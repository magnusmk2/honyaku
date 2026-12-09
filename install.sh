#!/bin/sh
# Install or update honyaku for the current user. Safe to run again. Never uses sudo.
#   install.sh --print-binds   only print the Hyprland keybind lines
#   install.sh --local         also set up a local translation model on an NVIDIA GPU (needs llama-cpp + ggml-cuda;
#                              about 21 GB download)
#   HONYAKU_ENGINE_DIR   engine checkout (default ~/.local/src/manga-image-translator)
#   HONYAKU_TORCH_INDEX  PyTorch wheel index (default CUDA 13.0; use .../whl/cpu without an NVIDIA GPU)
#   HONYAKU_NO_BUBBLES=1 skip the bubble and text detector download (170 MB)
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
ENGINE=${HONYAKU_ENGINE_DIR:-$HOME/.local/src/manga-image-translator}
ENGINE_REPO=https://github.com/zyddnys/manga-image-translator
ENGINE_COMMIT=89d7a8ead7fc6f9b21236a6c51d3854ccfe0acbf   # tested 2026-12-08
TORCH_INDEX=${HONYAKU_TORCH_INDEX:-https://download.pytorch.org/whl/cu130}
UNITS=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
CONF=${XDG_CONFIG_HOME:-$HOME/.config}/honyaku
say() { printf '==> %s\n' "$*"; }

# Full path: Hyprland starts commands with a PATH that may not include ~/.local/bin.
print_binds() {
cat <<EOF2
hl.bind("SUPER + Y",         hl.dsp.exec_cmd("$HOME/.local/bin/honyaku toggle monitor"), { description = "Translate Japanese on the focused screen" })
hl.bind("SUPER + SHIFT + Y", hl.dsp.exec_cmd("$HOME/.local/bin/honyaku toggle region"), { description = "Translate a selected region" })
hl.bind("SUPER + ALT + Y",   hl.dsp.exec_cmd("$HOME/.local/bin/honyaku menu"), { description = "honyaku menu at the pointer" })
EOF2
}
if [ "${1:-}" = --print-binds ]; then print_binds; exit 0; fi
LOCAL=0; [ "${1:-}" = --local ] && LOCAL=1

# 1. System packages (CachyOS / Arch repositories)
missing=""
for c in python3 uv git gcc grim slurp hyprctl notify-send; do
    command -v "$c" >/dev/null 2>&1 || missing="$missing $c"
done
command -v wl-copy >/dev/null 2>&1 || say "optional: sudo pacman -S wl-clipboard (menu: copy text, translate a copied image)"
python3 -c 'import gi; gi.require_version("Gtk4LayerShell", "1.0"); gi.require_version("Gtk", "4.0")' 2>/dev/null \
    || missing="$missing gtk4-layer-shell/python-gobject"
if [ -n "$missing" ]; then
    echo "Missing:$missing" >&2
    echo "Install with: sudo pacman -S --needed uv git base-devel grim slurp libnotify gtk4 gtk4-layer-shell python-gobject" >&2
    exit 1
fi

# 2. Engine checkout at the tested commit
if [ ! -d "$ENGINE/.git" ]; then
    say "cloning engine into $ENGINE"
    mkdir -p "$(dirname "$ENGINE")"
    git clone -q "$ENGINE_REPO" "$ENGINE"
    git -C "$ENGINE" checkout -q "$ENGINE_COMMIT"
elif [ "$(git -C "$ENGINE" rev-parse HEAD)" != "$ENGINE_COMMIT" ]; then
    say "note: $ENGINE is at $(git -C "$ENGINE" rev-parse --short HEAD), tested with ${ENGINE_COMMIT%"${ENGINE_COMMIT#???????}"}; left as is"
fi

# 3. Engine Python environment
if [ ! -x "$ENGINE/.venv/bin/python" ]; then
    say "creating engine venv (Python 3.13)"
    uv venv -q -p 3.13 "$ENGINE/.venv"
fi
say "installing PyTorch from $TORCH_INDEX"
uv pip install -q -p "$ENGINE/.venv" torch==2.14.1 torchvision==0.29.1 --index-url "$TORCH_INDEX"
say "installing engine requirements"
req=$(mktemp)
# Upstream's extra index lacks the pinned rusty-manga-image-translator; PyPI has it (same author).
grep -v 'extra-index-url' "$ENGINE/requirements.txt" > "$req"
uv pip install -q -p "$ENGINE/.venv" -r "$req"
rm -f "$req"

# 4. Services, command, settings
mkdir -p "$UNITS" "$HOME/.local/bin" "$CONF"
for u in honyaku honyaku-engine; do
    rm -f "$UNITS/$u.service"   # may be an old symlink into the repo
    sed "s|@HONYAKU_DIR@|$HERE|g; s|@ENGINE_DIR@|$ENGINE|g" "$HERE/systemd/$u.service.in" > "$UNITS/$u.service"
done
ln -sf "$HERE/bin/honyaku" "$HOME/.local/bin/honyaku"
[ -e "$CONF/config.toml" ] || { cp "$HERE/config.example.toml" "$CONF/config.toml"; say "wrote $CONF/config.toml: set [llm] url and model"; }
[ -e "$CONF/glossary.txt" ] || cp "$HERE/glossary.example.txt" "$CONF/glossary.txt"

# 5. Bubble and text detector (ogkalu/comic-text-and-bubble-detector, Apache-2.0, 170 MB): finds bubble text the
#    engine's detector misses and which lines share a bubble. Optional: the engine works without it.
BUBBLES=$HOME/.local/share/honyaku/models/comic-text-and-bubble-detector
if [ "${HONYAKU_NO_BUBBLES:-0}" != 1 ]; then
    mkdir -p "$BUBBLES"
    for f in config.json preprocessor_config.json model.safetensors; do
        [ -s "$BUBBLES/$f" ] || { say "downloading bubble detector: $f"
            curl -fL -C - --progress-bar -o "$BUBBLES/$f" \
                "https://huggingface.co/ogkalu/comic-text-and-bubble-detector/resolve/main/$f" || say "skipped: $f"; }
    done
fi

# 6. Browser extension (extension/, loaded unpacked): register its native-messaging host with Chrome/Chromium.
EXT_ID=pkokkhkibhbaenebnpobifbebhmjokkh
for dir in "$HOME/.config/google-chrome" "$HOME/.config/chromium"; do
    [ -d "$dir" ] || continue
    mkdir -p "$dir/NativeMessagingHosts"
    cat > "$dir/NativeMessagingHosts/dev.local.honyaku.json" <<EOF2
{"name": "dev.local.honyaku", "description": "honyaku screen translator", "path": "$HERE/bin/honyaku-native-host",
 "type": "stdio", "allowed_origins": ["chrome-extension://$EXT_ID/"]}
EOF2
done

# 7. Optional: a local translation model (llama.cpp with CUDA + Gemma 4 26B-A4B), used when the GPU is free
if [ "$LOCAL" = 1 ]; then
    if ! command -v llama-server >/dev/null 2>&1 || ! pacman -Q ggml-cuda >/dev/null 2>&1; then
        echo "The local model needs llama.cpp with CUDA: sudo pacman -S --needed llama-cpp ggml-cuda" >&2
        exit 1
    fi
    MODELS=$HOME/.local/share/honyaku/models
    HF=https://huggingface.co/llmfan46/gemma-4-26B-A4B-it-ultra-uncensored-heretic-GGUF/resolve/main
    mkdir -p "$MODELS"
    for f in gemma-4-26B-A4B-it-ultra-uncensored-heretic-Q5_K_M.gguf gemma-4-26B-A4B-it-mmproj-BF16.gguf; do
        [ -s "$MODELS/$f" ] || { say "downloading $f"; curl -fL -C - --progress-bar -o "$MODELS/$f" "$HF/$f"; }
    done
    if ! grep -q '^\[local\]' "$CONF/config.toml"; then
        cat >> "$CONF/config.toml" <<EOF2

[local]
enabled = true
model = "$MODELS/gemma-4-26B-A4B-it-ultra-uncensored-heretic-Q5_K_M.gguf"
mmproj = "$MODELS/gemma-4-26B-A4B-it-mmproj-BF16.gguf"
EOF2
    fi
    say "local model ready to use: it loads on demand and stays off the GPU while a game runs"
fi

if systemctl --user show-environment >/dev/null 2>&1; then
    systemctl --user daemon-reload
    systemctl --user enable -q honyaku honyaku-engine
    systemctl --user restart honyaku-engine honyaku
    say "services enabled and (re)started"
else
    say "no systemd user manager: start later with  systemctl --user enable --now honyaku honyaku-engine"
fi

say "done. Hyprland binds (Lua config), e.g. in binds.lua:"
print_binds
echo "   (hyprlang config: bind = SUPER, Y, exec, $HOME/.local/bin/honyaku toggle monitor"
echo "                      bind = SUPER ALT, Y, exec, $HOME/.local/bin/honyaku menu)"
echo "The first translation downloads the engine's models (about 700 MB)."
