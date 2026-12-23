"""The thread history a turn is given holds the newest messages, and says when it does not
hold all of them."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from tests.test_discord import BOT, HUMAN, GatewayCase, msg
from world.discord.gateway import HistoryLine
from world.slack.mentions import (
    TRANSCRIPT_CHARS,
    TRANSCRIPT_MAX_PAGES,
    TRANSCRIPT_PAGE,
    TRANSCRIPT_TURNS,
    MentionMixin,
)
from world.slack.rules import (
    NEWEST_MISSING,
    TRANSCRIPT_UNAVAILABLE,
    clip_message,
    earlier_omitted,
)


class FakeSlack:
    """conversations.replies as Slack documents it: oldest first, with a cursor to the
    next page. The thread's first message is repeated on every page, which the reader has
    to allow for."""

    def __init__(self, texts: list[str], *, fail_on_call: int = 0) -> None:
        self.messages = [{"ts": f"{i}.0", "user": "U1", "text": t} for i, t in enumerate(texts)]
        self.fail_on_call = fail_on_call
        self.calls: list[dict] = []

    async def conversations_replies(self, **kwargs) -> dict:
        self.calls.append(kwargs)
        if len(self.calls) == self.fail_on_call:
            raise RuntimeError("history unavailable")
        start = int(kwargs.get("cursor") or 0)
        end = start + kwargs["limit"]
        page = self.messages[start:end]
        if start:
            page = [self.messages[0], *page]
        cursor = str(end) if end < len(self.messages) else ""
        return {"messages": page, "response_metadata": {"next_cursor": cursor}}


class Listener(MentionMixin):
    def __init__(self, web: FakeSlack) -> None:
        self.web = web
        self.state = {"threads": {}}
        self.user_to_identity = {}
        self.logged: list[str] = []
        self.harness = SimpleNamespace(slack=SimpleNamespace(channel="C1"), log=self.logged.append)


def numbered(n: int) -> list[str]:
    return [f"message {i}" for i in range(n)]


class SlackTranscriptTests(unittest.IsolatedAsyncioTestCase):
    async def lines(self, web: FakeSlack, **kwargs) -> list[str]:
        self.listener = Listener(web)
        return (await self.listener._thread_transcript("0.0", **kwargs)).splitlines()

    async def test_a_thread_of_forty_shows_the_newest_messages(self) -> None:
        lines = await self.lines(FakeSlack(numbered(40)))
        self.assertEqual([f"[U1] message {i}" for i in range(25, 40)], lines[1:])
        self.assertEqual(earlier_omitted(25), lines[0])

    async def test_the_newest_messages_are_found_on_a_later_page(self) -> None:
        total = TRANSCRIPT_PAGE * 2 + 5
        web = FakeSlack(numbered(total))
        lines = await self.lines(web)
        self.assertEqual(3, len(web.calls))
        self.assertEqual(f"[U1] message {total - 1}", lines[-1])
        self.assertEqual(TRANSCRIPT_TURNS + 1, len(lines))
        # The first message comes back on every page and is counted once.
        self.assertEqual(earlier_omitted(total - TRANSCRIPT_TURNS), lines[0])

    async def test_a_thread_past_the_page_bound_says_newer_messages_are_missing(self) -> None:
        web = FakeSlack(numbered(TRANSCRIPT_PAGE * TRANSCRIPT_MAX_PAGES + 1))
        lines = await self.lines(web)
        self.assertEqual(TRANSCRIPT_MAX_PAGES, len(web.calls))
        self.assertEqual(NEWEST_MISSING, lines[-1])

    async def test_a_short_thread_carries_no_marks(self) -> None:
        self.assertEqual(["[U1] message 0", "[U1] message 1"],
                         await self.lines(FakeSlack(numbered(3)), exclude_ts="2.0"))

    async def test_a_cut_message_says_how_much_is_missing(self) -> None:
        [line] = await self.lines(FakeSlack(["x" * (TRANSCRIPT_CHARS + 25)]))
        self.assertEqual(f"[U1] {clip_message('x' * (TRANSCRIPT_CHARS + 25), TRANSCRIPT_CHARS)}", line)
        self.assertIn("25 more characters", line)
        self.assertEqual("x" * TRANSCRIPT_CHARS, clip_message("x" * TRANSCRIPT_CHARS, TRANSCRIPT_CHARS))

    async def test_a_failed_read_does_not_look_like_a_new_thread(self) -> None:
        lines = await self.lines(FakeSlack(numbered(3), fail_on_call=1))
        self.assertEqual([TRANSCRIPT_UNAVAILABLE], lines)
        self.assertIn("history unavailable", self.listener.logged[0])

    async def test_a_read_that_fails_partway_keeps_what_it_has_and_says_so(self) -> None:
        lines = await self.lines(FakeSlack(numbered(TRANSCRIPT_PAGE + 10), fail_on_call=2))
        self.assertEqual(f"[U1] message {TRANSCRIPT_PAGE - 1}", lines[-2])
        self.assertEqual(NEWEST_MISSING, lines[-1])


class DiscordTranscriptTests(GatewayCase):
    async def prompt(self, history: list[HistoryLine]) -> str:
        self.transport.history_lines = history
        await self.gw.on_message(msg("m0", content="and now?"))
        return self.runner.prompts[-1]

    async def test_left_out_and_cut_messages_are_marked(self) -> None:
        lines = [HistoryLine(HUMAN, False, f"message {i}") for i in range(20)]
        prompt = await self.prompt([*lines, HistoryLine(BOT, True, "y" * (TRANSCRIPT_CHARS + 7))])
        self.assertIn(earlier_omitted(), prompt)
        self.assertIn("7 more characters", prompt)
        self.assertIn("message 19", prompt)
        self.assertNotIn("message 5\n", prompt)

    async def test_a_short_history_carries_no_marks(self) -> None:
        prompt = await self.prompt([HistoryLine(HUMAN, False, "hello")])
        self.assertNotIn("(harness note:", prompt)

    async def test_a_failed_read_is_marked(self) -> None:
        async def fail(_channel, _limit):
            raise RuntimeError("history unavailable")

        self.transport.history = fail
        self.assertIn(TRANSCRIPT_UNAVAILABLE, await self.prompt([]))


if __name__ == "__main__":
    unittest.main()
