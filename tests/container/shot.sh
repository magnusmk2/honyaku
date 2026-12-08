#!/bin/sh
# Screenshot the container display to $1 (half size), optionally cropping x,y WxH at full size first.
U=$(dirname "$0")/u.sh
$U grim ${2:+-g "$2"} /tmp/shot.png && podman cp honyaku-test:/tmp/shot.png "$1.full.png" && magick "$1.full.png" -resize ${3:-50}% "$1"
