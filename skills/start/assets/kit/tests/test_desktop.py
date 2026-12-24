"""world.desktop: the hub the Slack path publishes to, and the loopback server a desktop
window reads it from (token, Host check, CORS, snapshot, SSE replay)."""
import asyncio
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from world.desktop import DesktopHub
from world.desktop.hub import SUBSCRIBER_QUEUE
from world.desktop.server import DesktopServer
from world.process.ledger import mark_decisions_live
from world.process.orchestrator import flush_run_log
from world.process.spawn import run_agent_oneshot
from world.slack.blocks import card
from world.slack.desktop_input import MIRROR_EVENT
from world.slack.listener import MAX_BOT_HOPS, SlackListener
from world.slack.ui import ToolTrail
from world.toolkit import result, tool
from world.types import (
    ENGLISH_APPROVAL_PHRASES,
    Agent,
    DesktopConfig,
    Persona,
    PollTrigger,
    RunResult,
    SlackConfig,
    StatusPhrases,
)

TOKEN = "t" * 43


class HubTests(unittest.TestCase):
    def test_ids_increase_and_since_replays(self):
        hub = DesktopHub()
        first = hub.publish("say", text="a")
        hub.publish("say", text="b")
        self.assertEqual([e["text"] for e in hub.since(first["id"])], ["b"])

    def test_dedup_keys_on_kind_and_value(self):
        hub = DesktopHub()
        self.assertIsNotNone(hub.publish("human", dedup="1.1", text="hi"))
        self.assertIsNone(hub.publish("human", dedup="1.1", text="hi"))
        self.assertIsNotNone(hub.publish("say", dedup="1.1", text="hi"))

    def test_a_window_that_stops_reading_is_closed_not_skipped(self):
        hub = DesktopHub()
        queue = hub.subscribe()
        for i in range(SUBSCRIBER_QUEUE + 5):
            hub.publish("say", text=str(i))
        items = [queue.get_nowait() for _ in range(queue.qsize())]
        self.assertIsNone(items[-1])
        self.assertEqual(len(items), SUBSCRIBER_QUEUE + 1)
        hub.publish("say", text="later")  # no longer delivered, no error
        self.assertTrue(queue.empty())


def harness(home: Path, hub: DesktopHub) -> SimpleNamespace:
    main = Persona(key="mina", display="미나", portrait="https://example.com/mina.png")
    duri = Persona(key="duri", display="두리")
    return SimpleNamespace(
        name="test-world", home=home, main_persona=main,
        personas={"mina": main, "duri": duri},
        desktop=DesktopConfig(token_env="WORLD_DESKTOP_TOKEN_UNSET_IN_TESTS"),
        desktop_hub=hub, log=lambda msg: None,
    )


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hub = DesktopHub()
        state = {"pending_approvals": [{"msg_ts": "9.9", "thread_ts": "1.0", "requester": "mina",
                                        "summary": "PR #131 머지", "ts": 1.0, "secret": "x"}]}
        self.server = DesktopServer(harness(Path(self.tmp.name), self.hub), state, self.hub)
        self.server.token = TOKEN
        self.client = TestClient(TestServer(self.server.app, host="127.0.0.1"))
        await self.client.start_server()
        self.auth = {"Authorization": f"Bearer {TOKEN}"}

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def test_no_token_no_entry(self):
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            resp = await self.client.get("/snapshot", headers=headers)
            self.assertEqual(resp.status, 401)

    async def test_a_rebound_hostname_is_refused_even_with_the_token(self):
        resp = await self.client.get("/snapshot", headers={**self.auth, "Host": "evil.example:80"})
        self.assertEqual(resp.status, 421)

    async def test_snapshot_shows_personas_and_asks_only(self):
        self.hub.publish("say", persona="mina", text="안녕하세요~")
        resp = await self.client.get("/snapshot", headers=self.auth)
        body = await resp.json()
        self.assertEqual([p["key"] for p in body["personas"]], ["mina", "duri"])
        self.assertTrue(body["personas"][0]["main"])
        self.assertEqual(body["personas"][0]["portrait"], "https://example.com/mina.png")
        self.assertEqual(body["pending_approvals"][0]["summary"], "PR #131 머지")
        self.assertNotIn("secret", body["pending_approvals"][0])
        self.assertEqual(body["last_event_id"], 1)

    async def test_an_ask_is_shown_with_every_file_the_card_named(self):
        """The entry's own `summary` is cut to 300 characters. Someone approving from the
        window must read the same files as someone approving from Slack."""
        full = "가" * 400 + "\n대상 1개 파일: `migrations/001.sql`"
        self.server.state["pending_approvals"][0].update(summary=full[:300], request_summary=full)
        body = await (await self.client.get("/snapshot", headers=self.auth)).json()
        self.assertEqual(body["pending_approvals"][0]["summary"], full)

    async def test_slack_link_appears_once_slack_named_the_workspace(self):
        body = await (await self.client.get("/snapshot", headers=self.auth)).json()
        self.assertIsNone(body["slack"])  # no listener yet: nothing to link to
        self.server.listener = SimpleNamespace(team_id="T123")
        self.server.harness.slack = SimpleNamespace(channel="C456")
        body = await (await self.client.get("/snapshot", headers=self.auth)).json()
        self.assertEqual(body["slack"], {"team": "T123", "channel": "C456"})

    async def test_cors_answers_only_the_desktop_origin(self):
        ok = await self.client.get("/snapshot", headers={**self.auth, "Origin": "tauri://localhost"})
        self.assertEqual(ok.headers.get("Access-Control-Allow-Origin"), "tauri://localhost")
        other = await self.client.get("/snapshot", headers={**self.auth, "Origin": "https://evil.example"})
        self.assertNotIn("Access-Control-Allow-Origin", other.headers)
        pre = await self.client.options("/snapshot", headers={"Origin": "tauri://localhost"})
        self.assertEqual(pre.status, 204)

    async def test_events_replay_since_then_stream_live(self):
        self.hub.publish("say", text="missed")
        self.hub.publish("say", text="seen")
        resp = await self.client.get("/events", params={"token": TOKEN, "since": "1"})
        self.assertEqual(resp.headers["Content-Type"], "text/event-stream")
        replayed = await read_event(resp)
        self.assertEqual(replayed["text"], "seen")
        await asyncio.sleep(0)  # let the handler reach its queue
        self.hub.publish("working", persona="mina", tool="Read")
        live = await read_event(resp)
        self.assertEqual((live["id"], live["type"]), (3, "working"))
        resp.close()

    async def test_info_file_is_owner_only_and_removed_on_stop(self):
        stop = asyncio.Event()
        task = asyncio.create_task(self.server.start(stop))
        for _ in range(100):
            if self.server.info_path.exists():
                break
            await asyncio.sleep(0.01)
        info = json.loads(self.server.info_path.read_text())
        self.assertEqual(info["token"], TOKEN)
        self.assertTrue(info["url"].startswith("http://127.0.0.1:"))
        if hasattr(self.server.info_path.stat(), "st_mode") and not _windows():
            self.assertEqual(self.server.info_path.stat().st_mode & 0o777, 0o600)
        stop.set()
        await task
        self.assertFalse(self.server.info_path.exists())

    async def test_an_open_window_does_not_hold_up_the_shutdown(self):
        import aiohttp

        stop = asyncio.Event()
        task = asyncio.create_task(self.server.start(stop))
        while not self.server.info_path.exists():
            await asyncio.sleep(0.01)
        url = json.loads(self.server.info_path.read_text())["url"]
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{url}/events", headers=self.auth) as stream:
                self.assertEqual(stream.status, 200)
                stop.set()
                await asyncio.wait_for(task, 1.5)
                self.assertEqual(await stream.content.read(), b"")

    async def test_a_port_in_use_turns_the_companion_off_and_nothing_else(self):
        logged = []
        self.server.harness.log = logged.append
        self.server.port = self.client.port
        await asyncio.wait_for(self.server.start(asyncio.Event()), 2)
        self.assertIn("the desktop companion is off", logged[0])
        self.assertFalse(self.server.info_path.exists())


class OptInTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_harness_without_a_desktop_opens_no_port(self):
        from world import Harness

        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(dry_run=False, once=False)
            off = Harness(name="off", home=tmp)
            self.assertIsNone(off.desktop_hub)
            with patch("world.desktop.server.DesktopServer") as server:
                self.assertIsNone(off._start_desktop({}, args, asyncio.Event()))
                on = Harness(name="on", home=tmp, desktop=DesktopConfig())
                for flag in ("dry_run", "once"):
                    short = SimpleNamespace(**{**vars(args), flag: True})
                    self.assertIsNone(on._start_desktop({}, short, asyncio.Event()))
                server.assert_not_called()


async def read_event(resp) -> dict:
    data = None
    while True:
        line = (await asyncio.wait_for(resp.content.readline(), 2)).decode().rstrip("\n")
        if line.startswith("data: "):
            data = json.loads(line[6:])
        elif line == "" and data is not None:
            return data


def _windows() -> bool:
    import os
    return os.name == "nt"


ENV = {
    "T_BOT": "xoxb-test", "T_CHANNEL": "C0HOME000", "T_APPROVER": "U0APPROVE",
    "T_DRIVER": "U0DRIVERB", "T_GUESTS": "C0GUEST00", "T_GUEST_BOTS": "U0HELPBOT",
    "T_RELAYS": "C0RELAY00", "T_CO": "U0FACEBOT", "T_DURI": "xoxb-duri",
}
HOME, GUEST, RELAY, APPROVER, PERSON = (
    "C0HOME000", "C0GUEST00", "C0RELAY00", "U0APPROVE", "U0PERSON0")
OURS, DURI = "U0MINA00", "U0DURI"


class NeverWithBashTests(unittest.IsolatedAsyncioTestCase):
    """An agent with Bash could read the token and approve its own request."""

    def harness(self, *, desktop: bool = True):
        from world import Harness

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@example.com",
                                      "commit", "-q", "--allow-empty", "-m", "x"]):
            subprocess.run(["git", *args], cwd=home, check=True)
        h = Harness(name="w", home=home, desktop=DesktopConfig() if desktop else None)
        self.logged = []
        h.log = self.logged.append
        return h

    @staticmethod
    def agent(name: str = "digger", *, allow_bash: bool = True) -> Agent:
        return Agent(name, PollTrigger(lambda *_: None), allow_bash=allow_bash)

    async def assert_refuses_to_start(self, h) -> None:
        for flags in ({}, {"once": True}, {"once": True, "dry_run": True}):
            args = SimpleNamespace(**{"once": False, "dry_run": False, "no_slack": True,
                                      "tick_interval": 60, **flags})
            with self.subTest(flags), self.assertRaisesRegex(ValueError, "allow_bash=True.*digger"):
                await asyncio.wait_for(h._main_async(args), 30)
            self.assertFalse((h.home / ".the-world" / "desktop.json").exists())
            self.assertFalse(h.state_path.exists())  # refused before anything was touched

    async def test_registering_an_agent_with_bash_is_refused_by_name(self):
        h = self.harness()
        with self.assertRaisesRegex(ValueError, r"allow_bash=True.*\(digger\).*approve its own"):
            h.register(self.agent("reader", allow_bash=False), self.agent())
        self.assertEqual([a.name for a in h.agents], ["reader"])

    async def test_bash_given_after_registering_is_refused_at_start(self):
        h = self.harness()
        agent = self.agent(allow_bash=False)
        h.register(agent)
        agent.allow_bash = True
        await self.assert_refuses_to_start(h)

    async def test_a_desktop_given_after_registering_is_refused_at_start(self):
        h = self.harness(desktop=False)
        h.register(self.agent())
        h.desktop = DesktopConfig()
        await self.assert_refuses_to_start(h)

    async def test_an_agent_put_on_the_list_by_hand_is_refused_at_start(self):
        h = self.harness()
        h.agents.append(self.agent())
        await self.assert_refuses_to_start(h)

    async def test_an_agent_given_bash_while_running_does_not_run(self):
        h = self.harness()
        h.runner = SimpleNamespace(provider="fake", run=AsyncMock(return_value=RunResult("ok", "hi")))
        for dry_run in (False, True):
            refused = await run_agent_oneshot(h, self.agent(), "dig", dry_run=dry_run)
            self.assertEqual(refused.status, "blocked")
            self.assertIn("approve its own request", refused.result_text)
        h.runner.run.assert_not_awaited()
        self.assertTrue(any("refused to spawn" in line for line in self.logged))
        ran = await run_agent_oneshot(h, self.agent(allow_bash=False), "read")
        self.assertEqual(ran.status, "ok")

    async def test_either_one_alone_is_fine(self):
        for desktop in (True, False):
            h = self.harness(desktop=desktop)
            h.runner = SimpleNamespace(provider="fake", run=AsyncMock(return_value=RunResult("ok", "hi")))
            agent = self.agent(allow_bash=not desktop)
            h.register(agent)
            await h._main_async(SimpleNamespace(once=True, dry_run=True, no_slack=True, tick_interval=60))
            self.assertEqual((await run_agent_oneshot(h, agent, "dig")).status, "ok")


class FakeSlack:
    """A Slack client that keeps what it was sent. Every message gets the next ts."""

    def __init__(self):
        self.messages: list[dict] = []
        self.updates: list[dict] = []
        self.next = 0

    async def chat_postMessage(self, **kwargs):  # noqa: N802 — Slack's name
        self.next += 1
        ts = f"1791768900.{self.next:06d}"
        self.messages.append({**kwargs, "ts": ts})
        return {"ts": ts}

    async def chat_update(self, **kwargs):
        self.updates.append(kwargs)
        return {"ts": kwargs["ts"]}

    async def conversations_replies(self, *, channel, ts, **_):
        return {"messages": [m for m in self.messages if ts in (m["ts"], m.get("thread_ts"))]}

    def __getattr__(self, name):  # reactions, thread status, ephemerals
        if name.startswith("__"):
            raise AttributeError(name)
        return AsyncMock(return_value={"ok": True})


class SlackCase(unittest.IsolatedAsyncioTestCase):
    """A real Harness and SlackListener over FakeSlack: only the network is fake."""

    def setUp(self):
        env = patch.dict("os.environ", ENV)
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(flush_run_log)  # runs first: a queued write would race the rmtree
        self.home = Path(tmp.name)

    def listener(self, *, desktop=DesktopConfig(), harness=None, **slack) -> SlackListener:
        from world import Harness

        config = {
            "bot_token_env": "T_BOT", "channel_env": "T_CHANNEL", "approver_env": "T_APPROVER",
            "driver_env": "T_DRIVER", "guest_channels_env": "T_GUESTS",
            "guest_bots_env": "T_GUEST_BOTS", "relay_channels_env": "T_RELAYS", **slack}
        h = Harness(
            name="test-world", home=self.home, slack=SlackConfig(**config), desktop=desktop,
            main_persona=Persona(key="mina", display="미나"),
            extra_personas=[Persona(key="duri", display="두리", bot_token_env="T_DURI")],
            **(harness or {}))
        h.log = lambda msg: None
        state = {"threads": {}, "pending_approvals": [], "approved_threads": {}, "worktrees": {}}
        obj = SlackListener(h, state, lambda: None)
        self.web = FakeSlack()
        obj.web = self.web
        for key, user in (("mina", OURS), ("duri", DURI)):
            obj.identities[key].update(web=self.web, user_id=user)
            obj.user_to_identity[user] = key
        obj.bot_user_id = OURS
        obj.ready.set()
        return obj

    async def deliver(self, obj, **event):
        event = {"type": "message", "channel": HOME, **event}
        await obj._on_request(
            SimpleNamespace(send_socket_mode_response=AsyncMock()),
            SimpleNamespace(type="events_api", envelope_id="e", payload={"event": event}))

    @staticmethod
    def events(obj, kind: str) -> list[dict]:
        return [e for e in obj.harness.desktop_hub.recent if e["type"] == kind]


class SayEventTests(SlackCase):
    """What the window shows is what people read in Slack: Block Kit, one event a post."""

    async def test_a_reply_split_across_messages_is_one_whole_event(self):
        obj = self.listener()
        text = "\n\n".join(f"문단 {i}" for i in range(120))
        ts = await obj.post(text, identity="mina", thread_ts="1.0")
        self.assertGreater(len(self.web.messages), 2)
        (event,) = self.events(obj, "say")
        self.assertEqual((event["text"], event["ts"], event["thread_ts"]), (text, ts, "1.0"))
        self.assertEqual((event["persona"], event["display"]), ("mina", "미나"))

    async def test_a_new_thread_is_rooted_at_its_first_message(self):
        obj = self.listener()
        ts = await obj.post("\n\n".join(["문단"] * 60), identity="mina")
        self.assertEqual(self.events(obj, "say")[0]["thread_ts"], ts)

    async def test_a_card_shows_its_blocks_not_the_notification_fallback(self):
        obj = self.listener()
        body = "본문 한 줄\n" * 1500
        text, blocks = card("배포 대기", fields={"모델": "`r12`"}, body=body, context="monitor")
        self.assertNotIn("monitor", text)  # the fallback is cut before the end
        await obj.post(text, identity="mina", blocks=blocks)
        shown = self.events(obj, "say")[0]["text"]
        for part in ("배포 대기", "*모델*: `r12`", "monitor"):
            self.assertIn(part, shown)
        self.assertEqual(shown.count("본문"), 1500)

    async def test_buttons_under_plain_text_keep_the_text(self):
        obj = self.listener()
        await obj.post("고를까요?", identity="mina", blocks=[{"type": "actions", "elements": []}])
        self.assertEqual(self.events(obj, "say")[0]["text"], "고를까요?")

    async def test_the_app_speaking_as_itself_carries_the_harness_name(self):
        obj = self.listener()
        await obj.post("[승인됨]")
        self.assertEqual(self.events(obj, "say")[0]["display"], "test-world")

    async def test_other_peoples_channels_are_not_shown(self):
        obj = self.listener()
        obj.state["threads"]["5.0"] = {"persona": "mina", "channel": GUEST}
        await obj.post("승인됨", channel=RELAY)
        await obj.post("게스트 답", thread_ts="5.0")
        self.assertEqual(self.events(obj, "say"), [])
        self.assertEqual([m["channel"] for m in self.web.messages], [RELAY, GUEST])

    async def test_the_tool_trail_and_its_edits_are_not_speech(self):
        obj = self.listener()
        trail = ToolTrail(obj, "mina", "1.0", "1.0", StatusPhrases())
        with patch("world.slack.ui.STATUS_UPDATE_MIN_S", 0):
            await trail.tool("mcp__kit__Read", {"path": "a"})
            await trail.tool("Grep", {"q": "b"})
            await trail.finish(True)
        self.assertEqual((len(self.web.messages), len(self.web.updates)), (1, 2))
        self.assertEqual(self.events(obj, "say"), [])
        self.assertEqual([(e["tool"], e["count"]) for e in self.events(obj, "working")],
                         [("Read", 1), ("Grep", 2)])
        self.assertEqual([e["ok"] for e in self.events(obj, "idle")], [True])

    async def test_a_quiet_trail_still_moves_the_character(self):
        obj = self.listener()
        trail = ToolTrail(obj, "mina", "1.0", "1.0", StatusPhrases(), detail="quiet")
        await trail.tool("Read", {})
        await trail.finish(True)
        self.assertEqual(self.web.messages, [])
        self.assertEqual([e["type"] for e in obj.harness.desktop_hub.recent], ["working", "idle"])

    async def test_an_ask_the_window_cannot_answer_is_still_shown(self):
        obj = self.listener()
        await obj.post_hop_buttons("1.0", "mina", "duri", "이어서", 4)
        await obj.ask_worktree_cleanup("1.0", "/w", "b")
        hop, cleanup = self.events(obj, "say")
        self.assertIn("두리", hop["text"])
        self.assertIn("워크트리", cleanup["text"])
        self.assertEqual(hop["ts"], self.web.messages[0]["ts"])

    async def test_without_a_desktop_posting_is_unchanged(self):
        obj = self.listener(desktop=None)
        self.assertTrue(await obj.post("안녕", identity="mina"))
        self.assertIsNone(obj.harness.desktop_hub)


class HumanEventTests(SlackCase):
    async def test_a_message_delivered_twice_is_shown_once(self):
        obj = self.listener()
        obj._handle_mention = AsyncMock()
        for etype in ("message", "app_mention"):
            await self.deliver(obj, type=etype, user=APPROVER, text=f"<@{OURS}> 할 일?", ts="7.1")
        (human,) = self.events(obj, "human")
        self.assertEqual((human["me"], human["to"], human["ts"]), (True, "mina", "7.1"))

    async def test_a_mention_in_a_guest_channel_is_not_shown(self):
        obj = self.listener()
        obj._handle_mention = AsyncMock()
        await self.deliver(obj, channel=GUEST, user=PERSON, text=f"<@{OURS}> 봐줘", ts="8.1")
        obj._handle_mention.assert_awaited_once()
        self.assertEqual(self.events(obj, "human"), [])



class HttpCase(SlackCase):
    """The window's requests over a real loopback socket, into a real listener."""

    async def connect(self, obj) -> TestClient:
        server = DesktopServer(obj.harness, obj.state, obj.harness.desktop_hub, obj)
        server.token = TOKEN
        client = TestClient(TestServer(server.app, host="127.0.0.1"),
                            headers={"Authorization": f"Bearer {TOKEN}"})
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def post(self, client, path: str, body: dict) -> tuple[int, dict]:
        resp = await client.post(path, json=body)
        return resp.status, await resp.json()

    @staticmethod
    async def settle(obj) -> None:
        while obj._desktop_turns:
            await asyncio.gather(*obj._desktop_turns)


class SayTests(HttpCase):
    THREAD = "1791768800.000100"

    def talking(self, **config):
        obj = self.listener(**config)
        obj.state["threads"][self.THREAD] = {"persona": "duri"}
        obj._handle_mention = AsyncMock()
        return obj

    async def test_the_copy_is_escaped_labelled_and_answered_once(self):
        obj = self.talking()
        client = await self.connect(obj)
        status, sent = await self.post(client, "/say", {
            "text": f"<@{DURI}> <!here> 오늘 할 일 & 회의?", "to": "duri"})
        await self.settle(obj)
        escaped = f"&lt;@{DURI}&gt; &lt;!here&gt; 오늘 할 일 &amp; 회의?"
        (copy,) = self.web.messages
        self.assertEqual((copy["channel"], copy["text"], copy["thread_ts"]), (HOME, escaped, None))
        self.assertEqual(copy["username"], "🖥️ 데스크톱")
        self.assertEqual(copy["metadata"]["event_type"], MIRROR_EVENT)
        self.assertEqual((status, sent), (202, {"ts": copy["ts"], "thread_ts": copy["ts"], "to": "duri"}))
        obj._handle_mention.assert_awaited_once()
        root, text, event, target = obj._handle_mention.call_args.args
        self.assertEqual((root, text, target), (copy["ts"], escaped, "duri"))
        self.assertEqual(event["user"], APPROVER)
        (human,) = self.events(obj, "human")
        self.assertEqual((human["via"], human["me"], human["user"], human["text"]),
                         ("desktop", True, APPROVER, escaped))

    async def test_a_reply_goes_to_the_threads_owner(self):
        obj = self.talking()
        client = await self.connect(obj)
        _, sent = await self.post(client, "/say", {"text": "이어서", "thread_ts": self.THREAD})
        await self.settle(obj)
        self.assertEqual((sent["thread_ts"], sent["to"]), (self.THREAD, "duri"))
        self.assertEqual(self.web.messages[0]["thread_ts"], self.THREAD)

    async def test_the_copy_coming_back_from_slack_is_never_answered(self):
        """Every shape the copy can arrive in: with or without metadata, and before or
        after desktop_say marked its ts, in a tracked thread where our own bot naming
        another persona would otherwise be a handoff."""
        for copy in ({"metadata": {"event_type": MIRROR_EVENT}, "text": f"<@{DURI}> 봐줘"},
                     {"text": f"&lt;@{DURI}&gt; 봐줘"}):
            with self.subTest(copy=copy):
                obj = self.talking(respond_to_channel_messages=True)
                for etype in ("message", "app_mention"):
                    await self.deliver(obj, type=etype, user=OURS, bot_id="B1", ts="1791768901.1",
                                       thread_ts=self.THREAD, **copy)
                obj._handle_mention.assert_not_awaited()
        # The control: with a live mention and no metadata it IS a handoff.
        obj = self.talking()
        await self.deliver(obj, user=OURS, bot_id="B1", ts="1791768903.1", thread_ts=self.THREAD,
                           text=f"<@{DURI}> 봐줘")
        obj._handle_mention.assert_awaited_once()

    async def test_the_window_is_a_person_so_the_bot_hop_budget_starts_over(self):
        obj = self.talking()
        obj.state["threads"][self.THREAD].update(
            bot_hops=MAX_BOT_HOPS, hop_limit_notified=True, pending_hop={"to": "duri"})
        client = await self.connect(obj)
        await self.post(client, "/say", {"text": "계속해요", "thread_ts": self.THREAD})
        await self.settle(obj)
        self.assertEqual(obj.state["threads"][self.THREAD], {"persona": "duri"})
        self.assertFalse(obj._handle_mention.call_args.kwargs.get("bot_hop", False))

    async def test_a_harness_behind_one_face_passes_the_message_on(self):
        obj = self.talking(co_approver_env="T_CO", escalate_human_mentions=True)
        client = await self.connect(obj)
        _, sent = await self.post(client, "/say", {"text": f"<@{PERSON}> 이거 봐줘"})
        await self.settle(obj)
        obj._handle_mention.assert_not_awaited()
        _, handoff = self.web.messages
        self.assertEqual(handoff["thread_ts"], sent["ts"])
        self.assertIn("<@U0FACEBOT> &lt;@U0PERSON0&gt; 이거 봐줘", handoff["text"])
        self.assertNotIn(f"<@{PERSON}>", handoff["text"])

    async def test_a_guest_thread_is_refused_before_anything_is_posted(self):
        obj = self.talking()
        obj.state["threads"][self.THREAD]["channel"] = GUEST
        client = await self.connect(obj)
        status, body = await self.post(client, "/say", {"text": "hi", "thread_ts": self.THREAD})
        self.assertEqual(status, 400)
        self.assertIn("guest channel", body["error"])
        self.assertEqual(self.web.messages, [])

    async def test_nobody_is_named_when_the_approver_is_unset_or_a_bot(self):
        for env in ({"T_APPROVER": ""}, {"T_APPROVER": ENV["T_DRIVER"]},
                    {"T_APPROVER": ENV["T_GUEST_BOTS"]}):
            with self.subTest(env=env), patch.dict("os.environ", env):
                obj = self.talking()
                client = await self.connect(obj)
                status, _ = await self.post(client, "/say", {"text": "안녕"})
                await self.settle(obj)
                self.assertEqual(status, 202)
                self.assertEqual(obj._handle_mention.call_args.args[2]["user"], "")
                (human,) = self.events(obj, "human")
                self.assertEqual((human["user"], human["me"]), ("", False))

    async def test_typing_approve_decides_nothing(self):
        obj = self.talking()
        obj.state["pending_approvals"] = [{"msg_ts": "9.9", "thread_ts": self.THREAD}]
        client = await self.connect(obj)
        await self.post(client, "/say", {"text": "승인", "thread_ts": self.THREAD})
        await self.settle(obj)
        self.assertEqual(obj.state["approved_threads"], {})
        self.assertEqual(len(obj.state["pending_approvals"]), 1)

    async def test_a_later_turn_reads_the_copy_as_the_persons_words(self):
        obj = self.talking()
        client = await self.connect(obj)
        _, sent = await self.post(client, "/say", {"text": "3번 해줘"})
        await self.settle(obj)
        await obj.post("했어요", identity="mina", thread_ts=sent["ts"])
        for message in self.web.messages:
            message["user"] = OURS
        lines = (await obj._thread_transcript(sent["ts"])).splitlines()
        self.assertEqual(lines, [f"[{APPROVER}] 3번 해줘", "[mina] 했어요"])

    async def test_bad_requests_are_named_and_post_nothing(self):
        obj = self.talking()
        client = await self.connect(obj)
        for body in ({"text": "  "}, {}, {"text": "x" * 4000}, {"text": "<" * 3000}, {"text": 1},
                     {"text": "hi", "to": "nobody"}, {"text": "hi", "thread_ts": "../../etc"}, []):
            with self.subTest(body=str(body)[:40]):
                status, answer = await self.post(client, "/say", body)
                self.assertEqual(status, 400)
                self.assertTrue(answer["error"])
        self.assertEqual((await client.post("/say", data="text")).status, 400)
        self.assertEqual(self.web.messages, [])

    async def test_slack_refusing_the_copy_is_reported_and_starts_no_turn(self):
        obj = self.talking()
        obj.web = SimpleNamespace(chat_postMessage=AsyncMock(side_effect=RuntimeError("boom")))
        client = await self.connect(obj)
        status, body = await self.post(client, "/say", {"text": "hi"})
        self.assertEqual(status, 502)
        self.assertNotIn("boom", body["error"])
        obj._handle_mention.assert_not_awaited()

    async def test_without_a_connected_channel_the_window_can_only_watch(self):
        obj = self.talking()
        obj.ready.clear()
        client = await self.connect(obj)
        self.assertEqual((await self.post(client, "/say", {"text": "hi"}))[0], 503)

    async def test_the_token_the_host_and_the_origin_are_checked_here_too(self):
        obj = self.talking()
        client = await self.connect(obj)
        for headers, status in (({"Authorization": "Bearer wrong"}, 401), ({"Host": "evil.example"}, 421)):
            resp = await client.post("/say", json={"text": "hi"}, headers=headers)
            self.assertEqual(resp.status, status)
        for origin, allowed in (("tauri://localhost", "GET, POST"), ("https://evil.example", None)):
            pre = await client.options("/say", headers={"Origin": origin})
            self.assertEqual(pre.headers.get("Access-Control-Allow-Methods"), allowed)
        self.assertEqual(self.web.messages, [])



class DecideTests(HttpCase):
    """An ask raised by the real post_approval_buttons, decided over HTTP, and spent by a
    tool behind the real gate. Where it can, a test runs the Slack button beside it."""

    THREAD = "1791768800.000100"
    WAYS = ("button", "desktop")

    async def asked(self, *, files: dict | None = None, **config):
        """(listener, client, the card's ts, the gated tool, its worktree or None)."""
        obj = self.listener(**config)
        mark_decisions_live(obj.harness)
        obj.state["threads"][self.THREAD] = {"persona": "mina"}
        obj._handle_mention = AsyncMock()
        root = None
        if files is not None:
            root = Path(tempfile.mkdtemp(dir=self.home))
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            for name, body in files.items():
                (root / name).write_text(body)
            obj.state["worktrees"][str(root)] = {"thread_ts": self.THREAD}
        self.ran = 0

        @tool("publish", "posts the notes", {})
        async def publish(_args: dict) -> dict:
            self.ran += 1
            return result(0, "posted")

        duri = obj.harness.personas["duri"]
        duri.mention_tools = [publish]
        (gated,) = await obj._gated_write_tools(duri, self.THREAD)
        await obj.post_approval_buttons(self.THREAD, "PR #131 머지", requester="duri")
        return obj, await self.connect(obj), self.web.messages[-1]["ts"], gated, root

    def click(self, action: str, ts: str, user: str = APPROVER) -> dict:
        card_ = next(m for m in self.web.messages if m["ts"] == ts)
        button = card_["blocks"][-1]["elements"][0]
        return {"type": "block_actions", "user": {"id": user},
                "actions": [{"action_id": f"world_{action}", "value": button["value"]}],
                "message": {"ts": ts, "thread_ts": card_["thread_ts"], "blocks": card_["blocks"]}}

    async def decide(self, way: str, obj, client, ts: str, decision: str = "approve") -> None:
        if way == "button":
            await obj._on_interactive(self.click(decision, ts))
            return
        status, _ = await self.post(client, f"/approvals/{ts}", {"decision": decision})
        self.assertEqual(status, 202)
        await self.settle(obj)

    async def runs(self, gated) -> bool:
        return not (await gated.handler({})).get("is_error")

    def ledger(self, obj) -> list[dict]:
        path = obj.harness.ledger_path
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    async def test_a_window_decision_is_the_button_decision(self):
        """Everything a decision leaves behind, side by side: the grant, the ledger, what
        Slack was told, who is resumed. Only the way in is named differently."""
        for decision in ("approve", "deny"):
            left = {}
            for way in self.WAYS:
                obj, client, ts, gated, _ = await self.asked(files={"m.sql": "ALTER"})
                obj.harness.ledger_path.unlink(missing_ok=True)
                await self.decide(way, obj, client, ts, decision)
                (line,) = self.ledger(obj)
                self.assertEqual(line.pop("kind"), way)
                (update,) = self.web.updates
                self.assertNotIn("actions", [b["type"] for b in update["blocks"]])
                footer = update["blocks"][-1]["elements"][0]["text"]
                self.assertEqual(footer.endswith(" · 🖥️ 데스크톱"), way == "desktop")
                resume = obj._handle_mention.call_args
                left[way] = {
                    "grants": _without_times(obj.state["approved_threads"]),
                    "pending": obj.state["pending_approvals"],
                    "ledger": _without_times(line),
                    "card": update["blocks"][:-1],
                    "footer": footer.removesuffix(" · 🖥️ 데스크톱"),
                    "thread": [m["blocks"] for m in self.web.messages[1:]],
                    "resume": (resume.args, resume.kwargs),
                    "runs": [await self.runs(gated), await self.runs(gated)],
                }
            with self.subTest(decision=decision):
                self.assertEqual(left["desktop"], left["button"])
                self.assertEqual(left["desktop"]["runs"], [decision == "approve", False])
                self.assertEqual(left["desktop"]["pending"], [])
                self.assertIn("m.sql", str(left["desktop"]["card"]))
                self.assertEqual(left["desktop"]["resume"][0][3],
                                 "duri" if decision == "approve" else "mina")

    async def test_files_edited_after_the_decision_are_not_covered(self):
        for way in self.WAYS:
            with self.subTest(way=way):
                obj, client, ts, gated, root = await self.asked(files={"m.sql": "ALTER"})
                await self.decide(way, obj, client, ts)
                (root / "m.sql").write_text("DROP TABLE t")
                self.assertFalse(await self.runs(gated))
                self.assertEqual((self.ran, obj.state["approved_threads"]), (0, {}))

    async def test_files_edited_between_the_ask_and_the_decision(self):
        """The grant is pinned to the files as they are when the decision arrives, so an
        edit made while the approver was reading is part of what was approved, and one
        made afterwards is not. What matters here is that both ways in agree."""
        left = {}
        for way in self.WAYS:
            obj, client, ts, gated, root = await self.asked(files={"m.sql": "ALTER"})
            (root / "m.sql").write_text("ALTER TABLE t")
            (root / "extra.sql").write_text("new")
            await self.decide(way, obj, client, ts)
            left[way] = (_without_times(obj.state["approved_threads"]), await self.runs(gated))
        self.assertEqual(left["desktop"], left["button"])
        grants, ran = left["desktop"]
        self.assertTrue(ran)
        self.assertEqual(grants[self.THREAD]["scope_files"], ["extra.sql", "m.sql"])

    async def test_the_window_is_shown_the_files_the_card_names(self):
        obj, client, ts, _, _ = await self.asked(files={"m.sql": "ALTER"})
        snap = await (await client.get("/snapshot")).json()
        (ask,) = snap["pending_approvals"]
        self.assertEqual((ask["msg_ts"], ask["requester"]), (ts, "duri"))
        self.assertIn("`m.sql`", ask["summary"])
        self.assertEqual(self.events(obj, "approvals")[-1]["pending"], [ask])

    async def test_an_ask_is_decided_once_by_whoever_comes_first(self):
        """Two requests in flight together, then a late one, then a click in Slack."""
        obj, client, ts, gated, _ = await self.asked()
        answers = await asyncio.gather(*(
            self.post(client, f"/approvals/{ts}", {"decision": d}) for d in ("approve", "deny")))
        self.assertEqual(sorted(status for status, _ in answers), [202, 409])
        won = next(body["decision"] for status, body in answers if status == 202)
        await self.settle(obj)
        self.assertEqual((await self.post(client, f"/approvals/{ts}", {"decision": "approve"}))[0], 409)
        await obj._on_interactive(self.click("approve", ts))
        self.assertEqual([line["decision"] for line in self.ledger(obj)], [won])
        self.assertEqual(await self.runs(gated), won == "approved")
        self.assertFalse(await self.runs(gated))
        obj._handle_mention.assert_awaited_once()

    async def test_an_ask_answered_in_slack_is_gone_from_the_window(self):
        for how in ("click", "typed"):
            with self.subTest(how=how):
                obj, client, ts, _, _ = await self.asked()
                if how == "click":
                    await obj._on_interactive(self.click("deny", ts))
                else:
                    await self.deliver(obj, user=APPROVER, text="승인", ts="1791769000.1",
                                       thread_ts=self.THREAD)
                self.assertEqual(self.events(obj, "approvals")[-1]["pending"], [])
                status, body = await self.post(client, f"/approvals/{ts}", {"decision": "approve"})
                self.assertEqual((status, body["error"]), (409, "that ask is no longer open"))

    async def test_with_no_one_to_decide_as_nothing_is_decided(self):
        driver, guest = ENV["T_DRIVER"], ENV["T_GUEST_BOTS"]
        for name, env, config in (
            ("unset", {"T_APPROVER": ""}, {}),
            ("only a co-approver", {"T_APPROVER": ""}, {"co_approver_env": "T_CO"}),
            ("only a list", {"T_APPROVER": "", "T_MORE": PERSON}, {"approvers_env": "T_MORE"}),
            ("the driver", {"T_APPROVER": driver}, {}),
            ("a guest bot", {"T_APPROVER": guest}, {}),
        ):
            with self.subTest(name), patch.dict("os.environ", env):
                obj, client, ts, gated, _ = await self.asked(**config)
                for decision in ("approve", "deny"):
                    status, body = await self.post(client, f"/approvals/{ts}", {"decision": decision})
                    self.assertEqual(status, 403)
                    self.assertIn("T_APPROVER", body["error"])
                self.assertEqual(len(obj.state["pending_approvals"]), 1)
                self.assertEqual((self.web.updates, self.ledger(obj)), ([], []))
                self.assertFalse(await self.runs(gated))

    async def test_an_ask_in_a_guest_channel_is_answered_there(self):
        obj, client, _, _, _ = await self.asked()
        obj.state["threads"]["1791768700.000100"] = {"persona": "mina", "channel": GUEST}
        await obj.post_approval_buttons("1791768700.000100", "티켓 수정", requester="mina")
        card_ = self.web.messages[-1]
        await self.decide("desktop", obj, client, card_["ts"])
        self.assertEqual([m["channel"] for m in (card_, self.web.messages[-1], self.web.updates[-1])],
                         [GUEST] * 3)

    async def test_a_relayed_ask_sends_its_answer_back_to_where_it_came_from(self):
        obj, client, _, _, _ = await self.asked()
        await obj.post_approval_buttons(self.THREAD, "릴레이", requester="mina",
                                        reply_channel=RELAY, reply_thread_ts="1791768600.000100")
        await self.decide("desktop", obj, client, self.web.messages[-1]["ts"])
        answer = self.web.messages[-1]
        self.assertEqual((answer["channel"], answer["thread_ts"]), (RELAY, "1791768600.000100"))
        obj._handle_mention.assert_not_awaited()  # the origin harness runs the work

    async def test_the_answer_keeps_the_language_of_the_ask(self):
        obj = self.listener(harness={"approval_phrases_by_language": {"en": ENGLISH_APPROVAL_PHRASES}})
        mark_decisions_live(obj.harness)
        obj._handle_mention = AsyncMock()
        obj.state["threads"][self.THREAD] = {"persona": "mina", "lang": "en"}
        await obj.post_approval_buttons(self.THREAD, "merge", requester="mina")
        asked = self.web.messages[-1]
        await self.decide("desktop", obj, await self.connect(obj), asked["ts"])
        (update,) = self.web.updates
        self.assertEqual(update["blocks"][:-1], asked["blocks"][:-1])
        self.assertTrue(update["text"].startswith(
            ENGLISH_APPROVAL_PHRASES.resolved_approved.format(who=APPROVER)))

    async def test_malformed_requests_are_refused(self):
        obj, client, ts, _, _ = await self.asked()
        for path, body in ((ts, {"decision": "yes"}), (ts, {}), (ts, []), ("nope", {"decision": "approve"})):
            self.assertEqual((await self.post(client, f"/approvals/{path}", body))[0], 400)
        unknown = await self.post(client, "/approvals/1791768999.000999", {"decision": "approve"})
        self.assertEqual(unknown[0], 409)
        wrong = await client.post(f"/approvals/{ts}", json={"decision": "approve"},
                                  headers={"Authorization": "Bearer wrong"})
        self.assertEqual(wrong.status, 401)
        obj.ready.clear()
        self.assertEqual((await self.post(client, f"/approvals/{ts}", {"decision": "approve"}))[0], 503)
        self.assertEqual(len(obj.state["pending_approvals"]), 1)


def _without_times(value):
    if isinstance(value, dict):
        return {k: _without_times(v) for k, v in value.items() if k not in ("at", "ts", "time")}
    return [_without_times(v) for v in value] if isinstance(value, list) else value


if __name__ == "__main__":
    unittest.main()
