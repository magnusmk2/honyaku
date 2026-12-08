# honyaku (翻訳)

Press a key, and the Japanese on your screen is replaced in place with natural English, lettered into the speech
bubbles like a scanlation. Built for reading manga on Hyprland, with local models only: nothing leaves your machine
except requests to the model server you choose.

- **Whole-screen or region:** `Super+Y` translates the focused screen; `Super+Shift+Y` lets you drag a region.
- **Lettered in place:** the Japanese is erased from the art and the English is typeset into the bubbles, exactly
  over the original. A faint amber edge and a small "訳 EN" badge show that a translation is up.
- **Natural translation:** the model gets the whole page at once, a picture of it (so it can see who is speaking and
  the mood), the previous pages, and your glossary of names.
- **Out of your way:** each monitor is independent and overlays never take the keyboard. Click or scroll on one, or
  press `Super+Y` on that screen again, to hide it. Pages you have already translated come back instantly.

## Requirements

- Hyprland (Wayland, layer shell). Arch / CachyOS packages are listed below.
- An NVIDIA GPU is recommended for the engine (tested on an RTX 5090 with CUDA 13; about 4 GB of GPU memory while
  loaded, freed after 15 idle minutes). It also runs on the CPU, slowly.
- An OpenAI-compatible model server: llama.cpp / llama-swap, Ollama (`/v1`), LM Studio, vLLM and so on. A model that
  accepts images works best. Tested with Gemma 4 26B-A4B.

## Install

```sh
sudo pacman -S --needed uv git base-devel grim slurp libnotify gtk4 gtk4-layer-shell python-gobject
git clone https://github.com/magnusmk2/honyaku ~/.local/src/honyaku
~/.local/src/honyaku/install.sh
```

`install.sh` is safe to re-run (it is also the update path). It clones
[manga-image-translator](https://github.com/zyddnys/manga-image-translator) at a tested commit, builds its Python 3.13
environment with CUDA PyTorch, generates two systemd user services, links the `honyaku` command and writes a starter
config. It never uses sudo. Without an NVIDIA GPU, run it as
`HONYAKU_TORCH_INDEX=https://download.pytorch.org/whl/cpu ./install.sh`.

Then:

1. Set `[llm] url` and `model` in `~/.config/honyaku/config.toml`, and `systemctl --user restart honyaku`.
2. Add the keybinds: `install.sh --print-binds` prints them for a Lua config (`binds.lua`); for a hyprlang config use
   `bind = SUPER, Y, exec, ~/.local/bin/honyaku toggle monitor`. Use the full path: Hyprland may start commands
   with a `PATH` that does not include `~/.local/bin`.

The first translation downloads the engine's models (about 700 MB).

## Use

```
honyaku toggle [monitor|window|region]   # translate that screen/window/region, or hide it if shown
honyaku hide                             # hide every overlay
honyaku reset                            # new series: forget the previous pages and the cache
honyaku status
```

Add names and terms to `~/.config/honyaku/glossary.txt`, one per line (`いつき = Itsuki`); it is read on every page.

## Configuration

`~/.config/honyaku/config.toml` (defaults and comments in [`honyaku/config.py`](honyaku/config.py)):

| Setting | Default | |
|---|---|---|
| `[llm] url`, `model`, `api_key` | | the model server |
| `[llm] vision` | `true` | send a picture of the page with the text |
| `[llm] vision_size` | `768` | longest side of that picture (larger costs prompt time) |
| `[translation] honorifics` | `keep` | `keep` (-san, senpai) or `drop` (localize them) |
| `[translation] context_pages` | `3` | previous pages given as context |
| `[engine] upscale_below` | `1400` | captures shorter than this (px) are upscaled 2x before OCR |
| `[overlay] cache_mb` | `512` | translated screens kept for instant re-show |

Engine settings that differ from manga-image-translator's defaults are in
[`honyaku/engine-config.json`](honyaku/engine-config.json); for example `"ocr": {"ocr": "mocr"}` switches to
manga-ocr. Logs: `journalctl --user -u honyaku -f` shows every line and its translation; `-u honyaku-engine` the
engine.

## How it works

1. The daemon (`honyaku.service`, GTK 4 + gtk4-layer-shell) captures the screen with `grim`.
2. The engine host (`honyaku-engine.service`, [`honyaku/engine_host.py`](honyaku/engine_host.py)) runs
   manga-image-translator in one process on the GPU: text detection, OCR (vertical Japanese too), LaMa inpainting
   and lettering. It replaces upstream's server + worker pair, which cost about 2 s per 4K screen.
3. The engine's model requests go to honyaku's proxy (`127.0.0.1:5010`), which replaces the engine's prompt with
   its own: the page's lines together, the page picture, the previous pages and the glossary. Text that is not
   Japanese goes back unchanged, so the engine leaves it alone; if nothing was translated, nothing is shown.
4. The result is shown on a layer-shell surface exactly over the original.

Measured on an RTX 5090 with the model on a separate server: 3.2 s (1440p) to 3.9 s (4K) per screen in the engine,
of which about 1.7 s is the model writing the English.

## Tests

```sh
python3 -I scripts/check_project.py
python3 -m unittest tests/test_core.py
```

`tests/cachyos/` is an end-to-end suite in a clean CachyOS container: `install.sh` from a `git archive`, the real
engine on the GPU, the real systemd units, a scriptable model server for failure cases and optionally a real model
(62 checks: alignment, cache, dismissing, context, multiple and rotated monitors, failures, GPU memory release).
It needs rootless Podman and an NVIDIA driver; see [`tests/cachyos/start.sh`](tests/cachyos/start.sh) and
[`run_tests.sh`](tests/cachyos/run_tests.sh). The test pages are not included: it uses Pepper&Carrot episode 6
(David Revoy, CC-BY 4.0), Japanese pages 2-4 and English page 2, from peppercarrot.com. Real Hyprland cannot run
nested in a container, so its desktop is GPU-rendered headless sway with a `hyprctl` stand-in.

## Credits and licence

honyaku is licensed under the GNU General Public License v3.0 (see [LICENSE](LICENSE)). It builds on
[manga-image-translator](https://github.com/zyddnys/manga-image-translator) (GPL-3.0), which it downloads at install
time rather than bundling.
