"""Progress text in the language of the message that started the turn (opt-in)."""

from __future__ import annotations

import re
import tempfile
import unittest
from dataclasses import fields

from world import ENGLISH_STATUS_PHRASES, Harness, Persona, StatusPhrases, message_language

HANGUL = re.compile("[\uac00-\ud7a3]")


class MessageLanguageTests(unittest.TestCase):
    def test_korean(self) -> None:
        self.assertEqual("ko", message_language("빌드 상태 알려줘"))

    def test_english(self) -> None:
        self.assertEqual("en", message_language("status of the build, please?"))

    def test_mixed_counts_as_korean(self) -> None:
        self.assertEqual("ko", message_language("weekly report 상태 알려줘"))

    def test_nothing_to_go_on(self) -> None:
        for text in ("", "   ", "<@U0123ABCD>", "<@U0123ABCD> :wave: 123", None):
            self.assertEqual("", message_language(text), repr(text))

    def test_mentions_and_links_do_not_count_as_words(self) -> None:
        self.assertEqual("ko", message_language("<@U0123ABCD> <https://example.com|link> 확인"))
        self.assertEqual("en", message_language("<@U0123ABCD> status?"))


class EnglishSetTests(unittest.TestCase):
    def test_every_field_is_english(self) -> None:
        for f in fields(StatusPhrases):
            self.assertNotRegex(getattr(ENGLISH_STATUS_PHRASES, f.name), HANGUL, f.name)

    def test_it_renders(self) -> None:
        e = ENGLISH_STATUS_PHRASES
        self.assertEqual("⚙️ Working (#2)", e.working_text(2))
        self.assertEqual("Used 1 tool", e.tools_used_text(1))
        self.assertEqual("Used 3 tools", e.tools_used_text(3))
        self.assertEqual("3m 5s", e.duration_text(185))
        self.assertEqual("Running read_file...", e.tool_text("read_file"))


class StatusPhrasesForTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.korean = StatusPhrases()

    def _harness(self, **kwargs) -> Harness:
        return Harness("t", home=self.tmp.name, **kwargs)

    def _by_language(self, **kwargs) -> Harness:
        return self._harness(
            status_phrases=self.korean,
            status_phrases_by_language={"ko": self.korean, "en": ENGLISH_STATUS_PHRASES},
            **kwargs)

    def test_korean_text_gets_korean(self) -> None:
        h = self._by_language()
        self.assertIs(self.korean, h.status_phrases_for(h.main_persona.key, "빌드 상태 알려줘"))

    def test_english_text_gets_english(self) -> None:
        h = self._by_language()
        self.assertIs(ENGLISH_STATUS_PHRASES,
                      h.status_phrases_for(h.main_persona.key, "status of the build?"))

    def test_mixed_text_gets_korean(self) -> None:
        h = self._by_language()
        self.assertIs(self.korean, h.status_phrases_for(h.main_persona.key, "CI 로그 확인해줘"))

    def test_empty_text_gets_the_default(self) -> None:
        default = StatusPhrases(queued="default")
        h = self._harness(status_phrases=default,
                          status_phrases_by_language={"en": ENGLISH_STATUS_PHRASES})
        self.assertIs(default, h.status_phrases_for(h.main_persona.key, ""))
        self.assertIs(default, h.status_phrases_for(h.main_persona.key))
        self.assertIs(default, h.status_phrases_for(h.main_persona.key, "<@U0123ABCD>"))

    def test_a_language_with_no_set_gets_the_default(self) -> None:
        h = self._harness(status_phrases_by_language={"en": ENGLISH_STATUS_PHRASES})
        self.assertIs(h.status_phrases, h.status_phrases_for(h.main_persona.key, "안녕"))

    def test_no_opt_in_is_one_language_whatever_the_text(self) -> None:
        h = self._harness()
        for text in ("status of the build?", "빌드 상태", ""):
            self.assertIs(h.status_phrases, h.status_phrases_for(h.main_persona.key, text))
        self.assertEqual({}, h.status_phrases_by_language)

    def test_a_personas_own_set_still_wins(self) -> None:
        own = StatusPhrases(queued="own voice")
        h = self._by_language(main_persona=Persona(key="m", display="M", status_phrases=own))
        self.assertIs(own, h.status_phrases_for("m", "status of the build?"))


if __name__ == "__main__":
    unittest.main()
