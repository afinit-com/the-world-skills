"""Approval cards and turn notices in the language of the turn that raised them (opt-in).

A harness that serves a Korean channel and an English one can give one ApprovalPhrases
set per language. The ask keeps the language of the turn that raised it, so the card,
the decision lines, the relayed decision and the resumed turn all read the same way,
whoever answers and in whatever words."""

from __future__ import annotations

import re
import string
import tempfile
import unittest
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from world import ENGLISH_APPROVAL_PHRASES, ENGLISH_STATUS_PHRASES, ApprovalPhrases, Harness, StatusPhrases
from world.process.ledger import mark_decisions_live
from world.slack.approval_text import decision_from_text, relay_decision
from world.slack.approvals import ApprovalMixin

HANGUL = re.compile("[가-힣]")


def _keys(template: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(template) if name}


class EnglishSetTests(unittest.TestCase):
    def test_every_approval_field_is_english(self) -> None:
        for f in fields(ApprovalPhrases):
            self.assertNotRegex(getattr(ENGLISH_APPROVAL_PHRASES, f.name), HANGUL, f.name)

    def test_english_sets_take_the_same_placeholders_as_the_defaults(self) -> None:
        for cls, english in ((ApprovalPhrases, ENGLISH_APPROVAL_PHRASES),
                             (StatusPhrases, ENGLISH_STATUS_PHRASES)):
            default = cls()
            for f in fields(cls):
                self.assertEqual(_keys(getattr(default, f.name)), _keys(getattr(english, f.name)),
                                 f"{cls.__name__}.{f.name}")


class ScopeLineTests(unittest.TestCase):
    def test_the_file_line_follows_the_set_and_defaults_to_today(self) -> None:
        from world.process import approval_scope

        files = [f"src/f{i}.py" for i in range(10)]
        english = approval_scope.describe(files, ENGLISH_APPROVAL_PHRASES)
        self.assertTrue(english.startswith("10 file(s) covered: `src/f0.py`"))
        self.assertNotRegex(english, HANGUL)
        self.assertEqual(approval_scope.describe(files), approval_scope.describe(files, ApprovalPhrases()))


class ApprovalPhrasesForTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_opted_in_picks_by_language_and_falls_back(self) -> None:
        h = Harness("t", home=self.tmp.name,
                    approval_phrases_by_language={"en": ENGLISH_APPROVAL_PHRASES})
        self.assertIs(ENGLISH_APPROVAL_PHRASES, h.approval_phrases_for("en"))
        self.assertIs(h.approval_phrases, h.approval_phrases_for("ko"))
        self.assertIs(h.approval_phrases, h.approval_phrases_for(""))

    def test_no_opt_in_is_the_default_for_every_language(self) -> None:
        h = Harness("t", home=self.tmp.name)
        for language in ("en", "ko", ""):
            self.assertIs(h.approval_phrases, h.approval_phrases_for(language))


class RelayBodyTests(unittest.TestCase):
    def test_the_body_is_copy_and_the_marker_still_parses(self) -> None:
        with patch.dict("os.environ", {"RELAY_SECRET": "example-secret"}):
            text = relay_decision(True, "t", "1700000000.000100", body=ENGLISH_APPROVAL_PHRASES.relay_approved_body)
            self.assertTrue(text.endswith(ENGLISH_APPROVAL_PHRASES.relay_approved_body))
            self.assertEqual("approve", decision_from_text(text, author_is_bot=True, thread_ts="t"))

    def test_the_default_body_is_unchanged(self) -> None:
        self.assertTrue(relay_decision(False).endswith(ApprovalPhrases().relay_rejected_body))


class FakeListener(ApprovalMixin):
    def __init__(self, root: Path, by_language: dict):
        default = ApprovalPhrases()
        self.state = {"threads": {"t": {"persona": "keeper"}}, "pending_approvals": [],
                      "approved_threads": {}, "relay_nonces": []}
        self.harness = SimpleNamespace(
            approval_phrases=default,
            approval_phrases_for=lambda language="": by_language.get(language) or default,
            ledger_path=root / "ledger.jsonl",
            log=lambda _text: None,
            main_persona=SimpleNamespace(key="keeper"),
            slack=SimpleNamespace(channel="C0123ABCD", approver="U0123ABCD", co_approver=None,
                                  addressee="U0123ABCD",
                                  is_approver=lambda who: who == "U0123ABCD"),
        )
        self.identities = {}
        self.web = SimpleNamespace(
            chat_postMessage=AsyncMock(return_value={"ts": "card"}),
            chat_update=AsyncMock(), chat_postEphemeral=AsyncMock(),
        )
        self.posts, self.notified, self.resumed = [], [], []

    def save_state(self):
        pass

    def thread_worktree(self, thread_ts):
        return None

    async def post(self, text, **kwargs):
        self.posts.append(text)

    async def notify_thread(self, thread_ts, text, *, channel=None):
        self.notified.append(text)

    async def _record_decision(self, thread_ts, entry):
        pass

    async def _handle_mention(self, thread_ts, text, event, identity, *, note="", language=None):
        self.resumed.append((text, language))


def _click(action_id: str) -> dict:
    return {"type": "block_actions", "actions": [{"action_id": action_id, "value": "C0123ABCD:t|keeper"}],
            "user": {"id": "U0123ABCD"},
            "message": {"ts": "card", "thread_ts": "t", "blocks": [{"type": "actions"}]}}


class SlackFlowTests(unittest.IsolatedAsyncioTestCase):
    def listener(self, raw: str, lang: str = "en", opted_in: bool = True) -> FakeListener:
        listener = FakeListener(Path(raw), {"en": ENGLISH_APPROVAL_PHRASES} if opted_in else {})
        if lang:
            listener.state["threads"]["t"]["lang"] = lang
        mark_decisions_live(listener.harness)
        return listener

    async def test_an_english_turn_gets_an_english_card_and_keeps_its_language(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            listener = self.listener(raw)
            await listener.post_approval_buttons("t", "restart the build runner", requester="keeper")
            kwargs = listener.web.chat_postMessage.await_args.kwargs
            self.assertTrue(kwargs["text"].startswith("🔐 <@U0123ABCD> Approval request"))
            buttons = [e["text"]["text"] for b in kwargs["blocks"] if b["type"] == "actions"
                       for e in b["elements"]]
            self.assertEqual(["✅ Approve", "❌ Reject"], buttons)
            self.assertEqual("en", listener.state["pending_approvals"][0]["lang"])

    async def test_the_click_the_relay_and_the_resume_follow_the_ask(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            listener = self.listener(raw)
            await listener.post_approval_buttons("t", "restart the build runner", requester="keeper")
            # The thread has moved on to Korean since; the ask keeps its own language.
            listener.state["threads"]["t"]["lang"] = "ko"
            await listener._on_interactive(_click("world_approve"))
            resolved = listener.web.chat_update.await_args.kwargs["blocks"][-1]["elements"][0]["text"]
            self.assertEqual("✅ Approved — <@U0123ABCD>", resolved)
            self.assertTrue(listener.notified[0].endswith(ENGLISH_APPROVAL_PHRASES.relay_approved_body))
            self.assertEqual([(ENGLISH_APPROVAL_PHRASES.resume_approved, "en")], listener.resumed)

    async def test_a_typed_decision_answers_in_the_asks_language(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            listener = self.listener(raw)
            await listener.post_approval_buttons("t", "restart the build runner", requester="keeper")
            listener.posts.clear()
            await listener.on_approver_message("t", "승인", {"user": "U0123ABCD"})
            self.assertTrue(listener.posts[0].startswith("✅ Approved — <@U0123ABCD> (message)"))
            self.assertEqual("en", listener.resumed[0][1])

    async def test_a_stale_click_is_told_in_the_threads_language(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            listener = self.listener(raw)
            await listener._on_interactive(_click("world_approve"))
            text = listener.web.chat_postEphemeral.await_args.kwargs["text"]
            self.assertEqual(ENGLISH_APPROVAL_PHRASES.approval_stale, text)

    async def test_a_thread_with_no_language_gets_the_default(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            listener = self.listener(raw, lang="")
            await listener.post_approval_buttons("t", "restart the build runner", requester="keeper")
            self.assertIn("승인 요청", listener.web.chat_postMessage.await_args.kwargs["text"])
            self.assertEqual("", listener.state["pending_approvals"][0]["lang"])

    async def test_no_opt_in_keeps_today_s_text_for_an_english_turn(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            listener = self.listener(raw, opted_in=False)
            await listener.post_approval_buttons("t", "restart the build runner", requester="keeper")
            await listener._on_interactive(_click("world_approve"))
            self.assertIn("승인 요청", listener.web.chat_postMessage.await_args.kwargs["text"])
            self.assertTrue(listener.notified[0].endswith(ApprovalPhrases().relay_approved_body))
            self.assertEqual(ApprovalPhrases().resume_approved, listener.resumed[0][0])


if __name__ == "__main__":
    unittest.main()
