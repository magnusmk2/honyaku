# honyaku (翻訳)

Press a key, and the Japanese on screen is replaced in place with natural English, lettered into the
speech bubbles like a scanlation. Built for manga on Hyprland, with local models only.

## How it works

1. `Super+Y` captures the active window (`Super+Shift+Y`: drag a region).
2. **Engine**: [manga-image-translator](https://github.com/zyddnys/manga-image-translator) on the local GPU
   finds the text, reads it (vertical Japanese too), erases it from the art (LaMa inpainting) and letters
   the English into the bubbles.
3. **Translation**: the engine's model requests go to honyaku's proxy (`127.0.0.1:5010`). The proxy throws away the
   engine's prompt and sends the model the page's lines all together, a downscaled screenshot (so it can see who is
   speaking and the mood), the last 3 pages with their translations, and your glossary.
   Text that isn't Japanese is sent back unchanged, so the engine leaves it alone.
4. The finished image is shown on a layer-shell surface exactly over the original. Click, scroll, any key or
   `Super+Y` again hides it. Pages are cached, so going back to a page is instant.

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
tests/container/                                # click test in a disposable sway desktop (see start.sh)
```

The container test uses a stand-in engine that returns the capture grayscaled with a red frame, so overlay
alignment can be checked pixel for pixel against the original.
