"""Shows /page.png in a plain window: the 'manga page' honyaku translates in the test desktop."""
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gio, Gtk  # noqa: E402
app = Gtk.Application(application_id="test.page", flags=Gio.ApplicationFlags.NON_UNIQUE)
def activate(a):
    w = Gtk.Window(application=a)
    p = Gtk.Picture.new_for_filename("/page.png")
    p.set_content_fit(Gtk.ContentFit.FILL)
    w.set_child(p)
    w.present()
app.connect("activate", activate)
app.run([])
