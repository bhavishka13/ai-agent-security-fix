"""The WorkflowIQ web app: one page and a few JSON routes, using only Python's standard library.

Run it with:  python -m workflowiq   (add --users users.json to require logins, see auth.py)
The page runs the analyzer and the Approval Desk (which uses the real assistant code).
Every outcome and decision is written to the Black Box Recorder (see blackbox.py).
It listens on this computer only (127.0.0.1), and refuses any request whose Host or Origin is not this server.
"""

from __future__ import annotations

import json
import re
import secrets
import time
import uuid
from collections import deque
from dataclasses import asdict
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import RLock
from urllib.parse import parse_qs, urlsplit

from assistant import crm
from assistant.ledger import DiscountLedger

from .analyzer import analyze
from .auth import ROLES, Auth, Throttled, is_reserved
from .blackbox import AuditError, Recorder, now
from .desk import Desk, StaleDecision

HERE = Path(__file__).parent
DEFAULT_LOG = HERE / "data" / "audit_log.jsonl"
CUSTOMER = "nordvik-cold"  # the demo customer every proposed action is about
MAX_BODY = 100_000
MAX_NAME = 60
MAX_REASON = 300
AUDIT_PAGE = 200  # how many of the newest entries the page shows
MAX_ANALYSES_PER_MINUTE = 20
COOKIE = "wfiq_session"


class ApiError(Exception):
    """A problem to tell the caller about. The message is ours and safe to show."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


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

    def __init__(self, recorder: Recorder, auth: Auth | None = None):
        self.lock = RLock()
        self.recorder = recorder
        self.auth = auth
        self.ledger = DiscountLedger.from_entries(recorder.entries())  # shared by every workflow run
        self.desk = Desk(customer_id=CUSTOMER, ledger=self.ledger)
        self.report = None
        self.item_ids = {}
        self.run_owner = None  # who started the workflow on screen (when logins are on)
        self.analysis_times: deque = deque()

    def analyze(self, text, user: dict | None = None) -> dict:
        if not isinstance(text, str):
            raise ApiError(400, "text must be text.")
        with self.lock:
            moment = time.monotonic()
            while self.analysis_times and moment - self.analysis_times[0] > 60:
                self.analysis_times.popleft()
            if len(self.analysis_times) >= MAX_ANALYSES_PER_MINUTE:
                raise ApiError(429, "Too many analyses. Wait a minute and try again.")
            report = analyze(text, CUSTOMER, crm.ACCOUNTS[CUSTOMER]["contact"])
            steps = [step for step in report["steps"] if step.proposal]  # the analyzer reads at most 40 steps
            self.analysis_times.append(moment)
            self.desk = Desk(customer_id=CUSTOMER, recorder=self.recorder, run=uuid.uuid4().hex[:8], ledger=self.ledger)
            self.report = report
            self.run_owner = user["name"] if user else None
            self.item_ids = {}
            for step in steps:
                self.item_ids[step.number] = self.desk.submit(step.number, step.proposal).id
            return self.state()

    def decide(self, item_id, approve, ref, by="", reason="", user: dict | None = None) -> dict:
        # Only a real JSON integer id and a real JSON true or false count. Text such as "2" or "false",
        # decimals, booleans, null, lists and objects are refused before anything is decided, run or
        # written to the audit log. (A bool is a kind of int in Python, so it is ruled out by name.)
        if not isinstance(item_id, int) or isinstance(item_id, bool):
            raise ApiError(400, "id must be a whole number (a JSON integer).")
        if not isinstance(approve, bool):
            raise ApiError(400, "approve must be true or false (a JSON Boolean).")
        try:
            if user is not None:
                by = user["label"]  # who decided comes from the login, not from anything typed
            else:
                by = clean_text(by, MAX_NAME, "The name") or "unidentified user"
                if is_reserved(by):
                    raise ValueError("That name is reserved for the system. Use your own name.")
            reason = clean_text(reason, MAX_REASON, "The reason")
        except ValueError as problem:
            raise ApiError(400, str(problem)) from None
        with self.lock:
            if user is not None and self.run_owner == user["name"]:
                raise ApiError(403, "Separation of duties: you started this workflow, so someone else must decide it.")
            if not any(i.id == item_id and i.status == "pending" for i in self.desk.items):
                raise ApiError(400, "That item is not waiting for a decision.")
            if not isinstance(ref, str) or not 8 <= len(ref) <= 64:
                raise ApiError(400, "ref must be the reference shown for this item.")
            try:
                self.desk.decide(item_id, approve, by, reason, ref)
            except StaleDecision as problem:
                raise ApiError(409, str(problem)) from None
            except ValueError as problem:
                raise ApiError(400, str(problem)) from None
            return self.state()

    def state(self) -> dict:
        with self.lock:
            if self.report is None:
                return {"steps": [], "totals": None, "items": []}
            steps = [{**asdict(step), "item_id": self.item_ids.get(step.number)} for step in self.report["steps"]]
            return {"steps": steps, "totals": self.report["totals"], "items": [asdict(item) for item in self.desk.items]}

    def audit(self) -> dict:
        """The newest entries (newest first), whether the whole chain still checks out, and held items nobody ever decided."""
        with self.lock:
            entries = self.recorder.entries()
            decided = {(e["run"], e["item"]) for e in entries if e["event"] in ("approved", "denied", "failed")}
            unresolved = [e for e in entries if e["event"] == "held" and e["run"] != self.desk.run
                          and (e["run"], e["item"]) not in decided]
            return {"total": len(entries), "entries": entries[::-1][:AUDIT_PAGE], "verification": self.recorder.verify(),
                    "unresolved": unresolved[-AUDIT_PAGE:]}

    def export(self, form: str) -> tuple[bytes, str, str]:
        """The audit log as (content, content type, file name). jsonl is the exact file, json adds the check."""
        if form == "jsonl":
            return self.recorder.raw(), "application/x-ndjson", "workflowiq-audit.jsonl"
        if form == "json":
            report = {"exported_at": now(), "verification": self.recorder.verify(), "entries": self.recorder.entries()}
            return json.dumps(report, indent=2).encode("utf-8"), "application/json", "workflowiq-audit.json"
        raise ApiError(400, "Choose format=jsonl or format=json.")


class Handler(BaseHTTPRequestHandler):
    timeout = 10  # seconds a client may stay silent before the connection is dropped
    server_version = "WorkflowIQ"
    sys_version = ""

    def version_string(self):
        return self.server_version

    # ---- replies -------------------------------------------------------------------------

    def send(self, status: int, body: bytes, content_type: str, filename: str | None = None,
             nonce: str | None = None, headers: tuple = ()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        script = f"'nonce-{nonce}'" if nonce else "'none'"
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; script-src {script}; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status: int, data: dict, headers: tuple = ()):
        self.send(status, json.dumps(data).encode("utf-8"), "application/json", headers=headers)

    def _guard(self, work):
        """Run one request. Whatever goes wrong, the caller gets a short plain answer and the server carries on."""
        try:
            self._check_host_and_origin()
            work()
        except ApiError as problem:
            self._fail(problem.status, problem.message)
        except AuditError:
            self._fail(503, "The audit log is unavailable, so nothing was done.")
        except (TimeoutError, ConnectionError):
            self.close_connection = True
        except Exception:
            self._fail(500, "Something went wrong.")

    def _fail(self, status: int, message: str):
        self.close_connection = True
        try:
            self.send_json(status, {"error": message})
        except OSError:
            pass

    # ---- who is asking ---------------------------------------------------------------------

    def _check_host_and_origin(self):
        """Only this server's own address is accepted, so a rebound DNS name or another site cannot use it."""
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host", "").lower() not in allowed:
            raise ApiError(403, "That host name is not allowed.")
        origin = self.headers.get("Origin")
        if origin is not None and origin.lower() not in {f"http://{host}" for host in allowed}:
            raise ApiError(403, "That origin is not allowed.")

    def _token(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            return None
        return cookie[COOKIE].value if COOKIE in cookie else None

    def _require(self, roles, csrf: bool = False):
        """The logged-in user (None when logins are off). Refuses a missing login, the wrong role or a missing CSRF token."""
        auth = self.server.app.auth
        if auth is None:
            return None
        session = auth.session(self._token())
        if session is None:
            raise ApiError(401, "Log in first.")
        if not set(roles) & set(session["user"]["roles"]):
            raise ApiError(403, "Your role does not allow that.")
        if csrf and not secrets.compare_digest(self.headers.get("X-CSRF-Token", ""), session["csrf"]):
            raise ApiError(403, "The CSRF token is missing or wrong.")
        return session["user"]

    # ---- routes ----------------------------------------------------------------------------

    def do_GET(self):
        self._guard(self._get)

    def do_POST(self):
        self._guard(self._post)

    def _get(self):
        app = self.server.app
        url = urlsplit(self.path)
        if url.path == "/":
            nonce = secrets.token_urlsafe(16)
            page = (HERE / "static" / "index.html").read_bytes().replace(b"<script>", f'<script nonce="{nonce}">'.encode())
            self.send(200, page, "text/html; charset=utf-8", nonce=nonce)
        elif url.path == "/api/sample":
            self.send_json(200, {"text": (HERE / "sample_workflow.txt").read_text(encoding="utf-8")})
        elif url.path == "/api/state":
            self._require(ROLES)
            self.send_json(200, app.state())
        elif url.path == "/api/audit":
            self._require(("auditor", "manager"))
            self.send_json(200, app.audit())
        elif url.path == "/api/audit/export":
            self._require(("auditor", "manager"))
            content, content_type, filename = app.export(parse_qs(url.query).get("format", ["jsonl"])[0])
            self.send(200, content, content_type, filename)
        else:
            self.send_json(404, {"error": "Not found."})

    def _body(self) -> dict:
        raw = self.headers.get("Content-Length")
        if raw is None:
            length = 0
        elif re.fullmatch(r"[0-9]{1,12}", raw):
            length = int(raw)
        else:
            raise ApiError(400, "Content-Length is not valid.")
        if length > MAX_BODY:
            if length <= 1_000_000:
                self.rfile.read(length)  # read it so the caller gets the answer instead of a reset connection
            raise ApiError(413, "That is too big.")
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, RecursionError):
            raise ApiError(400, "That is not valid JSON.") from None
        if not isinstance(data, dict):
            raise ApiError(400, "Send a JSON object.")
        return data

    def _post(self):
        app = self.server.app
        # Requiring JSON makes a browser ask first, so another website cannot post here.
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            raise ApiError(415, "Send JSON.")
        path = urlsplit(self.path).path
        roles = {"/api/analyze": ("analyst", "manager"), "/api/decide": ("manager",), "/api/logout": ROLES}.get(path)
        if path == "/api/login" and app.auth is not None:
            data = self._body()
            try:
                session = app.auth.login(data.get("name"), data.get("password"))
            except Throttled:
                raise ApiError(429, "Too many wrong passwords. Try again later.") from None
            if session is None:
                raise ApiError(401, "Wrong name or password.")
            cookie = f"{COOKIE}={session['token']}; HttpOnly; SameSite=Strict; Path=/; Max-Age=3600"
            user = session["user"]
            return self.send_json(200, {"csrf": session["csrf"], "user": user["label"], "roles": user["roles"]},
                                  headers=(("Set-Cookie", cookie),))
        if roles is None:
            raise ApiError(404, "Not found.")
        user = self._require(roles, csrf=True)
        data = self._body()
        if path == "/api/logout":
            if app.auth is not None:
                app.auth.logout(self._token())
            return self.send_json(200, {"ok": True})
        if path == "/api/analyze":
            return self.send_json(200, app.analyze(data.get("text", ""), user))
        return self.send_json(200, app.decide(data.get("id"), data.get("approve"), data.get("ref"),
                                              data.get("by", ""), data.get("reason", ""), user))

    def log_message(self, *args):
        pass  # keep the terminal quiet


def serve(port: int = 8000, log_path: Path | str | None = None, users_path: Path | str | None = None) -> ThreadingHTTPServer:
    app = App(Recorder(log_path or DEFAULT_LOG), Auth(users_path) if users_path else None)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.app = app
    return server
