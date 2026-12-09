"""The daemon: a keybind command captures a screen, the engine translates it, and the result is shown on a
layer-shell surface exactly over the original. Each monitor has its own slot, so screens don't affect each other."""
from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import logging
import os
import queue
import secrets
import signal
import socketserver
import subprocess
import threading
import time
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk  # noqa: E402
from gi.repository import Gtk4LayerShell as Layer  # noqa: E402

from . import config, core, engine, proxy  # noqa: E402

log = logging.getLogger("honyaku")
SOCKET = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "honyaku.sock")
EXT_SOCKET = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "honyaku-ext.sock")
CSS = b"""
window.honyaku-clear { background: transparent; }
.honyaku-pill { background: rgba(18,18,22,0.88); color: #fff; border-radius: 999px; padding: 6px 14px;
  font-weight: 600; }
.honyaku-frame { box-shadow: inset 0 0 0 2px rgba(255,176,72,0.45); }
window.honyaku-menu-layer { background: transparent; }
.honyaku-menu { background: rgba(22,22,28,0.96); border-radius: 12px; padding: 6px;
  box-shadow: 0 8px 28px rgba(0,0,0,0.45), inset 0 0 0 1px rgba(255,176,72,0.35); }
.honyaku-menu-title { color: rgba(255,214,160,0.95); font-weight: 700; font-size: 12px; padding: 4px 10px 6px; }
.honyaku-item { background: transparent; border: none; box-shadow: none; border-radius: 8px; padding: 6px 10px;
  color: #eee; }
.honyaku-item:hover, .honyaku-item:focus { background: rgba(255,176,72,0.18); }
.honyaku-item:disabled { color: rgba(255,255,255,0.35); }
.honyaku-key { color: rgba(255,176,72,0.9); font-weight: 700; min-width: 18px; }
.honyaku-badge { background: rgba(18,18,22,0.55); color: rgba(255,214,160,0.95); border-radius: 999px;
  padding: 2px 9px; font-size: 11px; font-weight: 700; margin: 10px; }
"""


@dataclass
class Slot:
    """What one monitor is doing."""
    job: int = 0                       # the job whose result this monitor will show
    pending: bool = False
    windows: list = field(default_factory=list)
    pairs: list = field(default_factory=list)   # the shown translation's [japanese, english] (menu: copy text)


@dataclass
class Result:
    rgb: bytes | None                  # None when nothing was translated
    width: int
    height: int
    pairs: list = field(default_factory=list)   # [japanese, english] of each text lettered


def notify(summary: str, body: str = "") -> None:
    log.warning("%s: %s", summary, body)
    with contextlib.suppress(OSError):
        subprocess.Popen(["notify-send", "-a", "honyaku", "-i", "accessories-dictionary", summary, body],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Daemon:
    def __init__(self) -> None:
        self.cfg = config.load()
        self.session = proxy.Session(self.cfg)
        self.app = Gtk.Application(application_id="dev.local.honyaku", flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.app.connect("activate", self._activate)
        self.slots: dict[str, Slot] = {}
        self.ids = itertools.count(1)
        self.jobs: queue.Queue = queue.Queue()   # one worker: the engine runs one page at a time anyway
        self.cache: OrderedDict[str, Result] = OrderedDict()
        self.cache_bytes = 0
        self.cache_lock = threading.Lock()
        self.menu: Gtk.Window | None = None
        self.menu_closed = 0.0
        self.ext: list = []                 # connected browser extensions (native-messaging hosts)
        self.ext_lock = threading.Lock()
        self.ext_token = secrets.token_hex(16)
        self.ext_pill: Gtk.Window | None = None

    # ---- startup -------------------------------------------------------------
    def run(self) -> int:
        proxy.serve(self.session, int(self.cfg["proxy"]["port"]))
        self._serve_extension()
        threading.Thread(target=self._worker, daemon=True, name="worker").start()
        return self.app.run([])

    def _activate(self, app: Gtk.Application) -> None:
        app.hold()
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda: app.quit() or False)
        self._serve_socket()
        log.info("ready; socket %s", SOCKET)
        if self.cfg.get("error"):
            notify("honyaku settings could not be read", self.cfg["error"][:300] + " — using defaults")

    def _serve_socket(self) -> None:
        daemon = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                words = self.rfile.readline().decode().split() or ["toggle"]
                done = threading.Event()
                reply = []

                def run():
                    reply.append(daemon.command(words))
                    done.set()
                    return False
                GLib.idle_add(run)
                done.wait(5)
                self.wfile.write(((reply[0] if reply else "timeout") + "\n").encode())

        if os.path.exists(SOCKET):
            os.unlink(SOCKET)
        server = socketserver.ThreadingUnixStreamServer(SOCKET, Handler)
        os.chmod(SOCKET, 0o600)
        threading.Thread(target=server.serve_forever, daemon=True, name="control").start()

    # ---- the browser extension --------------------------------------------------
    def _serve_extension(self) -> None:
        """The extension's two channels: commands over the native-messaging host's socket, and images over a local
        HTTP endpoint (127.0.0.1, with a token given on the socket, so other pages cannot use it)."""
        daemon = self
        port = int(self.cfg.get("extension", {}).get("port", 5011))

        class Commands(socketserver.StreamRequestHandler):
            def handle(self):
                with daemon.ext_lock:
                    daemon.ext.append(self.wfile)
                hello = {"cmd": "hello", "token": daemon.ext_token, "endpoint": f"http://127.0.0.1:{port}"}
                self.wfile.write(json.dumps(hello).encode() + b"\n")
                self.wfile.flush()
                log.info("browser extension connected")
                try:
                    for line in self.rfile:
                        GLib.idle_add(daemon._extension_said, json.loads(line))
                finally:
                    with daemon.ext_lock:
                        daemon.ext.remove(self.wfile)
                    log.info("browser extension disconnected")

        class Images(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                if self.path != "/image" or self.headers.get("X-Honyaku-Token") != daemon.ext_token:
                    self.send_error(403)
                    return
                image = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                title = urllib.parse.unquote(self.headers.get("X-Title", ""))
                try:
                    result = daemon._translate(image, series=core.series_of(title))
                except Exception as e:
                    log.exception("browser image failed")
                    self.send_error(502, str(e)[:200])
                    return
                if result.rgb is None:
                    self.send_response(204)
                    self.end_headers()
                    return
                body = _jpeg(result)
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        if os.path.exists(EXT_SOCKET):
            os.unlink(EXT_SOCKET)
        commands = socketserver.ThreadingUnixStreamServer(EXT_SOCKET, Commands)
        os.chmod(EXT_SOCKET, 0o600)
        threading.Thread(target=commands.serve_forever, daemon=True, name="extension").start()
        images = ThreadingHTTPServer(("127.0.0.1", port), Images)
        threading.Thread(target=images.serve_forever, daemon=True, name="extension-http").start()

    def _grab_browser_image(self, mon: dict, x: int, y: int) -> None:
        """Ask the extension to translate the image under the pointer (or show its original again)."""
        with self.ext_lock:
            out = self.ext[-1] if self.ext else None
        if out is None:
            notify("Browser extension not connected", "Install the honyaku extension (see the README).")
            return
        self._close_ext_pill()
        win = self._layer(mon["name"], mon["x"], mon["y"], x + 14, y + 14, css="honyaku-clear")
        label = Gtk.Label(label="翻訳中…  Translating")
        label.add_css_class("honyaku-pill")
        win.set_child(label)
        win.present()
        self.ext_pill = win
        with contextlib.suppress(OSError):
            out.write(json.dumps({"cmd": "grab", "job": next(self.ids)}).encode() + b"\n")
            out.flush()

    def _extension_said(self, msg: dict) -> bool:
        self._close_ext_pill()
        if msg.get("cmd") == "error":
            notify("Browser image not translated", str(msg.get("error", ""))[:300])
        elif msg.get("result") == "no Japanese":
            notify("No Japanese text found", "Nothing in that image needed translating.")
        return False

    def _close_ext_pill(self) -> None:
        if self.ext_pill is not None:
            self.ext_pill.destroy()
            self.ext_pill = None

    # ---- commands (GTK thread) ---------------------------------------------------
    def slot(self, name: str) -> Slot:
        return self.slots.setdefault(name, Slot())

    def command(self, words: list[str]) -> str:
        log.info("command: %s", " ".join(words))
        cmd, mode = words[0], (words[1] if len(words) > 1 else "monitor")
        if cmd == "toggle":
            if mode == "region":  # the monitor is only known once the region is drawn
                self.jobs.put((next(self.ids), "region", None, None))
                return "selecting"
            if mode not in ("window", "monitor"):
                return "unknown mode: " + mode
            region = engine.active_window() if mode == "window" else engine.focused_monitor()
            if region is None:
                return "no active window"
            mon = engine.monitor_for(region)
            s = self.slot(mon["name"])
            if s.windows or s.pending:
                self.hide(mon["name"])
                return "hidden"
            return self._start(mode, engine.clip_to_monitor(region, mon), mon)
        if cmd == "menu":
            self._open_menu()
            return "menu"
        if cmd == "hide":
            self._close_menu()
            self.hide()
            return "hidden"
        if cmd == "reset":
            self.session.reset()
            with self.cache_lock:
                self.cache.clear()
                self.cache_bytes = 0
            return "context and cache cleared"
        if cmd == "forget":
            self.session.memory.forget()
            self.session.memory.save()
            return "translation memory and learned names cleared"
        if cmd == "status":
            states = {n: ("translating" if s.pending else "showing") for n, s in self.slots.items()
                      if s.pending or s.windows}
            overall = ("translating" if "translating" in states.values() else "showing" if states else "idle")
            mons = ", ".join(f"{n}={st}" for n, st in sorted(states.items()))
            local = self.session.local
            lstate = ("off" if not local.enabled else f"blocked ({local.blocked})" if local.blocked else local.state)
            return (f"{overall}; context pages: {len(self.session.history.pages)}; cached: {len(self.cache)}"
                    f"; remembered lines: {self.session.memory.size()}"
                    f"; local model: {lstate}" + (f"; {mons}" if mons else "") + ("; menu open" if self.menu else ""))
        return "commands: toggle [monitor|window|region] | menu | hide | reset | forget | status"

    def _start(self, mode: str, region, mon: dict) -> str:
        """Translate a region of a monitor (replacing what that monitor shows)."""
        self.hide(mon["name"])
        s = self.slot(mon["name"])
        job = next(self.ids)
        s.job, s.pending = job, True
        self.jobs.put((job, mode, region, mon))
        return "translating"

    # ---- the menu (GTK thread) -----------------------------------------------------
    def _open_menu(self) -> None:
        """A small menu at the pointer: translate this screen, the window here, a region or a copied image at full
        quality, copy the text, show the original. Keys: the item's number, arrows and Enter, Esc to close."""
        self._close_menu()
        x, y = engine.cursor()
        mon = engine.monitor_at(x, y)
        name = mon["name"]
        s = self.slot(name)
        here = engine.window_at(x, y)
        items = [
            ("Translate this screen", True, lambda: self._start("monitor", engine.monitor_region(mon), mon)),
            ("Translate the window here", here is not None,
             lambda: self._start("window", engine.clip_to_monitor(here, mon), mon)),
            ("Translate a region…", True, lambda: self.jobs.put((next(self.ids), "region", None, None))),
            ("Translate the image here (browser)", bool(self.ext), lambda: self._grab_browser_image(mon, x, y)),
            ("Translate copied image (full quality)", True,
             lambda: self._start("clipboard", engine.monitor_region(mon), mon)),
            ("Copy the Japanese", bool(s.pairs), lambda: _copy("\n".join(jp for jp, _ in s.pairs))),
            ("Copy the translation", bool(s.pairs), lambda: _copy("\n".join(en for _, en in s.pairs))),
            ("Show the original", bool(s.windows), lambda: self.hide(name)),
            ("New series: forget context", True, lambda: self.command(["reset"])),
        ]
        win = Gtk.Window(application=self.app)
        win.add_css_class("honyaku-menu-layer")
        Layer.init_for_window(win)
        Layer.set_namespace(win, "honyaku-menu")
        Layer.set_layer(win, Layer.Layer.OVERLAY)
        monitors = Gdk.Display.get_default().get_monitors()
        for i in range(monitors.get_n_items()):
            if monitors.get_item(i).get_connector() == name:
                Layer.set_monitor(win, monitors.get_item(i))
        for edge in (Layer.Edge.TOP, Layer.Edge.BOTTOM, Layer.Edge.LEFT, Layer.Edge.RIGHT):
            Layer.set_anchor(win, edge, True)
        Layer.set_exclusive_zone(win, -1)
        Layer.set_keyboard_mode(win, Layer.KeyboardMode.EXCLUSIVE)   # only while open: it closes on any choice
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        box.add_css_class("honyaku-menu")
        title = Gtk.Label(label="訳  honyaku", xalign=0)
        title.add_css_class("honyaku-menu-title")
        box.append(title)
        buttons = []
        for n, (text, enabled, action) in enumerate(items, start=1):
            row = Gtk.Box(spacing=8)
            key = Gtk.Label(label=str(n))
            key.add_css_class("honyaku-key")
            row.append(key)
            row.append(Gtk.Label(label=text, xalign=0))
            b = Gtk.Button(child=row, sensitive=enabled)
            b.add_css_class("honyaku-item")
            b.connect("clicked", lambda _b, a=action: self._choose(a))
            box.append(b)
            buttons.append((b, enabled, action))
        mw, mh = core.monitor_logical_size(mon)
        fixed = Gtk.Fixed()
        fixed.put(box, max(8, min(x - mon["x"], mw - 330)), max(8, min(y - mon["y"], mh - 40 * len(items) - 50)))
        win.set_child(fixed)
        click = Gtk.GestureClick()
        click.connect("released", lambda g, _n, px, py: None if box.contains(*win.translate_coordinates(
            box, px, py) or (-1, -1)) else self._close_menu())
        win.add_controller(click)
        keys = Gtk.EventControllerKey()

        def key_pressed(_c, keyval, _code, _state):
            if keyval == Gdk.KEY_Escape:
                self._close_menu()
                return True
            digit = Gdk.keyval_name(keyval) or ""
            if digit.isdigit() and 1 <= int(digit) <= len(buttons) and buttons[int(digit) - 1][1]:
                self._choose(buttons[int(digit) - 1][2])
                return True
            return False
        keys.connect("key-pressed", key_pressed)
        win.add_controller(keys)
        win.present()
        next((b for b, enabled, _ in buttons if enabled), buttons[0][0]).grab_focus()
        self.menu = win

    def _choose(self, action) -> None:
        self._close_menu()
        action()

    def _close_menu(self) -> None:
        if self.menu is not None:
            self.menu.destroy()
            self.menu, self.menu_closed = None, time.monotonic()

    def hide(self, name: str | None = None) -> None:
        for n in ([name] if name else list(self.slots)):
            s = self.slot(n)
            s.job, s.pending = 0, False   # a job in flight for this monitor will be dropped
            for w in s.windows:
                w.destroy()
            s.windows.clear()

    # ---- worker thread -----------------------------------------------------------
    def _worker(self) -> None:
        while True:
            job, mode, region, mon = self.jobs.get()
            try:
                self._work(job, mode, region, mon)
            except Exception as e:
                log.exception("translation failed")
                GLib.idle_add(self._finish, job, mon["name"] if mon else None, None, None, str(e))

    def _work(self, job: int, mode: str, region, mon) -> None:
        wait = 0.15 - (time.monotonic() - self.menu_closed)
        if wait > 0:
            time.sleep(wait)   # let the menu leave the screen before it is captured
        t0 = time.monotonic()
        if mode == "clipboard":
            self._work_clipboard(job, region, mon)
            return
        if mode == "region":
            region = engine.select_region()
            if region is None:
                log.info("region: selection cancelled")
                return
            mon = engine.monitor_for(region)
            region = engine.clip_to_monitor(region, mon)
            GLib.idle_add(self._claim, job, mon["name"])
        elif not self._current(job, mon["name"]):
            return  # cancelled while queued
        image = engine.capture(region)
        GLib.idle_add(self._show_pill, job, region, mon)
        t1 = time.monotonic()
        result = self._translate(image, mon)
        log.info("timing: capture %.2f s, translate %.2f s", t1 - t0, time.monotonic() - t1)
        GLib.idle_add(self._finish, job, mon["name"], region, result, None)

    def _translate(self, image: bytes, mon: dict | None = None, series: str | None = None) -> Result:
        """The translated image (from the cache if this exact image was translated before)."""
        key = hashlib.sha1(image).hexdigest()
        with self.cache_lock:
            result = self.cache.get(key)
        if result is not None:
            return result
        if not self.session.local.usable() and self.session.idle_seconds() > 60:
            self.session.warm()  # start loading the server's model while the engine reads the screen
        with self.session.lock:
            self.session.sent = self.session.translated = 0
        llm = self.cfg["llm"]
        vision = int(llm["vision_size"]) if llm.get("vision") else 0
        find = int(llm["find_size"]) if vision and llm.get("find_missed") else 0
        series = engine.window_series(mon) if series is None else series
        try:
            rgb, w, h, regions, pairs = engine.translate_image(image, self.cfg["engine"], vision, find, series)
        except engine.GpuMemoryError:
            if self.session.local.state == "stopped":
                raise
            self.session.local.stop("the engine needed the GPU memory")  # this page goes to the server
            with self.session.lock:
                self.session.sent = self.session.translated = 0
            rgb, w, h, regions, pairs = engine.translate_image(image, self.cfg["engine"], vision, find, series)
        if self.session.sent and not self.session.translated:
            raise RuntimeError("The model gave no usable translation (see journalctl --user -u honyaku).")
        result = Result(rgb if regions and self.session.translated else None, w, h, pairs)
        self._remember(key, result)
        return result

    def _work_clipboard(self, job: int, region, mon: dict) -> None:
        """Translate the copied original image (full resolution, so small text reads better) and letter it exactly
        over where it is shown on this monitor (found by matching it against a screenshot)."""
        source = engine.clipboard_image()
        if not source:
            raise RuntimeError("No image on the clipboard: right-click an image, choose “Copy image”, try again.")
        if not self._current(job, mon["name"]):
            return
        screen = engine.capture(region)
        GLib.idle_add(self._show_pill, job, region, mon)
        box = engine.locate(source, screen, self.cfg["engine"])
        if not box:
            raise RuntimeError("The copied image is not visible on this screen.")
        sw, sh = core.image_size(screen)
        result = self._translate(source, mon)
        if result.rgb is None:
            GLib.idle_add(self._finish, job, mon["name"], region, result, None)
            return
        # The part of the image on screen (it may be partly scrolled out of view), in the screenshot's pixels.
        vx0, vy0 = max(0, box["x"]), max(0, box["y"])
        vx1, vy1 = min(sw, box["x"] + box["w"]), min(sh, box["y"] + box["h"])
        if vx1 - vx0 < 8 or vy1 - vy0 < 8:
            raise RuntimeError("The copied image is not visible on this screen.")
        fx, fy = result.width / box["w"], result.height / box["h"]
        crop = (round((vx0 - box["x"]) * fx), round((vy0 - box["y"]) * fy),
                round((vx1 - box["x"]) * fx), round((vy1 - box["y"]) * fy))
        crop = (crop[0], crop[1], min(result.width, crop[2]), min(result.height, crop[3]))
        shown = Result(_crop(result.rgb, result.width, *crop), crop[2] - crop[0], crop[3] - crop[1], result.pairs)
        kx, ky = region.w / sw, region.h / sh   # screenshot pixels to layout pixels
        where = engine.Region(region.x + round(vx0 * kx), region.y + round(vy0 * ky),
                              round((vx1 - vx0) * kx), round((vy1 - vy0) * ky))
        log.info("copied image (%dx%d) shown at %s", result.width, result.height, where)
        GLib.idle_add(self._finish, job, mon["name"], where, shown, None)

    def _remember(self, key: str, result: Result) -> None:
        budget = int(self.cfg["overlay"]["cache_mb"]) * 1024 * 1024
        with self.cache_lock:
            self.cache[key] = result
            self.cache_bytes += len(result.rgb or b"")
            while self.cache_bytes > budget and len(self.cache) > 1:
                _, old = self.cache.popitem(last=False)
                self.cache_bytes -= len(old.rgb or b"")

    # ---- results (GTK thread) ----------------------------------------------------
    def _current(self, job: int, name: str) -> bool:
        return self.slots.get(name, Slot()).job == job

    def _claim(self, job: int, name: str) -> bool:
        self.hide(name)  # a region replaces whatever that monitor was showing
        s = self.slot(name)
        s.job, s.pending = job, True
        return False

    def _finish(self, job: int, name: str | None, region, result: Result | None, error: str | None) -> bool:
        if name is None or not self._current(job, name):
            if error and name is None:
                notify("Translation failed", error[:300])
            return False
        self.hide(name)
        if error:
            notify("Translation failed", error[:300])
        elif result.rgb is None:
            notify("No Japanese text found", "Nothing here needed translating.")
        else:
            self._show_result(job, name, region, result)
        return False

    def _layer(self, name: str, mon_x: int, mon_y: int, x: int, y: int, css: str = "") -> Gtk.Window:
        win = Gtk.Window(application=self.app)
        if css:
            win.add_css_class(css)
        Layer.init_for_window(win)
        Layer.set_namespace(win, "honyaku")
        Layer.set_layer(win, Layer.Layer.OVERLAY)
        monitors = Gdk.Display.get_default().get_monitors()
        for i in range(monitors.get_n_items()):
            if monitors.get_item(i).get_connector() == name:
                Layer.set_monitor(win, monitors.get_item(i))
        Layer.set_anchor(win, Layer.Edge.TOP, True)
        Layer.set_anchor(win, Layer.Edge.LEFT, True)
        Layer.set_margin(win, Layer.Edge.LEFT, x - mon_x)
        Layer.set_margin(win, Layer.Edge.TOP, y - mon_y)
        Layer.set_exclusive_zone(win, -1)
        Layer.set_keyboard_mode(win, Layer.KeyboardMode.NONE)  # never take the keyboard from other screens
        return win

    def _show_pill(self, job: int, region, mon: dict) -> bool:
        s = self.slots.get(mon["name"])
        if not s or s.job != job or not s.pending:
            return False
        win = self._layer(mon["name"], mon["x"], mon["y"], region.x + 16, region.y + 16, css="honyaku-clear")
        label = Gtk.Label(label="翻訳中…  Translating")
        label.add_css_class("honyaku-pill")
        win.set_child(label)
        win.present()
        s.windows.append(win)
        return False

    def _show_result(self, job: int, name: str, region, result: Result) -> None:
        s = self.slot(name)
        s.job, s.pairs = job, result.pairs
        mon = next(m for m in engine.monitors() if m["name"] == name)
        win = self._layer(name, mon["x"], mon["y"], region.x, region.y)
        texture = Gdk.MemoryTexture.new(result.width, result.height, Gdk.MemoryFormat.R8G8B8,
                                        GLib.Bytes.new(result.rgb), result.width * 3)
        pic = Gtk.Picture.new_for_paintable(texture)
        pic.set_content_fit(Gtk.ContentFit.FILL)
        pic.set_can_shrink(True)
        pic.set_size_request(region.w, region.h)
        # Subtle signs that this is a translation: a faint amber edge and a small corner badge.
        frame = Gtk.Box(hexpand=True, vexpand=True, can_target=False)
        frame.add_css_class("honyaku-frame")
        badge = Gtk.Label(label="訳 EN", halign=Gtk.Align.END, valign=Gtk.Align.START, can_target=False)
        badge.add_css_class("honyaku-badge")
        layers = Gtk.Overlay(child=pic)
        layers.add_overlay(frame)
        layers.add_overlay(badge)
        win.set_default_size(region.w, region.h)
        win.set_child(layers)
        # A click or scroll on the translation hides it (the page underneath is back to read on).
        click = Gtk.GestureClick(button=0)
        click.connect("released", lambda *a: self.hide(name))
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.BOTH_AXES)
        scroll.connect("scroll", lambda *a: self.hide(name) or True)
        win.add_controller(click)
        win.add_controller(scroll)
        win.present()
        s.windows.append(win)


def _jpeg(result: Result) -> bytes:
    pix = GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(result.rgb), GdkPixbuf.Colorspace.RGB, False, 8,
                                          result.width, result.height, result.width * 3)
    return pix.save_to_bufferv("jpeg", ["quality"], ["92"])[1]


def _crop(rgb: bytes, width: int, x0: int, y0: int, x1: int, y1: int) -> bytes:
    """A rectangle of raw RGB pixels."""
    row = width * 3
    return b"".join(rgb[y * row + x0 * 3:y * row + x1 * 3] for y in range(y0, y1))


def _copy(text: str) -> None:
    with contextlib.suppress(OSError):
        subprocess.run(["wl-copy"], input=text.encode(), timeout=5)
    notify("Copied", text[:120])


def main() -> int:
    logging.basicConfig(level=os.environ.get("HONYAKU_LOG", "INFO"), format="%(name)s %(levelname)s %(message)s")
    return Daemon().run()
