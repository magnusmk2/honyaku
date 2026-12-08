"""Virtual pointer for the test container's headless sway (wlr-virtual-pointer-v1).

Usage: vpointer.py FIFO, then write "click X Y" or "scroll X Y STEPS" lines to FIFO.
Coordinates are in output pixels on a WIDTHxHEIGHT output (env VP_SIZE, default 1600x1000).
"""
import os
import sys
import time

sys.path.insert(0, "/opt/vp")
from pywayland.client import Display  # noqa: E402
from protocols.wayland import WlSeat  # noqa: E402
from protocols.wlr_virtual_pointer_unstable_v1 import ZwlrVirtualPointerManagerV1  # noqa: E402

BTN_LEFT = 0x110
width, height = (int(v) for v in os.environ.get("VP_SIZE", "1600x1000").split("x"))
found = {}


def on_global(registry, name, interface, version):
    if interface == "wl_seat":
        found["seat"] = registry.bind(name, WlSeat, 1)
    elif interface == "zwlr_virtual_pointer_manager_v1":
        found["manager"] = registry.bind(name, ZwlrVirtualPointerManagerV1, 1)


def now():
    return int(time.monotonic() * 1000) & 0xFFFFFFFF


display = Display()
display.connect()
registry = display.get_registry()
registry.dispatcher["global"] = on_global
display.roundtrip()
if "manager" not in found:
    sys.exit("compositor lacks zwlr_virtual_pointer_manager_v1")

pointer = found["manager"].create_virtual_pointer(found["seat"])
display.roundtrip()


def frame():
    pointer.frame()
    display.roundtrip()


def run(words):
    action, x, y = words[0], int(words[1]), int(words[2])
    pointer.motion_absolute(now(), x, y, width, height)
    frame()
    time.sleep(0.15)
    if action == "click":
        pointer.button(now(), BTN_LEFT, 1)
        frame()
        time.sleep(0.08)
        pointer.button(now(), BTN_LEFT, 0)
        frame()
    elif action in ("press", "release"):  # drag: press X Y, move X Y, release X Y
        pointer.button(now(), BTN_LEFT, 1 if action == "press" else 0)
        frame()
    elif action == "scroll":
        steps = int(words[3])
        for _ in range(abs(steps)):
            pointer.axis_source(0)  # wheel
            pointer.axis_discrete(now(), 0, 15.0 if steps > 0 else -15.0, 1 if steps > 0 else -1)
            frame()
            time.sleep(0.05)


# Serve: keep one pointer alive so clients see a stable pointer capability.
fifo = sys.argv[1]
while True:
    with open(fifo) as commands:
        for line in commands:
            if line.strip():
                run(line.split())
