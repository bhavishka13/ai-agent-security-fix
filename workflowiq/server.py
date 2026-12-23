"""The WorkflowIQ web app: one page and a few JSON routes, using only Python's standard library.

Run it with:  python -m workflowiq
The page runs the analyzer and the Approval Desk (which uses the real assistant code).
Every outcome and decision is written to the Black Box Recorder (see blackbox.py).
It listens on this computer only (127.0.0.1).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit

from assistant import crm

from .analyzer import analyze
from .blackbox import Recorder, now
from .desk import Desk

HERE = Path(__file__).parent
DEFAULT_LOG = HERE / "data" / "audit_log.jsonl"
CUSTOMER = "nordvik-cold"  # the demo customer every proposed action is about
MAX_BODY = 100_000
MAX_NAME = 60
MAX_REASON = 300
AUDIT_PAGE = 200  # how many of the newest entries the page shows


def clean_text(value, limit: int, label: str) -> str:
    """Text typed by a person for the audit log: plain, one line, not too long."""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text.")
    value = value.strip()
    if len(value) > limit:
        raise ValueError(f"{label} is longer than {limit} characters.")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{label} must be one plain line.")
    return value


class App:
    """The one workflow on screen, its Approval Desk and the audit log."""

    def __init__(self, recorder: Recorder):
        self.lock = Lock()
        self.recorder = recorder
        self.desk = Desk(customer_id=CUSTOMER)
        self.report = None
        self.item_ids = {}

    def analyze(self, text: str) -> dict:
        with self.lock:
            self.desk = Desk(customer_id=CUSTOMER, recorder=self.recorder, run=uuid.uuid4().hex[:8])
            self.report = analyze(text, CUSTOMER, crm.ACCOUNTS[CUSTOMER]["contact"])
            self.item_ids = {}
            for step in self.report["steps"]:
                if step.proposal:
                    self.item_ids[step.number] = self.desk.submit(step.number, step.proposal).id
            return self.state()

    def decide(self, item_id: int, approve: bool, by: str = "", reason: str = "") -> dict:
        # Only a real JSON integer id and a real JSON true or false count. Text such as "2" or "false",
        # decimals, booleans, null, lists and objects are refused before anything is decided, run or
        # written to the audit log. (A bool is a kind of int in Python, so it is ruled out by name.)
        if not isinstance(item_id, int) or isinstance(item_id, bool):
            raise ValueError("id must be a whole number (a JSON integer).")
        if not isinstance(approve, bool):
            raise ValueError("approve must be true or false (a JSON Boolean).")
        by = clean_text(by, MAX_NAME, "The name") or "unidentified user"
        reason = clean_text(reason, MAX_REASON, "The reason")
        with self.lock:
            self.desk.decide(item_id, approve, by, reason)
            return self.state()

    def state(self) -> dict:
        if self.report is None:
            return {"steps": [], "totals": None, "items": []}
        steps = [{**asdict(step), "item_id": self.item_ids.get(step.number)} for step in self.report["steps"]]
        return {"steps": steps, "totals": self.report["totals"], "items": [asdict(item) for item in self.desk.items]}

    def audit(self) -> dict:
        """The newest entries (newest first) and whether the whole chain still checks out."""
        entries = self.recorder.entries()
        return {"total": len(entries), "entries": entries[::-1][:AUDIT_PAGE], "verification": self.recorder.verify()}

    def export(self, form: str) -> tuple[bytes, str, str]:
        """The audit log as (content, content type, file name). jsonl is the exact file, json adds the check."""
        if form == "jsonl":
            return self.recorder.raw(), "application/x-ndjson", "workflowiq-audit.jsonl"
        if form == "json":
            report = {"exported_at": now(), "verification": self.recorder.verify(), "entries": self.recorder.entries()}
            return json.dumps(report, indent=2).encode("utf-8"), "application/json", "workflowiq-audit.json"
        raise ValueError("Choose format=jsonl or format=json.")


class Handler(BaseHTTPRequestHandler):
    def send(self, status: int, body: bytes, content_type: str, filename: str | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status: int, data: dict):
        self.send(status, json.dumps(data).encode("utf-8"), "application/json")

    def do_GET(self):
        app = self.server.app
        url = urlsplit(self.path)
        if url.path == "/":
            self.send(200, (HERE / "static" / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/api/sample":
            self.send_json(200, {"text": (HERE / "sample_workflow.txt").read_text(encoding="utf-8")})
        elif url.path == "/api/state":
            self.send_json(200, app.state())
        elif url.path == "/api/audit":
            self.send_json(200, app.audit())
        elif url.path == "/api/audit/export":
            try:
                content, content_type, filename = app.export(parse_qs(url.query).get("format", ["jsonl"])[0])
            except ValueError as problem:
                return self.send_json(400, {"error": str(problem)})
            self.send(200, content, content_type, filename)
        else:
            self.send_json(404, {"error": "Not found."})

    def do_POST(self):
        app = self.server.app
        # Requiring JSON makes a browser ask first, so another website cannot post here.
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.send_json(415, {"error": "Send JSON."})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self.send_json(413, {"error": "That is too big."})
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/analyze":
                return self.send_json(200, app.analyze(str(data.get("text", ""))))
            if self.path == "/api/decide":
                return self.send_json(200, app.decide(data["id"], data["approve"], data.get("by", ""), data.get("reason", "")))
        except (ValueError, KeyError, TypeError) as problem:
            return self.send_json(400, {"error": str(problem)})
        self.send_json(404, {"error": "Not found."})

    def log_message(self, *args):
        pass  # keep the terminal quiet


def serve(port: int = 8000, log_path: Path | str | None = None) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.app = App(Recorder(log_path or DEFAULT_LOG))
    return server
