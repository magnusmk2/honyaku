"""Lettering rules on synthetic pages. Needs numpy, OpenCV, Pillow and freetype (the engine's environment):
    ~/.local/src/manga-image-translator/.venv/bin/python -m unittest tests/test_layout.py"""
import glob
import unittest

try:
    import cv2
    import numpy as np
    from PIL import Image, ImageDraw

    from honyaku import layout
except ImportError as e:  # pragma: no cover
    raise unittest.SkipTest(f"layout dependencies missing: {e}") from None

FONTS = sorted(glob.glob("/usr/share/fonts/**/DejaVuSans.ttf", recursive=True))
if not FONTS:  # pragma: no cover
    raise unittest.SkipTest("DejaVuSans.ttf not found")
FONT = layout.Lettering(FONTS[0], FONTS[0])


def page(w=800, h=600):
    return Image.new("RGB", (w, h), (150, 150, 150))  # grey "art"


def mask_of(img: Image.Image, box, pad=0):
    m = np.zeros((img.height, img.width), np.uint8)
    x1, y1, x2, y2 = box
    m[y1 + pad:y2 - pad, x1 + pad:x2 - pad] = 255
    return m


def full_mask(sp: layout.Space, shape):
    out = np.zeros(shape, bool)
    out[sp.y0:sp.y0 + sp.mask.shape[0], sp.x0:sp.x0 + sp.mask.shape[1]] = sp.mask
    return out


class Spaces(unittest.TestCase):
    def test_bubble_is_found_and_lettering_follows_its_shape(self):
        img = page()
        d = ImageDraw.Draw(img)
        d.ellipse((200, 100, 600, 400), fill="white", outline="black", width=4)
        box = (330, 200, 470, 300)  # the Japanese text's box, well inside the bubble
        sp = layout.find_spaces(np.asarray(img), mask_of(img, box, 10), [box], [30])[0]
        self.assertTrue(sp.enclosed)
        inside = np.zeros((600, 800), np.uint8)
        cv2.ellipse(inside, (400, 250), (198, 148), 0, 0, 360, 1, -1)
        space = full_mask(sp, (600, 800))
        self.assertGreater(space.sum(), 3 * (140 * 100))     # uses the bubble, not just the text box
        self.assertFalse((space & (inside == 0)).any())       # never outside the bubble
        lay = layout.fit(sp, "This is a fairly long English line that needs several lines in the bubble",
                         FONT, 40, 10)
        self.assertTrue(lay.fits)
        widths = [FONT.width(line, lay.size) for line in lay.lines]
        mid = len(widths) // 2
        self.assertGreaterEqual(widths[mid], max(widths[0], widths[-1]))  # widest in the middle, like the ellipse

    def test_caption_box_touching_its_text_does_not_leak(self):
        img = page()
        d = ImageDraw.Draw(img)
        d.rectangle((100, 100, 500, 400), fill=(245, 245, 245))   # light panel background
        d.rectangle((150, 200, 450, 260), fill="white", outline="black", width=2)
        box = (150, 200, 451, 261)  # the detector's box reaches the caption box's outline
        sp = layout.find_spaces(np.asarray(img), mask_of(img, box), [box], [40])[0]
        ys, xs = np.nonzero(full_mask(sp, (600, 800)))
        self.assertGreaterEqual(ys.min(), 195)
        self.assertLessEqual(ys.max(), 266)   # stays in the caption box, not the panel around it

    def test_one_block_split_in_two_is_lettered_together(self):
        img = page()
        ImageDraw.Draw(img).rectangle((100, 100, 500, 260), fill="white", outline="black", width=3)
        boxes = [(130, 130, 470, 170), (130, 180, 470, 220)]
        m = mask_of(img, boxes[0], 6) | mask_of(img, boxes[1], 6)
        spaces = layout.find_spaces(np.asarray(img), m, boxes, [30, 30])
        self.assertIs(spaces[0], spaces[1])
        self.assertEqual(layout.groups(spaces), [[0, 1]])

    def test_overlapping_bubbles_with_different_lettering_stay_apart(self):
        img = page()
        d = ImageDraw.Draw(img)
        d.ellipse((150, 150, 330, 450), fill="white", outline="black", width=4)
        d.ellipse((280, 200, 460, 400), fill="white")  # drawn over the first: interiors join
        boxes = [(200, 220, 270, 380), (290, 250, 420, 350)]  # close together: only the size difference tells
        m = mask_of(img, boxes[0], 4) | mask_of(img, boxes[1], 4)
        spaces = layout.find_spaces(np.asarray(img), m, boxes, [50, 24])
        self.assertTrue(spaces[0].enclosed and spaces[1].enclosed)  # one shared white interior
        self.assertIsNot(spaces[0], spaces[1])
        a, b = full_mask(spaces[0], (600, 800)), full_mask(spaces[1], (600, 800))
        self.assertFalse((a & b).any())


class EarlyErase(unittest.TestCase):
    def test_untranslated_text_gets_its_original_pixels_back(self):
        try:
            from honyaku.engine_host import _restore_untranslated
        except ImportError as e:
            self.skipTest(f"engine not importable: {e}")

        class R:
            def __init__(self, box):
                self.xyxy = box
        original = np.full((200, 400, 3), 7, np.uint8)
        inpainted = np.full((200, 400, 3), 255, np.uint8)
        mask = np.full((200, 400), 255, np.uint8)
        kept, dropped = R((20, 20, 120, 80)), R((250, 100, 350, 160))
        m, out = _restore_untranslated(original, mask, inpainted, [kept, dropped], [kept])
        self.assertTrue((out[110:150, 260:340] == 7).all())     # dropped text: original back
        self.assertTrue((out[30:70, 30:110] == 255).all())      # translated text: stays erased
        self.assertTrue((m[110:150, 260:340] == 0).all())
        self.assertTrue((inpainted == 255).all())               # input untouched


class Text(unittest.TestCase):
    def test_hyphen_break_points(self):
        self.assertEqual(layout.tokens("so re-employment"), ["so", "re-", "\0employment"])
        self.assertEqual(layout._join("re-", "\0employment"), "re-employment")
        self.assertEqual(layout._join("so", "re-"), "so re-")

    def test_fallback_font_runs(self):
        font = layout.Lettering(FONTS[0], FONTS[0])
        font._has = {"○": False}
        self.assertEqual(font.runs("○Hi"), [("○", True), ("Hi", False)])

    def test_overlong_word_is_hyphenated(self):
        pieces = layout._split_word("Supercalifragilistic", lambda t: len(t) * 10.0, 60)
        self.assertTrue(all(len(p) * 10 <= 60 for p in pieces))
        self.assertEqual("".join(p.rstrip("-") for p in pieces), "Supercalifragilistic")

    def test_budgets_split_a_shared_space_by_source_length(self):
        sp = layout.Space(0, 0, np.ones((200, 400), bool), True)
        hints = layout.budgets([sp, sp], [30, 30], ["あいうえお", "あい"])
        self.assertGreater(hints[0], hints[1])
        self.assertAlmostEqual(hints[0] / hints[1], 5 / 2, delta=0.3)


if __name__ == "__main__":
    unittest.main()
