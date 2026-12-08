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
        "temperature": 0.3,
        "timeout": 180,
    },
    "translation": {
        "honorifics": "keep",    # keep | drop
        "context_pages": 3,
        "reset_after_minutes": 30,
        "glossary": str(CONFIG_DIR / "glossary.txt"),
    },
    "engine": {
        "url": "http://127.0.0.1:5003",
        "config": str(PACKAGE_DIR / "engine-config.json"),
        "timeout": 240,
        "upscale_below": 1400,   # captures shorter than this (physical px) are upscaled 2x for better OCR; 0 = never
    },
    "proxy": {"port": 5010},
    "overlay": {"cache_pages": 40},
}


def load() -> dict:
    cfg = {k: dict(v) for k, v in DEFAULTS.items()}
    path = CONFIG_DIR / "config.toml"
    if path.exists():
        with open(path, "rb") as f:
            for section, values in tomllib.load(f).items():
                cfg.setdefault(section, {}).update(values)
    return cfg
