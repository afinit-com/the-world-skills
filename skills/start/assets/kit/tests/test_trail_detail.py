"""How much of the tool trail a thread shows: full, brief or quiet.

Below "full" the thread no longer carries the audit, so it goes to the run log, where a
maintainer can still read how the agent worked."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from unittest.mock import AsyncMock

from world import ENGLISH_APPROVAL_PHRASES, ENGLISH_STATUS_PHRASES, ApprovalPhrases, RunResult
from world.process import orchestrator
from world.process.ledger import mark_decisions_live
from world.slack import ui
from world.slack.approvals import ApprovalMixin
from world.slack.mentions import MentionMixin, MentionTurn
from world.types import SlackConfig, StatusPhrases

from tests.test_core import FakeHandoffListener
from tests.test_tool_trail import Listener, _Clock

PHRASES = StatusPhrases(stall_soft="soft", stall_hard="hard", tool="{tool}")


class SlackConfigTests(unittest.TestCase):
    def test_default_is_full_everywhere(self) -> None:
        self.assertEqual("full", SlackConfig().trail_detail_for("C0123ABCD"))
        self.assertEqual("full", SlackConfig().trail_detail_for(None))

    def test_a_channel_override_wins_over_the_harness_default(self) -> None:
        config = SlackConfig(trail_detail="brief", trail_detail_env="T_TRAIL")
        with patch.dict("os.environ", {"T_TRAIL": "C0123ABCD=quiet, C0456EFGH = full"}):
            self.assertEqual("quiet", config.trail_detail_for("C0123ABCD"))
            self.assertEqual("full", config.trail_detail_for("C0456EFGH"))
            self.assertEqual("brief", config.trail_detail_for("C0789IJKL"))
            self.assertEqual([], config.trail_detail_problems())

    def test_a_bad_setting_is_named_and_falls_back_to_full(self) -> None:
        config = SlackConfig(trail_detail="silent", trail_detail_env="T_TRAIL")
        with patch.dict("os.environ", {"T_TRAIL": "C0123ABCD=loud,C0456EFGH"}):
            self.assertEqual("full", config.trail_detail_for("C0123ABCD"))
            problems = config.trail_detail_problems()
        self.assertEqual(3, len(problems))
        self.assertIn("'silent'", problems[0])


class TrailDetailTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.clock = _Clock()
        patcher = patch.object(ui, "time", SimpleNamespace(monotonic=self.clock))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.logged: list[dict] = []
        log_patch = patch.object(orchestrator, "append_run_log",
                                 lambda _harness, entry: self.logged.append(entry))
        log_patch.start()
        self.addCleanup(log_patch.stop)
        self.listener = Listener()

    def _trail(self, detail: str) -> ui.ToolTrail:
        return ui.ToolTrail(self.listener, "main", "T", "M", PHRASES, timed=True, detail=detail)

    async def _two_calls(self, trail: ui.ToolTrail, *, second_ok: bool = True) -> None:
        await trail.tool("mcp__world__search", {"q": "build status"})
        self.clock.now += 2
        await trail.tool_done(0)
        await trail.tool("read_log", {"path": "ci.log"})
        self.clock.now += 3
        await trail.tool_done(1, ok=second_ok)

    async def test_full_is_today_and_logs_nothing_extra(self) -> None:
        trail = self._trail("full")
        await self._two_calls(trail)
        await trail.finish(True)
        self.assertIn('"q": "build status"', self.listener.posted()[0])
        self.assertEqual([], self.logged)

    async def test_brief_shows_the_live_line_then_one_line_without_arguments(self) -> None:
        trail = self._trail("brief")
        await self._two_calls(trail)
        live = self.listener.web.chat_postMessage.await_args_list[0].kwargs["text"]
        self.assertIn("`search`", live)
        await trail.finish(True)
        [closing] = self.listener.posted()
        self.assertEqual("🛠 툴 2회 사용 · 5.0초", closing)
        self.assertEqual(1, self.listener.web.chat_postMessage.await_count)

    async def test_brief_marks_a_failure_and_an_errored_call(self) -> None:
        trail = self._trail("brief")
        await self._two_calls(trail, second_ok=False)
        await trail.finish(False)
        self.assertEqual("⚠️ 툴 2회 사용 (실패로 종료) · 5.0초 · 오류", self.listener.posted()[0])

    async def test_brief_keeps_the_skill_only_note(self) -> None:
        trail = self._trail("brief")
        await trail.tool("Skill", {"skill": "release-notes"})
        await trail.finish(True)
        self.assertEqual(ui.skill_only_note([("Skill", {})]),
                         self.listener.posted()[0].splitlines()[-1])

    async def test_quiet_posts_nothing_and_sets_no_status(self) -> None:
        trail = self._trail("quiet")
        await self._two_calls(trail)
        await trail.finish(True)
        self.listener.web.chat_postMessage.assert_not_awaited()
        self.listener.web.chat_update.assert_not_awaited()
        self.assertEqual([], self.listener.statuses)

    async def test_quiet_still_swaps_the_reaction_on_a_stall(self) -> None:
        with patch.object(ui, "STALL_SOFT_S", 0.02), patch.object(ui, "STALL_HARD_S", 60.0):
            trail = ui.ToolTrail(self.listener, "main", "T", "M", PHRASES, detail="quiet")
            await asyncio.sleep(0.08)
            await trail.finish(True)
        self.assertEqual([(ui.EMOJI_STALL_SOFT, ui.EMOJI_WORKING)], self.listener.reactions)
        self.assertEqual([], self.listener.statuses)

    async def test_below_full_the_audit_goes_to_the_run_log(self) -> None:
        for detail in ("brief", "quiet"):
            self.logged.clear()
            trail = self._trail(detail)
            await self._two_calls(trail, second_ok=False)
            await trail.finish(False)
            [entry] = self.logged
            self.assertEqual(("mention-trail", detail, "failed", "T"),
                             (entry["agent"], entry["detail"], entry["status"], entry["thread_ts"]))
            self.assertEqual(
                [{"tool": "search", "input": {"q": "build status"}, "seconds": 2.0},
                 {"tool": "read_log", "input": {"path": "ci.log"}, "seconds": 3.0, "error": True}],
                entry["calls"])

    async def test_a_turn_with_no_calls_logs_nothing(self) -> None:
        trail = self._trail("quiet")
        await trail.finish(True)
        self.assertEqual([], self.logged)


class AnsweringListener(MentionMixin, ApprovalMixin):
    """Enough of a listener to run _answer: the turn, its trail, its notices, its card."""

    def __init__(self, root, detail: str, turn: MentionTurn) -> None:
        by_language = {"en": ENGLISH_APPROVAL_PHRASES}
        self.harness = SimpleNamespace(
            slack=SlackConfig(trail_detail=detail),
            approval_phrases=ApprovalPhrases(),
            approval_phrases_for=lambda language="": by_language.get(language) or ApprovalPhrases(),
            agent_runner=lambda: None, ledger_path=root / "ledger.jsonl", log=lambda _t: None,
            main_persona=SimpleNamespace(key="main"),
        )
        self.state = {"threads": {"T": {"persona": "main", "lang": "en"}}, "pending_approvals": []}
        self.identities = {}
        self.web = SimpleNamespace(chat_postMessage=AsyncMock(return_value={"ts": "card"}),
                                   chat_update=AsyncMock())
        self.posts: list[str] = []
        self.statuses: list[str] = []
        self.turn = turn

    def save_state(self):
        pass

    def thread_worktree(self, _thread_ts):
        return None

    def _web_for(self, _identity):
        return self.web

    def _face(self, _identity):
        return {}

    def _footer(self, _fields):
        return None

    async def _react(self, *_args, **_kwargs):
        pass

    async def _set_thread_status(self, _thread_ts, status, *, identity=None):
        self.statuses.append(status)

    async def post(self, text, **_kwargs):
        self.posts.append(text)
        return "p"

    async def _run_mention_turn(self, identity, persona, prompt, *, tools, on_tool, on_tool_done):
        await on_tool("read_log", {"path": "ci.log"})
        return self.turn


class WithTheAsksLanguageTests(unittest.IsolatedAsyncioTestCase):
    """Below "full" a thread still gets its approval card and failure notice, in the
    language picked for the turn; brief's closing line uses that turn's phrases too."""

    async def _answer(self, detail: str, turn: MentionTurn) -> AnsweringListener:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as raw, \
                patch.object(orchestrator, "append_run_log", lambda *_: None):
            listener = AnsweringListener(Path(raw), detail, turn)
            mark_decisions_live(listener.harness)
            await listener._answer("T", "main", None, "prompt", [], "M", ENGLISH_STATUS_PHRASES)
        return listener

    async def test_the_card_comes_in_the_asks_language_at_every_level(self) -> None:
        turn = MentionTurn(RunResult(status="ok", result_text=""), "", "restart the build runner")
        for detail in ("quiet", "brief"):
            listener = await self._answer(detail, turn)
            card = listener.web.chat_postMessage.await_args.kwargs
            self.assertTrue(card["text"].startswith("🔐 Approval request"), detail)
            self.assertEqual("en", listener.state["pending_approvals"][0]["lang"])

    async def test_the_failure_notice_comes_in_the_turns_language_at_every_level(self) -> None:
        turn = MentionTurn(RunResult(status="error", result_text="runner crashed"), "", None)
        for detail in ("quiet", "brief"):
            listener = await self._answer(detail, turn)
            self.assertTrue(listener.posts[-1].startswith("⚠️ Something went wrong while answering"),
                            detail)

    async def test_brief_closes_with_the_turns_phrases_and_quiet_shows_nothing(self) -> None:
        turn = MentionTurn(RunResult(status="ok", result_text="done"), "done", None)
        brief = await self._answer("brief", turn)
        closing = brief.web.chat_update.await_args.kwargs["text"]
        self.assertTrue(closing.startswith("🛠 Used 1 tool · "), closing)
        self.assertEqual(["Thinking...", "Running read_log...", ""], brief.statuses)
        quiet = await self._answer("quiet", turn)
        quiet.web.chat_postMessage.assert_not_awaited()
        self.assertEqual([], quiet.statuses)


class HandoffLineTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_quiet_thread_gets_no_handoff_line_but_the_handoff_runs(self) -> None:
        listener = FakeHandoffListener(slack=SlackConfig(trail_detail="quiet"))
        listener._queue_handoff("t1", "guide", "lumen", "check the CI log")
        await listener._drain_handoffs("t1")
        self.assertEqual([], listener.posts)
        self.assertEqual([("guide", "lumen", "check the CI log")], listener.hops)

    async def test_brief_keeps_the_handoff_line(self) -> None:
        listener = FakeHandoffListener(slack=SlackConfig(trail_detail="brief"))
        listener._queue_handoff("t1", "guide", "lumen", "check the CI log")
        await listener._drain_handoffs("t1")
        self.assertEqual([("→ Lumen: check the CI log", "guide")], listener.posts)


if __name__ == "__main__":
    unittest.main()
