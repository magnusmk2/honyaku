"""Stand-in for the engine: returns the captured image grayscaled with a red frame, after a delay.
If the overlay is misaligned, the shift is visible against the colour original underneath."""
import subprocess
import time
from http.server import BaseHTTPRequestHandler, HTTPServer


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        start = body.index(b"\x89PNG")
        end = body.index(b"IEND", start) + 8
        out = subprocess.run(["magick", "png:-", "-colorspace", "Gray", "-shave", "4x4", "-bordercolor", "red",
                              "-border", "4", "png:-"], input=body[start:end], capture_output=True, check=True).stdout
        time.sleep(2)
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)
        with open("/tmp/engine-calls", "a") as f:
            f.write("call\n")


HTTPServer(("127.0.0.1", 5003), H).serve_forever()
