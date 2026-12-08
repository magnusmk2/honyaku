"""Shows the image in /tmp/page-path fitted with aspect kept, like a reader; SIGUSR1 reloads it (page turn)."""

import signal
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

app = Gtk.Application(application_id="test.viewer", flags=Gio.ApplicationFlags.NON_UNIQUE)
pic = Gtk.Picture()
pic.set_content_fit(Gtk.ContentFit.CONTAIN)


def load():
    with open("/tmp/page-path") as f:
        pic.set_filename(f.read().strip())
    return True


def activate(a):
    w = Gtk.Window(application=a, title="viewer")
    w.set_child(pic)
    load()
    w.present()
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, load)


app.connect("activate", activate)
app.run([])
