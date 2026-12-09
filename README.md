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
- Optional, with an NVIDIA GPU of about 24 GB or more: a local model on this machine (`install.sh --local`), used
  whenever the GPU is free, with the server as the fallback. It loads on demand, unloads after 10 idle minutes, and
  stays off the GPU while a game runs.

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

The first translation downloads the engine's models (about 700 MB); `install.sh` also fetches the bubble detector
(170 MB; `HONYAKU_NO_BUBBLES=1` skips it, and the engine works without it).

**Local model (optional):** `sudo pacman -S --needed llama-cpp ggml-cuda`, then `install.sh --local` downloads
Gemma 4 26B-A4B uncensored, Q5_K_M with its image encoder (about 21 GB), and enables `[local]` in the config. Chosen by benchmark
on real pages against an official human translation: it matched or beat the same model at Q8 on a server, and was
faster and more accurate than Sugoi 14B Ultra, Shisa V2.1 8B and VNTL 8B. On an RTX 5090 a 21-line page takes
2.8 s to translate (about 12 s on a llama-swap server running the model on Vulkan).

- It starts when you first translate (that page goes to the server while it loads, about 6 s) and stops after
  `idle_minutes` unused.
- A game stops it within seconds and keeps it off until the game ends; meanwhile everything goes to the server.
  Games are windows on Hyprland's `gaming` workspace rules (`steam_app*`, `gamescope`, content type "game"), Steam's
  launcher, Proton/Wine and gamescope processes, and any names in `[local] game_processes`.
- It is not started when less than `needs_mb` of GPU memory is free, and a failure falls back to the server.
- `honyaku status` shows its state: stopped, starting, ready, or blocked (and by what).

## Use

- **Translate:** press `Super+Y` on the screen with the Japanese. A "翻訳中… Translating" pill appears in its corner,
  then the English version of that screen replaces it (about 4 s; the first time after a break can take up to 20 s
  while models load). `Super+Shift+Y` instead lets you drag a box around just the part you want.
- **Hide:** click or scroll on the translation, or press `Super+Y` on that screen again. Typing and clicking on other
  screens leave it alone, so you can keep a translation up while you work elsewhere, and translate several screens.
- **Next page or after scrolling:** the overlay is a snapshot, so press `Super+Y` again. Every line translated is
  remembered (`~/.cache/honyaku/memory.json`), so after a scroll only the new bubbles go to the model, and a page
  you have read before comes back without it.
- **Series:** context, remembered lines and names are kept per series: what the window shows (its title, without
  the browser's name and page numbers). Names the model meets (`花京院 = Kakyoin`) are learned per series and used
  for its later pages, so they stay the same.
- **Names:** to set a name yourself, add it to `~/.config/honyaku/glossary.txt`, one per line (`いつき = Itsuki`).
  Your glossary wins over learned names, and editing it translates remembered lines again.
- Text that is not Japanese is left exactly as it is. If a screen has no Japanese, nothing is shown and a
  notification says so.

```
honyaku toggle [monitor|window|region]   # what the keybinds run: translate it, or hide it if shown
honyaku hide                             # hide every overlay
honyaku reset                            # forget the previous pages and the cache
honyaku forget                           # forget remembered lines and learned names
honyaku menu                             # the menu at the pointer (what Super+Alt+Y runs)
honyaku status                           # what each monitor is doing
```

### The menu (`Super+Alt+Y`)

A small menu opens at the pointer: press an item's number, use the arrows and Enter, or click; Esc or a click
elsewhere closes it.

1. Translate this screen
2. Translate the window here (the one under the pointer)
3. Translate a region
4. Translate the image here (browser): the image under the pointer, from its original file (needs the extension)
5. Translate copied image (full quality): right-click an image in the browser, *Copy image*, then this. The
   original is translated at full resolution and lettered exactly over where it is shown (found by matching it
   against the screen), so small text reads better than from a screenshot. Needs `wl-clipboard`.
6. Copy the Japanese / 7. Copy the translation: of what this screen shows
8. Show the original (hide the translation) · 9. New series: forget context

### Browser extension (Chrome, Chromium)

With it, right-click an image and choose **Translate image with honyaku**, or use *Translate the image here* in
honyaku's menu: the original image file (no screenshot) is translated and the translation put into the page itself,
so it scrolls and resizes with the page. The same again on a translated image shows the original. Everything stays on this machine: the extension talks only to honyaku (native messaging and
`127.0.0.1:5011`, with a token).

1. Run `install.sh` (it registers the extension's native-messaging host with Chrome/Chromium).
2. In Chrome open `chrome://extensions`, turn on *Developer mode*, click *Load unpacked* and pick
   `~/.local/src/honyaku/extension`.
3. Reload open tabs (or hover the image once after the first try). After updating honyaku, press the reload
   button on the extension's card in `chrome://extensions`.

## Configuration

`~/.config/honyaku/config.toml` (defaults and comments in [`honyaku/config.py`](honyaku/config.py)):

| Setting | Default | |
|---|---|---|
| `[llm] url`, `model`, `api_key` | | the model server |
| `[llm] vision` | `true` | send a picture of the page with the text |
| `[llm] vision_size` | `768` | longest side of that picture (made by the engine from the capture) |
| `[llm] find_missed` | `true` | look for text the detectors missed outside bubbles (decorative titles, rotated or curved text): the model is shown the page with the found text greyed out, and the detector searches again around anything it still sees. Needs `vision`. Runs only when the bubble detector sees unread text outside bubbles (always, without it); nothing when nothing is missing |
| `[llm] find_size` | `1024` | longest side of the picture for that search |
| `[llm] parallel` | `3` | busy pages are split into this many requests at once (needs a server with parallel slots; 1 = off) |
| `[translation] honorifics` | `keep` | `keep` (-san, senpai) or `drop` (localize them) |
| `[translation] context_pages` | `3` | previous pages given as context |
| `[engine] upscale_below` | `1400` | captures shorter than this (px) are upscaled 2x before OCR |
| `[overlay] cache_mb` | `512` | translated screens kept for instant re-show |
| `[local] enabled`, `model`, `mmproj` | off | the local model (set by `install.sh --local`) |
| `[local] idle_minutes` | `10` | free the GPU after this long unused |
| `[local] needs_mb` | `23000` | free GPU memory needed to start it (the model uses about 21.6 GB) |
| `[local] low_mb` | `1000` | when idle and less than this is free, unload it to make room |
| `[local] game_processes` | `[]` | extra process names that count as a game |

Engine settings that differ from manga-image-translator's defaults are in
[`honyaku/engine-config.json`](honyaku/engine-config.json); for example `"ocr": {"ocr": "mocr"}` switches to
manga-ocr. That file is read on every translation; changes to `config.toml` need `systemctl --user restart honyaku`.

## How it works

1. The daemon (`honyaku.service`, GTK 4 + gtk4-layer-shell) captures the screen with `grim`.
2. The engine host (`honyaku-engine.service`, [`honyaku/engine_host.py`](honyaku/engine_host.py)) runs
   manga-image-translator in one process on the GPU: text detection, OCR (vertical Japanese too) and LaMa
   inpainting. It replaces upstream's server + worker pair, which cost about 2 s per 4K screen. A second detector,
   [comic-text-and-bubble-detector](https://huggingface.co/ogkalu/comic-text-and-bubble-detector) (RT-DETR-v2,
   Apache-2.0, about 30 ms), finds speech bubbles and the text in them: bubble text the first detector missed is
   searched for again and read (hand-drawn lettering it cannot outline is taken from the box's ink).
3. Before translating, it finds the space each text may be lettered in ([`honyaku/layout.py`](honyaku/layout.py)):
   its bubble or caption box, or modest room over open art. Texts split from one block share a space, and spaces
   never overlap. It sends the lines and the room each has (in characters) to honyaku's translator
   (`127.0.0.1:5010`, in the daemon), which asks the model for JSON (grammar-constrained where the server supports
   it) with the page picture, the previous pages and the glossary. The picture has each line's number marked at
   its text, and the request says which lines share a bubble, so the model can tell speakers apart and keep each
   bubble's meaning in that bubble (after Lippmann et al., COLING 2025). For each line the model returns the first few
   characters of the Japanese (answers that land on the wrong line are caught and retried), the English, and the
   kind of text. Text that is not Japanese is left alone; if nothing was translated, nothing is shown.
   Where the bubble detector sees text outside bubbles that nothing read, the model is shown the page with every
   line found so far greyed out and asked for any Japanese text still visible; the detector searches again around
   what it reports (keeping only what OCR confirms), so stylised titles and rotated text are translated too.
4. The English is fitted into each space: the largest size at which it wraps inside the space's shape, sizes kept
   consistent across the page. Speech, thoughts and sound effects are lettered in a comic font; printed or interface
   text (notices, labels, dates, websites) and narration in a clean sans-serif (Noto Sans), with a fallback font for
   symbols.
5. The result is shown on a layer-shell surface exactly over the original.

Measured with `scripts/benchmark.py` on an RTX 5090 with the local model (median of warm runs, engine time):
0.9-1.0 s for a page or screen with a few texts, 1.5 s with 12 texts, 2.2 s for a busy 4K screen with 20 texts.
Run it yourself with `scripts/benchmark.py IMAGE...`; it prints the time of every stage.

To check reading accuracy, put test pages in `~/.local/share/honyaku/eval/` with a `.txt` beside each listing the
Japanese lines the page really contains, and run `scripts/evaluate.py`: it prints the share of those characters
read, the lines missed, and with `--verbose` what was read instead. `HONYAKU_EVAL_CONFIG` tries other engine
settings, e.g. `HONYAKU_EVAL_CONFIG='{"detector": {"detector": "ctd"}}'`. `scripts/make_eval_pages.py` makes test pages with
exactly known text in 22 display formats (web pages, app screens, game text boxes, subtitles, vertical text,
furigana, signage, a low-quality scan, low contrast, dense small text, and one page per typeface) into
`~/.local/share/honyaku/eval/formats`; score them with `scripts/evaluate.py ~/.local/share/honyaku/eval/formats`.

## Troubleshooting

| What you see | What to do |
|---|---|
| The keybind does nothing | Use the full path in the bind (`~/.local/bin/honyaku`): Hyprland may not have `~/.local/bin` on its `PATH`. `journalctl --user -u honyaku -f` logs a `command:` line for every press that arrives. |
| "The engine is not running yet" | It takes a few seconds to start after login. Check `systemctl --user status honyaku-engine`. |
| "no model set" or "Translation failed" with an HTTP error | Set `[llm] url` and `model` and check that the server answers: `curl <url>/models`. |
| "The model gave no usable translation" | The model did not answer in the numbered format. Try another model or lower `temperature`. |
| "No Japanese text found" | Nothing on that screen was read as Japanese. For very small text, zoom the page in or use `Super+Shift+Y` on it. |
| Small text misread | Text is enlarged before reading when the capture is under `upscale_below` px tall. Zooming the page in helps most; adding names to the glossary helps the model correct them. |
| The local model is never used | `honyaku status` says why: blocked by a game (and which), or stopped. If it never starts, `journalctl --user -u honyaku` logs "not started: N MB free"; lower `needs_mb` only if the model really fits. |
| The first translation is slow | The engine downloads (first time only) and loads its models, and the model server may be loading the model. Later pages are faster; models are freed after 15 idle minutes. |

Logs: `journalctl --user -u honyaku -f` (commands, every line and its translation, timings) and
`journalctl --user -u honyaku-engine -f` (the engine).

## Update and uninstall

Update: `git -C ~/.local/src/honyaku pull && ~/.local/src/honyaku/install.sh` (restarts the services; your config and
glossary are kept).

Uninstall:

```sh
systemctl --user disable --now honyaku honyaku-engine
rm ~/.config/systemd/user/honyaku.service ~/.config/systemd/user/honyaku-engine.service ~/.local/bin/honyaku
rm -rf ~/.local/src/honyaku ~/.local/src/manga-image-translator ~/.config/honyaku   # code, engine and models, settings
```

Then remove the two keybind lines from your Hyprland config.

## Tests

```sh
python3 -I scripts/check_project.py
python3 -m unittest tests/test_core.py tests/test_local.py
~/.local/src/manga-image-translator/.venv/bin/python -m unittest tests/test_layout.py   # needs numpy, OpenCV, freetype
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
