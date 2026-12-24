"""world.desktop: the hub the Slack path publishes to, and the loopback server a desktop
window reads it from (token, Host check, CORS, snapshot, SSE replay)."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from world.desktop import DesktopHub
from world.desktop.hub import SUBSCRIBER_QUEUE
from world.desktop.server import DesktopServer
from world.slack.blocks import card
from world.slack.desktop_input import MIRROR_EVENT
from world.slack.listener import MAX_BOT_HOPS, SlackListener
from world.slack.ui import ToolTrail
from world.types import DesktopConfig, Persona, SlackConfig, StatusPhrases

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


if __name__ == "__main__":
    unittest.main()
