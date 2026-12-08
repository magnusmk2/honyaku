# honyaku (翻訳)

Press a key, and the Japanese on screen is replaced in place with natural English, lettered into the
speech bubbles like a scanlation. Built for manga on Hyprland, with local models only.

## How it works

1. `Super+Y` captures the whole focused screen (`Super+Shift+Y`: drag a region).
2. **Engine**: [manga-image-translator](https://github.com/zyddnys/manga-image-translator) on the local GPU
   finds the text, reads it (vertical Japanese too), erases it from the art (LaMa inpainting) and letters
   the English into the bubbles.
3. **Translation**: the engine's model requests go to honyaku's proxy (`127.0.0.1:5010`). The proxy throws away the
   engine's prompt and sends the model the page's lines all together, a downscaled screenshot (so it can see who is
   speaking and the mood), the last 3 pages with their translations, and your glossary.
   Text that isn't Japanese is sent back unchanged, so the engine leaves it alone.
4. The finished image is shown on a layer-shell surface exactly over the original. Click, scroll, any key or
   `Super+Y` again hides it. Pages are cached, so going back to a page is instant.

## Install

```
sudo pacman -S --needed uv git base-devel grim slurp libnotify gtk4 gtk4-layer-shell python-gobject
./install.sh                 # engine at a tested commit, venv, user services, settings; safe to re-run
./install.sh --print-binds   # the Hyprland keybind lines
```
Then set `[llm] url` and `model` in `~/.config/honyaku/config.toml`. Without an NVIDIA GPU use
`HONYAKU_TORCH_INDEX=https://download.pytorch.org/whl/cpu ./install.sh` (slow).

## Commands

```
honyaku toggle [window|monitor|region]   # translate, or hide if shown
honyaku hide | reset | status            # reset forgets context pages and cache (new series)
```

## Files

| What | Where |
|---|---|
| Settings (model, vision, honorifics, context) | `~/.config/honyaku/config.toml` (defaults in `honyaku/config.py`) |
| Glossary: names and terms, `キャロット = Carrot` | `~/.config/honyaku/glossary.txt` (read on every page) |
| Engine settings (detector, OCR, inpainting, renderer) | `honyaku/engine-config.json` |
| Services | `systemd/honyaku.service` (overlay + proxy), `systemd/honyaku-engine.service` (engine), linked into `~/.config/systemd/user/` |
| Engine checkout and venv | `~/.local/src/manga-image-translator` (`.venv`, Python 3.13, torch cu130) |

Logs: `journalctl --user -u honyaku -f` shows every line and its translation; `-u honyaku-engine` for the engine.

## Tests

```
python3 -m unittest tests/test_core.py          # prompt, parsing and context rules
uvx ruff check --select E,F,W,B --line-length 120 honyaku tests bin/honyaku
tests/container/      # quick click test: sway desktop, stand-in engine (capture grayscaled + red frame)
tests/cachyos/        # end-to-end: clean CachyOS image, install.sh, real engine on the GPU, real units
```

End-to-end (rootless Podman, NVIDIA userspace matching the host driver):
```
cd tests/cachyos
podman build -t honyaku-cachyos-base --build-arg NVIDIA_VERSION=$(pacman -Q nvidia-utils | awk '{print $2}') -f Containerfile.base .
git -C ../.. archive -o tests/cachyos/honyaku.tar HEAD && podman build -t honyaku-cachyos -f Containerfile .
./start.sh SAMPLES_DIR          # pages: ja_E06P02-04.jpg, en_E06P02.jpg (Pepper&Carrot ep. 6, CC-BY)
./sync.sh                       # optional: apply the working tree via install.sh
./run_tests.sh OUT_DIR [real]   # real: REAL_LLM_URL / REAL_LLM_MODEL
```
Real Hyprland cannot run here (nested, aquamarine finds no allocator), so the desktop is GPU-rendered headless
sway with a `hyprctl` stand-in; Hyprland itself only validates the keybind syntax.
