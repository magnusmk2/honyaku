import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from honyaku import memory  # noqa: E402


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "m.json")

    def tearDown(self):
        self.dir.cleanup()

    def test_lookup_after_store_ignores_punctuation(self):
        m = memory.Memory(self.path)
        m.store("pixiv", [("承太郎ッ⁉", "Jotaro?!", "speech")], "")
        self.assertEqual(m.lookup("pixiv", "承太郎ッ！？", ""), ("Jotaro?!", "speech"))
        self.assertIsNone(m.lookup("other series", "承太郎ッ⁉", ""))
        self.assertIsNone(m.lookup("pixiv", "承太郎ッ⁉", "花京院 = Kakyoin"))  # glossary changed: translate again

    def test_near_identical_ocr_reading(self):
        m = memory.Memory(self.path)
        m.store("s", [("俺は花京院の魂を賭けるぜ", "I bet Kakyoin's soul", "speech")], "")
        self.assertEqual(m.lookup("s", "俺は花京院の魂を賭けるぜ。", "")[0], "I bet Kakyoin's soul")
        self.assertIsNone(m.lookup("s", "俺は花京院の魂を", ""))   # a different line, not a misreading

    def test_saved_and_loaded(self):
        m = memory.Memory(self.path)
        m.store("s", [("負けたぜ", "I lost.", "speech")], "")
        m.add_names("s", {"花京院": "Kakyoin"})
        m.add_names("s", {"花京院": "Hayakarin"})      # the first rendering stays
        m.add_names("s", {"きゅうとあぐれいよん": "Kyuto Agureyon"})   # a hiragana phrase, not a name
        m.save()
        again = memory.Memory(self.path)
        self.assertEqual(again.lookup("s", "負けたぜ", ""), ("I lost.", "speech"))
        self.assertEqual(again.names("s"), {"花京院": "Kakyoin"})

    def test_limits(self):
        m = memory.Memory(self.path, per_series=3, series_kept=2)
        m.store("a", [(f"行{i}行", f"line {i}", "speech") for i in range(5)], "")
        self.assertEqual(len(m.data["a"]["lines"]), 3)
        m.store("b", [("あいう", "x", "speech")], "")
        m.store("c", [("かきく", "y", "speech")], "")
        self.assertEqual(len(m.data), 2)


if __name__ == "__main__":
    unittest.main()
