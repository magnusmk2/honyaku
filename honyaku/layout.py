"""Lettering for translated text: find the space each text may use, fit the English into it, draw it.

Runs in the engine host (numpy, OpenCV, Pillow, freetype). Ideas taken from other tools and their bug reports:
- fit each line to the space's width at that line's height, so text follows a bubble's shape;
- scan font sizes downwards, because word wrapping is not monotonic in size (binary search can pick a far-too-small
  size), starting from an area-based cap so only a few sizes are measured;
- balance line breaks, and tighten leading before shrinking the font;
- keep sizes consistent across the page, and never let two texts share space.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

import cv2
import freetype
import numpy as np
from PIL import Image, ImageDraw, ImageFont

FILL = 0.92            # use this share of each line's available width
LEADINGS = (1.12, 1.0)  # line height / font size: normal, then tight before shrinking
MIN_PX = 11            # smallest readable size on screen, before any upscaling


@dataclass
class Space:
    """Where one text may be lettered: a crop of the image."""
    x0: int
    y0: int
    mask: np.ndarray            # bool, True where text may go
    enclosed: bool              # inside a bubble or box (False: text over open art)
    cx: float = 0.0             # where to centre the lettering
    cy: float = 0.0
    rows: object = None         # Rows cache, built on first fit


@dataclass
class Layout:
    size: int
    lines: list[str] = field(default_factory=list)
    centres: list[float] = field(default_factory=list)   # x centre of each line (image coords)
    top: float = 0.0                                     # y of the first line (image coords)
    line_h: float = 0.0
    fits: bool = True


# ---- fonts --------------------------------------------------------------------------------------------------------

class Lettering:
    """A lettering font with a fallback for characters it lacks (○ ♪ ♥ — and the like)."""

    def __init__(self, primary: str, fallback: str):
        self.paths = (primary, fallback)
        self.face = freetype.Face(primary)
        self._has: dict[str, bool] = {}
        self._fonts: dict[tuple[int, bool], ImageFont.FreeTypeFont] = {}

    def has(self, ch: str) -> bool:
        if ch not in self._has:
            self._has[ch] = ch.isspace() or self.face.get_char_index(ord(ch)) != 0
        return self._has[ch]

    def font(self, size: int, fallback: bool = False) -> ImageFont.FreeTypeFont:
        key = (size, fallback)
        if key not in self._fonts:
            # Basic layout: Latin lettering needs no complex shaping, and raqm failed intermittently under memory
            # pressure ("raqm_layout() failed"), turning a whole page into an error.
            self._fonts[key] = ImageFont.truetype(self.paths[fallback], size, layout_engine=ImageFont.Layout.BASIC)
        return self._fonts[key]

    def runs(self, text: str) -> list[tuple[str, bool]]:
        out: list[tuple[str, bool]] = []
        for ch in text:
            fb = not self.has(ch)
            if out and out[-1][1] == fb:
                out[-1] = (out[-1][0] + ch, fb)
            else:
                out.append((ch, fb))
        return out

    def width(self, text: str, size: int) -> float:
        return sum(self.font(size, fb).getlength(t) for t, fb in self.runs(text))

    def draw(self, draw: ImageDraw.ImageDraw, x: float, y: float, text: str, size: int, fill, stroke, sw: int):
        for t, fb in self.runs(text):
            f = self.font(size, fb)
            draw.text((x, y), t, font=f, fill=fill, stroke_width=sw, stroke_fill=stroke)
            x += f.getlength(t)


# ---- finding space ------------------------------------------------------------------------------------------------

def find_spaces(img: np.ndarray, text_mask: np.ndarray, boxes: list[tuple[int, int, int, int]],
                glyphs: list[int]) -> list[Space]:
    """For each text box, the bubble/box interior around it, or a little room around the text over open art.
    Spaces never overlap: contested pixels go to the nearest text, and no space reaches into another text."""
    h, w = img.shape[:2]
    if text_mask.shape[:2] != (h, w):  # the engine's mask can be at another resolution
        text_mask = cv2.resize(text_mask.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST)
    text = cv2.dilate((text_mask > 0).astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
    spaces = []
    for box, g in zip(boxes, glyphs, strict=True):
        m = int(max(2 * g, 0.6 * max(box[2] - box[0], box[3] - box[1])))
        sp = _space_for(img, text, box, g, m)
        if not sp.enclosed:  # a bubble much larger than its text can reach past the window: look wider once
            wider = _space_for(img, text, box, g, 2 * m)
            if wider.enclosed:
                sp = wider
        spaces.append(sp)
    spaces = _group(spaces, boxes, glyphs)
    unique = list({id(sp): sp for sp in spaces}.values())
    members = [[i for i, sp in enumerate(spaces) if sp is u] for u in unique]
    _make_exclusive(unique, [[boxes[i] for i in m] for m in members], [max(glyphs[i] for i in m) for m in members])
    for sp, m in zip(unique, members, strict=True):
        g = int(np.median([glyphs[i] for i in m]))
        xs1, ys1 = min(boxes[i][0] for i in m), min(boxes[i][1] for i in m)
        xs2, ys2 = max(boxes[i][2] for i in m), max(boxes[i][3] for i in m)
        _inset(sp, g)
        ys, xs = np.nonzero(sp.mask)
        if len(xs) == 0:  # inset removed everything: fall back to the texts' own box
            mh, mw = sp.mask.shape
            sp.mask[max(0, ys1 - sp.y0):min(mh, ys2 - sp.y0), max(0, xs1 - sp.x0):min(mw, xs2 - sp.x0)] = True
            ys, xs = np.nonzero(sp.mask)
        if sp.enclosed:
            sp.cx, sp.cy = sp.x0 + xs.mean(), sp.y0 + ys.mean()
        else:
            sp.cx, sp.cy = (xs1 + xs2) / 2, (ys1 + ys2) / 2
    return spaces


def _group(spaces: list[Space], boxes, glyphs) -> list[Space]:
    """Texts that are one block split in two (same bubble or box, next to each other, lettered at a similar
    size) share one space and are lettered together, as a letterer would. Bubbles drawn over each other can
    share a white interior, so being in the same container is not enough on its own."""
    parent = list(range(len(spaces)))

    def root(i):
        while parent[i] != i:
            i = parent[i]
        return i

    for i, a in enumerate(spaces):
        for j in range(i + 1, len(spaces)):
            b = spaces[j]
            if not (a.enclosed and b.enclosed):
                continue
            g1, g2 = glyphs[i], glyphs[j]
            if abs(g1 - g2) > 0.25 * max(g1, g2):
                continue
            (ax1, ay1, ax2, ay2), (bx1, by1, bx2, by2) = boxes[i], boxes[j]
            gap = max(bx1 - ax2, ax1 - bx2, by1 - ay2, ay1 - by2, 0)
            if gap > 1.2 * min(g1, g2):
                continue
            x0, y0 = max(a.x0, b.x0), max(a.y0, b.y0)
            x1 = min(a.x0 + a.mask.shape[1], b.x0 + b.mask.shape[1])
            y1 = min(a.y0 + a.mask.shape[0], b.y0 + b.mask.shape[0])
            if x0 >= x1 or y0 >= y1:
                continue
            both = (a.mask[y0 - a.y0:y1 - a.y0, x0 - a.x0:x1 - a.x0]
                    & b.mask[y0 - b.y0:y1 - b.y0, x0 - b.x0:x1 - b.x0]).sum()
            if both > 0.5 * min(a.mask.sum(), b.mask.sum()):
                parent[root(j)] = root(i)
    merged: dict[int, Space] = {}
    for i in range(len(spaces)):
        r = root(i)
        if r not in merged:
            group = [spaces[k] for k in range(len(spaces)) if root(k) == r]
            if len(group) == 1:
                merged[r] = group[0]
                continue
            x0, y0 = min(g.x0 for g in group), min(g.y0 for g in group)
            x1 = max(g.x0 + g.mask.shape[1] for g in group)
            y1 = max(g.y0 + g.mask.shape[0] for g in group)
            mask = np.zeros((y1 - y0, x1 - x0), bool)
            for g in group:
                mask[g.y0 - y0:g.y0 - y0 + g.mask.shape[0], g.x0 - x0:g.x0 - x0 + g.mask.shape[1]] |= g.mask
            merged[r] = Space(x0, y0, mask, True)
    return [merged[root(i)] for i in range(len(spaces))]


def _space_for(img: np.ndarray, text: np.ndarray, box, g: int, m: int) -> Space:
    h, w = img.shape[:2]
    x1, y1, x2, y2 = box
    bw, bh = x2 - x1, y2 - y1
    wx1, wy1, wx2, wy2 = max(0, x1 - m), max(0, y1 - m), min(w, x2 + m), min(h, y2 + m)
    crop = img[wy1:wy2, wx1:wx2]
    tcrop = text[wy1:wy2, wx1:wx2]
    bx1, by1, bx2, by2 = x1 - wx1, y1 - wy1, x2 - wx1, y2 - wy1
    # Text counts as interior only well inside its box: a text box often reaches a caption box's thin outline,
    # and counting it there would bridge the outline and leak into the panel behind.
    inner = np.zeros_like(tcrop)
    inner[by1 + 3:by2 - 3, bx1 + 3:bx2 - 3] = True
    tcrop = tcrop & inner
    inside = crop[by1:by2, bx1:bx2][~tcrop[by1:by2, bx1:bx2]]
    if len(inside) < 20:  # text fills its box: sample a ring around it
        inside = crop[max(0, by1 - 4):by2 + 4, max(0, bx1 - 4):bx2 + 4].reshape(-1, 3)
    bg = np.median(inside.reshape(-1, 3), axis=0)
    lo, hi = np.clip(bg - 31, 0, 255).astype(np.uint8), np.clip(bg + 31, 0, 255).astype(np.uint8)
    similar = (cv2.inRange(np.ascontiguousarray(crop), lo, hi) > 0) | tcrop  # every channel within 31 of bg
    k = max(3, int(g / 10) | 1)  # opening cuts thin leaks through gaps in a bubble's outline
    similar = cv2.morphologyEx(similar.astype(np.uint8), cv2.MORPH_OPEN, np.ones((k, k), np.uint8)) > 0
    similar |= tcrop
    _, labels, stats, _ = cv2.connectedComponentsWithStats(similar.astype(np.uint8), connectivity=4)
    box_labels = labels[by1:by2, bx1:bx2].ravel()
    box_labels = box_labels[box_labels > 0]
    mask = np.zeros(similar.shape, bool)
    enclosed = False
    if len(box_labels):
        lab = np.bincount(box_labels).argmax()
        comp = labels == lab
        sx, sy, sw_, sh_ = stats[lab, :4]
        touches = sx == 0 or sy == 0 or sx + sw_ >= comp.shape[1] or sy + sh_ >= comp.shape[0]
        if not touches:
            enclosed = True
            mask = _fill_holes(comp)
        else:  # open background: some room around the text, only over the same colour
            grow = int(max(0.35 * g, 0.5 * min(bw, bh)))
            near = np.zeros_like(comp)
            near[max(0, by1 - grow):by2 + grow, max(0, bx1 - grow):bx2 + grow] = True
            mask = comp & near
    mask[by1:by2, bx1:bx2] = True  # the original text's own area is always usable
    return Space(wx1, wy1, mask, enclosed)


def _fill_holes(mask: np.ndarray) -> np.ndarray:
    filled = mask.astype(np.uint8).copy()
    h, w = filled.shape
    flood = np.zeros((h + 2, w + 2), np.uint8)
    inv = (1 - filled).astype(np.uint8)
    cv2.floodFill(inv, flood, (0, 0), 0)  # background outside the shape
    return (filled | inv).astype(bool)


def _box_distance(boxes, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """Distance from each point to the nearest of a space's text boxes."""
    best = None
    for x1, y1, x2, y2 in boxes:
        d = np.hypot(np.maximum(np.maximum(x1 - xs, 0), xs - x2), np.maximum(np.maximum(y1 - ys, 0), ys - y2))
        best = d if best is None else np.minimum(best, d)
    return best


def _area(box) -> int:
    return max(0, box[2] - box[0]) * max(0, box[3] - box[1])


def _make_exclusive(spaces: list[Space], boxes: list[list], glyphs: list[int]) -> None:
    """Work pairwise on overlapping crops only: memory stays small on 4K pages with many texts."""
    for i, a in enumerate(spaces):
        for j in range(i + 1, len(spaces)):
            b = spaces[j]
            x0, y0 = max(a.x0, b.x0), max(a.y0, b.y0)
            x1 = min(a.x0 + a.mask.shape[1], b.x0 + b.mask.shape[1])
            y1 = min(a.y0 + a.mask.shape[0], b.y0 + b.mask.shape[0])
            if x0 >= x1 or y0 >= y1:
                continue
            ma = a.mask[y0 - a.y0:y1 - a.y0, x0 - a.x0:x1 - a.x0]
            mb = b.mask[y0 - b.y0:y1 - b.y0, x0 - b.x0:x1 - b.x0]
            both = ma & mb
            if not both.any():
                continue
            ys, xs = np.nonzero(both)
            gx, gy = xs + x0, ys + y0
            da, db = _box_distance(boxes[i], gx, gy), _box_distance(boxes[j], gx, gy)
            smaller_a = sum(_area(bx) for bx in boxes[i]) <= sum(_area(bx) for bx in boxes[j])
            a_wins = (da < db) | ((da == db) & smaller_a)  # ties (overlapping boxes): the smaller text box wins
            mb[ys[a_wins], xs[a_wins]] = False
            ma[ys[~a_wins], xs[~a_wins]] = False
    for j, sp in enumerate(spaces):  # keep clear of every other space's text, but never lose your own box
        mh, mw = sp.mask.shape
        keep = np.zeros_like(sp.mask)
        for x1, y1, x2, y2 in boxes[j]:
            keep[max(0, y1 - sp.y0):max(0, y2 - sp.y0), max(0, x1 - sp.x0):max(0, x2 - sp.x0)] = True
        keep &= sp.mask
        for i, group in enumerate(boxes):
            if i == j:
                continue
            g = int(glyphs[i] * 0.3)
            for x1, y1, x2, y2 in group:
                cx1, cy1 = max(0, x1 - g - sp.x0), max(0, y1 - g - sp.y0)
                cx2, cy2 = min(mw, x2 + g - sp.x0), min(mh, y2 + g - sp.y0)
                if cx1 < cx2 and cy1 < cy2:
                    sp.mask[cy1:cy2, cx1:cx2] = False
        sp.mask |= keep


def _inset(sp: Space, g: int) -> None:
    """Keep lettering off the outline: drop pixels closer than a margin to the space's edge."""
    pad = max(2, int(0.18 * g)) if sp.enclosed else max(1, int(0.05 * g))
    padded = np.pad(sp.mask.astype(np.uint8), 1)
    dist = cv2.distanceTransform(padded, cv2.DIST_L2, 3)[1:-1, 1:-1]
    sp.mask = dist >= pad


# ---- fitting -------------------------------------------------------------------------------------------------------

class Rows:
    """For each row of a space: the free run of columns around the centre column, so the span free in every row
    of a band is just max(left) .. min(right) over the band's rows."""

    def __init__(self, mask: np.ndarray, cx: int):
        h, w = mask.shape
        cx = min(max(cx, 0), w - 1)
        on = mask[:, cx]
        left_part = mask[:, cx::-1]                       # from cx leftwards
        right_part = mask[:, cx:]
        lgap = np.where(left_part.all(axis=1), left_part.shape[1], np.argmin(left_part, axis=1))
        rgap = np.where(right_part.all(axis=1), right_part.shape[1], np.argmin(right_part, axis=1))
        # Plain lists: max/min over short slices is much faster than numpy calls in the fitting loop.
        self.left = np.where(on, cx - lgap + 1, cx).tolist()
        self.right = np.where(on, cx + rgap, cx).tolist()
        self.h = h

    def span(self, r0: int, r1: int) -> tuple[int, int]:
        if r0 < 0 or r1 > self.h or r0 >= r1:
            return 0, 0
        s, e = max(self.left[r0:r1]), min(self.right[r0:r1])
        return (s, e) if e > s else (0, 0)


def tokens(text: str) -> list[str]:
    """Words, with a break allowed after an existing hyphen: "re-employment" -> "re-", "\x00employment"
    (a leading NUL marks a piece that joins the previous one without a space)."""
    out = []
    for word in text.split():
        parts = [p for p in re.split(r"(?<=[A-Za-z]-)(?=[A-Za-z])", word) if p]
        out.append(parts[0])
        out.extend("\0" + p for p in parts[1:])
    return out


def _join(cur: str, tok: str) -> str:
    if tok.startswith("\0"):
        return cur + tok[1:]
    return f"{cur} {tok}" if cur else tok


def _pack(words: list[str], caps: list[float], measure) -> list[str] | None:
    lines, cur, k = [], "", 0
    for word in words:
        trial = _join(cur, word)
        if measure(trial) <= caps[k]:
            cur = trial
            continue
        if not cur:
            return None  # a single word wider than the line
        lines.append(cur)
        k += 1
        if k >= len(caps):
            return None
        cur = word.lstrip("\0")
        if measure(cur) > caps[k]:
            return None
    lines.append(cur)
    return lines


def fit(sp: Space, text: str, font: Lettering, s_max: int, s_min: int) -> Layout:
    words = tokens(text)
    if not words:
        return Layout(s_min, fits=True)
    area = int(sp.mask.sum())
    one_line = font.width(text, 100) / 100  # width per px of size
    cap = int(math.sqrt(area / (1.15 * max(one_line, 1e-3))))  # cannot be larger than this and still fit
    cx, cy = sp.cx - sp.x0, sp.cy - sp.y0
    if getattr(sp, "rows", None) is None:
        sp.rows = Rows(sp.mask, int(cx))
    size = min(s_max, cap)
    while size >= s_min:
        for lead in LEADINGS:
            lay = _try(sp, words, font, size, lead, cx, cy)
            if lay:
                return lay
        size -= max(1, int(size * 0.05))
    # Smaller than the usual minimum, rather than break a word ("Read-y?" in a bubble of huge hand-drawn text).
    for size in range(s_min - 1, max(8, int(s_min * 0.6)) - 1, -max(1, s_min // 20)):
        lay = _try(sp, words, font, size, LEADINGS[-1], cx, cy)
        if lay:
            return lay
    # Does not fit even then: break over-long words and letter it centred at the minimum size.
    cols = np.flatnonzero(sp.mask.any(axis=0))
    width = max(1.0, ((cols[-1] - cols[0] + 1) if len(cols) else sp.mask.shape[1]) * FILL)
    broken = [p for w in text.split() for p in _split_word(w, lambda t: font.width(t, s_min), width)]
    lay = _try(sp, broken, font, s_min, LEADINGS[-1], cx, cy, force=True)
    if lay is None:  # still no room: one piece per line, centred on the space
        lh = s_min * LEADINGS[-1]
        lay = Layout(s_min, broken, [sp.cx] * len(broken), sp.cy - len(broken) * lh / 2, lh)
    lay.fits = False
    return lay


def _split_word(word: str, measure, width: float) -> list[str]:
    """Hyphenate a word that is wider than the line into pieces that fit."""
    if measure(word) <= width or len(word) < 4:
        return [word]
    pieces, cur = [], ""
    for ch in word:
        if cur and measure(cur + ch + "-") > width:
            pieces.append(cur + "-")
            cur = ch
        else:
            cur += ch
    return [*pieces, cur]


def _try(sp: Space, words, font: Lettering, size: int, lead: float, cx: float, cy: float,
         force: bool = False) -> Layout | None:
    lh = size * lead
    measure = lambda t: font.width(t, size)  # noqa: E731
    rows = sp.rows
    max_lines = int(sp.mask.shape[0] / lh) + 1 if not force else len(words)
    # Fewer lines than the text's width over the widest line cannot work: start there, not at one line.
    bands = range(0, sp.mask.shape[0], max(1, int(lh)))
    widest = max((e - s for s, e in (rows.span(int(r), int(r + lh)) for r in bands)), default=0) * FILL
    first = max(1, int(measure(" ".join(w.lstrip("\0") for w in words)) / widest)) if widest > 0 else 1
    if force:  # keep to the space's own width; lines may run past its top and bottom
        cols = np.flatnonzero(sp.mask.any(axis=0))
        wide = (int(cols[0]), int(cols[-1]) + 1) if len(cols) else (0, sp.mask.shape[1])
    for n in range(min(first, max(1, max_lines)), max(1, max_lines) + 1):
        top = cy - n * lh / 2
        spans = [rows.span(int(top + i * lh), int(top + (i + 1) * lh)) for i in range(n)]
        if force:
            spans = [(s, e) if e - s > 0 else wide for s, e in spans]
        caps = [(e - s) * FILL for s, e in spans]
        if min(caps) <= 0:
            continue
        lines = _pack(words, caps, measure)
        if lines is None:
            continue
        lines = _balance(words, caps, measure, len(lines)) or lines
        n = len(lines)
        top = cy - n * lh / 2
        spans = spans[:n] if len(spans) >= n else spans
        centres = []
        for i, line in enumerate(lines):
            s, e = spans[i]
            half = measure(line) / 2
            c = min(max(cx, s + half), e - half) if e - s >= 2 * half else (s + e) / 2
            centres.append(sp.x0 + c)
        return Layout(size, lines, centres, sp.y0 + top, lh)
    return None


def _balance(words, caps, measure, n) -> list[str] | None:
    """Narrow the lines as far as possible while keeping n lines: even line lengths, like text-wrap: balance."""
    lo, hi, best = 0.4, 1.0, None
    for _ in range(7):
        mid = (lo + hi) / 2
        lines = _pack(words, [c * mid for c in caps[:n]], measure)
        if lines is not None and len(lines) <= n:
            best, hi = lines, mid
        else:
            lo = mid
    return best


# ---- the page --------------------------------------------------------------------------------------------------------

def groups(spaces: list[Space]) -> list[list[int]]:
    """Indices of the texts that share each space, in order of first appearance (reading order)."""
    order: dict[int, list[int]] = {}
    for i, sp in enumerate(spaces):
        order.setdefault(id(sp), []).append(i)
    return list(order.values())


PLAIN_KINDS = ("plain", "narration")   # lettered in the clean typeface; everything else in the comic one


def letter_page(inpainted: np.ndarray, original: np.ndarray, text_mask: np.ndarray, regions: list,
                fonts: dict[str, Lettering] | Lettering, scale: float = 1.0,
                spaces: list[Space] | None = None) -> tuple[np.ndarray, list[Layout]]:
    """Letter every region's translation onto the inpainted page. regions: objects with xyxy, font_size,
    translation and get_font_colors() (manga-image-translator TextBlocks). Texts sharing a bubble or box are
    lettered together as one block."""
    glyphs = [max(8, int(r.font_size)) for r in regions]
    if spaces is None:
        spaces = find_spaces(original, text_mask, [tuple(int(v) for v in r.xyxy) for r in regions], glyphs)
    blocks = groups(spaces)
    texts = [" ".join(regions[i].translation.strip() for i in m if regions[i].translation.strip()) for m in blocks]
    if isinstance(fonts, Lettering):
        fonts = {"comic": fonts, "plain": fonts}
    block_fonts = [fonts["plain" if getattr(regions[m[0]], "honyaku_kind", "speech") in PLAIN_KINDS else "comic"]
                   for m in blocks]
    sizes_in = [int(np.median([glyphs[i] for i in m])) for m in blocks]
    floor = int(MIN_PX * scale)
    limits = [(max(floor, int(g * 0.95)), max(floor, min(int(g * 0.95), int(g * 0.35)))) for g in sizes_in]
    layouts = [fit(spaces[m[0]], t, f, hi, lo)
               for m, t, f, (hi, lo) in zip(blocks, texts, block_fonts, limits, strict=True)]
    # Consistency: texts lettered at a similar size in the original get similar sizes here (scanlations keep one
    # size for dialogue), and nothing is much larger than the page's typical lettering.
    page_sizes = sorted(x.size for x in layouts if x.lines)
    for i, lay in enumerate(layouts):
        peers = sorted(layouts[j].size for j in range(len(layouts))
                       if layouts[j].lines and abs(sizes_in[j] - sizes_in[i]) <= 0.2 * sizes_in[i])
        caps = [int(peers[len(peers) // 2] * 1.15)] if len(peers) >= 2 else []
        if len(page_sizes) >= 3:
            caps.append(int(page_sizes[len(page_sizes) // 2] * 1.35))
        cap = min(caps) if caps else lay.size
        if lay.lines and lay.size > cap:
            layouts[i] = fit(spaces[blocks[i][0]], texts[i], block_fonts[i], cap, min(cap, limits[i][1]))
    page = Image.fromarray(inpainted)
    draw = ImageDraw.Draw(page)
    for m, lay, font in zip(blocks, layouts, block_fonts, strict=True):
        fg, bg = _colours(regions[m[0]])
        sw = max(1, round(lay.size * 0.09))
        asc = font.font(lay.size).getmetrics()[0]
        for i, line in enumerate(lay.lines):
            y = lay.top + i * lay.line_h + (lay.line_h - asc) / 2
            x = lay.centres[i] - font.width(line, lay.size) / 2
            font.draw(draw, x, y, line, lay.size, fg, bg, sw)
    return np.asarray(page), layouts


def _colours(region) -> tuple[tuple, tuple]:
    """Text and outline colours read from the original lettering; if they are too alike to read, use black on
    white or white on black (a cheap check: upstream's own converts every colour to Lab)."""
    fg = tuple(int(c) for c in region.fg_colors)
    bg = tuple(int(c) for c in region.bg_colors)
    if sum(abs(a - b) for a, b in zip(fg, bg, strict=True)) < 90:
        bg = (255, 255, 255) if sum(fg) < 384 else (0, 0, 0)
    return fg, bg


def budgets(spaces: list[Space], glyphs: list[int], sources: list[str], scale: float = 1.0) -> list[int]:
    """Roughly how many characters fit each text's space at a comfortable size: a length hint for the translator.
    A shared space is divided between its texts in proportion to their source length."""
    out = [0] * len(spaces)
    for m in groups(spaces):
        sp, g = spaces[m[0]], float(np.median([glyphs[i] for i in m]))
        s = max(MIN_PX * scale, 0.8 * g)
        total = max(4, int(sp.mask.sum() * 0.75 / (0.62 * s * 1.12 * s)))
        lengths = [max(1, len(sources[i])) for i in m]
        for i, n in zip(m, lengths, strict=True):
            out[i] = max(4, int(total * n / sum(lengths)))
    return out
