"""Pure translation rules: no I/O, so they can be unit-tested directly.

The engine host sends a page's lines in reading order; we ask the model with our own prompt
(page context, glossary, lettering room) and parse its answer.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

JP_RE = re.compile(r"[぀-ヿ㐀-䶿一-鿿ｦ-ﾟ々〆]")
# Models sometimes drop the pipes ("<1>") or add spaces; accept those too.
# Line markers as models write them: "<|1|>", "<1>", "< |1| >", and "<|16|" with the ">" lost.
# Without a pipe the ">" is required, so a "<3" heart in a translation is not a marker.
_MARK_RE = re.compile(r"<\s*\|\s*(\d+)\s*\|?\s*>?|<\s*(\d+)\s*\|?\s*>")
_THINK_RE = re.compile(r"<think>.*?</think>", re.S)


def has_japanese(text: str) -> bool:
    return bool(JP_RE.search(text))


SYSTEM_PROMPT = """You are a professional manga localizer translating Japanese into natural, idiomatic English, \
like a polished official release.

Rules:
- Write dialogue the way a native English speaker would actually say it. Keep each character's voice: \
rough, polite, childish, archaic, cute, sarcastic. Never translate word-for-word.
- Japanese drops subjects and objects. Work out who is speaking and who is meant from the page image \
(if given), the previous pages and the surrounding lines.
- Lines are separate text boxes in reading order. Lines listed as sharing a bubble are one speech: a sentence \
may run across them, and translate them so they read naturally in sequence. Otherwise a sentence runs on only \
into the same speaker's next bubble. Every line keeps its own meaning: never move words into another line or \
leave a line's meaning out. A short line (a shouted name, "シよ？") is translated as itself, and words never \
travel between bubbles of different speakers.
- Leave out marks that only label a speaker or a bullet at the start of a line (such as ○ ● ◆ ・).
- The text came from OCR and may contain errors, often look-alike kanji (e.g. 閉/開, 案/薬). Use the page image
  (if given) and the context to work out what was really written, and translate that.
- Sound effects: words that imitate a sound (giongo) become a short English sound effect ("THUMP", \
"Rumble..."); words that depict a state or mood (gitaigo: ゴゴゴ a looming threat, シーン silence, ドキドキ a racing \
heart, キラキラ sparkle) become a short descriptive word ("MENACE", "Silence...", "Ba-dump", "Sparkle").
- {honorifics}
- Keep "...", "!" and "?" where they carry tone. No notes or explanations.
- Lettering space is limited. Where a line's room is given (in characters), keep within it: choose a shorter
  natural phrasing rather than a literal one, but keep what matters.
{glossary}
{answer}"""

IMAGE_NOTE = ("The attached image is the current page, for context: speakers, expressions, situation. Each line's"
              " number is marked in red at its text.")
ANSWER_JSON = """Answer with compact JSON on one line: an object that maps each line number to [src, translation, kind]:
  src: the first 4 characters of that Japanese line, copied exactly (so each answer stays on its own line);
  translation: the English;
  kind: speech (dialogue), thought, narration (caption boxes), sfx (sound effects), or plain (printed or interface
  text in an ordinary typeface: notices, labels, signs, dates, prices, websites, menus)."""
ANSWER_NAMES = """Also give "names": the people and places named in these lines that the glossary does not have yet, as
{"Japanese": "English"} ({} if none), so later pages spell them the same way."""
KINDS = ("speech", "thought", "narration", "sfx", "plain")
ANSWER_LINES = "Answer with exactly one line per input line, in the form <|n|>translation, using the same numbers."

HONORIFICS = {
    "keep": "Keep honorifics such as -san, -chan, -kun, -sama and senpai as they are.",
    "drop": "Localize honorifics into natural English (drop -san, use names or titles) instead of keeping them.",
}


@dataclass
class Page:
    source: list[str]
    target: list[str]


@dataclass
class History:
    """Recent pages, used as context for the next one."""
    max_pages: int = 3
    max_chars: int = 2500
    pages: list[Page] = field(default_factory=list)

    def add(self, page: Page) -> None:
        if self.pages and self.pages[-1].source == page.source:
            self.pages[-1] = page  # the same page translated again
        else:
            self.pages.append(page)
        del self.pages[: max(0, len(self.pages) - self.max_pages)]

    def clear(self) -> None:
        self.pages.clear()

    def render(self) -> str:
        blocks: list[str] = []
        used = 0
        for page in reversed(self.pages):
            block = "\n".join(f"{s}  =>  {t}" for s, t in zip(page.source, page.target, strict=True))
            if used + len(block) > self.max_chars:
                break
            blocks.append(block)
            used += len(block)
        return "\n---\n".join(reversed(blocks))


def build_messages(lines: list[str], ids: list[int], history: History, *, glossary: str = "",
                   honorifics: str = "keep", image_url: str | None = None, room: dict[str, int] | None = None,
                   json_answer: bool = True, page: list[int] | None = None,
                   bubbles: list[list[int]] | None = None, names: bool = False) -> list[dict]:
    """Chat messages for translating lines[i] for each i in ids (0-based). room: characters of lettering space
    by source line. bubbles: groups of line indices that share one bubble or box."""
    gloss = f"\nGlossary (always use these renderings):\n{glossary.strip()}\n" if glossary.strip() else ""
    system = SYSTEM_PROMPT.format(honorifics=HONORIFICS.get(honorifics, HONORIFICS["keep"]), glossary=gloss,
                                  answer=(ANSWER_JSON + ("\n" + ANSWER_NAMES if names else "")) if json_answer
                                  else ANSWER_LINES)
    parts = []
    ctx = history.render()
    if ctx:
        parts.append("Previous pages, already translated (context only, do not repeat):\n" + ctx)
    if image_url:
        parts.append(IMAGE_NOTE)
    if page and set(page) != set(ids):  # a share of a busy page: show the whole page, translate only this share
        parts.append("All lines on this page (context only):\n" + "\n".join(f"<|{i + 1}|>{lines[i]}" for i in page))
    parts.append("Translate these lines from the current page:\n" + "\n".join(f"<|{i + 1}|>{lines[i]}" for i in ids))
    shared = ["+".join(str(i + 1) for i in g if i in ids) for g in bubbles or [] if sum(i in ids for i in g) > 1]
    if shared:
        parts.append("Lines sharing one bubble: " + ", ".join(shared))
    sized = [f"{i + 1}: {room[lines[i]]}" for i in ids if room and lines[i] in room]
    if sized:
        parts.append("Room for each line, in characters (roughly): " + ", ".join(sized))
    text = "\n\n".join(parts)
    content: str | list = text
    if image_url:
        content = [{"type": "image_url", "image_url": {"url": image_url}}, {"type": "text", "text": text}]
    return [{"role": "system", "content": system}, {"role": "user", "content": content}]


def split_lines(ids: list[int], parts: int, min_share: int = 6) -> list[list[int]]:
    """Consecutive shares of a page's lines for parallel requests: no share smaller than min_share lines."""
    k = max(1, min(parts, len(ids) // min_share))
    size = -(-len(ids) // k)
    return [ids[i:i + size] for i in range(0, len(ids), size)]


@dataclass
class Answer:
    text: str
    kind: str = "speech"
    src: str = ""        # the start of the source line, as the model copied it (empty: not given)


def answer_schema(ids: list[int], names: bool = True) -> dict:
    """JSON schema for the answer: every line number (1-based) present, each [src, translation, kind]. Arrays rather
    than objects: about 30% fewer tokens to generate (no repeated field names)."""
    keys = [str(i + 1) for i in ids]
    item = {"type": "array", "minItems": 3, "maxItems": 3,
            "prefixItems": [{"type": "string", "maxLength": 4}, {"type": "string"},
                            {"type": "string", "enum": list(KINDS)}]}
    if not names:
        return {"type": "object", "properties": dict.fromkeys(keys, item), "required": keys,
                "additionalProperties": False}
    found = {"type": "object", "additionalProperties": {"type": "string", "maxLength": 40}, "maxProperties": 8}
    return {"type": "object", "properties": {**dict.fromkeys(keys, item), "names": found},
            "required": [*keys, "names"], "additionalProperties": False}


_SKIP = re.compile(r"[\s\W_○●◆・…「」『』“”\"'（）()【】〈〉《》]+")


def _overlap(src: str, line: str) -> int:
    """How many characters of src appear near the start of line (src may be a reading, or slightly off)."""
    head = _SKIP.sub("", line)[:12]
    return sum(1 for ch in dict.fromkeys(_SKIP.sub("", src)) if ch in head)


def misaligned(lines: list[str], answers: dict[int, Answer], bubbles: list[list[int]] | None = None) -> list[int]:
    """Line numbers whose answer belongs to another line: its copied src shares nothing with its own line's start
    but clearly matches a different line. Models sometimes copy a reading (もうさい for 最高) or drop a character,
    so an imperfect copy alone is not a shift; nor is one within a bubble (bubbles: groups of 0-based indices),
    whose lines are lettered together and whose English may follow a different word order."""
    mates = {i + 1: {j + 1 for j in g} for g in bubbles or [] for i in g}
    bad = []
    for n, a in answers.items():
        if not a.src or not 0 < n <= len(lines) or _overlap(a.src, lines[n - 1]):
            continue
        if any(_overlap(a.src, other) >= 2 for i, other in enumerate(lines, start=1)
               if i != n and i not in mates.get(n, ())):
            bad.append(n)
    return bad


FIND_PROMPT = ("The text already found in this image has been covered with grey boxes. List any Japanese text that is"
               " still visible: sound effects drawn into the art, titles, logos, decorative, rotated, curved or"
               " vertical text, text in speech bubbles, or"
               " parts of text sticking out from a grey box. One entry per line of text, with the text and its box as"
               " [ymin, xmin, ymax, xmax] scaled 0-1000. Ignore the grey boxes themselves."
               ' Answer with compact JSON: {"texts": [[text, ymin, xmin, ymax, xmax], ...]}; {"texts": []} if none.')


def find_schema() -> dict:
    """Bounded: a repeated sound effect (パチパチパチ...) once sent the model round "パパパパ" until the token limit."""
    coord = {"type": "integer", "minimum": 0, "maximum": 1000}
    item = {"type": "array", "minItems": 5, "maxItems": 5,
            "prefixItems": [{"type": "string", "maxLength": 24}, coord, coord, coord, coord]}
    return {"type": "object", "properties": {"texts": {"type": "array", "items": item, "maxItems": 12}},
            "required": ["texts"], "additionalProperties": False}


_FOUND_RE = re.compile(r'\["((?:[^"\\]|\\.)*)",\s*(\d+),\s*(\d+),\s*(\d+),\s*(\d+)\]')


def parse_found(text: str) -> list[tuple[str, float, float, float, float]]:
    """(text, x0, y0, x1, y1) with coordinates as fractions of the page, from the model's list of the page's text."""
    text = _THINK_RE.sub("", text or "").strip()
    try:
        obj = json.loads(text or "{}")
        items = obj.get("texts", []) if isinstance(obj, dict) else []
    except ValueError:  # cut off at the token limit: keep the complete entries
        items = [[m[0], *m[1:]] for m in _FOUND_RE.findall(text)]
    out, seen = [], {}
    for it in dict.fromkeys(map(tuple, (i for i in items if isinstance(i, list)))):  # repeats dropped
        it = list(it)
        seen[it[0]] = seen.get(it[0], 0) + 1
        if seen[it[0]] > 2:   # the same text all over the page: the model is looping, not reading
            continue
        if isinstance(it, list) and len(it) == 5 and isinstance(it[0], str) and has_japanese(it[0]):
            try:
                y0, x0, y1, x1 = (min(1.0, max(0.0, float(v) / 1000)) for v in it[1:])
            except (TypeError, ValueError):
                continue
            if x1 > x0 and y1 > y0:
                out.append((it[0], x0, y0, x1, y1))
    return out


def parse_names(text: str) -> dict[str, str]:
    """The "names" the model reported with its answer ({} if none or unreadable)."""
    text = _THINK_RE.sub("", text or "")
    start, end = text.find("{"), text.rfind("}")
    try:
        names = json.loads(text[start:end + 1]).get("names", {}) if start != -1 else {}
    except (ValueError, AttributeError):
        return {}
    if not isinstance(names, dict):
        return {}
    return {k: v for k, v in names.items() if isinstance(k, str) and isinstance(v, str)}


def parse_reply(text: str) -> dict[int, Answer]:
    """Map of 1-based line number to answer, from a JSON object or from <|n|> lines."""
    text = _THINK_RE.sub("", text or "")
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            if isinstance(obj, dict):
                parsed = {}
                for k, v in obj.items():
                    if not str(k).strip().isdigit():
                        continue
                    if isinstance(v, list) and len(v) == 3 and all(isinstance(x, str) for x in v):
                        # An empty translation is an answer too: the model judged there is nothing to letter.
                        parsed[int(k)] = Answer(v[1].strip(), v[2] if v[2] in KINDS else "speech", v[0])
                    elif isinstance(v, dict):
                        en, kind = str(v.get("en", "")).strip(), v.get("kind")
                        if en:
                            parsed[int(k)] = Answer(en, kind if kind in KINDS else "speech", str(v.get("src", "")))
                    elif isinstance(v, str) and v.strip():
                        parsed[int(k)] = Answer(v.strip())
                if parsed:
                    return parsed
        except ValueError:
            pass
    out: dict[int, Answer] = {}
    marks = list(_MARK_RE.finditer(text))
    for k, m in enumerate(marks):
        num = int(m.group(1) or m.group(2))
        body = text[m.end():marks[k + 1].start() if k + 1 < len(marks) else len(text)].strip()
        if body and num not in out:
            out[num] = Answer(body)
    return out


def image_size(data: bytes) -> tuple[int, int]:
    """Width and height of a PNG, binary PPM (what grim writes), JPEG or WebP (images copied from a browser)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:2] == b"P6":
        fields = re.sub(rb"#[^\n]*\n", b"\n", data[:200]).split(maxsplit=3)
        return int(fields[1]), int(fields[2])
    if data[:2] == b"\xff\xd8":   # JPEG: the first start-of-frame marker holds the size
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker, length = data[i + 1], int.from_bytes(data[i + 2:i + 4], "big")
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
            i += 2 + length
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X":
            return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
        if chunk == b"VP8L":
            bits = int.from_bytes(data[21:25], "little")
            return 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
        if chunk == b"VP8 ":
            return int.from_bytes(data[26:28], "little") & 0x3FFF, int.from_bytes(data[28:30], "little") & 0x3FFF
    raise ValueError("not a PNG, PPM, JPEG or WebP image")


_BROWSER = re.compile(r"\s+[-–—|]\s+(Google Chrome|Chromium|Mozilla Firefox|Firefox|Brave|Vivaldi|Microsoft Edge|"
                      r"Opera|LibreWolf|Zen Browser)$")


def series_of(title: str, app: str = "") -> str:
    """What a window shows, for keeping context per series: its title without the browser's name and without
    numbers (chapter and page numbers change from page to page of one work)."""
    title = _BROWSER.sub("", title or "").strip()
    title = re.sub(r"[\d０-９]+", "#", title)
    return (title or app or "")[:120]


_KANA = re.compile(r"^[\u3041-\u309f\u30a0-\u30ffー]+$")


def furigana(boxes: list[tuple[float, float, float, float]], texts: list[str]) -> set[int]:
    """Indices of furigana: small all-kana lines just above a line at least 1.6 times their size (beside it, to the
    right, for vertical text), overlapping it along its length. They are reading aids for the line's kanji; read as
    text they were merged into it ("かんじ漢字の読み方") or translated as junk of their own ("おぼ")."""
    out = set()
    for i, ((x0, y0, x1, y1), text) in enumerate(zip(boxes, texts, strict=True)):
        if not _KANA.match(re.sub(r"\s", "", text or "")):
            continue
        h, w = y1 - y0, x1 - x0
        for j, (a0, b0, a1, b1) in enumerate(boxes):
            if j == i:
                continue
            bh, bw = b1 - b0, a1 - a0
            if bw >= bh and w >= h * 0.8:  # horizontal: above the line, overlapping it across
                if bh >= 1.6 * h and min(x1, a1) - max(x0, a0) > 0.5 * w and -0.5 * h <= b0 - y1 <= 0.6 * bh:
                    out.add(i)
            elif bh > bw and h >= w * 0.8 and bw >= 1.6 * w and min(y1, b1) - max(y0, b0) > 0.5 * h \
                    and -0.5 * w <= x0 - a1 <= 0.6 * bw:  # vertical: to the right of the column
                out.add(i)
    return out


def engine_config(base: dict, height: int, upscale_below: int) -> dict:
    """Engine settings for one capture. Small captures are enlarged 2x first (Lanczos, in the engine host): on pages
    shrunk to 1000 px this cut OCR character errors from 13.5% to 3.1%, and at 800 px from 47% to 16%; 3x was worse
    (measured 2026-12-09)."""
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    up = cfg.setdefault("upscale", {})
    up["upscale_ratio"] = 2 if 0 < height < upscale_below else None
    return cfg


def monitor_logical_size(m: dict) -> tuple[int, int]:
    """Layout size of a Hyprland monitor. hyprctl reports width/height in physical pixels before rotation;
    transforms 1, 3, 5 and 7 turn it by 90 or 270 degrees, swapping them (portrait monitors)."""
    w, h = m["width"] / m["scale"], m["height"] / m["scale"]
    if int(m.get("transform", 0)) % 2:
        w, h = h, w
    return round(w), round(h)
