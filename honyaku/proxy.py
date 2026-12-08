"""OpenAI-compatible endpoint for the engine. It replaces the engine's prompt with ours
(page image, previous pages, glossary) and forwards the request to the real model."""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import core

log = logging.getLogger("honyaku.proxy")


class Session:
    """State shared with the overlay: the page being translated and recent pages."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        t = cfg["translation"]
        self.history = core.History(max_pages=int(t["context_pages"]))
        self.image_url: str | None = None
        self.last_used = 0.0
        self.sent = 0         # Japanese lines sent / translated for the current capture (reset per capture)
        self.translated = 0
        self.room: dict[str, int] = {}   # lettering space per source line, from the engine host (per capture)
        self.json_ok = True              # False once the model server refuses response_format json_schema
        self.lock = threading.Lock()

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

    def translate(self, prompt: str) -> str:
        lines = core.parse_queries(prompt)
        ids = [i for i, line in enumerate(lines) if core.has_japanese(line)]
        if not ids:
            return core.assemble(lines, {})
        llm = self.cfg["llm"]
        with self.lock:
            idle_min = (time.time() - self.last_used) / 60
            if idle_min > float(self.cfg["translation"]["reset_after_minutes"]):
                self.history.clear()
            history = core.History(self.history.max_pages, self.history.max_chars, list(self.history.pages))
            image = self.image_url if llm.get("vision") else None
        want = {i + 1 for i in ids}
        got: dict[int, str] = {}
        room = dict(self.room)
        for attempt_image in ([image, None] if image else [None]):
            msgs = core.build_messages(lines, ids, history, glossary=self.glossary(), room=room,
                                       honorifics=self.cfg["translation"]["honorifics"], image_url=attempt_image,
                                       json_answer=self.json_ok)
            got = {k: v for k, v in core.parse_reply(self._answer(msgs, ids)).items() if k in want}
            if len(got) >= len(want):
                break
            log.warning("model answered %d of %d lines; retrying", len(got), len(want))
        with self.lock:
            self.history.add(core.Page([lines[i] for i in ids], [got.get(i + 1, lines[i]) for i in ids]))
            self.last_used = time.time()
            self.sent += len(ids)
            self.translated += len(got)
        for i in ids:
            log.info("%s  =>  %s", lines[i], got.get(i + 1, "(untranslated)"))
        return core.assemble(lines, got)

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
        llm = self.cfg["llm"]
        if not llm.get("model"):
            raise RuntimeError("no model set: put [llm] url and model in ~/.config/honyaku/config.toml")
        body = {
            "model": llm["model"], "messages": messages, "temperature": float(llm["temperature"]),
            "max_tokens": max_tokens, "stream": False,
            "chat_template_kwargs": {"enable_thinking": False},  # thinking models: answer directly
        }
        if response_format:
            body["response_format"] = response_format
        headers = {"Content-Type": "application/json"}
        if llm.get("api_key"):
            headers["Authorization"] = "Bearer " + llm["api_key"]
        req = urllib.request.Request(llm["url"].rstrip("/") + "/chat/completions",
                                     json.dumps(body).encode(), headers)
        with urllib.request.urlopen(req, timeout=float(llm["timeout"])) as r:
            data = json.load(r)
        return data["choices"][0]["message"].get("content") or ""


def serve(session: Session, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

        def _send(self, code: int, obj: dict) -> None:
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.rstrip("/").endswith("/models"):
                self._send(200, {"object": "list", "data": [{"id": "honyaku", "object": "model"}]})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path.rstrip("/") == "/honyaku/room":  # from the engine host, before it asks for translations
                try:
                    room = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                    session.room = {str(k): int(v) for k, v in room.items()}
                except (ValueError, AttributeError) as e:
                    return self._send(400, {"error": str(e)})
                return self._send(200, {"ok": True})
            if not self.path.rstrip("/").endswith("/chat/completions"):
                return self._send(404, {"error": {"message": "not found"}})
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                user = [m for m in req.get("messages", []) if m.get("role") == "user"]
                content = user[-1]["content"] if user else ""
                if isinstance(content, list):
                    content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
                text = session.translate(content)
            except Exception as e:  # report to the engine, which retries and then gives up
                log.exception("translation failed")
                return self._send(502, {"error": {"message": str(e), "type": "upstream_error"}})
            self._send(200, {
                "id": "honyaku-%d" % time.time_ns(), "object": "chat.completion", "created": int(time.time()),
                "model": "honyaku",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            })

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="proxy").start()
    return server
