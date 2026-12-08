"""Pure translation rules: no I/O, so they can be unit-tested directly.

The engine (manga-image-translator, translator "custom_openai") sends one chat
request per page whose last user message lists the page's text in reading
order as "<|1|>text\n<|2|>text...". It expects the same numbering back.
We throw its prompt away and build our own, with page context and a glossary.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

JP_RE = re.compile(r"[぀-ヿ㐀-䶿一-鿿ｦ-ﾟ々〆]")
_QUERY_RE = re.compile(r"<\|(\d+)\|>(.*?)(?=<\|\d+\|>|\Z)", re.S)
# Models sometimes drop the pipes ("<1>") or add spaces; accept those too.
# Line markers as models write them: "<|1|>", "<1>", "< |1| >", and "<|16|" with the ">" lost.
# Without a pipe the ">" is required, so a "<3" heart in a translation is not a marker.
_MARK_RE = re.compile(r"<\s*\|\s*(\d+)\s*\|?\s*>?|<\s*(\d+)\s*\|?\s*>")
_THINK_RE = re.compile(r"<think>.*?</think>", re.S)


def has_japanese(text: str) -> bool:
    return bool(JP_RE.search(text))


def parse_queries(prompt: str) -> list[str]:
    """Lines of the engine's prompt, in order. Template text before <|1|> is ignored."""
    items = [t.strip() for _, t in _QUERY_RE.findall(prompt)]
    while items and not items[-1]:  # a trailing "<|1|>" answer prefix
        items.pop()
    return items


SYSTEM_PROMPT = """You are a professional manga localizer translating Japanese into natural, idiomatic English, \
like a polished official release.

Rules:
- Write dialogue the way a native English speaker would actually say it. Keep each character's voice: \
rough, polite, childish, archaic, cute, sarcastic. Never translate word-for-word.
- Japanese drops subjects and objects. Work out who is speaking and who is meant from the page image \
(if given), the previous pages and the surrounding lines.
- Lines are separate text boxes in reading order. A sentence may run across several boxes: translate \
each box so it reads naturally in sequence, but every translation carries its own line's meaning. Never move \
content into another line or leave a line's meaning out.
- Leave out marks that only label a speaker or a bullet at the start of a line (such as ○ ● ◆ ・).
- The text came from OCR and may contain errors, often look-alike kanji (e.g. 閉/開, 案/薬). Use the page image
  (if given) and the context to work out what was really written, and translate that.
- Sound effects and onomatopoeia: a short English sound effect (e.g. "THUMP", "Rumble...").
- {honorifics}
- Keep "...", "!" and "?" where they carry tone. No notes or explanations.
- Lettering space is limited. Where a line's room is given (in characters), keep within it: choose a shorter
  natural phrasing rather than a literal one, but keep what matters.
{glossary}
{answer}"""

ANSWER_JSON = "Answer with a JSON object that maps each line number to its translation."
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
                   json_answer: bool = True) -> list[dict]:
    """Chat messages for translating lines[i] for each i in ids (0-based). room: characters of lettering space
    by source line."""
    gloss = f"\nGlossary (always use these renderings):\n{glossary.strip()}\n" if glossary.strip() else ""
    system = SYSTEM_PROMPT.format(honorifics=HONORIFICS.get(honorifics, HONORIFICS["keep"]), glossary=gloss,
                                  answer=ANSWER_JSON if json_answer else ANSWER_LINES)
    parts = []
    ctx = history.render()
    if ctx:
        parts.append("Previous pages, already translated (context only, do not repeat):\n" + ctx)
    if image_url:
        parts.append("The attached image is the current page, for context: speakers, expressions, situation.")
    parts.append("Translate these lines from the current page:\n" + "\n".join(f"<|{i + 1}|>{lines[i]}" for i in ids))
    sized = [f"{i + 1}: {room[lines[i]]}" for i in ids if room and lines[i] in room]
    if sized:
        parts.append("Room for each line, in characters (roughly): " + ", ".join(sized))
    text = "\n\n".join(parts)
    content: str | list = text
    if image_url:
        content = [{"type": "image_url", "image_url": {"url": image_url}}, {"type": "text", "text": text}]
    return [{"role": "system", "content": system}, {"role": "user", "content": content}]


def answer_schema(ids: list[int]) -> dict:
    """JSON schema for the answer: every line number (1-based) present, each a string."""
    keys = [str(i + 1) for i in ids]
    return {"type": "object", "properties": {k: {"type": "string"} for k in keys}, "required": keys,
            "additionalProperties": False}


def parse_reply(text: str) -> dict[int, str]:
    """Map of 1-based line number to translation, from a JSON object or from <|n|> lines."""
    text = _THINK_RE.sub("", text or "")
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            if isinstance(obj, dict):
                parsed = {int(k): v.strip() for k, v in obj.items()
                          if str(k).strip().isdigit() and isinstance(v, str) and v.strip()}
                if parsed:
                    return parsed
        except ValueError:
            pass
    out: dict[int, str] = {}
    marks = list(_MARK_RE.finditer(text))
    for k, m in enumerate(marks):
        num = int(m.group(1) or m.group(2))
        body = text[m.end():marks[k + 1].start() if k + 1 < len(marks) else len(text)].strip()
        if body and num not in out:
            out[num] = body
    return out


def assemble(lines: list[str], translated: dict[int, str]) -> str:
    """Reply in the engine's format. Lines with no translation are returned unchanged:
    the engine then leaves them untouched on the page (it drops identical lines)."""
    return "\n".join(f"<|{i + 1}|>{translated.get(i + 1, line)}" for i, line in enumerate(lines))


def image_size(data: bytes) -> tuple[int, int]:
    """Width and height of a PNG or binary PPM (what grim writes)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:2] == b"P6":
        fields = re.sub(rb"#[^\n]*\n", b"\n", data[:200]).split(maxsplit=3)
        return int(fields[1]), int(fields[2])
    raise ValueError("not a PNG or PPM image")


def engine_config(base: dict, height: int, upscale_below: int) -> dict:
    """Engine settings for one capture. Small captures are upscaled 2x first: at typical reading sizes
    (page about 1000 px tall) this cut OCR errors from up to 12% to about 1% (measured 2026-12-08)."""
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    up = cfg.setdefault("upscale", {})
    if 0 < height < upscale_below:
        up.update(upscaler=up.get("upscaler") or "esrgan", upscale_ratio=2)
    else:
        up["upscale_ratio"] = None
    return cfg


def monitor_logical_size(m: dict) -> tuple[int, int]:
    """Layout size of a Hyprland monitor. hyprctl reports width/height in physical pixels before rotation;
    transforms 1, 3, 5 and 7 turn it by 90 or 270 degrees, swapping them (portrait monitors)."""
    w, h = m["width"] / m["scale"], m["height"] / m["scale"]
    if int(m.get("transform", 0)) % 2:
        w, h = h, w
    return round(w), round(h)
