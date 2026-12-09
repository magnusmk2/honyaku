"""A translation model on this machine's GPU, used when it is free, with the configured server as the fallback.

The local llama.cpp server runs only on demand (a transient systemd user unit, honyaku-llm) and stops after an idle
spell, or at once when a game starts: while a game runs the GPU belongs to the game and every request goes to the
server. The first request after a break goes to the server while the local model loads in the background.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from . import engine

log = logging.getLogger("honyaku.local")
UNIT = "honyaku-llm"


# ---- is a game running? -------------------------------------------------------------------------------------------

GAME_CLASS = re.compile(r"^(steam_app.*|gamescope)$")


def is_game(argv: list[str], extra: tuple[str, ...] = ()) -> bool:
    """Judged by the program being run (argv[0]), not by words anywhere in a command line: a shell or editor that
    merely mentions "proton" or ".exe" is not a game."""
    if not argv:
        return False
    prog = argv[0].replace("\\", "/")
    name = prog.rsplit("/", 1)[-1]
    if name in extra or name == "gamescope" or name.lower().endswith(".exe"):
        return True
    if name == "reaper" and "SteamLaunch" in argv:        # Steam's game launcher
        return True
    if name.startswith("wine"):                            # wine, wine64, wineserver, wine64-preloader
        return True
    return name.startswith("python") and len(argv) > 1 and argv[1].endswith("/proton")  # Proton's launcher


def game_windows(clients: list[dict]) -> list[str]:
    """Windows Hyprland treats as games (the same rules as the gaming workspace in the user's config)."""
    hits = []
    for c in clients:
        ws = (c.get("workspace") or {}).get("name", "")
        tags = " ".join(c.get("tags") or [])
        if (GAME_CLASS.match(c.get("class", "") or "") or ws == "gaming" or c.get("contentType") == "game"
                or "game" in tags):
            hits.append(c.get("class") or c.get("title") or "?")
    return hits


def game_processes(proc: str = "/proc", extra: tuple[str, ...] = ()) -> list[str]:
    """Running game processes: Steam's launcher, Proton/Wine, gamescope, or user-listed names."""
    hits = []
    me = os.getuid()
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        try:
            if os.stat(f"{proc}/{pid}").st_uid != me:
                continue
            raw = Path(f"{proc}/{pid}/cmdline").read_bytes()
        except OSError:
            continue
        argv = [a for a in raw.decode(errors="replace").split("\0") if a]
        if is_game(argv, extra):
            hits.append(argv[0].replace("\\", "/").rsplit("/", 1)[-1])
    return hits


def game_running(extra: tuple[str, ...] = ()) -> str | None:
    """What makes the GPU busy with a game, or None."""
    windows = game_windows(engine._hypr("clients", default=[]))
    if windows:
        return "window " + windows[0]
    procs = game_processes(extra=extra)
    return ("process " + procs[0]) if procs else None


def _unit_active() -> bool:
    return subprocess.run(["systemctl", "--user", "is-active", "--quiet", UNIT]).returncode == 0


def free_gpu_mb() -> int:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5).stdout
        return int(out.split()[0])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return 0


# ---- the local server ---------------------------------------------------------------------------------------------

class LocalModel:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.state = "stopped"      # stopped | starting | ready
        self.last_used = 0.0
        self.blocked: str | None = None   # why the local model may not run right now (a game), if anything
        self.lock = threading.Lock()
        if self.enabled:
            subprocess.run(["systemctl", "--user", "stop", UNIT], capture_output=True)  # left over from before
            threading.Thread(target=self._watch, daemon=True, name="local-watch").start()

    @property
    def enabled(self) -> bool:
        c = self.cfg
        return bool(c.get("enabled")) and Path(os.path.expanduser(c.get("model", ""))).exists()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{int(self.cfg.get('port', 5020))}/v1"

    def usable(self) -> bool:
        """Ready to translate now. Otherwise (and not blocked) it starts loading for the next request."""
        if not self.enabled or self.blocked:
            return False
        if self.state == "ready":
            self.last_used = time.time()
            return True
        self.start()
        return False

    def start(self) -> None:
        with self.lock:
            if self.state != "stopped" or self.blocked or not self.enabled:
                return
            need = int(self.cfg.get("needs_mb", 24000))
            free = free_gpu_mb()
            if free < need:
                log.info("local model not started: %d MB free on the GPU, needs %d", free, need)
                return
            self.state = "starting"
        threading.Thread(target=self._launch, daemon=True, name="local-start").start()

    def stop(self, reason: str) -> None:
        with self.lock:
            if self.state == "stopped":
                return
            self.state = "stopped"
        subprocess.run(["systemctl", "--user", "stop", UNIT], capture_output=True)
        log.info("local model stopped (%s)", reason)

    def failed(self, error: Exception) -> None:
        log.warning("local model failed (%s); using the server", error)
        self.stop("error")

    def _command(self) -> list[str]:
        c = self.cfg
        exe = os.path.expanduser(c["server"])
        port = str(int(c.get("port", 5020)))
        cmd = [exe, "--host", "127.0.0.1", "--port", port, "-m", os.path.expanduser(c["model"]),
               "--alias", "honyaku-local", "-ngl", "999", "--flash-attn", "on", "--jinja",
               "-np", str(int(c.get("slots", 3))), "-c", str(int(c.get("context", 8192)) * int(c.get("slots", 3)))]
        if c.get("mmproj"):
            cmd += ["--mmproj", os.path.expanduser(c["mmproj"])]
        return cmd

    def _launch(self) -> None:
        exe_dir = os.path.dirname(os.path.expanduser(self.cfg["server"]))
        libs = ":".join([exe_dir] + [os.path.expanduser(p) for p in self.cfg.get("library_path", [])])
        subprocess.run(["systemctl", "--user", "reset-failed", UNIT], capture_output=True)
        r = subprocess.run(["systemd-run", "--user", "--quiet", f"--unit={UNIT}", "--collect",
                            "--property=Description=honyaku local translation model",
                            f"--setenv=LD_LIBRARY_PATH={libs}", "--", *self._command()],
                           capture_output=True, text=True)
        if r.returncode != 0:
            log.warning("could not start the local model: %s", r.stderr.strip()[:300])
            with self.lock:
                self.state = "stopped"
            return
        t0 = time.time()
        while time.time() - t0 < 180:
            if self.state != "starting":
                return  # stopped meanwhile (a game started)
            try:
                with urllib.request.urlopen(self.url.rsplit("/v1", 1)[0] + "/health", timeout=2) as resp:
                    if resp.status == 200:
                        with self.lock:
                            if self.state == "starting":
                                self.state, self.last_used = "ready", time.time()
                        log.info("local model ready after %.1f s", time.time() - t0)
                        return
            except OSError:
                pass
            time.sleep(0.5)
        self.stop("did not become ready")

    def _watch(self) -> None:
        extra = tuple(self.cfg.get("game_processes", []))
        idle = float(self.cfg.get("idle_minutes", 10)) * 60
        while True:
            game = game_running(extra)
            if game != self.blocked:
                log.info("game %s: local model %s", game or "ended", "off" if game else "allowed again")
                self.blocked = game
            if self.state == "ready" and not _unit_active():
                with self.lock:
                    self.state = "stopped"   # it ended by itself (crash, out-of-memory kill, stopped by hand)
                log.warning("local model ended unexpectedly; it will start again when needed")
            if game:
                self.stop("game running: " + game)
            elif self.state == "ready" and time.time() - self.last_used > idle:
                self.stop("idle")
            elif (self.state == "ready" and time.time() - self.last_used > 30
                  and free_gpu_mb() < int(self.cfg.get("low_mb", 1000))):
                self.stop("GPU memory low")  # something else needs the memory: make room, use the server
            time.sleep(3)
