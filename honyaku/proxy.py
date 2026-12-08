"""The translator: the engine host sends a page's lines (with the lettering room each has), and this asks the model
with honyaku's prompt (page image, previous pages, glossary) and returns the translations."""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import core, localllm

log = logging.getLogger("honyaku.proxy")


class Session:
    """State shared with the overlay: the page being translated and recent pages."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.history = core.History(max_pages=int(cfg["translation"]["context_pages"]))
        self.image_url: str | None = None
        self.last_used = 0.0
        self.sent = 0         # Japanese lines sent / translated for the current capture (reset per capture)
        self.translated = 0
        self.json_ok = True   # False once the model server refuses response_format json_schema
        self.lock = threading.Lock()
        self.local = localllm.LocalModel(cfg.get("local", {}))

    def glossary(self) -> str:
        try:
            lines = Path(self.cfg["translation"]["glossary"]).expanduser().read_text().splitlines()
        except OSError:
            return ""
        return "\n".join(line for line in lines if line.strip() and not line.lstrip().startswith("#"))

    def idle_seconds(self) -> float:
        return time.time() - self.last_used

    def warm(self) -> None:
        """Ask for one token in the background so a model server that unloaded the model starts loading it."""
        def ping():
            try:
                self._chat([{"role": "user", "content": "ok"}], max_tokens=1)
            except Exception as e:  # only an optimisation
                log.debug("warm-up failed: %s", e)
        threading.Thread(target=ping, daemon=True, name="warm").start()

    def reset(self) -> None:
        with self.lock:
            self.history.clear()

    def translate(self, lines: list[str], room: list[int] | None = None) -> list[str | None]:
        """Translations for each line (None where there is nothing to translate or the model gave nothing)."""
        ids = [i for i, line in enumerate(lines) if core.has_japanese(line)]
        if not ids:
            return [None] * len(lines)
        with self.lock:
            if self.idle_seconds() / 60 > float(self.cfg["translation"]["reset_after_minutes"]):
                self.history.clear()
            history = core.History(self.history.max_pages, self.history.max_chars, list(self.history.pages))
            image = self.image_url if self.cfg["llm"].get("vision") else None
        rooms = {lines[i]: room[i] for i in ids if room and i < len(room) and room[i]}
        glossary = self.glossary()
        shares = core.split_lines(ids, int(self.cfg["llm"].get("parallel", 1)))
        got: dict[int, str] = {}
        if len(shares) == 1:
            got = self._translate_share(lines, ids, ids, history, glossary, rooms, image)
        else:  # busy page: the model server writes several shares at once (continuous batching)
            results: list[dict] = [{} for _ in shares]
            errors: list[Exception] = []

            def run(k: int, share: list[int]) -> None:
                try:
                    results[k] = self._translate_share(lines, share, ids, history, glossary, rooms, image)
                except Exception as e:
                    errors.append(e)
            threads = [threading.Thread(target=run, args=(k, sh)) for k, sh in enumerate(shares)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            if errors and not any(results):
                raise errors[0]
            for r in results:
                got.update(r)
        with self.lock:
            self.history.add(core.Page([lines[i] for i in ids], [got.get(i + 1, lines[i]) for i in ids]))
            self.last_used = time.time()
            self.sent += len(ids)
            self.translated += len(got)
        for i in ids:
            log.info("%s  =>  %s", lines[i], got.get(i + 1, "(untranslated)"))
        return [got.get(i + 1) for i in range(len(lines))]

    def _translate_share(self, lines, share, page, history, glossary, rooms, image) -> dict[int, str]:
        want = {i + 1 for i in share}
        got: dict[int, str] = {}
        for attempt_image in ([image, None] if image else [None]):
            msgs = core.build_messages(lines, share, history, glossary=glossary, room=rooms, page=page,
                                       honorifics=self.cfg["translation"]["honorifics"], image_url=attempt_image,
                                       json_answer=self.json_ok)
            got = {k: v for k, v in core.parse_reply(self._answer(msgs, share)).items() if k in want}
            if len(got) >= len(want):
                break
            log.warning("model answered %d of %d lines; retrying", len(got), len(want))
        return got

    def _answer(self, messages: list[dict], ids: list[int]) -> str:
        """Ask for a JSON answer held to a schema (grammar-constrained on llama.cpp); if the server refuses
        response_format, remember that and use numbered lines from then on."""
        if self.json_ok:
            fmt = {"type": "json_schema",
                   "json_schema": {"name": "translations", "strict": True, "schema": core.answer_schema(ids)}}
            try:
                return self._chat(messages, response_format=fmt)
            except urllib.error.HTTPError as e:
                if e.code not in (400, 422, 501):
                    raise
                log.warning("model server refused JSON answers (HTTP %d); using numbered lines", e.code)
                self.json_ok = False
                text = messages[0]["content"].replace(core.ANSWER_JSON, core.ANSWER_LINES)
                messages = [{**messages[0], "content": text}, *messages[1:]]
        return self._chat(messages)

    def _chat(self, messages: list[dict], max_tokens: int = 4096, response_format: dict | None = None) -> str:
        """Ask the local model when it is ready and no game is running, otherwise (or if it fails) the server."""
        if self.local.usable():
            msgs = messages if self.local.cfg.get("mmproj") else _without_images(messages)
            try:
                return self._post(self.local.url, "honyaku-local", "", msgs, max_tokens, response_format)
            except urllib.error.HTTPError as e:
                if e.code in (400, 422, 501) and response_format:
                    raise  # a format refusal: let _answer fall back to numbered lines
                self.local.failed(e)
            except OSError as e:
                self.local.failed(e)
        llm = self.cfg["llm"]
        if not llm.get("model"):
            raise RuntimeError("no model set: put [llm] url and model in ~/.config/honyaku/config.toml")
        return self._post(llm["url"], llm["model"], llm.get("api_key", ""), messages, max_tokens, response_format)

    def _post(self, url: str, model: str, api_key: str, messages: list[dict], max_tokens: int,
              response_format: dict | None) -> str:
        llm = self.cfg["llm"]
        body = {
            "model": model, "messages": messages, "temperature": float(llm["temperature"]),
            "max_tokens": max_tokens, "stream": False,
            "chat_template_kwargs": {"enable_thinking": False},  # thinking models: answer directly
        }
        if response_format:
            body["response_format"] = response_format
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = "Bearer " + api_key
        req = urllib.request.Request(url.rstrip("/") + "/chat/completions",
                                     json.dumps(body).encode(), headers)
        with urllib.request.urlopen(req, timeout=float(llm["timeout"])) as r:
            data = json.load(r)
        return data["choices"][0]["message"].get("content") or ""


def _without_images(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            c = "\n".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
            c = c.replace("The attached image is the current page, for context: speakers, expressions, situation.\n\n",
                          "")
        out.append({**m, "content": c})
    return out


def serve(session: Session, port: int) -> ThreadingHTTPServer:
    """POST /translate {"lines": [...], "room": [...]} -> {"translations": [... or null]}"""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

        def _send(self, code: int, obj: dict) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if self.path.rstrip("/") != "/translate":
                return self._send(404, {"error": "not found"})
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                out = session.translate([str(x) for x in req["lines"]], req.get("room"))
            except Exception as e:
                log.exception("translation failed")
                return self._send(502, {"error": str(e)})
            self._send(200, {"translations": out})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="translator").start()
    return server
