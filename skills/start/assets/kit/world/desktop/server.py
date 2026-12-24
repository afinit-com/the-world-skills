"""The desktop companion's door into the harness: a loopback-only HTTP server.

    GET /snapshot   who is here (personas + portraits), what awaits approval, recent events
    GET /events     Server-Sent Events, one `data:` line per hub event; `since=<id>` or
                    the Last-Event-ID header replays what the window missed
    POST /say       {"text", "thread_ts"?, "to"?} — talk to the bots from the window; the
                    harness answers and Slack gets a copy (world/slack/desktop_input.py)
    POST /approvals/<msg_ts>  {"decision": "approve"|"deny"} — decide an open ask as the
                    approver; the same code a Slack button click runs

🔒 Why a token on a loopback port: 127.0.0.1 keeps other machines out, not other
programs. Any local process, and any web page the user has open (through DNS
rebinding or a plain fetch), can reach a loopback port. The token is the only thing
that makes "the desktop window" a narrower audience than "everything on this Mac", and
since this server can approve, that difference is the approval gate. So:

  - every request needs `Authorization: Bearer <token>` (or `?token=` for an
    EventSource, which cannot set headers), compared in constant time;
  - the Host header must name the loopback address, which is what defeats rebinding;
  - CORS answers only the origins in DesktopConfig.allowed_origins.

The token and port are written to `.the-world/desktop.json` (owner-only on POSIX),
which is where the desktop app reads them. A fresh token every start, unless the env
var DesktopConfig.token_env pins one.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import secrets
from typing import TYPE_CHECKING

from aiohttp import web

from .hub import DesktopHub, pending_view

if TYPE_CHECKING:
    from ..harness import Harness

HEARTBEAT_S = 15.0  # SSE comment line; keeps idle proxies and the window's watchdog quiet
LOOPBACK = "127.0.0.1"


def _portrait_src(harness: "Harness", portrait: str) -> str:
    """A URL as-is, a harness-local image file as a data URI, anything else as ""."""
    if not portrait or portrait.startswith(("https://", "http://")):
        return portrait
    from ..world_map import _portrait

    try:
        return _portrait(harness.home, portrait)
    except (OSError, ValueError) as exc:
        harness.log(f"desktop: portrait {portrait!r} not shown ({exc})")
        return ""


def snapshot(harness: "Harness", state: dict, hub: DesktopHub, listener=None) -> dict:
    main_key = harness.main_persona.key
    personas = [
        {"key": p.key, "display": p.display, "main": p.key == main_key,
         "portrait": _portrait_src(harness, p.portrait)}
        for p in harness.personas.values()
    ]
    return {
        "harness": harness.name,
        "personas": personas,
        "pending_approvals": pending_view(state),
        "last_event_id": hub.recent[-1]["id"] if hub.recent else 0,
        "recent": list(hub.recent),
        "slack": _slack_link(harness, listener),
    }


def _slack_link(harness: "Harness", listener) -> dict | None:
    """Where the window's "open in Slack" goes: the home channel, once Slack has said
    which workspace it is. None until then, or when the harness has no Slack."""
    team = getattr(listener, "team_id", "")
    slack = getattr(harness, "slack", None)
    channel = slack.channel if slack is not None else None
    if not team or not channel:
        return None
    return {"team": team, "channel": channel}


class DesktopServer:
    def __init__(self, harness: "Harness", state: dict, hub: DesktopHub,
                 listener=None) -> None:
        self.harness = harness
        # The conversation channel, when it is connected; None means the window can watch
        # but not talk (poll-only harness, --no-slack, or a channel without desktop_say).
        self.listener = listener
        self.state = state
        self.hub = hub
        config = harness.desktop
        self.allowed_origins = frozenset(config.allowed_origins)
        self.token = os.environ.get(config.token_env) or secrets.token_urlsafe(32)
        self.port = config.port
        self.info_path = harness.home / ".the-world" / "desktop.json"
        self.app = web.Application(middlewares=[self._guard])
        self.app.router.add_get("/snapshot", self._snapshot)
        self.app.router.add_get("/events", self._events)
        self.app.router.add_post("/say", self._say)
        self.app.router.add_post("/approvals/{msg_ts}", self._decide)

    # --- the gate --------------------------------------------------------------

    def _allowed_host(self, host: str) -> bool:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        return name in (LOOPBACK, "localhost")

    def _authorized(self, request: web.Request) -> bool:
        header = request.headers.get("Authorization", "")
        given = header[7:] if header.startswith("Bearer ") else request.query.get("token", "")
        return bool(given) and hmac.compare_digest(given.encode(), self.token.encode())

    def _cors(self, request: web.Request, response: web.StreamResponse) -> None:
        origin = request.headers.get("Origin")
        if origin and origin in self.allowed_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Headers"] = (
                "Authorization, Content-Type, Last-Event-ID"
            )
            response.headers["Access-Control-Allow-Methods"] = "GET, POST"
            response.headers["Vary"] = "Origin"

    @web.middleware
    async def _guard(self, request: web.Request, handler):
        if not self._allowed_host(request.host or ""):
            return web.Response(status=421, text="loopback only")
        if request.method == "OPTIONS":  # CORS preflight carries no credentials
            response = web.Response(status=204)
            self._cors(request, response)
            return response
        if not self._authorized(request):
            response = web.Response(status=401, text="token required")
            self._cors(request, response)
            return response
        response = await handler(request)
        if not response.prepared:  # an SSE stream already set its headers in _events
            self._cors(request, response)
        return response

    # --- handlers --------------------------------------------------------------

    async def _snapshot(self, request: web.Request) -> web.Response:
        return web.json_response(snapshot(self.harness, self.state, self.hub, self.listener),
                                 dumps=lambda o: json.dumps(o, ensure_ascii=False))

    def _channel_call(self, name: str):
        """The connected channel's desktop method, or None when the window can only watch."""
        call = getattr(self.listener, name, None)
        return call if call is not None and self.listener.ready.is_set() else None

    @staticmethod
    async def _json_body(request: web.Request) -> dict | None:
        try:
            body = await request.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    async def _decide(self, request: web.Request) -> web.Response:
        decide = self._channel_call("desktop_decide")
        if decide is None:
            return web.json_response({"error": "slack is not connected"}, status=503)
        from ..slack.desktop_input import DesktopInputError

        decision = (await self._json_body(request) or {}).get("decision")
        if decision not in ("approve", "deny"):
            return web.json_response({"error": 'decision is "approve" or "deny"'}, status=400)
        try:
            done = await decide(request.match_info["msg_ts"], decision == "approve")
        except DesktopInputError as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)
        return web.json_response(done, status=202)

    async def _say(self, request: web.Request) -> web.Response:
        say = self._channel_call("desktop_say")
        if say is None:
            return web.json_response({"error": "slack is not connected"}, status=503)
        from ..slack.desktop_input import DesktopInputError

        body = await self._json_body(request)
        if body is None:
            return web.json_response({"error": "body must be a JSON object"}, status=400)
        if not all(isinstance(body[k], str) for k in ("text", "thread_ts", "to") if k in body):
            return web.json_response({"error": "text, thread_ts and to are strings"}, status=400)
        try:
            sent = await say(body.get("text", ""), thread_ts=body.get("thread_ts"),
                             to=body.get("to"))
        except DesktopInputError as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)
        return web.json_response(sent, status=202)

    async def _events(self, request: web.Request) -> web.StreamResponse:
        try:
            last_id = int(request.headers.get("Last-Event-ID") or request.query.get("since") or 0)
        except ValueError:
            last_id = 0
        response = web.StreamResponse(headers={
            "Content-Type": "text/event-stream", "Cache-Control": "no-cache",
        })
        self._cors(request, response)
        await response.prepare(request)
        # Subscribe before replaying, so nothing published during the replay is lost;
        # an event both replayed and queued is skipped by id.
        queue = self.hub.subscribe()
        try:
            sent = last_id
            for event in self.hub.since(last_id):
                await self._send(response, event)
                sent = event["id"]
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), HEARTBEAT_S)
                except asyncio.TimeoutError:
                    await response.write(b": keepalive\n\n")
                    continue
                if event is None:  # the hub dropped this window for falling behind
                    break
                if event["id"] > sent:
                    await self._send(response, event)
                    sent = event["id"]
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self.hub.unsubscribe(queue)
        return response

    @staticmethod
    async def _send(response: web.StreamResponse, event: dict) -> None:
        data = json.dumps(event, ensure_ascii=False)
        await response.write(f"id: {event['id']}\nevent: {event['type']}\ndata: {data}\n\n".encode())

    # --- lifecycle -------------------------------------------------------------

    def _write_info(self, port: int) -> None:
        self.info_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.info_path.with_suffix(".json.tmp")
        body = json.dumps({"url": f"http://{LOOPBACK}:{port}", "token": self.token,
                           "harness": self.harness.name, "pid": os.getpid()})
        # Created owner-only, not chmod'ed after: the token must never exist on disk
        # readable by others, even for a moment.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        tmp.replace(self.info_path)

    async def start(self, stop: asyncio.Event) -> None:
        # The streams are closed by hand below, so there is nothing left to wait long for.
        runner = web.AppRunner(self.app, access_log=None, shutdown_timeout=2.0)
        await runner.setup()
        try:
            await web.TCPSite(runner, LOOPBACK, self.port).start()
            port = runner.addresses[0][1]
            self._write_info(port)
        except OSError as exc:
            self.harness.log(f"desktop: could not start on {LOOPBACK}:{self.port} ({exc}) — "
                             "the desktop companion is off; the harness runs on")
            await runner.cleanup()
            return
        self.harness.log(f"desktop: listening on http://{LOOPBACK}:{port} "
                         f"(token in {self.info_path.relative_to(self.harness.home)})")
        try:
            await stop.wait()
        finally:
            with contextlib.suppress(FileNotFoundError):
                self.info_path.unlink()
            self.hub.close()
            await runner.cleanup()
