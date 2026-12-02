import unittest

from alfred import spell


@unittest.skipUnless(spell.available(), "pyspellchecker not installed")
class SpellTest(unittest.TestCase):
    def test_flags_misspelling_with_offsets_and_suggestions(self):
        text = "I definately want to recieve it"
        out = spell.check(text)
        self.assertEqual([m["word"] for m in out], ["definately", "recieve"])
        for m in out:
            self.assertEqual(text[m["start"]:m["end"]], m["word"])
        self.assertEqual(out[0]["suggestions"][0], "definitely")
        self.assertIn("receive", out[1]["suggestions"])

    def test_correct_text_acronyms_and_contractions_pass(self):
        self.assertEqual(spell.check("I don't think the GPU and ESP are fine, Alfred's"), [])

    def test_own_words_are_accepted(self):
        self.assertEqual(spell.check("that's bussin", own_words={"bussin"}), [])
        self.assertEqual(spell.check("that's bussin")[0]["word"], "bussin")
        self.assertEqual(spell.check("Mukarram\u2019s and Mukarram's", own_words={"mukarram"}), [])

    def test_whole_words_with_accents_and_curly_apostrophes(self):
        self.assertEqual(spell.check("a café and I couldn\u2019t"), [])
        out = spell.check("I could\u2019nt go")
        self.assertEqual(out[0]["word"], "could\u2019nt")
        self.assertTrue(all("'" not in c for c in out[0]["suggestions"]))

    def test_offsets_are_utf16_after_emoji(self):
        text = "\U0001F60A recieve"
        m = spell.check(text)[0]
        self.assertEqual((m["start"], m["end"]), (3, 10))
        utf16 = text.encode("utf-16-le")
        self.assertEqual(utf16[m["start"] * 2:m["end"] * 2].decode("utf-16-le"), "recieve")

    def test_keeps_capital_in_suggestions(self):
        self.assertEqual(spell.check("Tommorow works")[0]["suggestions"][0], "Tomorrow")


if __name__ == "__main__":
    unittest.main()
