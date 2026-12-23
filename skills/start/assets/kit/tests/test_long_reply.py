"""A long reply keeps its approval request, a cut is marked, and only a run that failed
or saw a rate-limit event counts as rate limited."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_claude_contract import install_fake_sdk
from tests.test_discord import CHANNEL, GatewayCase, msg
from world.process.spawn import enforce_completion
from world.runners.codex import CodexRunner
from world.slack.rules import (
    REPLY_CHARS,
    SUMMARY_CHARS,
    clip,
    split_approval_request,
)
from world.types import Agent, PollTrigger, RunResult

ASK = "APPROVAL_REQUEST: restart the build runner"
LONG = "The build log, line by line.\n" * 200  # over 4,000 characters


def agent(**kwargs):
    return Agent("watch", PollTrigger(lambda *_: None), **kwargs)


class SplitTests(unittest.TestCase):
    def test_a_reply_that_fits_is_unchanged(self) -> None:
        self.assertEqual(("brief", "restart the build runner"),
                         split_approval_request(f"brief\n{ASK}"))
        self.assertEqual((LONG, None), split_approval_request(LONG))

    def test_a_cut_reply_says_how_much_is_missing_and_keeps_the_request(self) -> None:
        reply, summary = split_approval_request("x" * (REPLY_CHARS + 50) + "\n" + ASK)
        self.assertEqual("restart the build runner", summary)
        self.assertLessEqual(len(reply), REPLY_CHARS)
        kept = reply.count("x")
        self.assertTrue(reply.endswith(f"… (+{REPLY_CHARS + 50 - kept:,} chars)"), reply[-40:])

    def test_a_cut_reply_closes_its_code_block(self) -> None:
        reply, _ = split_approval_request("```\n" + "x\n" * REPLY_CHARS + "```")
        self.assertEqual(0, reply.count("```") % 2)
        self.assertLessEqual(len(reply), REPLY_CHARS)

    def test_a_cut_request_is_marked(self) -> None:
        _, summary = split_approval_request("APPROVAL_REQUEST: " + "y" * (SUMMARY_CHARS + 1))
        self.assertEqual(SUMMARY_CHARS, len(summary))
        self.assertTrue(summary.endswith("…"))

    def test_clip_marks_only_a_cut(self) -> None:
        self.assertEqual("abc", clip("abc", 3))
        self.assertEqual("ab…", clip("abcd", 3))


class BlockedTurnTests(unittest.TestCase):
    def test_a_denied_tool_call_does_not_cost_a_long_reply_its_request(self) -> None:
        run = RunResult(status="ok", result_text=LONG + ASK, permission_denials=("Bash:ls",))
        outcome = enforce_completion(SimpleNamespace(log=lambda _: None), agent(), run, None)
        self.assertEqual("blocked", outcome.status)
        self.assertEqual("restart the build runner",
                         split_approval_request(outcome.result_text)[1])


class ClaudeReplyTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        install_fake_sdk()
        from world.runners import claude

        cls.adapter = claude

    def message(self, kind: str, **fields):
        # Built without __init__, so the same test runs on the real SDK and the fake one.
        message = object.__new__(getattr(self.adapter, kind))
        message.__dict__.update(fields)
        return message

    def final(self, text: str | None, *, is_error: bool = False, errors=None):
        return self.message("ResultMessage", result=text, is_error=is_error, errors=errors,
                            permission_denials=None, usage=None, model_usage=None,
                            total_cost_usd=None)

    async def run_stream(self, *messages, raises: Exception | None = None) -> RunResult:
        async def query(**_kwargs):
            for message in messages:
                yield message
            if raises:
                raise raises

        runner = self.adapter.ClaudeRunner(SimpleNamespace())
        with patch.object(self.adapter, "query", query), \
                patch.object(self.adapter, "_build_options", lambda *_: None), \
                patch.dict(os.environ):
            os.environ.pop("ANTHROPIC_API_KEY", None)
            return await runner.run(agent(), "hello")

    def limit_event(self):
        return self.message("AssistantMessage", error="rate_limit", content=[])

    async def test_an_approval_line_after_4000_characters_survives(self) -> None:
        result = await self.run_stream(self.final(LONG + ASK))
        self.assertEqual("ok", result.status)
        reply, summary = split_approval_request(result.result_text)
        self.assertEqual("restart the build runner", summary)
        self.assertEqual(LONG.strip(), reply)

    async def test_a_successful_reply_about_limits_is_ok(self) -> None:
        for text in ("The server answered 429 twice.", "Your usage limit resets at noon.",
                     "rate_limit is set to 5"):
            self.assertEqual("ok", (await self.run_stream(self.final(text))).status, text)

    async def test_an_error_result_that_names_a_limit_is_rate_limited(self) -> None:
        for result in (self.final("API Error: 429", is_error=True),
                       self.final(None, is_error=True, errors=["429 too many requests"])):
            self.assertEqual("rate_limited", (await self.run_stream(result)).status)

    async def test_an_error_result_without_a_limit_is_an_error(self) -> None:
        result = await self.run_stream(self.final("disk full", is_error=True))
        self.assertEqual(("error", "disk full"), (result.status, result.result_text))

    async def test_a_limit_is_recognised_without_a_result_message(self) -> None:
        self.assertEqual("rate_limited", (await self.run_stream(self.limit_event())).status)
        self.assertEqual("rate_limited",
                         (await self.run_stream(raises=RuntimeError("HTTP 429"))).status)
        # The event is what says so here: the exception text names no limit.
        self.assertEqual("rate_limited", (await self.run_stream(
            self.limit_event(), raises=RuntimeError("exit code 1"))).status)

    async def test_a_stream_that_ends_with_nothing_is_an_error(self) -> None:
        self.assertEqual("error", (await self.run_stream()).status)


class CodexReplyTests(unittest.IsolatedAsyncioTestCase):
    async def run_cli(self, *events: dict, stderr: str = "", code: int = 0) -> RunResult:
        class Process:
            returncode = code

            async def communicate(self, _prompt):
                return "\n".join(map(json.dumps, events)).encode(), stderr.encode()

        async def start(*_args, **_kwargs):
            return Process()

        with tempfile.TemporaryDirectory() as raw, \
                patch.object(asyncio, "create_subprocess_exec", start):
            harness = SimpleNamespace(git_root=Path(raw), home=Path(raw))
            return await CodexRunner(harness).run(agent(), "hello")

    @staticmethod
    def said(text: str) -> dict:
        return {"type": "item.completed", "item": {"type": "agent_message", "text": text}}

    async def test_a_long_reply_keeps_its_opening_and_its_request(self) -> None:
        opening = "Two jobs failed.\n"
        result = await self.run_cli(self.said(opening + LONG + ASK), stderr="notice\n" * 1000)
        self.assertEqual("ok", result.status)
        reply, summary = split_approval_request(result.result_text)
        self.assertEqual("restart the build runner", summary)
        self.assertTrue(reply.startswith(opening))

    async def test_a_successful_reply_about_limits_is_ok(self) -> None:
        for text in ("The server answered 429 twice.", "Your usage limit resets at noon."):
            self.assertEqual("ok", (await self.run_cli(self.said(text))).status, text)

    async def test_a_real_limit_is_rate_limited(self) -> None:
        failed = {"type": "turn.failed", "error": {"message": "429 too many requests"}}
        self.assertEqual("rate_limited", (await self.run_cli(failed, code=1)).status)
        self.assertEqual("rate_limited",
                         (await self.run_cli(self.said("Partial."), failed)).status)
        self.assertEqual("rate_limited",
                         (await self.run_cli(stderr="usage limit reached", code=1)).status)

    async def test_a_failure_whose_reply_mentions_429_is_an_error(self) -> None:
        result = await self.run_cli(self.said("The server answered 429."),
                                    {"type": "turn.failed", "error": {"message": "disk full"}},
                                    code=1)
        self.assertEqual("error", result.status)


class DiscordLongReplyTests(GatewayCase):
    async def test_a_long_reply_still_gets_buttons(self) -> None:
        self.runner.reply = LONG + ASK
        await self.gw.on_message(msg("m0", channel=CHANNEL))
        self.assertIn("restart the build runner", self.transport.sent[-1]["text"])
        self.assertTrue(self.transport.sent[-1]["buttons"])

    async def test_a_long_request_is_cut_visibly_and_keeps_its_file_list(self) -> None:
        with patch("world.discord.gateway.approval_scope.fingerprint",
                   return_value=("hash", ["app.py"])):
            await self.gw.post_approval_buttons("t-m0", "y" * 2500)
        text = self.transport.sent[-1]["text"]
        self.assertIn("y…", text)
        self.assertIn("app.py", text)
