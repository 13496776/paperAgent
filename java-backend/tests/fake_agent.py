"""Disposable upstream for test_reliability_integration.py; never use in production."""
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeAgent(BaseHTTPRequestHandler):
    count = 0

    def do_POST(self):
        type(self).count += 1
        payload = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        response = json.dumps({"count": self.count, "trace_id": self.headers.get("X-Trace-Id"),
                               "body": payload.decode()}).encode()
        self.send_response(503 if "failure" in self.path else 200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if "slow" in self.path:
            time.sleep(2.5)
        try:
            self.wfile.write(response)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        response = json.dumps({"count": self.count, "trace_id": self.headers.get("X-Trace-Id")}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 18105), FakeAgent).serve_forever()
