"""The WorkflowIQ web app: one page and a few JSON routes, using only Python's standard library.

Run it with:  python -m workflowiq
The page runs the analyzer and the Approval Desk (which uses the real assistant code).
It listens on this computer only (127.0.0.1).
"""

from __future__ import annotations

import json
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock

from assistant import crm

from .analyzer import analyze
from .desk import Desk

HERE = Path(__file__).parent
CUSTOMER = "nordvik-cold"  # the demo customer every proposed action is about
MAX_BODY = 100_000


class App:
    """The one workflow on screen and its Approval Desk."""

    def __init__(self):
        self.lock = Lock()
        self.desk = Desk(customer_id=CUSTOMER)
        self.report = None
        self.item_ids = {}

    def analyze(self, text: str) -> dict:
        with self.lock:
            self.desk = Desk(customer_id=CUSTOMER)
            self.report = analyze(text, CUSTOMER, crm.ACCOUNTS[CUSTOMER]["contact"])
            self.item_ids = {}
            for step in self.report["steps"]:
                if step.proposal:
                    self.item_ids[step.number] = self.desk.submit(step.number, step.proposal).id
            return self.state()

    def decide(self, item_id: int, approve: bool) -> dict:
        with self.lock:
            self.desk.decide(item_id, approve)
            return self.state()

    def state(self) -> dict:
        if self.report is None:
            return {"steps": [], "totals": None, "items": []}
        steps = [{**asdict(step), "item_id": self.item_ids.get(step.number)} for step in self.report["steps"]]
        return {"steps": steps, "totals": self.report["totals"], "items": [asdict(item) for item in self.desk.items]}


APP = App()


class Handler(BaseHTTPRequestHandler):
    def send(self, status: int, body: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status: int, data: dict):
        self.send(status, json.dumps(data).encode("utf-8"), "application/json")

    def do_GET(self):
        if self.path == "/":
            self.send(200, (HERE / "static" / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/sample":
            self.send_json(200, {"text": (HERE / "sample_workflow.txt").read_text(encoding="utf-8")})
        elif self.path == "/api/state":
            self.send_json(200, APP.state())
        else:
            self.send_json(404, {"error": "Not found."})

    def do_POST(self):
        # Requiring JSON makes a browser ask first, so another website cannot post here.
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.send_json(415, {"error": "Send JSON."})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self.send_json(413, {"error": "That is too big."})
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/analyze":
                return self.send_json(200, APP.analyze(str(data.get("text", ""))))
            if self.path == "/api/decide":
                return self.send_json(200, APP.decide(int(data["id"]), bool(data["approve"])))
        except (ValueError, KeyError, TypeError) as problem:
            return self.send_json(400, {"error": str(problem)})
        self.send_json(404, {"error": "Not found."})

    def log_message(self, *args):
        pass  # keep the terminal quiet


def serve(port: int = 8000) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
