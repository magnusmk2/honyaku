"""The daemon: a keybind command captures a screen, the engine translates it, and the result is shown on a
layer-shell surface exactly over the original. Each monitor has its own slot, so screens don't affect each other."""
from __future__ import annotations

import contextlib
import hashlib
import itertools
import logging
import os
import queue
import signal
import socketserver
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402
from gi.repository import Gtk4LayerShell as Layer  # noqa: E402

from . import config, engine, proxy  # noqa: E402

log = logging.getLogger("honyaku")
SOCKET = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "honyaku.sock")
CSS = b"""
window.honyaku-clear { background: transparent; }
.honyaku-pill { background: rgba(18,18,22,0.88); color: #fff; border-radius: 999px; padding: 6px 14px;
  font-weight: 600; }
.honyaku-frame { box-shadow: inset 0 0 0 2px rgba(255,176,72,0.45); }
.honyaku-badge { background: rgba(18,18,22,0.55); color: rgba(255,214,160,0.95); border-radius: 999px;
  padding: 2px 9px; font-size: 11px; font-weight: 700; margin: 10px; }
"""


@dataclass
class Slot:
    """What one monitor is doing."""
    job: int = 0                       # the job whose result this monitor will show
    pending: bool = False
    windows: list = field(default_factory=list)


@dataclass
class Result:
    rgb: bytes | None                  # None when nothing was translated
    width: int
    height: int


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

    # ---- startup -------------------------------------------------------------
    def run(self) -> int:
        proxy.serve(self.session, int(self.cfg["proxy"]["port"]))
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
            job = next(self.ids)
            s.job, s.pending = job, True
            self.jobs.put((job, mode, engine.clip_to_monitor(region, mon), mon))
            return "translating"
        if cmd == "hide":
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
                    f"; local model: {lstate}" + (f"; {mons}" if mons else ""))
        return "commands: toggle [monitor|window|region] | hide | reset | forget | status"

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
        t0 = time.monotonic()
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
        key = hashlib.sha1(image).hexdigest()
        with self.cache_lock:
            result = self.cache.get(key)
        t1 = time.monotonic()
        if result is None:
            if not self.session.local.usable() and self.session.idle_seconds() > 60:
                self.session.warm()  # start loading the server's model while the engine reads the screen
            with self.session.lock:
                self.session.sent = self.session.translated = 0
            llm = self.cfg["llm"]
            vision = int(llm["vision_size"]) if llm.get("vision") else 0
            find = int(llm["find_size"]) if vision and llm.get("find_missed") else 0
            series = engine.window_series(mon)
            try:
                rgb, w, h, regions = engine.translate_image(image, self.cfg["engine"], vision, find, series)
            except engine.GpuMemoryError:
                if self.session.local.state == "stopped":
                    raise
                self.session.local.stop("the engine needed the GPU memory")  # this page goes to the server
                with self.session.lock:
                    self.session.sent = self.session.translated = 0
                rgb, w, h, regions = engine.translate_image(image, self.cfg["engine"], vision, find, series)
            if self.session.sent and not self.session.translated:
                raise RuntimeError("The model gave no usable translation (see journalctl --user -u honyaku).")
            result = Result(rgb if regions and self.session.translated else None, w, h)
            self._remember(key, result)
        log.info("timing: capture %.2f s, translate %.2f s", t1 - t0, time.monotonic() - t1)
        GLib.idle_add(self._finish, job, mon["name"], region, result, None)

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
        s.job = job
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


def main() -> int:
    logging.basicConfig(level=os.environ.get("HONYAKU_LOG", "INFO"), format="%(name)s %(levelname)s %(message)s")
    return Daemon().run()
