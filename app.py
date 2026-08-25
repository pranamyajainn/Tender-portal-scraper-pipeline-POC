"""
Goodwill tender discovery - demo web app.

    python3 app.py

Serves one page on localhost. Two modes:
  Replay  - streams a recorded real run at watchable pace (the default)
  Live    - hits the portal now, through tender_poc's verified fetch functions

Standard library only, apart from what tender_poc already needs.
No CAPTCHA is solved, bypassed or sent anywhere, in either mode.
"""

import json
import os
import sys
import threading
import warnings
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

warnings.filterwarnings("ignore")

import pipeline as P

HERE = os.path.dirname(os.path.abspath(__file__))
PORT_CHOICES = [7700, 7701, 7702, 7710, 8750]

_gen_lock = threading.Lock()
_generation = {"n": 0}


def next_generation():
    with _gen_lock:
        _generation["n"] += 1
        return _generation["n"]


def current_generation():
    with _gen_lock:
        return _generation["n"]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "GoodwillDemo"

    def log_message(self, *a):
        pass

    # ---------------- helpers ----------------

    def _send(self, code, body, ctype, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, default=str), "application/json; charset=utf-8")

    def _file(self, name, ctype):
        path = os.path.join(HERE, name)
        if not os.path.exists(path):
            self._send(404, "not found", "text/plain; charset=utf-8")
            return
        with open(path, "rb") as f:
            self._send(200, f.read(), ctype)

    # ---------------- routes ----------------

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            self._file("static/index.html", "text/html; charset=utf-8")
        elif u.path == "/api/config":
            self._json(self.config_payload())
        elif u.path == "/api/run":
            self.stream_run(q)
        else:
            self._send(404, "not found", "text/plain; charset=utf-8")

    def config_payload(self):
        snaps = P.list_snapshots()
        default = P.default_snapshot_file()
        label = None
        for s in snaps:
            if s["file"] == default:
                label = s["captured_at_display"]
        return {
            "values": P.VALUE_CHOICES,
            "days": P.DAYS_CHOICES,
            "categories": [{"id": k, "label": v["label"]}
                           for k, v in P.CATEGORY_GROUPS.items()],
            "sources": P.SOURCES,
            "defaults": P.DEFAULT_SETTINGS,
            "snapshots": snaps,
            "default_snapshot": default,
            "default_snapshot_label": label,
            "has_snapshot": bool(default),
        }

    # ---------------- the event stream ----------------

    def stream_run(self, q):
        mode = (q.get("mode", ["replay"])[0] or "replay").lower()
        if mode not in ("replay", "live"):
            mode = "replay"
        try:
            settings = json.loads(q.get("settings", ["{}"])[0])
        except ValueError:
            settings = {}
        settings = P.normalise_settings(settings)

        snapshot = None
        if mode == "replay":
            snapshot = P.load_snapshot(q.get("snapshot", [None])[0])
            if snapshot is None:
                self._json({"error": "no snapshot"}, 409)
                return

        my_gen = next_generation()

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()

        broken = {"yes": False}

        def push(payload):
            if broken["yes"]:
                return
            try:
                self.wfile.write(("data: %s\n\n" % json.dumps(payload, default=str))
                                 .encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ValueError, OSError):
                broken["yes"] = True

        def should_stop():
            return broken["yes"] or current_generation() != my_gen

        try:
            P.run(settings, mode=mode, snapshot=snapshot, emit=push,
                  should_stop=should_stop, detail_cap=P.DEMO_DETAIL_CAP)
        except Exception:
            push({"type": "run_error", "t": 0,
                  "message": "Something went wrong. Nothing on the portal was changed."})
        push({"type": "stream_end"})
        self.close_connection = True


def serve():
    if not P.default_snapshot_file():
        print("  note: no snapshot recorded yet - run  python3 capture.py  for replay mode.")
    httpd = None
    for port in PORT_CHOICES:
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if httpd is None:
        sys.exit("Could not open a local port. Close whatever is using 7700 and retry.")
    url = "http://localhost:%d" % httpd.server_address[1]
    print("")
    print("  Goodwill tender discovery demo")
    print("  %s" % url)
    print("  Ctrl-C to stop.")
    print("")
    sys.stdout.flush()
    try:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    except Exception:
        pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopped.")


if __name__ == "__main__":
    serve()
