"""One approval contract, run on every way a decision can arrive: a Slack button, a typed
message, a relayed one, and a Discord button."""

from __future__ import annotations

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
from world.slack.rules import name_requested_tool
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
        self.failing = False

        def gated(name: str):
            @tool(name, f"does {name}", {})
            async def run(_args: dict) -> dict:
                self.ran.append(name)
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

    async def call(self, name: str = "apply") -> str:
        """The gated tool's answer: "" when it ran, else what the agent is told."""
        tools = await self.gw._gated_write_tools(self.persona, self.thread)
        res = await next(t for t in tools if t.name == name).handler({})
        return res["content"][0]["text"] if res["is_error"] else ""

    def grants(self):
        return self.gw.state.get("approved_threads", {}).get(self.thread)

    async def hold(self, *names: str) -> None:
        """The requester's turn runs with these gated tools."""
        self.persona.mention_tools = [self.gated(n) for n in names]
        await self.gw._gated_write_tools(self.persona, self.thread)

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
        await self.ask()
        for key in ("tool", "scope_files"):
            del self.gw.state["pending_approvals"][0][key]
        await self.approve()
        self.assertIn("stored by an earlier version", await self.call())
        self.assertEqual([], self.ran)
        self.assertIsNone(self.grants())
        await self.ask()
        await self.approve()
        self.assertEqual("", await self.call())

    async def test_a_grant_stored_by_an_earlier_version_is_asked_again(self) -> None:
        for scope in ({}, {"scope_hash": ""}):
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
