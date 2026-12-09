#!/usr/bin/env python3
"""Score honyaku's text reading against pages whose text is known.

    scripts/evaluate.py [DIR] [--verbose] [--json out.json]

HONYAKU_EVAL_CONFIG='{"detector": {"detector": "ctd"}}' tries other engine settings.
DIR (default ~/.local/share/honyaku/eval) holds test pages (PNG/JPEG) and, beside each, a .txt file with the
Japanese lines the page really contains, one per line. Each page goes to the running engine host the way the daemon
sends a capture; the engine reports the text it read (X-Texts). For every expected line the best-matching text read
counts its matching characters (punctuation and spaces ignored, NFKC-normalised): the page's score is the share of
expected characters read. A line under half read is "missed". Extra Japanese text read that matches no expected line
is "extra": its share of the Japanese characters read is shown (junk such as furigana read as text, but also real
text left out of the .txt, such as a browser tab title or the art behind a test page).
"""
import argparse
import difflib
import itertools
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from honyaku import core  # noqa: E402

ENGINE = os.environ.get("HONYAKU_ENGINE", "http://127.0.0.1:5003")
CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "honyaku", "engine-config.json")
_DROP = re.compile(r"[\W_]+")


def norm(text: str) -> str:
    return _DROP.sub("", unicodedata.normalize("NFKC", text))


def matched(expected: str, read: str) -> int:
    return sum(b.size for b in difflib.SequenceMatcher(None, expected, read, autojunk=False).get_matching_blocks())


def read_page(path: str, base: dict) -> tuple[list[str], float]:
    ppm = subprocess.run(["magick", path, "-depth", "8", "ppm:-"], capture_output=True, check=True).stdout
    cfg = core.engine_config(base, int(ppm.split()[2]), 1400)
    req = urllib.request.Request(ENGINE + "/translate", ppm, {
        "Content-Type": "application/octet-stream", "X-Config": json.dumps(cfg),
        "X-Vision": os.environ.get("HONYAKU_VISION", "768"), "X-Find": os.environ.get("HONYAKU_FIND", "1024"),
        "X-Memory": "off"})
    subprocess.run(["honyaku", "reset"], capture_output=True)
    t = time.monotonic()
    with urllib.request.urlopen(req, timeout=600) as r:
        r.read()
        texts = json.loads(urllib.parse.unquote(r.headers.get("X-Texts") or "[]"))
    return texts, time.monotonic() - t


def score(expected: list[str], texts: list[str]) -> dict:
    reads = [norm(t) for t in texts]
    # A line may be read as two blocks (both halves of one bubble): adjacent pairs count too.
    joined = reads + [a + b for a, b in itertools.pairwise(reads)]
    lines, got, total = [], 0, 0
    for line in expected:
        e = norm(line)
        best = max(joined, key=lambda r: matched(e, r), default="")
        m = matched(e, best)
        got, total = got + m, total + len(e)
        lines.append({"expected": line, "share": m / len(e) if e else 1.0, "read": best})
    extra = [t for t, r in zip(texts, reads, strict=True) if core.has_japanese(t)
             and max((matched(r, norm(e)) for e in expected), default=0) < 0.3 * max(1, len(r))]
    japanese = sum(len(norm(t)) for t in texts if core.has_japanese(t))
    junk = sum(len(norm(t)) for t in extra) / japanese if japanese else 0.0
    return {"score": got / total if total else 1.0, "missed": [x for x in lines if x["share"] < 0.5],
            "lines": lines, "extra": extra, "extra_share": junk}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("dir", nargs="?", default=os.path.expanduser("~/.local/share/honyaku/eval"))
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--json")
    a = ap.parse_args()
    with open(CONFIG) as f:
        base = json.load(f)
    for section, values in json.loads(os.environ.get("HONYAKU_EVAL_CONFIG", "{}")).items():  # try engine settings
        base.setdefault(section, {}).update(values)
    pages = sorted(f for f in os.listdir(a.dir) if f.lower().endswith((".png", ".jpg", ".jpeg"))
                   and os.path.exists(os.path.join(a.dir, os.path.splitext(f)[0] + ".txt")))
    results, got, total = {}, 0.0, 0
    for name in pages:
        with open(os.path.join(a.dir, os.path.splitext(name)[0] + ".txt"), encoding="utf-8") as f:
            expected = [x.strip() for x in f if x.strip()]
        texts, seconds = read_page(os.path.join(a.dir, name), base)
        res = score(expected, texts)
        res["seconds"] = seconds
        results[name] = res
        n = sum(len(norm(e)) for e in expected)
        got, total = got + res["score"] * n, total + n
        print(f"{name:22} {100 * res['score']:5.1f}%  missed {len(res['missed']):2}/{len(expected):<2}  "
              f"extra {100 * res['extra_share']:4.0f}%  {seconds:5.2f} s")
        if a.verbose:
            for x in res["lines"]:
                if x["share"] < 1:
                    print(f"    {100 * x['share']:3.0f}%  {x['expected']}  <-  {x['read'][:60]}")
            for t in res["extra"]:
                print(f"    extra: {t[:70]}")
    print(f"{'all':22} {100 * got / max(1, total):5.1f}%")
    if a.json:
        with open(a.json, "w") as f:
            json.dump(results, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
