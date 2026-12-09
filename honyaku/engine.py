"""Screen capture (Hyprland, grim, slurp) and the manga-image-translator HTTP client."""
from __future__ import annotations

import json
import logging
import subprocess
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import core

log = logging.getLogger("honyaku.engine")


@dataclass
class Region:
    x: int
    y: int
    w: int
    h: int

    def grim(self) -> str:
        return f"{self.x},{self.y} {self.w}x{self.h}"


def _hypr(what: str, default=None):
    """hyprctl's JSON output; with a default, failures return it instead of raising."""
    try:
        out = subprocess.run(["hyprctl", what, "-j"], capture_output=True, text=True, check=True, timeout=3).stdout
        return json.loads(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        if default is None:
            raise
        return default


def monitors() -> list[dict]:
    return _hypr("monitors")


def active_window() -> Region | None:
    w = _hypr("activewindow")
    if not w or not w.get("size"):
        return None
    return Region(w["at"][0], w["at"][1], w["size"][0], w["size"][1])


def focused_monitor() -> Region:
    m = next(m for m in monitors() if m["focused"])
    return Region(m["x"], m["y"], *core.monitor_logical_size(m))


def cursor() -> tuple[int, int]:
    p = _hypr("cursorpos")
    return int(p["x"]), int(p["y"])


def monitor_at(x: int, y: int) -> dict:
    for m in monitors():
        w, h = core.monitor_logical_size(m)
        if m["x"] <= x < m["x"] + w and m["y"] <= y < m["y"] + h:
            return m
    return next(m for m in monitors() if m["focused"])


def monitor_region(m: dict) -> Region:
    return Region(m["x"], m["y"], *core.monitor_logical_size(m))


def window_at(x: int, y: int) -> Region | None:
    """The window under a point, on the active workspace of its monitor (most recently focused if they overlap)."""
    m = monitor_at(x, y)
    ws = (m.get("activeWorkspace") or {}).get("id")
    under = [c for c in _hypr("clients", []) if (c.get("workspace") or {}).get("id") == ws and c.get("size")
             and c["at"][0] <= x < c["at"][0] + c["size"][0] and c["at"][1] <= y < c["at"][1] + c["size"][1]]
    if not under:
        return None
    c = min(under, key=lambda c: c.get("focusHistoryID", 99))
    return Region(c["at"][0], c["at"][1], c["size"][0], c["size"][1])


def clipboard_image() -> bytes | None:
    """An image on the clipboard ("Copy image" in a browser), as PNG/JPEG/WebP bytes, or None."""
    try:
        types = subprocess.run(["wl-paste", "--list-types"], capture_output=True, text=True, timeout=3).stdout.split()
        kind = next((t for t in ("image/png", "image/jpeg", "image/webp") if t in types), None)
        if not kind:
            return None
        data = subprocess.run(["wl-paste", "--type", kind], capture_output=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return data or None


def locate(image: bytes, screen: bytes, engine: dict) -> dict | None:
    """Where the image is shown on the screenshot ({x, y, w, h} in its pixels), from the engine host."""
    req = urllib.request.Request(engine["url"].rstrip("/") + "/locate", image + screen,
                                 {"Content-Type": "application/octet-stream", "X-Image-Length": str(len(image))})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def select_region() -> Region | None:
    r = subprocess.run(["slurp", "-f", "%x %y %w %h"], capture_output=True, text=True)
    if r.returncode != 0:
        log.info("slurp exited %d: %s", r.returncode, r.stderr.strip() or "(cancelled)")
        return None
    x, y, w, h = map(int, r.stdout.split())
    return Region(x, y, w, h) if w > 8 and h > 8 else None


def monitor_for(region: Region) -> dict:
    cx, cy = region.x + region.w / 2, region.y + region.h / 2
    for m in monitors():
        w, h = core.monitor_logical_size(m)
        if m["x"] <= cx < m["x"] + w and m["y"] <= cy < m["y"] + h:
            return m
    return next(m for m in monitors() if m["focused"])


def clip_to_monitor(region: Region, m: dict) -> Region:
    """A layer surface can't span monitors: keep the part on the monitor holding its centre."""
    mx, my = m["x"], m["y"]
    mw, mh = core.monitor_logical_size(m)
    x0, y0 = max(region.x, mx), max(region.y, my)
    x1, y1 = min(region.x + region.w, mx + mw), min(region.y + region.h, my + mh)
    return Region(x0, y0, x1 - x0, y1 - y0)


def capture(region: Region) -> bytes:
    """Uncompressed PPM: fastest for grim to write and for the engine to read."""
    return subprocess.run(["grim", "-g", region.grim(), "-t", "ppm", "-"], capture_output=True, check=True).stdout


class GpuMemoryError(RuntimeError):
    """The engine ran out of GPU memory; freeing GPU memory and retrying can help."""


def window_series(mon: dict | None) -> str:
    """The series shown on a monitor: the most recently focused window on its active workspace (core.series_of)."""
    if not mon:
        return ""
    ws = (mon.get("activeWorkspace") or {}).get("id")
    shown = [c for c in _hypr("clients", []) if c.get("monitor") == mon.get("id")
             and (c.get("workspace") or {}).get("id") == ws and c.get("mapped", True) and not c.get("hidden")]
    if not shown:
        return ""
    c = min(shown, key=lambda c: c.get("focusHistoryID", 99))
    return core.series_of(c.get("title", ""), c.get("class", ""))


def translate_image(image: bytes, engine: dict, vision: int = 0, find: int = 0,
                    series: str = "") -> tuple[bytes, int, int, int, list]:
    """Send a capture to honyaku's engine host. vision: longest side of the page picture the model gets (0: none).
    find: longest side of the picture the model lists the page's text from, to catch missed lines (0: off).
    Returns raw RGB pixels, width, height, regions drawn and the [japanese, english] of each text lettered."""
    base = json.loads(Path(engine["config"]).expanduser().read_text())
    cfg = core.engine_config(base, core.image_size(image)[1], int(engine.get("upscale_below", 0)))
    req = urllib.request.Request(engine["url"].rstrip("/") + "/translate", image,
                                 {"Content-Type": "application/octet-stream", "X-Config": json.dumps(cfg),
                                  "X-Vision": str(vision), "X-Find": str(find),
                                  "X-Series": urllib.parse.quote(series)})
    try:
        with urllib.request.urlopen(req, timeout=float(engine["timeout"])) as r:
            pairs = json.loads(urllib.parse.unquote(r.headers.get("X-Pairs") or "[]"))
            return r.read(), int(r.headers["X-Width"]), int(r.headers["X-Height"]), int(r.headers["X-Regions"]), pairs
    except urllib.error.HTTPError as e:
        if e.code == 507:
            raise GpuMemoryError("the GPU ran out of memory") from None
        raise RuntimeError(f"engine error {e.code}: {e.read().decode(errors='replace')[:300]}") from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, ConnectionRefusedError):
            raise RuntimeError("The engine is not running yet. It takes a few seconds to start after login; "
                               "check: systemctl --user status honyaku-engine") from None
        raise
