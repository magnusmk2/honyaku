"""Screen capture (Hyprland, grim, slurp) and the manga-image-translator HTTP client."""
from __future__ import annotations

import json
import logging
import subprocess
import urllib.request
import uuid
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


def _hypr(what: str):
    return json.loads(subprocess.run(["hyprctl", what, "-j"], capture_output=True, text=True, check=True).stdout)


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
    return subprocess.run(["grim", "-g", region.grim(), "-t", "png", "-l", "1", "-"],
                          capture_output=True, check=True).stdout


def translate_image(png: bytes, engine: dict) -> bytes:
    """Send a screenshot to the engine; get the translated, re-lettered image back."""
    base = json.loads(Path(engine["config"]).expanduser().read_text())
    config = json.dumps(core.engine_config(base, core.png_size(png)[1], int(engine.get("upscale_below", 0))))
    boundary = uuid.uuid4().hex
    body = b"".join([
        f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="page.png"\r\n'
        "Content-Type: image/png\r\n\r\n".encode(), png, b"\r\n",
        f'--{boundary}\r\nContent-Disposition: form-data; name="config"\r\n\r\n'.encode(),
        config.encode(), b"\r\n", f"--{boundary}--\r\n".encode(),
    ])
    req = urllib.request.Request(engine["url"].rstrip("/") + "/translate/with-form/image", body,
                                 {"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=float(engine["timeout"])) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"engine error {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, ConnectionRefusedError):
            raise RuntimeError("The engine is not running yet. It takes about 10 s to start after login; "
                               "check: systemctl --user status honyaku-engine") from None
        raise
    if not data.startswith(b"\x89PNG"):
        raise RuntimeError("engine returned no image: " + data[:200].decode(errors="replace"))
    return data
