"""The daemon: a keybind command captures the screen, the engine translates it, and the
result is shown on a layer-shell surface exactly over the original."""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import signal
import socketserver
import subprocess
import threading
from collections import OrderedDict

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
window.honyaku-pill { background: transparent; }
.honyaku-pill-label { background: rgba(18,18,22,0.88); color: #fff; border-radius: 999px;
  padding: 6px 14px; font-weight: 600; }
"""


def vision_data_url(region: engine.Region, longest: int = 1280) -> str:
    """A second, smaller JPEG capture of the same region for the model to look at."""
    scale = min(1.0, longest / max(region.w, region.h))
    jpg = subprocess.run(["grim", "-g", region.grim(), "-s", f"{scale:.3f}", "-t", "jpeg", "-q", "85", "-"],
                         capture_output=True, check=True).stdout
    return "data:image/jpeg;base64," + base64.b64encode(jpg).decode()


def notify(summary: str, body: str = "") -> None:
    log.warning("%s: %s", summary, body)
    try:
        subprocess.Popen(["notify-send", "-a", "honyaku", "-i", "accessories-dictionary", summary, body],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


class Daemon:
    def __init__(self) -> None:
        self.cfg = config.load()
        self.session = proxy.Session(self.cfg)
        self.app = Gtk.Application(application_id="dev.local.honyaku", flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.app.connect("activate", self._activate)
        self.windows: list[Gtk.Window] = []
        self.job = 0           # bumped to cancel a translation in flight
        self.pending = False
        self.cache: OrderedDict[str, bytes] = OrderedDict()
        self.cache_lock = threading.Lock()

    # ---- startup -------------------------------------------------------------
    def run(self) -> int:
        proxy.serve(self.session, int(self.cfg["proxy"]["port"]))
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
    def command(self, words: list[str]) -> str:
        log.info("command: %s", " ".join(words))
        cmd, arg = words[0], (words[1] if len(words) > 1 else "window")
        if cmd == "toggle":
            if self.windows or self.pending:
                self.hide()
                return "hidden"
            if arg not in ("window", "monitor", "region"):
                return "unknown mode: " + arg
            self.start(arg)
            return "translating"
        if cmd == "hide":
            self.hide()
            return "hidden"
        if cmd == "reset":
            self.session.reset()
            with self.cache_lock:
                self.cache.clear()
            return "context and cache cleared"
        if cmd == "status":
            state = "translating" if self.pending else "showing" if self.windows else "idle"
            return f"{state}; context pages: {len(self.session.history.pages)}; cached: {len(self.cache)}"
        return "commands: toggle [window|monitor|region] | hide | reset | status"

    def hide(self) -> None:
        self.job += 1
        self.pending = False
        for w in self.windows:
            w.destroy()
        self.windows.clear()

    def start(self, mode: str) -> None:
        self.job += 1
        self.pending = True
        job = self.job
        threading.Thread(target=self._work, args=(job, mode), daemon=True).start()

    # ---- worker thread -----------------------------------------------------------
    def _work(self, job: int, mode: str) -> None:
        try:
            region = {"window": engine.active_window, "monitor": engine.focused_monitor,
                      "region": engine.select_region}[mode]()
            if region is None:
                log.info("%s: nothing to capture (selection cancelled or no active window)", mode)
                GLib.idle_add(self._cancel, job)
                return
            mon = engine.monitor_for(region)
            region = engine.clip_to_monitor(region, mon)
            png = engine.capture(region)
            GLib.idle_add(self._show_pill, job, region, mon)
            key = hashlib.sha1(png).hexdigest()
            with self.cache_lock:
                cached = self.cache.get(key)
            if cached is None:
                self.session.image_url = vision_data_url(region) if self.cfg["llm"].get("vision") else None
                with self.session.lock:
                    self.session.sent = self.session.translated = 0
                result = engine.translate_image(png, self.cfg["engine"])
                if self.session.sent and not self.session.translated:
                    raise RuntimeError("The model gave no usable translation (see journalctl --user -u honyaku).")
                cached = (result, self.session.translated)
                with self.cache_lock:
                    self.cache[key] = cached
                    while len(self.cache) > int(self.cfg["overlay"]["cache_pages"]):
                        self.cache.popitem(last=False)
            result, translated = cached
            if not translated:  # nothing to show: leave the screen exactly as it is
                GLib.idle_add(self._nothing, job)
                return
            GLib.idle_add(self._show_result, job, region, mon, result)
        except Exception as e:
            log.exception("translation failed")
            GLib.idle_add(self._fail, job, str(e))

    # ---- results (GTK thread) ----------------------------------------------------
    def _cancel(self, job: int) -> bool:
        if job == self.job:
            self.hide()
        return False

    def _nothing(self, job: int) -> bool:
        if job == self.job:
            self.hide()
            notify("No Japanese text found", "Nothing here needed translating.")
        return False

    def _fail(self, job: int, msg: str) -> bool:
        if job == self.job:
            self.hide()
            notify("Translation failed", msg[:300])
        return False

    def _layer(self, mon: dict, x: int, y: int, keyboard: bool, css: str = "") -> Gtk.Window:
        win = Gtk.Window(application=self.app)
        if css:
            win.add_css_class(css)
        Layer.init_for_window(win)
        Layer.set_namespace(win, "honyaku")
        Layer.set_layer(win, Layer.Layer.OVERLAY)
        monitors = Gdk.Display.get_default().get_monitors()
        for i in range(monitors.get_n_items()):
            if monitors.get_item(i).get_connector() == mon["name"]:
                Layer.set_monitor(win, monitors.get_item(i))
        Layer.set_anchor(win, Layer.Edge.TOP, True)
        Layer.set_anchor(win, Layer.Edge.LEFT, True)
        Layer.set_margin(win, Layer.Edge.LEFT, x - mon["x"])
        Layer.set_margin(win, Layer.Edge.TOP, y - mon["y"])
        Layer.set_exclusive_zone(win, -1)
        Layer.set_keyboard_mode(win, Layer.KeyboardMode.EXCLUSIVE if keyboard else Layer.KeyboardMode.NONE)
        return win

    def _show_pill(self, job: int, region: engine.Region, mon: dict) -> bool:
        if job != self.job or not self.pending:
            return False
        win = self._layer(mon, region.x + 16, region.y + 16, keyboard=False, css="honyaku-pill")
        label = Gtk.Label(label="翻訳中…  Translating")
        label.add_css_class("honyaku-pill-label")
        win.set_child(label)
        win.present()
        self.windows.append(win)
        return False

    def _show_result(self, job: int, region: engine.Region, mon: dict, png: bytes) -> bool:
        if job != self.job:
            return False
        self.hide()
        self.job = job  # keep this result current
        win = self._layer(mon, region.x, region.y, keyboard=True)
        pic = Gtk.Picture.new_for_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(png)))
        pic.set_content_fit(Gtk.ContentFit.FILL)
        pic.set_can_shrink(True)
        pic.set_size_request(region.w, region.h)
        win.set_default_size(region.w, region.h)
        win.set_child(pic)
        # Any click, scroll or key dismisses it, so the page underneath is back for reading on.
        click = Gtk.GestureClick(button=0)
        click.connect("released", lambda *a: self.hide())
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.BOTH_AXES)
        scroll.connect("scroll", lambda *a: self.hide() or True)
        key = Gtk.EventControllerKey()
        key.connect("key-pressed", lambda *a: self.hide() or True)
        for c in (click, scroll, key):
            win.add_controller(c)
        win.present()
        self.windows.append(win)
        return False


def main() -> int:
    logging.basicConfig(level=os.environ.get("HONYAKU_LOG", "INFO"), format="%(name)s %(levelname)s %(message)s")
    return Daemon().run()
