#!/usr/bin/env python3
"""Time honyaku's engine on test screens, stage by stage (median of warm runs).

    scripts/benchmark.py IMAGE... [--runs 3] [--json out.json]

Each image is sent to the running engine host the way the daemon sends a capture (8-bit PPM, small captures
enlarged as the default [engine] upscale_below says). The translator's
context is reset before each image so prompts stay comparable. Needs ImageMagick (`magick`) to make the PPMs.
"""
import argparse
import json
import os
import statistics
import subprocess
import time
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from honyaku import core  # noqa: E402

ENGINE = os.environ.get("HONYAKU_ENGINE", "http://127.0.0.1:5003")
CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "honyaku", "engine-config.json")


def honyaku(*args: str) -> str:
    return subprocess.run(["honyaku", *args], capture_output=True, text=True).stdout.strip()


def translate(ppm: bytes, config: str) -> tuple[float, dict[str, float], int]:
    req = urllib.request.Request(ENGINE + "/translate", ppm,
                                 {"Content-Type": "application/octet-stream", "X-Config": config,
                                  "X-Vision": os.environ.get("HONYAKU_VISION", "768"),
                                  "X-Find": os.environ.get("HONYAKU_FIND", "1024"), "X-Memory": "off"})
    t = time.monotonic()
    with urllib.request.urlopen(req, timeout=600) as r:
        r.read()
        stages = dict(kv.split("=") for kv in (r.headers.get("X-Timings") or "").split())
        regions = int(r.headers.get("X-Regions", 0))
    return time.monotonic() - t, {k: float(v) for k, v in stages.items()}, regions


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("images", nargs="+")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--json")
    a = ap.parse_args()
    with open(CONFIG) as f:
        base = json.load(f)
    ppms = {os.path.basename(p): subprocess.run(["magick", p, "-depth", "8", "ppm:-"], capture_output=True,
                                                check=True).stdout for p in a.images}
    height = {name: int(ppm.split()[2]) for name, ppm in ppms.items()}   # PPM header: P6 width height 255
    configs = {name: json.dumps(core.engine_config(base, height[name], 1400)) for name in ppms}
    # Warm up the engine and, if configured, wait for the local model so the normal path is measured.
    translate(next(iter(ppms.values())), next(iter(configs.values())))
    for _ in range(120):
        if "local model: ready" in honyaku("status") or "local model: off" in honyaku("status"):
            break
        time.sleep(1)
    print(f"status: {honyaku('status')}")
    results = {}
    cols = ["decode", "upscale", "detect", "bubbles", "ocr", "find", "merge", "bubble_ocr", "spaces", "erase",
            "wait_model", "letter",
            "total"]
    print(f"{'image':22}{'texts':>6}" + "".join(f"{c[:8]:>9}" for c in cols) + f"{'trip':>7}")
    for name, ppm in ppms.items():
        config = configs[name]
        honyaku("reset")
        translate(ppm, config)  # warm run for this image (models, caches)
        runs = []
        for _ in range(a.runs):
            honyaku("reset")
            runs.append(translate(ppm, config))
        med = {c: statistics.median(r[1].get(c, 0.0) for r in runs) for c in cols}
        trip = statistics.median(r[0] for r in runs)
        results[name] = {"regions": runs[0][2], "stages": med, "round_trip": trip}
        print(f"{name[:22]:22}{runs[0][2]:>6}" + "".join(f"{med[c]:>9.2f}" for c in cols) + f"{trip:>7.2f}")
    if a.json:
        with open(a.json, "w") as f:
            json.dump(results, f, indent=1)


if __name__ == "__main__":
    main()
