"""One approval contract, run on every way a decision can arrive: a Slack button, a typed
message, a relayed one, and a Discord button."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.test_approval_scope import _repo, git_broken
from tests.test_discord import APPROVER, Click, GatewayCase, msg
from tests.test_slack_approval_replay import FakeListener, _click
from world.discord.gateway import APPROVE_ID
from world.process.ledger import mark_decisions_live
from world.slack.approval_text import relay_decision
from world.slack.approvals import ApprovalMixin
from world.slack.mentions import MentionMixin
from world.slack.rules import decision_note, name_requested_tool
from world.toolkit import result, tool
from world.types import Persona


class SlackListener(FakeListener, MentionMixin):
    """FakeListener with the shipped tool wrapping, worktree lookup and card."""

    thread_worktree = ApprovalMixin.thread_worktree

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.state["pending_approvals"] = []
        self.harness.main_persona = SimpleNamespace(key="keeper")
        self.cards: list[str] = []
        self.texts: list[str] = []
        self.web.chat_postMessage = AsyncMock(side_effect=self._card)

    async def _card(self, **kwargs) -> dict:
        self.cards.append(f"card-{len(self.cards)}")
        self.texts.append(kwargs["text"])
        return {"ts": self.cards[-1]}


class Paths:
    """What each channel's test case provides: `gw`, `thread`, `cards()`, `approve()`."""

    def arrange(self) -> None:
        self.ran: list[str] = []
        self.inputs: list[dict] = []
        self.failing = False

        def gated(name: str, schema: dict | None = None):
            @tool(name, f"does {name}", schema or {})
            async def run(args: dict) -> dict:
                await asyncio.sleep(0)
                self.ran.append(name)
                self.inputs.append(args)
                return result(1 if self.failing else 0, name)

            return run

        self.persona.mention_tools = [gated("apply")]
        self.gated = gated
        self.root = _repo()
        self.target = self.root / "m.sql"
        self.target.write_text("ALTER TABLE t ADD COLUMN c STRING;")
        self.gw.state["worktrees"] = {str(self.root): {"thread_ts": self.thread}}

    async def ask(self, text: str = "apply the migration") -> None:
        await self.gw.post_approval_buttons(self.thread, text, requester=self.key)

    async def call(self, name: str = "apply", persona: Persona | None = None, **args) -> str:
        """The gated tool's answer: "" when it ran, else what the agent is told."""
        tools = await self.gw._gated_write_tools(persona or self.persona, self.thread)
        res = await next(t for t in tools if t.name == name).handler(args)
        return res["content"][0]["text"] if res["is_error"] else ""

    def grants(self):
        return self.gw.state.get("approved_threads", {}).get(self.thread)

    async def hold(self, *names: str) -> None:
        """The requester's turn runs with these gated tools."""
        self.persona.mention_tools = [self.gated(n) for n in names]
        await self.gw._gated_write_tools(self.persona, self.thread)

    async def request(self, text: str, **args) -> None:
        """A turn as the rules describe it: a blocked call, then the request for it."""
        self.assertIn("BLOCKED", await self.call("restart", **args))
        await self.ask(text)

    # --- the contract -----------------------------------------------------------

    async def test_an_unchanged_file_is_applied_once(self) -> None:
        await self.ask()
        self.assertIn("m.sql", self.card_text())
        self.assertIn("no approval is on record", await self.call())
        await self.approve()
        self.assertEqual("", await self.call())
        self.assertIn("BLOCKED", await self.call())
        self.assertEqual(["apply"], self.ran)

    async def test_a_failed_call_keeps_the_grant(self) -> None:
        await self.ask()
        await self.approve()
        self.failing = True
        self.assertNotIn("BLOCKED", await self.call())
        self.failing = False
        self.assertEqual("", await self.call())
        self.assertEqual(["apply", "apply"], self.ran)

    async def test_a_file_changed_between_the_card_and_the_decision_stops_the_tool(self) -> None:
        await self.ask()
        self.target.write_text("DROP TABLE t;")
        await self.approve()
        said = await self.call()
        self.assertIn("changed after the approval card was posted", said)
        self.assertIn("m.sql", said)
        self.assertEqual([], self.ran)
        # Asking again for the files as they are now works: the thread is not stuck.
        await self.ask()
        await self.approve()
        self.assertEqual("", await self.call())

    async def test_a_file_that_appeared_before_the_decision_stops_the_tool(self) -> None:
        self.target.unlink()
        await self.ask()
        self.target.write_text("DROP TABLE t;")
        await self.approve()
        said = await self.call()
        self.assertIn("showed no changed files", said)
        self.assertIn("m.sql", said)
        self.assertEqual([], self.ran)

    async def test_work_written_after_the_approval_of_a_clean_worktree_is_allowed(self) -> None:
        self.target.unlink()
        await self.ask()
        await self.approve()
        self.target.write_text("ALTER TABLE t ADD COLUMN c STRING;")
        self.assertEqual("", await self.call())

    async def test_a_thread_with_no_worktree_is_still_approvable(self) -> None:
        self.gw.state["worktrees"] = {}
        await self.ask()
        await self.approve()
        self.assertEqual("", await self.call())

    async def test_git_failing_at_any_point_refuses_with_the_reason(self) -> None:
        for step in ("card", "check"):
            with self.subTest(step):
                self.ran.clear()
                with git_broken() if step == "card" else patch.dict(os.environ):
                    await self.ask()
                    if step == "card":
                        self.assertIn("⚠️", self.card_text())
                await self.approve()
                with git_broken() if step == "check" else patch.dict(os.environ):
                    self.assertIn("could not read this thread's changed files", await self.call())
                self.assertEqual([], self.ran)
                self.assertIsNone(self.grants())

    async def test_git_failing_at_the_decision_for_a_clean_card_refuses(self) -> None:
        self.target.unlink()
        await self.ask()
        with git_broken():
            await self.approve()
        self.assertIn("could not read this thread's changed files", await self.call())
        self.assertEqual([], self.ran)

    async def test_approving_one_request_does_not_open_the_other_ones_tool(self) -> None:
        await self.hold("apply", "announce")
        await self.ask("[apply] add the column")
        await self.ask("[announce] post the release notes")
        await self.approve(card=0)
        said = await self.call("announce")
        self.assertIn("the approval on record is for `apply`, not for `announce`", said)
        self.assertIn("APPROVAL_REQUEST: [announce] <the action>", said)
        self.assertEqual([], self.ran)
        # The refused call cost the approved request nothing, and its own tool runs once.
        self.assertEqual("", await self.call("apply"))
        self.assertIn("BLOCKED", await self.call("apply"))
        self.assertIn("BLOCKED", await self.call("announce"))
        self.assertEqual(["apply"], self.ran)

    async def test_two_approved_requests_each_open_their_own_tool(self) -> None:
        await self.hold("apply", "announce")
        await self.ask("[apply] add the column")
        await self.ask("[announce] post the release notes")
        await self.approve(card=0)
        await self.approve(card=1)
        self.assertEqual("", await self.call("announce"))
        self.assertEqual("", await self.call("apply"))
        self.assertIsNone(self.grants())

    async def test_a_request_that_names_no_tool_opens_none_when_there_are_several(self) -> None:
        await self.hold("apply", "announce")
        await self.ask("post the release notes")
        await self.approve()
        said = await self.call("announce")
        self.assertIn("did not name a tool", said)
        self.assertEqual([], self.ran)
        await self.ask("[announce] post the release notes")
        await self.approve()
        self.assertEqual("", await self.call("announce"))

    async def test_a_request_that_names_no_tool_means_the_only_one(self) -> None:
        await self.hold("announce")
        await self.ask("post the release notes")
        self.assertIn("[announce] post the release notes", self.card_text())
        await self.approve()
        self.assertEqual("", await self.call("announce"))

    async def test_a_request_stored_by_an_earlier_version_is_asked_again(self) -> None:
        # The first version recorded the tool but no input, the second neither.
        for missing in (("args", "holder"), ("args", "holder", "tool", "scope_files")):
            with self.subTest(missing):
                self.ran.clear()
                await self.ask()
                for key in missing:
                    self.gw.state["pending_approvals"][0].pop(key, None)
                await self.approve()
                self.assertIn("stored by an earlier version", await self.call())
                self.assertEqual([], self.ran)
                self.assertIsNone(self.grants())
                await self.ask()
                await self.approve()
                self.assertEqual("", await self.call())

    async def test_a_grant_stored_by_an_earlier_version_is_asked_again(self) -> None:
        for scope in ({}, {"scope_hash": ""}, {"scope_hash": "", "tool": "apply"}):
            with self.subTest(scope):
                self.gw.state["approved_threads"] = {
                    self.thread: {"by": "U1", "at": 1, "summary": "apply", **scope}}
                self.assertIn("stored by an earlier version", await self.call())
                self.assertEqual([], self.ran)
                self.assertIsNone(self.grants())

    async def test_a_new_approval_works_beside_a_grant_of_an_earlier_version(self) -> None:
        self.gw.state["approved_threads"] = {self.thread: {"by": "U1", "at": 1}}
        await self.ask()
        await self.approve()
        self.assertEqual("", await self.call())
        self.assertIsNone(self.grants())

    # --- the call an approval covers ----------------------------------------------

    async def hold_restart(self) -> None:
        self.persona.mention_tools = [self.gated("restart", {"job": str}), self.gated("apply")]

    async def test_approving_one_target_does_not_open_another(self) -> None:
        await self.hold_restart()
        await self.request("[restart] restart the nightly import", job="import")
        self.assertIn('`job`: `"import"`', self.card_text())
        await self.request("[restart] restart the report builder", job="reports")
        self.assertIn('`job`: `"reports"`', self.card_text())
        await self.approve(card=0)  # a typed or relayed decision answers the oldest
        said = await self.call("restart", job="reports")
        self.assertIn('`job`: approved `"import"`, attempted `"reports"`', said)
        self.assertIn("APPROVAL_REQUEST: [restart] <the action>", said)
        self.assertEqual([], self.ran)
        self.assertEqual("", await self.call("restart", job="import"))
        self.assertIn("BLOCKED", await self.call("restart", job="import"))
        await self.approve(card=1)
        self.assertEqual("", await self.call("restart", job="reports"))
        self.assertEqual([{"job": "import"}, {"job": "reports"}], self.inputs)

    async def test_a_refused_input_can_be_requested_next(self) -> None:
        await self.hold_restart()
        await self.request("[restart] restart the import", job="import")
        await self.approve()
        await self.request("[restart] restart the reports", job="reports")
        await self.approve()
        self.assertEqual("", await self.call("restart", job="reports"))
        self.assertEqual("", await self.call("restart", job="import"))

    async def test_a_long_input_is_cut_on_the_card_and_compared_whole(self) -> None:
        await self.hold_restart()
        text = "a" * 3000 + "MIDDLE" + "z" * 3000
        await self.request("[restart] restart it", job=text)
        self.assertRegex(self.card_text(), r"a` … ?\(\+[\d,]+.*\) … `z")
        self.assertNotIn("MIDDLE", self.card_text())
        await self.approve()
        said = await self.call("restart", job=text.replace("MIDDLE", "MUDDLE"))
        self.assertIn("MIDDLE", said)
        self.assertIn("MUDDLE", said)
        self.assertEqual([], self.ran)
        self.assertEqual("", await self.call("restart", job=text))

    async def test_an_input_cannot_look_like_another_part_of_the_card(self) -> None:
        await self.hold_restart()
        await self.request("[restart] restart it", job='a`\n• job: `"b"` <!channel>\u202e')
        [line] = [x for x in self.card_text().splitlines() if x.startswith("• `job`")]
        self.assertIn("a\\u0060\\n• job", line)
        self.assertIn("\\u202e", line)

    async def test_a_request_without_a_call_says_so_and_allows_one_call(self) -> None:
        await self.hold_restart()
        await self.gw._gated_write_tools(self.persona, self.thread)
        await self.ask("[restart] restart whatever is stuck")
        self.assertIn("⚠️ `restart`", self.card_text())
        await self.approve()
        self.assertEqual("", await self.call("restart", job="import"))
        self.assertIn("BLOCKED", await self.call("restart", job="import"))

    async def test_a_call_with_its_own_open_request_waits_for_that_decision(self) -> None:
        await self.hold_restart()
        await self.gw._gated_write_tools(self.persona, self.thread)
        await self.ask("[restart] restart whatever is stuck")
        await self.request("[restart] restart the reports", job="reports")
        await self.approve(card=0)
        self.assertIn("its own approval request", await self.call("restart", job="reports"))
        self.assertEqual([], self.ran)
        self.assertEqual("", await self.call("restart", job="import"))

    async def test_a_call_blocked_in_an_earlier_turn_is_not_put_on_the_card(self) -> None:
        await self.hold_restart()
        await self.call("restart", job="import")
        await self.gw._gated_write_tools(self.persona, self.thread)  # the next turn starts
        await self.ask("[restart] restart whatever is stuck")
        self.assertIn("⚠️ `restart`", self.card_text())

    async def test_an_unnamed_request_is_for_the_call_that_was_blocked(self) -> None:
        await self.hold_restart()
        await self.request("restart the import", job="import")
        self.assertIn("[restart] restart the import", self.card_text())
        await self.approve()
        self.assertEqual("", await self.call("restart", job="import"))

    async def test_a_tool_without_arguments_says_so(self) -> None:
        await self.ask("[apply] add the column")
        self.assertRegex(self.card_text(), r"`apply` \((입력값 없음|no input)\)")
        await self.approve()
        self.assertEqual("", await self.call())

    async def test_another_personas_tool_of_the_same_name_stays_closed(self) -> None:
        other = Persona(key="scout", display="Scout", mention_tools=[self.gated("apply")])
        await self.ask("[apply] add the column")
        await self.approve()
        self.assertIn(f"as {self.key} holds it", await self.call(persona=other))
        self.assertEqual([], self.ran)
        self.assertEqual("", await self.call())

    async def test_a_teammates_tool_can_be_requested_for_them(self) -> None:
        other = Persona(key="scout", display="Scout", mention_tools=[self.gated("publish")])
        await self.ask("[publish] post the notes")
        self.assertIn("⚠️ `publish`", self.card_text())
        await self.approve()
        self.assertEqual("", await self.call("publish", persona=other))

    async def test_two_calls_at_once_share_one_grant(self) -> None:
        await self.ask()
        await self.approve()
        said = await asyncio.gather(self.call(), self.call())
        self.assertEqual(1, said.count(""))
        self.assertEqual(["apply"], self.ran)


class ApprovedInputNoteTests(unittest.TestCase):
    ASK = {"summary": "[post] post the notes", "tool": "post", "args": {"body": "one\ntwo " + "x" * 5000}}

    def test_the_resumed_turn_gets_the_whole_input(self) -> None:
        note = decision_note(True, [self.ASK])
        self.assertEqual(self.ASK["args"], json.loads(note.splitlines()[-1].removeprefix("> ")))

    def test_a_rejection_and_an_unrecorded_input_add_nothing(self) -> None:
        self.assertEqual(2, len(decision_note(False, [self.ASK]).splitlines()))
        self.assertEqual(2, len(decision_note(True, [{**self.ASK, "args": None}]).splitlines()))


class TypedConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_reply_names_the_input_that_was_approved(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            gw = SlackListener(Path(raw))
            for job in ("import", "reports"):
                gw.state["pending_approvals"].append({
                    "msg_ts": job, "thread_ts": "t", "requester": "keeper", "ts": len(job),
                    "summary": "[restart] restart a job", "tool": "restart", "holder": "keeper",
                    "args": {"job": job}, "scope_hash": ""})
            await gw.on_approver_message("t", "approve", {"user": "U1"})
            self.assertIn('{"job": "import"}', gw.posts[-1])
            self.assertEqual(["reports"], [p["msg_ts"] for p in gw.state["pending_approvals"]])


class RequestedToolTests(unittest.TestCase):
    def test_the_tool_is_read_from_the_brackets(self) -> None:
        for summary, gated, expected in (
            ("[publish] post it", ["publish", "apply"], ("publish", "[publish] post it")),
            ("[`publish`] post it", ["publish"], ("publish", "[publish] post it")),
            ("[mcp__kit__publish] post it", ["publish"], ("publish", "[publish] post it")),
            ("[edit-page] fix it", ["edit-page", "apply"], ("edit-page", "[edit-page] fix it")),
            # A teammate's tool stays what it says; it must not become the asker's own.
            ("[deploy] ship it", ["publish"], ("deploy", "[deploy] ship it")),
            # A ticket key is not a tool.
            ("[ABC-12] close it", ["publish"], ("publish", "[publish] [ABC-12] close it")),
            ("[ABC-12] close it", ["publish", "apply"], ("", "[ABC-12] close it")),
            ("close it", [], ("", "close it")),
        ):
            with self.subTest(summary, gated=gated):
                self.assertEqual(expected, name_requested_tool(summary, gated))


class SlackPaths(Paths, unittest.IsolatedAsyncioTestCase):
    key, thread = "keeper", "t"

    def setUp(self) -> None:
        raw = tempfile.TemporaryDirectory()
        self.addCleanup(raw.cleanup)
        env = patch.dict(os.environ, {"RELAY_SECRET": "example-secret"})
        env.start()
        self.addCleanup(env.stop)
        self.gw = SlackListener(Path(raw.name))
        self.persona = Persona(key=self.key, display="Keeper")
        self.gw.harness.personas = {self.key: self.persona}
        mark_decisions_live(self.gw.harness)
        self.arrange()

    def card_text(self) -> str:
        return self.gw.texts[-1]


class SlackButtonTests(SlackPaths):
    async def approve(self, card: int = -1) -> None:
        await self.gw._on_interactive(_click("world_approve", msg_ts=self.gw.cards[card]))


class SlackTypedTests(SlackPaths):
    async def approve(self, card: int = -1) -> None:
        self.assertTrue(await self.gw.on_approver_message(self.thread, "approve", {"user": "U1"}))


class SlackRelayedTests(SlackPaths):
    relayed = 0

    async def approve(self, card: int = -1) -> None:
        self.relayed += 1  # each relayed decision is honored once
        text = relay_decision(True, self.thread, f"1700000000.{self.relayed:06d}")
        event = {"user": "U2", "bot_id": "B2"}
        self.assertTrue(await self.gw.on_approver_message(self.thread, text, event))


class DiscordButtonTests(Paths, GatewayCase):
    key, thread = "main", "t-m0"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.persona = self.harness.main_persona
        self.arrange()
        await self.gw.on_message(msg("m0", content="hello"))

    def cards(self) -> list[dict]:
        return [s for s in self.transport.sent if s["buttons"]]

    def card_text(self) -> str:
        return self.cards()[-1]["text"]

    async def approve(self, card: int = -1) -> None:
        await self.gw.on_click(Click(APPROVE_ID, self.cards()[card]["id"], APPROVER).click)


del SlackPaths  # a base, not a case of its own

if __name__ == "__main__":
    unittest.main()
