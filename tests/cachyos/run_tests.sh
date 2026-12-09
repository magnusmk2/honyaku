#!/bin/bash
# End-to-end tests of honyaku in the clean-install CachyOS container (start.sh first).
# Real engine on the GPU, real daemon and units, scriptable model server. Usage: run_tests.sh OUT_DIR [real]
#   real: also run the real-model test (needs [real] url/model in $REAL_LLM_URL / $REAL_LLM_MODEL).
D=$(cd "$(dirname "$0")" && pwd); U=$D/u.sh; C=honyaku-e2e; OUT=${1:?out dir}; mkdir -p "$OUT"
pass=0; fail=0
ok()   { pass=$((pass+1)); printf 'PASS  %s\n' "$*"; }
bad()  { fail=$((fail+1)); printf 'FAIL  %s\n' "$*"; }
check(){ if eval "$2"; then ok "$1"; else bad "$1  [$2]"; fi; }
st()   { $U honyaku status 2>/dev/null | cut -d';' -f1; }
wait_state() { local t=$((${2:-30}*4)); for _ in $(seq $t); do [ "$(st)" = "$1" ] && return 0; sleep 0.25; done; return 1; }
# Translation requests only (warm-up pings ask for a single token).
# Not the missed-text search either (its JSON schema is named "texts").
reqs() { $U sh -c 'jq -c "select(.max_tokens != 1 and .response_format.json_schema.name != \"texts\")" /tmp/llm-requests.jsonl 2>/dev/null | wc -l'; }
finds() { $U sh -c 'jq -c "select(.response_format.json_schema.name == \"texts\")" /tmp/llm-requests.jsonl 2>/dev/null | wc -l'; }
# The bubble and text detector is installed and runs: the engine reports its stage in X-Timings.
bubbles_ran() { $U sh -c 'test -s ~/.local/share/honyaku/models/comic-text-and-bubble-detector/model.safetensors &&
    magick "$(ls /samples/*.jpg | head -1)" -depth 8 ppm:/tmp/bubbles.ppm &&
    curl -s -o /dev/null -D - -H "X-Config: {\"translator\":{\"translator\":\"none\"}}" \
        --data-binary @/tmp/bubbles.ppm http://127.0.0.1:5003/translate | grep -qi "x-timings:.*bubbles="'; }
# A clean slate: context, page cache and translation memory (tests below translate the same pages again).
fresh() { $U honyaku reset >/dev/null; $U honyaku forget >/dev/null; }
lastreq() { $U sh -c 'jq -c "select(.max_tokens != 1 and .response_format.json_schema.name != \"texts\")" /tmp/llm-requests.jsonl | tail -n1'; }
mode() { $U sh -c "echo $1 > /tmp/llm-mode"; }
page() { $U sh -c "echo /samples/$1 > /tmp/page-path; pkill -USR1 -f viewer.py"; sleep 1; }
shot() { $U grim ${2:+-g "$2"} /tmp/s.png && podman cp $C:/tmp/s.png "$OUT/$1.png"; }
win()  { $U hyprctl activewindow | jq -r '"\(.at[0]),\(.at[1]) \(.size[0])x\(.size[1])"'; }
rmse() { magick compare -metric RMSE "$1" "$2" null: 2>&1 | sed -E 's/.*\(([0-9.e-]+)\).*/\1/'; }
lt()   { awk -v a="$1" -v b="$2" 'BEGIN{exit !(a<b)}'; }
notes(){ $U sh -c 'cat /tmp/notifications 2>/dev/null; : > /tmp/notifications'; }
# Best alignment offset of image $2 (overlay) against $1 (reference), shifts of up to 2 px.
best_offset() {
  local w h; read -r w h < <(magick identify -format '%w %h' "$1")
  local best=9 bdx=0 bdy=0
  for dy in -2 0 2; do for dx in -2 -1 0 1 2; do
    magick "$1" -crop $((w-8))x$((h-8))+$((4+dx))+$((4+dy)) +repage "$OUT/_a.png"
    magick "$2" -crop $((w-8))x$((h-8))+4+4 +repage "$OUT/_b.png"
    local r; r=$(rmse "$OUT/_a.png" "$OUT/_b.png")
    if lt "$r" "$best"; then best=$r; bdx=$dx; bdy=$dy; fi
  done; done; echo "$bdx $bdy $best"
}

echo "== T1 clean install and services"
check "both services active" '[ "$($U systemctl --user is-active honyaku honyaku-engine | sort -u)" = active ]'
check "units point at the install paths" '$U grep -q "/home/tester/.local/src/manga-image-translator/.venv/bin/python -m honyaku.engine_host" /home/tester/.config/systemd/user/honyaku-engine.service'
check "control socket is private (0600)" '[ "$($U stat -c %a /run/user/1000/honyaku.sock)" = 600 ]'
check "daemon answers" '[ "$(st)" = idle ]'
check "engine host up" '[ "$($U curl -sf http://127.0.0.1:5003/health)" = ok ]'
check "engine and proxy listen on loopback only" '! $U ss -ltnH | awk "{print \$4}" | grep -E ":(5003|5010)$" | grep -vq "^127.0.0.1"'
check "one engine process (no upstream server/worker pair)" '[ "$($U pgrep -fc "honyaku.engine_host|server/main.py|manga_translator shared")" = 1 ]'
check "GPU visible to the engine" '$U /home/tester/.local/src/manga-image-translator/.venv/bin/python -c "import torch,sys; sys.exit(not torch.cuda.is_available())"'

echo "== T2 first translation (downloads engine models)"
page ja_E06P02.jpg; G=$(win); shot orig "$G"; r0=$(reqs); t0=$(date +%s)
$U honyaku toggle >/dev/null
if wait_state showing 400; then ok "overlay shown after $(( $(date +%s)-t0 ))s (first run)"; else bad "no overlay: $(st); $(notes)"; fi
shot overlay "$G"
check "one model request" '[ $(( $(reqs)-r0 )) -eq 1 ]'
check "cold start: model warm-up ping sent" '[ "$($U sh -c "jq -c \"select(.max_tokens == 1)\" /tmp/llm-requests.jsonl | wc -l")" -ge 1 ]'
R=$(lastreq)
check "request carries the page image" 'echo "$R" | jq -e ".messages[1].content[0].type == \"image_url\"" >/dev/null'
check "request uses the configured model" '[ "$(echo "$R" | jq -r .model)" = stub ]'
check "request lists the page's Japanese lines" 'echo "$R" | jq -r ".messages[1].content[1].text" | grep -Eq "<\|1\|>.*(キャロット|コンテスト|魔法)"'
check "engine prompt replaced by honyaku's" 'echo "$R" | jq -r ".messages[0].content" | grep -q "manga localizer"'
check "overlay differs from the page (text replaced)" '! lt "$(rmse "$OUT/orig.png" "$OUT/overlay.png")" 0.002'
read -r dx dy r < <(best_offset "$OUT/orig.png" "$OUT/overlay.png")
check "overlay aligned (best offset $dx,$dy)" '[ "$dx $dy" = "0 0" ]'
# What the engine itself makes of the same capture must be what is on screen.
podman cp "$OUT/orig.png" $C:/tmp/orig.png; podman exec $C chown tester /tmp/orig.png
# Settings for this capture as honyaku computes them (small captures are upscaled 2x).
$U sh -c 'cd ~/.local/src/honyaku && python3 -c "
import json; from honyaku import config, core
c = config.load()[\"engine\"]; png = open(\"/tmp/orig.png\", \"rb\").read()
print(json.dumps(core.engine_config(json.load(open(c[\"config\"])), core.image_size(png)[1], c[\"upscale_below\"])))" > /tmp/expected-cfg.json'
check "window capture (height ${G##*x}) is upscaled" '$U jq -e ".upscale.upscale_ratio == 2" /tmp/expected-cfg.json >/dev/null'
$U sh -c 'curl -s -o /tmp/direct.rgb -D /tmp/direct.h -H "X-Config: $(cat /tmp/expected-cfg.json)" --data-binary @/tmp/orig.png http://127.0.0.1:5003/translate'
dw=$($U sh -c "tr -d '\r' < /tmp/direct.h | awk '/^X-Width/{print \$2}'"); dh=$($U sh -c "tr -d '\r' < /tmp/direct.h | awk '/^X-Height/{print \$2}'")
podman cp $C:/tmp/direct.rgb "$OUT/direct.rgb"; magick -size ${dw}x${dh} -depth 8 rgb:"$OUT/direct.rgb" "$OUT/direct.png"
magick "$OUT/direct.png" -resize "$(magick identify -format %wx%h "$OUT/overlay.png")!" "$OUT/direct_scaled.png"
# Compare away from the edge frame and the corner badge, which honyaku draws on top.
read -r ow oh < <(magick identify -format '%w %h' "$OUT/overlay.png")
for f in direct_scaled overlay; do magick "$OUT/$f.png" -crop $((ow-12))x$((oh-60))+6+54 +repage "$OUT/${f}_in.png"; done
r=$(rmse "$OUT/direct_scaled_in.png" "$OUT/overlay_in.png")
check "overlay shows the engine's output, scaled to the window (RMSE $r)" 'lt "$r" 0.02'
magick "$OUT/overlay.png" -crop 90x40+$((ow-100))+6 +repage "$OUT/badge.png"; magick "$OUT/direct_scaled.png" -crop 90x40+$((ow-100))+6 +repage "$OUT/nobadge.png"
check "translation badge drawn in the corner" '! lt "$(rmse "$OUT/badge.png" "$OUT/nobadge.png")" 0.05'
edge=$(magick "$OUT/overlay.png" -crop 1x1+$((ow/2))+0 -format "%[fx:r-b]" info:); check "amber edge drawn (red-blue $edge)" 'lt 0.05 "$edge"'

echo "== T3 cache"
$U honyaku hide >/dev/null; r0=$(reqs); t0=$(date +%s%N); $U honyaku toggle >/dev/null
wait_state showing 5; ms=$(( ($(date +%s%N)-t0)/1000000 ))
check "cached page shown in ${ms} ms" '[ $ms -lt 2000 ] && [ "$(st)" = showing ]'
check "no model request for a cached page" '[ $(reqs) -eq $r0 ]'

echo "== T3b translation memory"
$U honyaku reset >/dev/null; r0=$(reqs); $U honyaku toggle >/dev/null; wait_state showing 120; $U honyaku hide >/dev/null
check "same page after reset: lines from memory, no model request" '[ $(reqs) -eq $r0 ]'
check "status counts remembered lines" '$U honyaku status | grep -q "remembered lines: [1-9]"'
$U honyaku forget >/dev/null; check "forget clears the memory" '$U honyaku status | grep -q "remembered lines: 0"'
$U honyaku toggle >/dev/null; wait_state showing 120; $U honyaku hide >/dev/null   # translated again: shown, cached

echo "== T4 dismissing"
$U swaymsg -q 'seat seat0 cursor set 800 500' 2>/dev/null
$U sh -c 'echo "click 800 500" > /run/user/1000/vp.fifo'; sleep 1; check "click hides" '[ "$(st)" = idle ]'
$U honyaku toggle >/dev/null; wait_state showing 5; $U wtype -s 300 -k Right; sleep 0.7; check "keys go to other apps, overlay stays" '[ "$(st)" = showing ]'; $U honyaku hide >/dev/null
$U honyaku toggle >/dev/null; wait_state showing 5; $U sh -c 'echo "scroll 800 500 2" > /run/user/1000/vp.fifo'; sleep 1; check "scroll hides" '[ "$(st)" = idle ]'
$U honyaku toggle >/dev/null; wait_state showing 5; $U honyaku toggle >/dev/null; sleep 0.3; check "toggle hides" '[ "$(st)" = idle ]'
shot after "$G"; check "page exactly restored after hiding" 'lt "$(rmse "$OUT/orig.png" "$OUT/after.png")" 0.0005'

echo "== T4b menu at the pointer"
# Clicks, not keys: in this headless sway, virtual-keyboard input never reaches layer surfaces (a bare GTK
# layer-shell window with exclusive keyboard gets none either), so the menu's keys are checked on Hyprland.
podman exec $C pacman -S --noconfirm --needed wl-clipboard >/dev/null 2>&1
item() { $U sh -c "echo 'click 940 $((552 + ($1 - 1) * 37))' > /run/user/1000/vp.fifo"; }   # menu opened at 800,500
$U honyaku hide >/dev/null; page ja_E06P02.jpg; G=$(win); shot m0 "$G"
echo "800 500" | podman exec -i -u tester $C tee /tmp/cursor-pos >/dev/null
$U honyaku menu >/dev/null; sleep 1; shot m1 "$G"
check "menu opens over the screen" '! lt "$(rmse "$OUT/m0.png" "$OUT/m1.png")" 0.002 && $U honyaku status | grep -q "menu open"'
$U sh -c 'echo "click 1300 300" > /run/user/1000/vp.fifo'; sleep 0.8; shot m2 "$G"
check "a click outside closes the menu, the page untouched" '! $U honyaku status | grep -q "menu open" && lt "$(rmse "$OUT/m0.png" "$OUT/m2.png")" 0.0005'
$U honyaku menu >/dev/null; sleep 0.8; $U honyaku hide >/dev/null; sleep 0.5
check "honyaku hide closes the menu" '! $U honyaku status | grep -q "menu open"'
$U honyaku toggle >/dev/null; wait_state showing 120
$U honyaku menu >/dev/null; sleep 0.8; item 7; sleep 1
check "menu: copy the translation" '$U wl-paste 2>/dev/null | grep -q "EN"'
$U honyaku menu >/dev/null; sleep 0.8; item 8; sleep 0.7
check "menu: show the original" '[ "$(st)" = idle ]'
fresh; $U sh -c 'magick /samples/ja_E06P02.jpg png:- | wl-copy --type image/png'
$U honyaku menu >/dev/null; sleep 0.8; item 5; wait_state showing 180
check "menu: the copied image found on screen and its translation shown" '[ "$(st)" = showing ]'
shot m3 "$G"; check "lettered over the page" '! lt "$(rmse "$OUT/m0.png" "$OUT/m3.png")" 0.01'
$U honyaku hide >/dev/null; fresh
page ja_E06P02.jpg; $U honyaku toggle >/dev/null; wait_state showing 120; $U honyaku hide >/dev/null  # T5's page 1

echo "== T5 context and glossary"
$U sh -c 'echo "シチミ = Shichimi-chan" >> ~/.config/honyaku/glossary.txt'
page ja_E06P03.jpg; r0=$(reqs); $U honyaku toggle >/dev/null; wait_state showing 120; $U honyaku hide >/dev/null
R=$(lastreq); T=$(echo "$R" | jq -r '.messages[1].content[1].text')
P1=$($U sh -c 'jq -c "select(.max_tokens != 1)" /tmp/llm-requests.jsonl | head -n1' | jq -r '.messages[1].content[1].text' | grep -m1 -oP '(?<=<\|1\|>).*')
check "page 2 request includes page 1 lines and translations as context" 'echo "$T" | grep -q "Previous pages" && echo "$T" | grep -qF "$P1  =>  EN"'
check "glossary entry in the system prompt" 'echo "$R" | jq -r ".messages[0].content" | grep -q "Shichimi-chan"'
page ja_E06P04.jpg; $U honyaku toggle >/dev/null; wait_state showing 120; $U honyaku hide >/dev/null
T=$(lastreq | jq -r '.messages[1].content[1].text')
check "page 3 request includes pages 1 and 2" '[ "$(echo "$T" | grep -c "^---$")" -ge 1 ] && echo "$T" | grep -qF "$P1"'
check "status reports 3 context pages" '$U honyaku status | grep -q "context pages: 3"'
$U honyaku reset >/dev/null; check "reset clears context" '$U honyaku status | grep -q "context pages: 0; cached: 0"'

echo "== T6 page without Japanese"
page en_E06P02.jpg; shot en_orig "$G"; r0=$(reqs); notes >/dev/null; $U honyaku toggle >/dev/null
for _ in $(seq 240); do [ "$(st)" = idle ] && break; sleep 0.5; done; N=$(notes); shot en_after "$G"
check "no model request for English text" '[ $(reqs) -eq $r0 ]'
check "no overlay for a page with nothing to translate" '[ "$(st)" = idle ] && echo "$N" | grep -q "No Japanese text found"'
r=$(rmse "$OUT/en_orig.png" "$OUT/en_after.png"); check "screen unchanged (RMSE $r)" 'lt "$r" 0.0005'

echo "== T7 model misbehaving"
page ja_E06P02.jpg; fresh
mode drop; r0=$(reqs); $U honyaku toggle >/dev/null; wait_state showing 120; $U honyaku hide >/dev/null
check "missing line: retried once" '[ $(( $(reqs)-r0 )) -eq 2 ]'
check "retry sent without the image" '[ "$(lastreq | jq -r ".messages[1].content | type")" = string ]'
fresh; mode garbage; notes >/dev/null; $U honyaku toggle >/dev/null
for _ in $(seq 240); do [ "$(st)" = idle ] && break; sleep 0.5; done
check "garbage answer: nothing shown, user told the model failed" '[ "$(st)" = idle ] && notes | grep -q "no usable translation"'
$U honyaku hide >/dev/null; fresh; notes >/dev/null
mode down; t0=$(date +%s); $U honyaku toggle >/dev/null
for _ in $(seq 300); do [ "$(st)" = idle ] && break; sleep 1; done; N=$(notes)
check "model down: overlay closes after $(( $(date +%s)-t0 ))s" '[ "$(st)" = idle ]'
check "model down: user notified" 'echo "$N" | grep -q "Translation failed"'
mode ok; $U honyaku toggle >/dev/null; check "recovers when the model is back" 'wait_state showing 120'; $U honyaku hide >/dev/null

echo "== T8 engine down"
fresh; $U systemctl --user stop honyaku-engine; notes >/dev/null; t0=$(date +%s)
$U honyaku toggle >/dev/null; for _ in $(seq 60); do [ "$(st)" = idle ] && break; sleep 0.5; done; N=$(notes)
check "engine down: notified within $(( $(date +%s)-t0 ))s" 'echo "$N" | grep -q "Translation failed"'
$U systemctl --user start honyaku-engine; sleep 12; $U honyaku toggle >/dev/null
check "engine back: translation works" 'wait_state showing 180'; $U honyaku hide >/dev/null

echo "== T9 robustness"
for _ in $(seq 20); do $U honyaku toggle >/dev/null & done; wait; sleep 3; $U honyaku hide >/dev/null
check "20 concurrent toggles: daemon alive and consistent" '[ "$(st)" = idle ]'
pid=$($U systemctl --user show honyaku -p MainPID --value); $U kill -9 "$pid"; sleep 5
check "killed daemon restarted by systemd" '[ "$(st)" = idle ] && [ "$($U systemctl --user show honyaku -p MainPID --value)" != "$pid" ]'
check "no tracebacks in the daemon log" '! $U journalctl --user -u honyaku -o cat | grep -q Traceback'

echo "== T10 second monitor at an offset, then scaled"
$U swaymsg -q 'create_output' ; $U swaymsg -q 'output HEADLESS-2 mode 1280x800 position 1600 200'
$U swaymsg -q '[app_id="test.viewer"] move to output HEADLESS-2'; $U swaymsg -q 'focus output HEADLESS-2'; sleep 1
G2=$(win); check "viewer now on monitor 2 ($G2)" '[ "${G2%%,*}" -ge 1600 ]'
shot m2_orig "$G2"; fresh; $U honyaku toggle >/dev/null; wait_state showing 120; shot m2_overlay "$G2"; $U honyaku hide >/dev/null
read -r dx dy r < <(best_offset "$OUT/m2_orig.png" "$OUT/m2_overlay.png")
check "overlay aligned on offset monitor (best $dx,$dy)" '[ "$dx $dy" = "0 0" ] && ! lt "$(rmse "$OUT/m2_orig.png" "$OUT/m2_overlay.png")" 0.002'
$U swaymsg -q 'output HEADLESS-2 scale 1.5'; sleep 1; G3=$(win)
shot sc_orig "$G3"; fresh; $U honyaku toggle >/dev/null; wait_state showing 120; shot sc_overlay "$G3"; $U honyaku hide >/dev/null
read -r dx dy r < <(best_offset "$OUT/sc_orig.png" "$OUT/sc_overlay.png")
check "overlay aligned on a 1.5x monitor (best $dx,$dy)" '[ "$dx $dy" = "0 0" ] && ! lt "$(rmse "$OUT/sc_orig.png" "$OUT/sc_overlay.png")" 0.002'
echo "   -- screens are independent"
fresh; $U swaymsg -q 'focus output HEADLESS-2'; $U honyaku toggle >/dev/null; wait_state showing 120
$U swaymsg -q 'focus output HEADLESS-1'
podman exec -d -u tester -e XDG_RUNTIME_DIR=/run/user/1000 -e WAYLAND_DISPLAY=wayland-1 -e GDK_DEBUG=no-portals -e GTK_A11Y=none $C python3 -I /opt/test/viewer.py >/dev/null
for _ in $(seq 40); do [ "$($U swaymsg -t get_tree -r | jq '[.. | objects | select(.app_id? == "test.viewer")] | length')" = 2 ] && break; sleep 0.25; done
$U honyaku toggle >/dev/null; sleep 0.3
check "translating monitor 1 leaves monitor 2's overlay" '$U honyaku status | grep -q "HEADLESS-2=showing"'
for _ in $(seq 240); do $U honyaku status | grep -q "HEADLESS-1=showing" && break; sleep 0.5; done
check "both monitors show translations at once" '$U honyaku status | grep -q "HEADLESS-1=showing, HEADLESS-2=showing"'
$U wtype -s 300 -k a; sleep 0.5
check "typing disturbs neither" '$U honyaku status | grep -q "HEADLESS-1=showing, HEADLESS-2=showing"'
$U sh -c 'echo "click 800 500" > /run/user/1000/vp.fifo'; sleep 1
check "clicking monitor 1's overlay hides only that one" '$U honyaku status | grep -q "showing.*HEADLESS-2=showing" && ! $U honyaku status | grep -q HEADLESS-1'
$U honyaku hide >/dev/null; podman exec $C sh -c 'pkill -n -f viewer.py'
$U swaymsg -q '[app_id="test.viewer"] move to output HEADLESS-2'; $U swaymsg -q 'focus output HEADLESS-2'
$U swaymsg -q 'output HEADLESS-2 scale 1 transform 90'; sleep 1; G4=$(win)
shot rot_orig "$G4"; fresh; $U honyaku toggle >/dev/null; wait_state showing 120; shot rot_overlay "$G4"; $U honyaku hide >/dev/null
read -r dx dy r < <(best_offset "$OUT/rot_orig.png" "$OUT/rot_overlay.png")
check "rotated (portrait) monitor: whole screen covered and aligned ($G4, best $dx,$dy)" '[ "$dx $dy" = "0 0" ] && [ "${G4##* }" = "800x1280" ]'
$U swaymsg -q 'output HEADLESS-2 transform normal'; $U swaymsg -q '[app_id="test.viewer"] move to output HEADLESS-1'; $U swaymsg -q 'focus output HEADLESS-1'; $U swaymsg -q 'output HEADLESS-2 unplug'; sleep 1

echo "== T11 region selection with slurp"
fresh; $U honyaku toggle region >/dev/null; sleep 1
$U sh -c 'printf "move 300 250\npress 300 250\nmove 700 600\nmove 900 750\nrelease 900 750\n" > /run/user/1000/vp.fifo'
check "dragged region translated" 'wait_state showing 120'
shot region_overlay "300,250 600x500"; $U honyaku hide >/dev/null; shot region_orig "300,250 600x500"
r=$(rmse "$OUT/region_orig.png" "$OUT/region_overlay.png"); check "region overlay covers the selection (RMSE vs page $r)" '! lt "$r" 0.002'
$U honyaku toggle region >/dev/null; sleep 1; $U wtype -s 300 -k Escape; sleep 1
check "Escape cancels selection" '[ "$(st)" = idle ] && ! $U pgrep -x slurp >/dev/null'

echo "== T12 GPU memory released after each page and when idle (TTL shortened to 20 s)"
$U sh -c 'mkdir -p ~/.config/systemd/user/honyaku-engine.service.d && printf "[Service]\nEnvironment=HONYAKU_MODELS_TTL=20\n" > ~/.config/systemd/user/honyaku-engine.service.d/ttl.conf'
$U systemctl --user daemon-reload; $U systemctl --user restart honyaku-engine; sleep 12; fresh
gpu() { $U nvidia-smi --query-compute-apps=used_memory --format=csv,noheader,nounits | awk '{s+=$1} END{print s+0}'; }
base=$(gpu); $U honyaku toggle >/dev/null; wait_state showing 120; $U honyaku hide >/dev/null; loaded=$(gpu); sleep 45; idle=$(gpu)
echo "      compute memory MiB: before $base, loaded $loaded, after 45 s idle $idle"
# The engine returns cached memory after every page, so little is left for the idle unload to free; what matters
# is that it holds little: about the CUDA context when idle, without a page's working memory after one.
check "engine returns working memory after a page (${loaded} MiB)" '[ $loaded -lt 2500 ]'
check "engine holds little GPU memory when idle (${idle} MiB)" '[ $idle -lt 1600 ]'
$U rm -rf /home/tester/.config/systemd/user/honyaku-engine.service.d; $U systemctl --user daemon-reload; $U systemctl --user restart honyaku-engine; sleep 12

echo "== T13 Hyprland accepts the bind syntax install.sh prints"
$U sh -c 'mkdir -p /tmp/hy && ~/.local/src/honyaku/install.sh --print-binds 2>/dev/null | grep "^hl.bind" > /tmp/hy/hyprland.lua; printf "local x = 1\n" >> /tmp/hy/hyprland.lua'
check "Hyprland --verify-config: printed binds are valid" '$U Hyprland --verify-config -c /tmp/hy/hyprland.lua 2>&1 | grep -q "config ok"'

if [ "${2:-}" = real ]; then
  echo "== T14 real model ($REAL_LLM_MODEL)"
  $U sh -c "printf '[llm]\nurl = \"$REAL_LLM_URL\"\nmodel = \"$REAL_LLM_MODEL\"\n' > ~/.config/honyaku/config.toml"
  $U systemctl --user restart honyaku; sleep 2; page ja_E06P02.jpg; fresh; G=$(win)
  for p in ja_E06P02.jpg ja_E06P03.jpg; do
    page $p; t0=$(date +%s); $U honyaku toggle >/dev/null
    if wait_state showing 300; then ok "real model: $p in $(( $(date +%s)-t0 ))s"; else bad "real model: $p $(notes)"; fi
    shot "real_${p%.jpg}" "$G"; $U honyaku hide >/dev/null
  done
  $U journalctl --user -u honyaku -o cat | grep '=>' | tail -25 > "$OUT/real_translations.txt"
fi

check "bubble detector installed and run on the page" bubbles_ran
echo "== $pass passed, $fail failed"
[ $fail -eq 0 ]
