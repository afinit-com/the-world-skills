"""Talking to the bots from the desktop window — the harness answers, Slack keeps the record.

Mixed into SlackListener, so `self` is the listener. world/desktop/server.py's POST /say
calls `desktop_say` and POST /approvals/<msg_ts> calls `desktop_decide`; nothing on the
Slack side calls either.

What saying something does, in order:
  1. posts a COPY of what the person typed into the home channel, through the main bot
     token under DesktopConfig.mirror_name, so the Slack thread stays the whole record;
  2. hands it to _dispatch_human, the same function a person's Slack message goes
     through, exactly once, rooted at that copy. So the window gets the rules a person in
     Slack gets: the bot-hop budget starts over, and a harness that speaks through one
     face (SlackConfig.escalate_human_mentions) passes the message on to it.

Who is speaking: the primary approver (`desktop_person`). The token in desktop.json is
readable only by the user running this harness, and APPROVER_SLACK_ID is the one person
the harness knows by name. It is never the driver or a guest bot, whose messages follow
narrower rules. With no approver set the message is still answered, attributed to nobody.
Typing "승인" here decides nothing: a decision is a request of its own.

🔒 The copy must never be answered a second time by the Slack path. It is our own
bot's message, and the listener already ignores those — except one that @-mentions a
DIFFERENT persona, which is a bot-to-bot handoff (listener._dispatch_bot_hop). "@두리
이거 봐줘" typed in the window would then be answered twice. Two independent locks:

  - the text is Slack-escaped (& < >), so no `<@U…>`, `<!here>` or link can exist in it —
    MENTION_RE has nothing to find, whatever the person typed;
  - the copy carries message metadata (MIRROR_EVENT), and _on_request drops any event
    that has it, before any routing.

The first is what actually holds: Slack's delivery of metadata in message events is not
something this file controls. The second is there so the intent is a line of code, not a
property of escaping. The turn gets the escaped text too, which is what Slack would have
delivered had the person typed the same thing there; an escalation quotes it into a post.
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING

from .as_human import safe_text
from .post import SLACK_CHUNK, slack_call, thread_channel

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from slack_sdk.web.async_client import AsyncWebClient

    from ..harness import Harness

MIRROR_EVENT = "world_desktop_mirror"
MAX_DESKTOP_TEXT = 3500  # with SLACK_CHUNK below: one Slack message, never chunked
_SLACK_TS = re.compile(r"\d{9,}\.\d{1,9}")


class DesktopInputError(ValueError):
    """A request the window should fix (bad text, unknown thread). Its message is shown."""

    status = 400


class DesktopForbiddenError(DesktopInputError):
    """The harness has no one the window could be deciding as."""

    status = 403


class DesktopConflictError(DesktopInputError):
    """The ask is no longer open: already decided (here or in Slack), or never existed."""

    status = 409


class DesktopSlackError(DesktopInputError):
    """Slack refused the copy, so nothing was said and nobody will answer."""

    status = 502


def is_desktop_mirror(event: dict) -> bool:
    return (event.get("metadata") or {}).get("event_type") == MIRROR_EVENT


def desktop_person(harness: "Harness") -> str:
    """The Slack user a request from the window counts as, or "" when there is none (see
    the module docstring). is_approver refuses an ID that is also the driver's or a guest
    bot's, and so does this."""
    approver = harness.slack.approver or ""
    return approver if harness.slack.is_approver(approver) else ""


def desktop_speaker(harness: "Harness", message: dict) -> str:
    """Whose words a thread message of our own bot holds, when it is a copy from the
    window: the person, as a transcript names people. "" for any other message. Read off
    the name it was posted under, because reading metadata back needs one more scope."""
    desktop = getattr(harness, "desktop", None)
    if desktop is None or message.get("username") != desktop.mirror_name:
        return ""
    return desktop_person(harness) or desktop.mirror_name


def slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class DesktopInputMixin:
    harness: "Harness"
    state: dict
    web: "AsyncWebClient | None"
    _desktop_turns: set[asyncio.Task]

    def _desktop_target(self, thread_ts: str | None, to: str | None) -> str:
        """Who answers: the persona the window named, else the thread's owner, else main.
        The same order the Slack path uses for a human message."""
        personas = self.harness.personas
        if to:
            if to not in personas:
                raise DesktopInputError(f"unknown persona {to!r}")
            return to
        owner = self.state["threads"].get(thread_ts or "", {}).get("persona")
        return owner if owner in personas else self.harness.main_persona.key

    async def desktop_say(self, text: str, *, thread_ts: str | None = None,
                          to: str | None = None) -> dict:
        text = safe_text(text or "", posting=True).strip()
        if not text:
            raise DesktopInputError("empty message")
        escaped = slack_escape(text)
        if len(text) > MAX_DESKTOP_TEXT or len(escaped) > SLACK_CHUNK:
            raise DesktopInputError(f"message too long for one Slack message (about {MAX_DESKTOP_TEXT} characters)")
        home = self.harness.slack.channel
        if thread_ts is not None:
            if not _SLACK_TS.fullmatch(thread_ts):
                raise DesktopInputError("thread_ts is not a Slack timestamp")
            if thread_channel(self, thread_ts) != home:
                # Other people's channel, and the window shows nothing said in it. Posting
                # there needs a mention made there.
                raise DesktopInputError("that thread is in a guest channel; reply to it in Slack")
        target = self._desktop_target(thread_ts, to)

        try:
            resp = await slack_call(self.web, "chat_postMessage",
                channel=home, text=escaped, thread_ts=thread_ts,
                username=self.harness.desktop.mirror_name,
                metadata={"event_type": MIRROR_EVENT, "event_payload": {"to": target}},
            )
        except Exception as exc:  # noqa: BLE001 — the window has to hear that nothing was said
            self.harness.log(f"desktop: the message was not posted to Slack ({exc!r})")
            raise DesktopSlackError("Slack did not take the message; see the harness log") from exc
        ts = resp["ts"]
        root = thread_ts or ts
        # Whichever delivery of the copy arrives (before or after this line), nothing on
        # the Slack path may act on it; see the module docstring.
        self._mark_handled(ts)

        person = desktop_person(self.harness)
        event = {"ts": ts, "user": person, "text": escaped, "channel": home, "via": "desktop"}
        # `to` stands in for the @-mention, so this counts as one even in a new thread.
        self._desktop_task(self._dispatch_human(
            root, escaped, event, "app_mention", ts, person, [target]))
        return {"ts": ts, "thread_ts": root, "to": target}

    async def desktop_decide(self, msg_ts: str, approve: bool) -> dict:
        """Approve or deny the open ask whose card is `msg_ts`, as the approver.

        🔒 The window is trusted as the approver because it holds the desktop token, which
        only this harness's OS user can read (desktop.json is owner-only, and a harness
        with an allow_bash agent does not start with a desktop, see docs/desktop.md). The
        approver it stands for still has to pass is_approver, the check a click passes
        (desktop_person), and it fails closed the same way: with no APPROVER_SLACK_ID there
        is no one to decide as, so nothing is decided. A co_approver alone is a relay bot,
        and a list of further approvers does not say which of them is at the desk.

        From there it is the button's own code: claim_ask, then settle_ask."""
        if not _SLACK_TS.fullmatch(msg_ts or ""):
            raise DesktopInputError("msg_ts is not a Slack timestamp")
        slack = self.harness.slack
        person = desktop_person(self.harness)
        if not person:
            raise DesktopForbiddenError(
                f"{slack.approver_env} names no one who may approve, so nothing was decided")
        entry = self.claim_ask(msg_ts)
        if entry is None:
            raise DesktopConflictError("that ask is no longer open")
        thread_ts = entry.get("thread_ts") or msg_ts

        async def resolve_buttons(result_line: str) -> None:
            await self.resolve_card(self.ask_blocks(entry), thread_ts, msg_ts,
                                    f"{result_line} · {self.harness.desktop.mirror_name}")

        self._desktop_task(self.settle_ask(
            entry, approve, msg_ts=msg_ts, thread_ts=thread_ts, value="", clicker=person,
            resolve_buttons=resolve_buttons, kind="desktop"))
        return {"msg_ts": msg_ts, "thread_ts": thread_ts,
                "decision": "approved" if approve else "denied"}

    def _desktop_task(self, work: "Coroutine") -> None:
        """Run a turn the window started, after its request was answered."""
        turn = asyncio.create_task(work)
        # Held so the turn is not garbage-collected mid-flight; dropped when it ends.
        self._desktop_turns.add(turn)
        turn.add_done_callback(self._desktop_turn_done)

    def _desktop_turn_done(self, turn: asyncio.Task) -> None:
        self._desktop_turns.discard(turn)
        if not turn.cancelled() and turn.exception() is not None:
            self.harness.log(f"desktop: a turn started from the window failed: {turn.exception()!r}")
