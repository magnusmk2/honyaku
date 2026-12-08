#!/bin/sh
# Run a command as the test user inside the session.
exec podman exec -u tester -e XDG_RUNTIME_DIR=/run/user/1000 -e WAYLAND_DISPLAY=wayland-1 \
  -e SWAYSOCK=/run/user/1000/sway.sock -e PATH=/opt/stubs:/home/tester/.local/bin:/usr/bin honyaku-e2e "$@"
