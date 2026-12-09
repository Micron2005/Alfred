import unittest
from pathlib import Path


class PersonaTests(unittest.TestCase):
    def test_persona_keeps_email_drafts_unsent_and_quoted_words_verbatim(self):
        persona = (
            Path(__file__).resolve().parents[1]
            / "alfred" / "core" / "persona.md"
        ).read_text()
        self.assertIn("use them exactly as he gave them", persona)
        self.assertIn(
            "never say or imply that a draft was sent", persona)
