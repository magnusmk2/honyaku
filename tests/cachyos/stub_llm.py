"""Scriptable OpenAI-compatible model server. Mode from /tmp/llm-mode:
ok (translate every line as "EN<n>"), drop (omit the last line once), down (HTTP 500), garbage (no numbered lines).
Every request is appended to /tmp/llm-requests.jsonl for inspection."""

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

dropped = False


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        global dropped
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with open("/tmp/llm-requests.jsonl", "a") as f:
            f.write(json.dumps(req) + "\n")
        try:
            with open("/tmp/llm-mode") as f:
                mode = f.read().strip()
        except OSError:
            mode = "ok"
        user = req["messages"][-1]["content"]
        text = user if isinstance(user, str) else "".join(p.get("text", "") for p in user)
        nums = re.findall(r"<\|(\d+)\|>", text.split("Translate these lines")[-1])
        if mode == "down":
            self.send_response(500)
            self.end_headers()
            return
        if mode == "drop" and not dropped and len(nums) > 1:
            nums, dropped = nums[:-1], True
        out = "I cannot do numbered lines." if mode == "garbage" else "\n".join(f"<|{n}|>EN{n}" for n in nums)
        body = json.dumps({"choices": [{"message": {"role": "assistant", "content": out}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


ThreadingHTTPServer(("127.0.0.1", 8099), H).serve_forever()
