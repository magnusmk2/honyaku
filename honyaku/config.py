"""Settings from ~/.config/honyaku/config.toml, with defaults."""
from __future__ import annotations

import os
import tomllib
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "honyaku"
PACKAGE_DIR = Path(__file__).resolve().parent

DEFAULTS = {
    "llm": {
        "url": "http://127.0.0.1:8080/v1",  # any OpenAI-compatible server
        "model": "",
        "api_key": "",
        "vision": True,          # send the page image so the model sees speakers and tone
        "find_missed": True,     # also ask the model to list the page's text, to catch lines the detector missed
        "find_size": 1024,       # longest side of the picture for that (its boxes are coarser at 768)
        "vision_size": 768,      # longest side of that image; larger costs prompt time (1280 px: +0.7 s)
        "temperature": 0.3,
        "parallel": 3,           # busy pages are split into up to this many requests at once; 1 = never
        "timeout": 180,
    },
    "translation": {
        "honorifics": "keep",    # keep | drop
        "context_pages": 3,
        "reset_after_minutes": 30,
        "glossary": str(CONFIG_DIR / "glossary.txt"),
        "memory": "~/.cache/honyaku/memory.json",   # remembered lines and names per series ("": not saved)
    },
    "engine": {
        "url": "http://127.0.0.1:5003",
        "config": str(PACKAGE_DIR / "engine-config.json"),
        "timeout": 240,
        "upscale_below": 1400,   # captures shorter than this (physical px) are upscaled 2x for better OCR; 0 = never
    },
    "local": {  # a model on this machine's GPU, used when free; [llm] is the fallback
        "enabled": False,
        "server": "/usr/bin/llama-server",   # Arch/CachyOS: llama-cpp + ggml-cuda
        "library_path": [],
        "model": "",             # GGUF file
        "mmproj": "",            # image encoder GGUF for models that can see the page (empty: text only)
        "port": 5020,
        "slots": 3,              # parallel requests (busy pages are split into this many shares)
        "context": 8192,         # per slot
        "idle_minutes": 10,      # stop and free the GPU after this long unused
        "needs_mb": 23000,       # free GPU memory to start it: Gemma 4 26B Q5 + encoder ~21.6 GB, + engine peaks
        "low_mb": 1000,          # idle and less than this free on the GPU: unload to make room
        "game_processes": [],    # extra process names that count as a game (Steam, Proton, Wine are built in)
    },
    "proxy": {"port": 5010},
    "overlay": {"cache_mb": 512},   # translated screens kept for instant re-show (raw pixels)
}


def load() -> dict:
    """Defaults updated with config.toml. A broken file is reported in cfg["error"] and the defaults are used, so
    the daemon still starts and can tell the user instead of crashing."""
    cfg = {k: dict(v) for k, v in DEFAULTS.items()}
    path = CONFIG_DIR / "config.toml"
    if path.exists():
        try:
            with open(path, "rb") as f:
                for section, values in tomllib.load(f).items():
                    cfg.setdefault(section, {}).update(values)
        except (tomllib.TOMLDecodeError, OSError, AttributeError) as e:
            cfg = {k: dict(v) for k, v in DEFAULTS.items()}
            cfg["error"] = f"{path}: {e}"
    return cfg
