#!/bin/sh
# Click (or "scroll STEPS") at x y on the container's headless display via the virtual pointer service.
U=$(dirname "$0")/u.sh
if [ "$1" = scroll ]; then $U sh -c "echo 'scroll $2 $3 $4' > /run/user/1000/vp.fifo"; sleep 1; exit; fi
$U sh -c "echo 'click $1 $2' > /run/user/1000/vp.fifo"
sleep "${3:-1}"
