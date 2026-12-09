"""Translation memory: the English of every line translated, and the names used, per series, kept across sessions.

A line seen before (after a scroll, re-reading a chapter, recurring interface text) needs no model: only new lines
are sent. Lines are matched by their text with punctuation and spaces ignored, and a near-identical OCR reading of
the same line (95% alike, same series) counts too. A series is what the window shows (its title, see
engine.series_of); names the model reports for it ("花京院": "Kakyoin") are added to the glossary for its later pages,
so they stay the same.
"""
import difflib
import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
from pathlib import Path

log = logging.getLogger("honyaku.memory")
_DROP = re.compile(r"[\W_]+")
# All-hiragana and long: a phrase (often misread by OCR, like きゅうとあぐれいよん for "cute aggression"), not a name.
_HIRAGANA_PHRASE = re.compile(r"[ぁ-ゖー〜]{5,}")


def key(text: str) -> str:
    return _DROP.sub("", unicodedata.normalize("NFKC", text or ""))


class Memory:
    def __init__(self, path: str | Path | None, per_series: int = 3000, series_kept: int = 100):
        self.path = Path(path).expanduser() if path else None
        self.per_series, self.series_kept = per_series, series_kept
        self.lock = threading.Lock()
        self.data: dict[str, dict] = {}   # series -> {"lines": {key: [english, kind, glossary, time]}, "names": {}}
        self.dirty = False
        if self.path and self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                log.warning("translation memory unreadable, starting afresh: %s", e)

    def _series(self, series: str) -> dict:
        return self.data.setdefault(series, {"lines": {}, "names": {}, "used": 0})

    def lookup(self, series: str, line: str, glossary: str) -> tuple[str, str] | None:
        """(english, kind) for a line translated before in this series with the same glossary, else None."""
        k, g = key(line), _digest(glossary)
        if len(k) < 2:
            return None
        with self.lock:
            lines = self.data.get(series, {}).get("lines", {})
            hit = lines.get(k)
            if hit is None and len(k) >= 6:  # the same line read slightly differently by OCR
                near = difflib.get_close_matches(k, list(lines)[-400:], n=1, cutoff=0.95)
                hit = lines[near[0]] if near else None
            if hit is None or hit[2] != g:
                return None
            hit[3] = time.time()
            return hit[0], hit[1]

    def store(self, series: str, pairs: list[tuple[str, str, str]], glossary: str) -> None:
        """Remember (japanese, english, kind) for the series."""
        g, now = _digest(glossary), time.time()
        with self.lock:
            s = self._series(series)
            s["used"] = now
            for jp, en, kind in pairs:
                if len(key(jp)) >= 2 and en:
                    s["lines"][key(jp)] = [en, kind, g, now]
            if len(s["lines"]) > self.per_series:  # forget the least recently used
                for k, _ in sorted(s["lines"].items(), key=lambda kv: kv[1][3])[:len(s["lines"]) - self.per_series]:
                    del s["lines"][k]
            if len(self.data) > self.series_kept:
                for name, _ in sorted(self.data.items(), key=lambda kv: kv[1].get("used", 0))[:len(self.data)
                                                                                              - self.series_kept]:
                    del self.data[name]
            self.dirty = True

    def names(self, series: str) -> dict[str, str]:
        with self.lock:
            return dict(self.data.get(series, {}).get("names", {}))

    def add_names(self, series: str, names: dict[str, str]) -> None:
        """Names the model used ("花京院": "Kakyoin"); the first rendering of a name is kept."""
        good = {jp.strip(): en.strip() for jp, en in names.items()
                if isinstance(jp, str) and isinstance(en, str) and 0 < len(jp.strip()) <= 20 and 0 < len(en) <= 40
                and not _HIRAGANA_PHRASE.fullmatch(jp.strip())}
        if not good:
            return
        with self.lock:
            known = self._series(series)["names"]
            new = {jp: en for jp, en in good.items() if jp not in known}
            if new:
                known.update(new)
                self.dirty = True
                log.info("names for %r: %s", series[:40], ", ".join(f"{jp} = {en}" for jp, en in new.items()))

    def forget(self, series: str | None = None) -> None:
        with self.lock:
            if series is None:
                self.data.clear()
            else:
                self.data.pop(series, None)
            self.dirty = True

    def save(self) -> None:
        if not self.path:
            return
        with self.lock:
            if not self.dirty:
                return
            text, self.dirty = json.dumps(self.data, ensure_ascii=False), False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.path)

    def size(self) -> int:
        with self.lock:
            return sum(len(s.get("lines", {})) for s in self.data.values())


def _digest(text: str) -> str:
    return hashlib.sha1((text or "").encode()).hexdigest()[:8]
