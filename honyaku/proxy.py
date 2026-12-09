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

from . import core, localllm, memory

log = logging.getLogger("honyaku.proxy")


class Session:
    """State shared with the overlay: the page being translated and recent pages."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.histories: dict[str, core.History] = {}   # recent pages per series (what the window shows)
        self.history = self._history("")
        self.memory = memory.Memory(cfg["translation"].get("memory", "~/.cache/honyaku/memory.json"))
        self.last_used = 0.0
        self.sent = 0         # Japanese lines sent / translated for the current capture (reset per capture)
        self.translated = 0
        self.json_ok = True   # False once the model server refuses response_format json_schema
        self.lock = threading.Lock()
        self.local = localllm.LocalModel(cfg.get("local", {}))

    def _history(self, series: str) -> core.History:
        return self.histories.setdefault(series, core.History(max_pages=int(self.cfg["translation"]["context_pages"])))

    def glossary(self) -> str:
        try:
            lines = Path(self.cfg["translation"]["glossary"]).expanduser().read_text().splitlines()
        except OSError:
            return ""
        return "\n".join(line for line in lines if line.strip() and not line.lstrip().startswith("#"))

    def glossary_for(self, series: str) -> str:
        """The glossary, plus the names learned for this series (the glossary wins where both have a name)."""
        own = self.glossary()
        learned = [f"{jp} = {en}" for jp, en in self.memory.names(series).items() if jp not in own]
        return "\n".join(filter(None, [own, *learned]))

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
            for h in self.histories.values():
                h.clear()

    def translate(self, lines: list[str], room: list[int] | None = None, image: str | None = None,
                  bubbles: list[list[int]] | None = None, series: str = "",
                  use_memory: bool = True) -> list[core.Answer | None]:
        """An answer for each line (None where there is nothing to translate or the model gave nothing).
        image: the page as a data URL, for the model to see speakers and situation. series: what the window shows
        (its title): history, learned names and the translation memory are kept per series."""
        ids = [i for i, line in enumerate(lines) if core.has_japanese(line)]
        if not ids:
            return [None] * len(lines)
        with self.lock:
            self.history = self._history(series)
            if self.idle_seconds() / 60 > float(self.cfg["translation"]["reset_after_minutes"]):
                self.history.clear()
            history = core.History(self.history.max_pages, self.history.max_chars, list(self.history.pages))
        rooms = {lines[i]: room[i] for i in ids if room and i < len(room) and room[i]}
        own = self.glossary()   # memory entries are tied to the user's glossary (an edit translates again)
        glossary = self.glossary_for(series)
        # Lines translated before (a scroll, a page read again): from memory. Only new ones go to the model, which
        # still sees the whole page.
        got: dict[int, core.Answer] = {}
        for i in ids if use_memory else []:
            hit = self.memory.lookup(series, lines[i], own)
            if hit:
                got[i + 1] = core.Answer(hit[0], hit[1])
        todo = [i for i in ids if i + 1 not in got]
        if got:
            log.info("%d of %d line(s) from memory", len(got), len(ids))
        shares = core.split_lines(todo, int(self.cfg["llm"].get("parallel", 1))) if todo else []
        names: dict[str, str] = {}
        if len(shares) == 1:
            new, names = self._translate_share(lines, todo, ids, history, glossary, rooms, image, bubbles,
                                               use_memory)
            got.update(new)
        elif shares:  # busy page: the model server writes several shares at once (continuous batching)
            results: list[tuple[dict, dict]] = [({}, {}) for _ in shares]
            errors: list[Exception] = []

            def run(k: int, share: list[int]) -> None:
                try:
                    results[k] = self._translate_share(lines, share, ids, history, glossary, rooms, image, bubbles,
                                                       use_memory and k == 0)   # names: one share is enough
                except Exception as e:
                    errors.append(e)
            threads = [threading.Thread(target=run, args=(k, sh)) for k, sh in enumerate(shares)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            if errors and not any(r[0] for r in results):
                raise errors[0]
            for new, found in results:
                got.update(new)
                names.update(found)
        if use_memory:
            self.memory.add_names(series, names)
            self.memory.store(series, [(lines[i], got[i + 1].text, got[i + 1].kind) for i in todo
                                       if i + 1 in got and got[i + 1].text], own)
            threading.Thread(target=self.memory.save, daemon=True, name="memory").start()
        with self.lock:
            self.history.add(core.Page([lines[i] for i in ids],
                                       [got[i + 1].text if i + 1 in got and got[i + 1].text else lines[i]
                                        for i in ids]))
            self.last_used = time.time()
            self.sent += len(ids)
            self.translated += sum(1 for a in got.values() if a.text)
        for i in ids:
            a = got.get(i + 1)
            log.info("%s  =>  %s", lines[i], f"{a.text}  [{a.kind}]" if a and a.text else "(untranslated)")
        return [got[i + 1] if i + 1 in got and got[i + 1].text else None for i in range(len(lines))]

    def find(self, image: str) -> list:
        """The page's text as the model reads it, with rough boxes (see core.FIND_PROMPT)."""
        msgs = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": image}},
                                             {"type": "text", "text": core.FIND_PROMPT}]}]
        fmt = {"type": "json_schema", "json_schema": {"name": "texts", "strict": True, "schema": core.find_schema()}}
        # Short and greedy: the answer is usually empty or a few entries (10-150 tokens), and sampling sometimes
        # sent the model round a repeating list until the token limit (5.6 s, and OCR slowed beside it).
        return core.parse_found(self._chat(msgs, max_tokens=320, response_format=fmt, temperature=0.0))

    def _translate_share(self, lines, share, page, history, glossary, rooms, image,
                         bubbles=None, ask_names=False) -> tuple[dict[int, core.Answer], dict[str, str]]:
        want = {i + 1 for i in share}
        got: dict[int, core.Answer] = {}
        names: dict[str, str] = {}
        for attempt, attempt_image in enumerate([image, None]):   # the retry goes without the picture
            msgs = core.build_messages(lines, share, history, glossary=glossary, room=rooms, page=page,
                                       honorifics=self.cfg["translation"]["honorifics"], image_url=attempt_image,
                                       json_answer=self.json_ok, bubbles=bubbles, names=ask_names)
            reply = self._answer(msgs, share, ask_names)
            got = {k: v for k, v in core.parse_reply(reply).items() if k in want}
            names = core.parse_names(reply)
            if not got:
                log.warning("unreadable answer from the model: %r", reply[:300])
            shifted = core.misaligned(lines, got, bubbles)
            if len(got) >= len(want) and not shifted:
                break
            if attempt == 0:
                detail = "; ".join(f"{n}: {got[n].src!r} vs {lines[n - 1][:8]!r}" for n in shifted[:3])
                log.warning("model answered %d of %d lines, %d shifted (%s); retrying", len(got), len(want),
                            len(shifted), detail)
            else:  # still shifted: better untranslated than in the wrong place
                for n in shifted:
                    got.pop(n, None)
        return got, names

    def _answer(self, messages: list[dict], ids: list[int], names: bool = False) -> str:
        """Ask for a JSON answer held to a schema (grammar-constrained on llama.cpp); if the server refuses
        response_format, remember that and use numbered lines from then on."""
        if self.json_ok:
            fmt = {"type": "json_schema",
                   "json_schema": {"name": "translations", "strict": True, "schema": core.answer_schema(ids, names)}}
            try:
                return self._chat(messages, response_format=fmt)
            except urllib.error.HTTPError as e:
                if e.code not in (400, 422, 501):
                    raise
                log.warning("model server refused JSON answers (HTTP %d); using numbered lines", e.code)
                self.json_ok = False
                text = messages[0]["content"].replace("\n" + core.ANSWER_NAMES, "")
                text = text.replace(core.ANSWER_JSON, core.ANSWER_LINES)
                messages = [{**messages[0], "content": text}, *messages[1:]]
        return self._chat(messages)

    def _chat(self, messages: list[dict], max_tokens: int = 4096, response_format: dict | None = None,
              temperature: float | None = None) -> str:
        """Ask the local model when it is ready and no game is running, otherwise (or if it fails) the server."""
        if self.local.usable():
            msgs = messages if self.local.cfg.get("mmproj") else _without_images(messages)
            try:
                return self._post(self.local.url, "honyaku-local", "", msgs, max_tokens, response_format, temperature)
            except urllib.error.HTTPError as e:
                if e.code in (400, 422, 501) and response_format:
                    raise  # a format refusal: let _answer fall back to numbered lines
                self.local.failed(e)
            except OSError as e:
                self.local.failed(e)
        llm = self.cfg["llm"]
        if not llm.get("model"):
            raise RuntimeError("no model set: put [llm] url and model in ~/.config/honyaku/config.toml")
        return self._post(llm["url"], llm["model"], llm.get("api_key", ""), messages, max_tokens, response_format,
                          temperature)

    def _post(self, url: str, model: str, api_key: str, messages: list[dict], max_tokens: int,
              response_format: dict | None, temperature: float | None = None) -> str:
        llm = self.cfg["llm"]
        body = {
            "model": model, "messages": messages,
            "temperature": float(llm["temperature"]) if temperature is None else temperature,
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
            c = c.replace(core.IMAGE_NOTE + "\n\n", "")
        out.append({**m, "content": c})
    return out


def serve(session: Session, port: int) -> ThreadingHTTPServer:
    """POST /translate {"lines": [...], "room": [...], "image": data URL or null}
    -> {"translations": [... or null], "kinds": [speech|thought|narration|sfx|plain or null]}"""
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
            path = self.path.rstrip("/")
            if path not in ("/translate", "/find"):
                self._send(404, {"error": "not found"})
                return
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                if path == "/find":
                    self._send(200, {"texts": session.find(req["image"])})
                    return
                answers = session.translate([str(x) for x in req["lines"]], req.get("room"), req.get("image"),
                                            req.get("bubbles"), str(req.get("series") or ""),
                                            req.get("memory", True) is not False)
            except Exception as e:
                log.exception("translation failed")
                self._send(502, {"error": str(e)})
                return
            self._send(200, {"translations": [a.text if a else None for a in answers],
                             "kinds": [a.kind if a else None for a in answers]})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="translator").start()
    return server
