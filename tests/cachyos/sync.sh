#!/bin/sh
# Apply the working tree to a running test container by re-running install.sh (the update path).
set -e
D=$(cd "$(dirname "$0")" && pwd); P=$(cd "$D/../.." && pwd)
tar -C "$P" -cf - --exclude='*.tar' --exclude=__pycache__ --exclude=.git . | podman exec -i -u tester honyaku-e2e tar -C /home/tester/.local/src/honyaku -xf -
"$D/u.sh" sh -c '~/.local/src/honyaku/install.sh >/tmp/install-update.log 2>&1' && echo "updated"
for i in $(seq 120); do "$D/u.sh" curl -sf -o /dev/null -X POST http://127.0.0.1:5003/queue-size && break; sleep 0.5; done
