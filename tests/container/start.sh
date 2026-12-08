#!/bin/sh
# (Re)create the test desktop: sway (1600x1000), a page window (tiled), fake engine (marks the capture), honyaku.
set -e
D=$(cd "$(dirname "$0")" && pwd); P=$(cd "$D/../.." && pwd); U=$D/u.sh
podman rm -f honyaku-test >/dev/null 2>&1 || true
podman run -d --name honyaku-test --network=none -v "$P":/app:ro,Z -v "$1":/page.png:ro,Z honyaku-test sleep infinity >/dev/null
podman exec honyaku-test sh -c 'mkdir -p /run/user/1000 /opt/stubs /opt/vp && chown tester /run/user/1000 && chmod 700 /run/user/1000'
podman cp "$D/hyprctl" honyaku-test:/opt/stubs/hyprctl; podman exec honyaku-test chmod +x /opt/stubs/hyprctl
podman cp "$D/vpointer.py" honyaku-test:/opt/vp/vpointer.py
podman exec -d -u tester -e XDG_RUNTIME_DIR=/run/user/1000 -e WLR_BACKENDS=headless -e WLR_RENDERER=pixman -e WLR_LIBINPUT_NO_DEVICES=1 -e SWAYSOCK=/run/user/1000/sway.sock honyaku-test sh -c 'sway > /tmp/sway.log 2>&1' >/dev/null
for i in $(seq 20); do $U swaymsg -t get_version >/dev/null 2>&1 && break; sleep 0.5; done
$U swaymsg -q output HEADLESS-1 mode 1600x1000
# The "manga page" under test.
podman exec -d -u tester -e XDG_RUNTIME_DIR=/run/user/1000 -e WAYLAND_DISPLAY=wayland-1 honyaku-test python3 -I /app/tests/container/page_viewer.py >/dev/null
for i in $(seq 20); do $U swaymsg -t get_tree | grep -q test.page && break; sleep 0.5; done
podman exec -d -u tester honyaku-test python3 -I /app/tests/container/fake_engine.py >/dev/null
$U sh -c 'rm -f /run/user/1000/vp.fifo; mkfifo /run/user/1000/vp.fifo'
podman exec -d -u tester -e XDG_RUNTIME_DIR=/run/user/1000 -e WAYLAND_DISPLAY=wayland-1 honyaku-test python3 -I /opt/vp/vpointer.py /run/user/1000/vp.fifo >/dev/null
podman exec -d -u tester -e XDG_RUNTIME_DIR=/run/user/1000 -e WAYLAND_DISPLAY=wayland-1 -e SWAYSOCK=/run/user/1000/sway.sock -e PATH=/opt/stubs:/usr/bin -e PYTHONPATH=/app -e LD_PRELOAD=/usr/lib/libgtk4-layer-shell.so -e XDG_CONFIG_HOME=/tmp/cfg honyaku-test sh -c 'python3 -m honyaku > /tmp/honyaku.log 2>&1' >/dev/null
for i in $(seq 20); do $U test -S /run/user/1000/honyaku.sock && break; sleep 0.5; done
echo "up"
