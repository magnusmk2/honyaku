# Changelog

## 0.1.0 (2026-12-08)

First public release.

- `Super+Y` translates the focused screen, `Super+Shift+Y` a dragged region; the English is lettered in place over
  the original, with a faint amber edge and a "訳 EN" badge.
- Per-monitor overlays that never take the keyboard; cached screens re-show instantly.
- Proxy prompt with the page picture, the previous pages and a glossary; non-Japanese text left untouched.
- One-process engine host for manga-image-translator (3.2 to 3.9 s per screen on an RTX 5090).
- Small captures upscaled 2x before OCR; rotated monitors handled.
- `install.sh` (install and update, no sudo) and a CachyOS end-to-end test suite.
