#!/bin/sh
# (Re)create the clean-install test desktop: systemd + user manager, GPU-rendered headless sway, page viewer,
# fake model server, and honyaku's own services as install.sh left them. Usage: start.sh SAMPLES_DIR
set -e
D=$(cd "$(dirname "$0")" && pwd); U=$D/u.sh; C=honyaku-e2e
podman rm -f $C >/dev/null 2>&1 || true
podman run -d --name $C --systemd=always \
  --device /dev/nvidia0 --device /dev/nvidiactl --device /dev/nvidia-uvm --device /dev/nvidia-uvm-tools \
  --device /dev/nvidia-modeset --device /dev/dri/renderD128 \
  -v "$1":/samples:ro,Z -v "$D":/opt/test:ro,Z honyaku-cachyos >/dev/null
podman exec $C systemctl is-system-running --wait >/dev/null 2>&1 || true
podman exec $C sh -c 'mkdir -p /opt/stubs && cp /opt/test/stubs/* /opt/stubs/ && chmod +x /opt/stubs/* && cp /opt/test/vpointer.py /opt/vp/
  mkdir -p /run/user/1000 && chown tester:tester /run/user/1000 && chmod 700 /run/user/1000'
for attempt in 1 2 3; do
  podman exec $C sh -c 'systemctl reset-failed tester-manager 2>/dev/null; rm -rf /run/user/1000/systemd'
  podman exec $C systemd-run -q --unit=tester-manager -p User=tester -p Delegate=yes -p Type=notify -p NotifyAccess=all \
    -E XDG_RUNTIME_DIR=/run/user/1000 /usr/lib/systemd/systemd --user 2>/dev/null && break
  sleep 1
done
sleep 2
$U systemctl --user set-environment XDG_CURRENT_DESKTOP=sway WAYLAND_DISPLAY=wayland-1 SWAYSOCK=/run/user/1000/sway.sock \
  PATH=/opt/stubs:/home/tester/.local/bin:/usr/bin
$U systemd-run -q --user --unit=sway -E WLR_BACKENDS=headless -E WLR_RENDERER=gles2 \
  -E WLR_RENDER_DRM_DEVICE=/dev/dri/renderD128 -E WLR_LIBINPUT_NO_DEVICES=1 sway --unsupported-gpu
for i in $(seq 40); do $U swaymsg -t get_version >/dev/null 2>&1 && break; sleep 0.25; done
$U swaymsg -q 'output HEADLESS-1 mode 1600x1000 position 0 0; bar bar-0 mode invisible; default_border none'
$U sh -c 'printf "[llm]\nurl = \"http://127.0.0.1:8099/v1\"\nmodel = \"stub\"\n" > ~/.config/honyaku/config.toml; echo /samples/ja_E06P02.jpg > /tmp/page-path; echo ok > /tmp/llm-mode'
$U systemd-run -q --user --unit=stub-llm python3 -I /opt/test/stub_llm.py
podman exec -d -u tester -e XDG_RUNTIME_DIR=/run/user/1000 -e WAYLAND_DISPLAY=wayland-1 -e GDK_DEBUG=no-portals -e GTK_A11Y=none $C python3 -I /opt/test/viewer.py >/dev/null
for i in $(seq 40); do [ "$($U hyprctl activewindow)" != "{}" ] && break; sleep 0.25; done
$U sh -c 'rm -f /run/user/1000/vp.fifo; mkfifo /run/user/1000/vp.fifo'
$U systemd-run -q --user --unit=vpointer python3 -I /opt/vp/vpointer.py /run/user/1000/vp.fifo
$U systemctl --user enable -q --now honyaku-engine honyaku
for i in $(seq 60); do $U test -S /run/user/1000/honyaku.sock && break; sleep 0.5; done
for i in $(seq 120); do $U curl -sf -o /dev/null -X POST http://127.0.0.1:5003/queue-size && break; sleep 0.5; done
echo "up (engine answered after ~$((i/2))s)"
