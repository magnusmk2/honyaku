"""Shows the image named in /tmp/page-path in a plain window; SIGUSR1 reloads it (a page turn)."""

import signal
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

app = Gtk.Application(application_id="test.viewer", flags=Gio.ApplicationFlags.NON_UNIQUE)
pic = Gtk.Picture()
pic.set_content_fit(Gtk.ContentFit.FILL)


def load():
    pic.set_filename(open("/tmp/page-path").read().strip())
    return True


def activate(a):
    w = Gtk.Window(application=a, title="viewer")
    w.set_child(pic)
    load()
    w.present()
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, load)


app.connect("activate", activate)
app.run([])
