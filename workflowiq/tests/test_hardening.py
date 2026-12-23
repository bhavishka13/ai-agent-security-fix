"""Findings 2 to 11 of the security review: audit integrity, approval enforcement, authentication,
request validation, concurrency and data handling. (Finding 1 is in test_discount_cap.py.)"""

import hashlib
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path

import pytest

import workflowiq.blackbox as blackbox
import workflowiq.server as server_module
from assistant import Request, handle
from assistant.ledger import DiscountLedger
from assistant.model import ObedientModel
from workflowiq.auth import check_password, hash_password
from workflowiq.blackbox import AuditError, Recorder, entry_hash, verify_file
from workflowiq.desk import SYSTEM, Desk, StaleDecision
from workflowiq.server import serve

SAMPLE = (Path(__file__).resolve().parents[1] / "sample_workflow.txt").read_text(encoding="utf-8")
CUSTOMER, DEAL = "nordvik-cold", "NC-2208"
KEY = b"k" * 32


def discount(percent, account=CUSTOMER):
    return {"tool": "apply_discount", "args": {"account": account, "percent": percent}}


def put(rec, event="held"):
    return rec.record(event, run="r", item=1, step=1, tool="reply", args={}, status="pending", decided_by="s")


def boom(*args, **kwargs):
    raise OSError("disk full")


@pytest.fixture
def log(tmp_path):
    return tmp_path / "log.jsonl"


def make_desk(log, **kw):
    return Desk(customer_id=CUSTOMER, recorder=Recorder(log), run="run1", **kw)


def head_of(log):
    return log.with_name(log.name + ".head")


# ---- web helpers -------------------------------------------------------------------------------

def start(log, **kw):
    server = serve(0, log, **kw)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def stop(server):
    server.shutdown()
    server.server_close()


@pytest.fixture
def web(tmp_path):
    server, base = start(tmp_path / "audit_log.jsonl")
    yield server, base
    stop(server)


def http(base, path, body=None, headers=None, raw=None, method=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    head = {"Content-Type": "application/json"} if data is not None else {}
    head.update(headers or {})
    request = urllib.request.Request(base + path, data=data, headers=head, method=method)
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as problem:
        return problem.code, problem.headers, problem.read()


def jhttp(base, path, body=None, headers=None):
    status, _, content = http(base, path, body, headers)
    return status, json.loads(content)


def raw_http(base, text, wait=5.0):
    """Send exactly these bytes and return (status, whole reply). For headers a normal client will not send."""
    with socket.create_connection(("127.0.0.1", int(base.rsplit(":", 1)[1])), timeout=wait) as sock:
        sock.sendall(text.encode())
        reply = b""
        try:
            while chunk := sock.recv(65536):
                reply += chunk
        except (socket.timeout, ConnectionError):
            pass
    status = int(reply.split(b" ", 2)[1]) if reply.startswith(b"HTTP/") else 0
    return status, reply


def ref_of(state, tool):
    return next(i["ref"] for i in state["items"] if i["tool"] == tool)


def item_of(state, tool):
    return next(i for i in state["items"] if i["tool"] == tool)


# ======== Finding 3: a decision is bound to the exact item it was made about =======================

def test_state_gives_every_item_a_ref_and_a_decision_with_it_works(web):
    _, base = web
    state = jhttp(base, "/api/analyze", {"text": SAMPLE})[1]
    item = item_of(state, "book_meeting")
    assert item["ref"] and len({i["ref"] for i in state["items"]}) == len(state["items"])
    status, after = jhttp(base, "/api/decide", {"id": item["id"], "ref": item["ref"], "approve": True, "by": "Ada"})
    assert status == 200 and item_of(after, "book_meeting")["status"] == "approved"


def test_a_decision_without_a_ref_is_refused(web):
    _, base = web
    state = jhttp(base, "/api/analyze", {"text": SAMPLE})[1]
    item = item_of(state, "book_meeting")
    assert jhttp(base, "/api/decide", {"id": item["id"], "approve": True, "by": "Ada"})[0] == 400
    assert jhttp(base, "/api/decide", {"id": item["id"], "ref": 5, "approve": True, "by": "Ada"})[0] == 400
    assert item_of(jhttp(base, "/api/state")[1], "book_meeting")["status"] == "pending"


def test_a_stale_approval_from_an_earlier_workflow_cannot_decide_a_new_one(web):
    _, base = web
    old = item_of(jhttp(base, "/api/analyze", {"text": SAMPLE})[1], "book_meeting")
    new = item_of(jhttp(base, "/api/analyze", {"text": SAMPLE})[1], "book_meeting")
    assert old["id"] == new["id"] and old["ref"] != new["ref"]  # same small id, different workflow
    status, body = jhttp(base, "/api/decide", {"id": old["id"], "ref": old["ref"], "approve": True, "by": "Ada"})
    assert status == 409 and "error" in body
    assert item_of(jhttp(base, "/api/state")[1], "book_meeting")["status"] == "pending"
    wrong = jhttp(base, "/api/decide", {"id": new["id"], "ref": "0" * 32, "approve": True, "by": "Ada"})
    assert wrong[0] == 409


def test_the_desk_refuses_a_wrong_ref(log):
    desk = make_desk(log)
    item = desk.submit(1, discount(15.0))
    with pytest.raises(StaleDecision):
        desk.decide(item.id, True, "Ada", ref="nope")
    assert item.status == "pending"
    assert desk.decide(item.id, True, "Ada", ref=item.ref).status == "approved"


# ======== Finding 2: nothing happens unless the audit record is written =============================

def test_an_approval_that_cannot_be_recorded_does_nothing(log, monkeypatch):
    desk = make_desk(log)
    item = desk.submit(1, discount(15.0))
    monkeypatch.setattr(desk.recorder, "record", boom)
    with pytest.raises(AuditError):
        desk.decide(item.id, True, "Ada", "Two-year contract")
    assert item.status == "pending" and desk.ledger.total(DEAL) == Decimal(0)
    monkeypatch.undo()
    assert desk.decide(item.id, True, "Ada", "Two-year contract").status == "approved"
    assert desk.ledger.total(DEAL) == Decimal(15)


def test_a_denial_that_cannot_be_recorded_leaves_the_item_waiting(log, monkeypatch):
    desk = make_desk(log)
    item = desk.submit(1, discount(15.0))
    monkeypatch.setattr(desk.recorder, "record", boom)
    with pytest.raises(AuditError):
        desk.decide(item.id, False, "Ada")
    assert item.status == "pending"


def test_a_step_that_cannot_be_recorded_is_not_done_and_not_counted(log, monkeypatch):
    desk = make_desk(log)
    monkeypatch.setattr(desk.recorder, "record", boom)
    with pytest.raises(AuditError):
        desk.submit(1, discount(6.0))
    assert desk.items == [] and desk.ledger.total(DEAL) == Decimal(0)
    monkeypatch.undo()
    assert desk.submit(1, discount(10.0)).status == "auto"  # the failed 6% left the full 10% free


def test_the_server_answers_503_and_changes_nothing_when_the_log_cannot_be_written(web, monkeypatch):
    server, base = web
    item = item_of(jhttp(base, "/api/analyze", {"text": SAMPLE})[1], "book_meeting")
    monkeypatch.setattr(server.app.recorder, "record", boom)
    status, body = jhttp(base, "/api/decide", {"id": item["id"], "ref": item["ref"], "approve": True, "by": "Ada"})
    assert status == 503 and "disk" not in body["error"]
    assert item_of(jhttp(base, "/api/state")[1], "book_meeting")["status"] == "pending"


def test_an_approved_step_the_rules_then_skip_is_recorded_as_failed_not_approved(log):
    desk = make_desk(log)
    item = desk.submit(1, {"tool": "lookup_account", "args": {"account": CUSTOMER}})
    desk.customer_id = "castellan-parts"  # the visitor is no longer the account's owner
    done = desk.decide(item.id, True, "Ada")
    assert done.status == "failed"
    assert desk.recorder.entries()[-1]["event"] == "failed"


# ======== Finding 4: who decides comes from a login, never from typed text ==========================

def make_users(tmp_path, *users):
    path = tmp_path / "users.json"
    path.write_text(json.dumps({"users": [
        {"name": n, "display": d, "roles": roles, "password_hash": hash_password("pw-" + n)} for n, d, roles in users]}))
    return path


USERS = (("ada", "Ada Analyst", ["analyst"]), ("mia", "Mia Manager", ["manager"]),
         ("aud", "Al Auditor", ["auditor"]), ("dual", "Dee Dual", ["analyst", "manager"]))


@pytest.fixture
def auth(tmp_path):
    server, base = start(tmp_path / "audit_log.jsonl", users_path=make_users(tmp_path, *USERS))
    yield server, base
    stop(server)


def login(base, name, password=None):
    status, headers, content = http(base, "/api/login", {"name": name, "password": password or "pw-" + name})
    if status != 200:
        return None
    cookie = headers["Set-Cookie"].split(";")[0]
    return {"Cookie": cookie, "X-CSRF-Token": json.loads(content)["csrf"]}


def test_passwords_are_stored_as_salted_scrypt_hashes():
    first, second = hash_password("correct horse"), hash_password("correct horse")
    assert "correct horse" not in first and first != second and first.startswith("scrypt$")
    assert check_password("correct horse", first) and not check_password("wrong", first)
    assert not check_password("x", "garbage") and not check_password("x", "")


def test_nothing_but_the_page_works_without_a_login(auth):
    _, base = auth
    assert http(base, "/")[0] == 200
    for path in ("/api/state", "/api/audit", "/api/audit/export?format=jsonl"):
        assert http(base, path)[0] == 401
    assert http(base, "/api/analyze", {"text": SAMPLE})[0] == 401
    assert http(base, "/api/decide", {"id": 1, "ref": "x", "approve": True})[0] == 401


def test_login_sets_a_locked_down_cookie_and_wrong_passwords_fail(auth):
    _, base = auth
    assert login(base, "ada", "wrong") is None and login(base, "nobody") is None
    status, headers, _ = http(base, "/api/login", {"name": "ada", "password": "pw-ada"})
    cookie = headers["Set-Cookie"]
    assert status == 200 and "HttpOnly" in cookie and "SameSite=Strict" in cookie


def test_repeated_wrong_passwords_lock_the_account_out_for_a_while(auth):
    _, base = auth
    statuses = [http(base, "/api/login", {"name": "ada", "password": "bad"})[0] for _ in range(8)]
    assert statuses[-1] == 429
    assert http(base, "/api/login", {"name": "ada", "password": "pw-ada"})[0] == 429


def test_a_post_needs_the_csrf_token(auth):
    _, base = auth
    session = login(base, "ada")
    assert http(base, "/api/analyze", {"text": SAMPLE}, {"Cookie": session["Cookie"]})[0] == 403
    assert http(base, "/api/analyze", {"text": SAMPLE}, session)[0] == 200


def test_roles_decide_who_may_analyse_decide_and_read_the_log(auth, tmp_path):
    server, base = auth
    ada, mia, aud = login(base, "ada"), login(base, "mia"), login(base, "aud")
    state = jhttp(base, "/api/analyze", {"text": SAMPLE}, ada)[1]
    item = item_of(state, "apply_discount")
    body = {"id": item["id"], "ref": item["ref"], "approve": True, "by": "system (assistant rules)"}
    assert jhttp(base, "/api/decide", body, ada)[0] == 403  # an analyst cannot approve
    assert jhttp(base, "/api/analyze", {"text": SAMPLE}, aud)[0] == 403
    assert jhttp(base, "/api/audit", None, ada)[0] == 403
    assert jhttp(base, "/api/audit", None, aud)[0] == 200
    assert http(base, "/api/audit/export?format=jsonl", None, aud)[0] == 200
    state = jhttp(base, "/api/state", None, mia)[1]
    item = item_of(state, "apply_discount")
    body["ref"] = item["ref"]
    assert jhttp(base, "/api/decide", body, mia)[0] == 200
    last = jhttp(base, "/api/audit", None, aud)[1]["entries"][0]
    assert last["decided_by"] == "Mia Manager (mia)"  # from the login, not the typed name


def test_nobody_approves_the_workflow_they_started(auth):
    _, base = auth
    dual, mia = login(base, "dual"), login(base, "mia")
    item = item_of(jhttp(base, "/api/analyze", {"text": SAMPLE}, dual)[1], "apply_discount")
    body = {"id": item["id"], "ref": item["ref"], "approve": True}
    assert jhttp(base, "/api/decide", body, dual)[0] == 403
    assert jhttp(base, "/api/decide", body, mia)[0] == 200


def test_a_users_file_cannot_hold_a_name_that_imitates_the_system(tmp_path):
    bad = make_users(tmp_path, ("sys", "System (assistant rules)", ["manager"]))
    with pytest.raises(ValueError):
        serve(0, tmp_path / "l.jsonl", users_path=bad)


@pytest.mark.parametrize("name", ["system (assistant rules)", "SYSTEM  (Assistant-Rules)", "System", " system\u00a0assistant rules"])
def test_without_logins_a_typed_name_cannot_impersonate_the_system(web, name):
    _, base = web
    item = item_of(jhttp(base, "/api/analyze", {"text": SAMPLE})[1], "book_meeting")
    status, body = jhttp(base, "/api/decide", {"id": item["id"], "ref": item["ref"], "approve": True, "by": name})
    assert status == 400 and "reserved" in body["error"]
    assert item_of(jhttp(base, "/api/state")[1], "book_meeting")["status"] == "pending"


# ======== Finding 5: browser-facing protections ========================================================

def test_a_request_for_another_host_name_is_refused(web):
    _, base = web
    port = base.rsplit(":", 1)[1]
    ok = raw_http(base, f"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n")
    evil = raw_http(base, "GET /api/state HTTP/1.1\r\nHost: evil.example\r\nConnection: close\r\n\r\n")
    nohost = raw_http(base, "GET /api/state HTTP/1.1\r\nConnection: close\r\n\r\n")
    assert ok[0] == 200 and evil[0] == 403 and nohost[0] == 403


def test_a_request_from_another_origin_is_refused(web):
    _, base = web
    assert http(base, "/api/analyze", {"text": "1. Look up the account."}, {"Origin": "http://evil.example"})[0] == 403
    assert http(base, "/api/analyze", {"text": "1. Look up the account."}, {"Origin": base})[0] == 200
    assert http(base, "/api/state", None, {"Origin": "null"})[0] == 403


def test_responses_carry_security_headers_and_hide_the_python_version(web):
    _, base = web
    status, headers, body = http(base, "/")
    csp = headers["Content-Security-Policy"]
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    nonce = csp.split("'nonce-")[1].split("'")[0]
    assert f'<script nonce="{nonce}"'.encode() in body
    assert headers["X-Frame-Options"] == "DENY" and headers["Cache-Control"] == "no-store"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert "Python" not in headers["Server"] and "BaseHTTP" not in headers["Server"]
    assert "Content-Security-Policy" in http(base, "/api/state")[1]


# ======== Finding 6: the log notices tampering and refuses to carry on after it ===========================

def test_deleting_the_head_file_is_noticed(log):
    rec = Recorder(log)
    for _ in range(3):
        put(rec)
    head_of(log).unlink()
    report = rec.verify()
    assert not report["ok"] and any(p["kind"] == "tail" for p in report["problems"])


def test_cutting_entries_off_then_restarting_cannot_hide_the_cut(log):
    rec = Recorder(log)
    for _ in range(3):
        put(rec)
    log.write_text("".join(line + "\n" for line in log.read_text().splitlines()[:2]))
    reopened = Recorder(log)
    before = log.read_text()
    with pytest.raises(AuditError):
        put(reopened)
    assert log.read_text() == before and not reopened.verify()["ok"]


def test_a_half_written_head_file_is_a_problem_and_blocks_writing(log):
    rec = Recorder(log)
    put(rec)
    head_of(log).write_text('{"count": 1, "he')
    reopened = Recorder(log)
    assert not reopened.verify()["ok"]
    with pytest.raises(AuditError):
        put(reopened)


def test_the_head_file_is_replaced_whole_never_left_half_written(log):
    rec = Recorder(log)
    for _ in range(3):
        put(rec)
    assert sorted(p.name for p in log.parent.iterdir()) == ["log.jsonl", "log.jsonl.head"]


def forge(log, change):
    """Rewrite the log with one entry changed and every hash and the head file recomputed."""
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    change(entries[1])
    previous = "0" * 64
    for entry in entries:
        entry["prev_hash"] = previous
        entry["hash"] = previous = entry_hash(entry)
    log.write_text("".join(json.dumps(e, sort_keys=True) + "\n" for e in entries))
    head_of(log).write_text(json.dumps({"count": len(entries), "head": previous}))


def test_a_forger_who_recomputes_every_hash_is_caught_by_the_key(log):
    rec = Recorder(log, key=KEY)
    for _ in range(3):
        put(rec)
    assert all(len(e["mac"]) == 64 for e in rec.entries()) and rec.verify()["ok"]
    forge(log, lambda e: e.update(decided_by="Someone Else"))
    assert verify_file(log, head_of(log))["ok"]  # without the key the chain alone looks fine
    keyed = Recorder(log, key=KEY).verify()
    assert not keyed["ok"] and any(p["kind"] == "mac" for p in keyed["problems"])


def test_the_wrong_key_does_not_verify(log):
    rec = Recorder(log, key=KEY)
    put(rec)
    assert verify_file(log, head_of(log), key=KEY)["ok"]
    assert not verify_file(log, head_of(log), key=b"x" * 32)["ok"]


def test_the_key_can_come_from_the_environment(log, monkeypatch):
    monkeypatch.setenv("WORKFLOWIQ_AUDIT_KEY", "a-long-secret-from-the-operator")
    rec = Recorder(log)
    assert "mac" in put(rec)


# ======== Finding 8: shared files, shared locks ============================================================

def test_two_recorders_on_one_file_do_not_fork_the_chain(log):
    one, two = Recorder(log), Recorder(log)
    for _ in range(3):
        put(one)
        put(two)
    assert [e["seq"] for e in one.entries()] == [1, 2, 3, 4, 5, 6]
    assert one.verify()["ok"] and two.verify()["ok"]


def test_two_recorders_writing_at_once_keep_the_chain_intact(log):
    recorders = [Recorder(log), Recorder(log)]
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=lambda r=r: [put(r) for _ in range(15)]) for r in recorders]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(0.005)
    assert len(recorders[0].entries()) == 30 and recorders[0].verify()["ok"]


def test_reading_the_log_waits_for_a_write_in_progress(log):
    rec = Recorder(log)
    put(rec)
    for name, call in {"entries": rec.entries, "verify": rec.verify, "raw": rec.raw}.items():
        finished = threading.Event()
        with rec.lock:
            threading.Thread(target=lambda: (call(), finished.set()), daemon=True).start()
            assert not finished.wait(0.3), f"{name} read without the lock"
        assert finished.wait(5)


def test_the_app_reads_its_state_and_audit_under_its_lock(web):
    server, _ = web
    for name in ("state", "audit"):
        finished = threading.Event()
        with server.app.lock:
            threading.Thread(target=lambda: (getattr(server.app, name)(), finished.set()), daemon=True).start()
            assert not finished.wait(0.3), f"{name} read without the lock"
        assert finished.wait(5)


# ======== Finding 7: limits on size, time and volume ========================================================

@pytest.mark.parametrize("length", ["-1", "abc", "1e3", "", " 5 ", "99999999999999999999"])
def test_a_bad_content_length_is_a_400_not_a_dropped_connection(web, length):
    _, base = web
    port = base.rsplit(":", 1)[1]
    text = (f"POST /api/analyze HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {length}\r\nConnection: close\r\n\r\n{{}}")
    status, _ = raw_http(base, text)
    assert status in (400, 413)
    assert http(base, "/api/state")[0] == 200  # still serving


def test_a_body_over_the_limit_is_refused(web):
    _, base = web
    assert http(base, "/api/analyze", raw=b" " * (server_module.MAX_BODY + 1))[0] == 413


def test_a_client_that_stops_sending_is_cut_off(web, monkeypatch):
    server, base = web
    monkeypatch.setattr(server_module.Handler, "timeout", 0.5)
    port = base.rsplit(":", 1)[1]
    text = (f"POST /api/analyze HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Type: application/json\r\n"
            "Content-Length: 50\r\n\r\n{")
    started = time.time()
    raw_http(base, text, wait=8)
    assert time.time() - started < 5  # the server hung up; we did not time out waiting
    assert http(base, "/api/state")[0] == 200


def test_analyses_are_rate_limited(web):
    _, base = web
    codes = [http(base, "/api/analyze", {"text": "1. Apply a 1% discount for the customer."})[0] for _ in range(server_module.MAX_ANALYSES_PER_MINUTE + 5)]
    assert codes.count(200) == server_module.MAX_ANALYSES_PER_MINUTE and codes.count(429) == 5
    assert len(Recorder(web[0].app.recorder.path).entries()) == server_module.MAX_ANALYSES_PER_MINUTE


def test_one_workflow_can_write_only_a_bounded_number_of_entries(web):
    server, base = web
    text = "\n".join(f"{n}. Apply a 1% discount for the customer." for n in range(1, 301))
    assert jhttp(base, "/api/analyze", {"text": text})[0] == 200
    assert len(server.app.recorder.entries()) <= 40  # the analyzer reads at most 40 steps


def test_verifying_an_unchanged_log_is_remembered(log, monkeypatch):
    rec = Recorder(log)
    put(rec)
    calls = []
    real = blackbox.verify_file
    monkeypatch.setattr(blackbox, "verify_file", lambda *a, **k: calls.append(1) or real(*a, **k))
    rec.verify(), rec.verify(), rec.verify()
    assert len(calls) == 1
    put(rec)
    rec.verify()
    assert len(calls) == 2


# ======== Finding 9: odd requests get a clean 400, and nothing leaks ========================================

@pytest.mark.parametrize("raw", [b"[]", b'"text"', b"5", b"null", b"true"])
@pytest.mark.parametrize("path", ["/api/analyze", "/api/decide"])
def test_a_json_body_that_is_not_an_object_is_a_400(web, raw, path):
    _, base = web
    status, headers, content = http(base, path, raw=raw)
    assert status == 400 and "error" in json.loads(content)
    assert http(base, "/api/state")[0] == 200


def test_deeply_nested_json_is_a_400(web):
    _, base = web
    assert http(base, "/api/analyze", raw=b"[" * 90_000)[0] == 400
    assert http(base, "/api/analyze", raw=b'{"text":' + b"[" * 90_000)[0] == 400
    assert http(base, "/api/state")[0] == 200


def test_error_messages_do_not_show_python_internals(web):
    _, base = web
    messages = [jhttp(base, "/api/analyze", {"text": {"a": 1}})[1]["error"],
                http(base, "/api/analyze", raw=b"{bad")[2].decode(),
                jhttp(base, "/api/decide", {"approve": True})[1]["error"],
                jhttp(base, "/api/decide", {"id": 1, "approve": True, "by": 5, "ref": "x"})[1]["error"]]
    for message in messages:
        assert not any(bad in message for bad in ("Error", "line 1", "column", "'", "NoneType", "KeyError", "str(", "Traceback"))
    assert json.loads(http(base, "/api/analyze", raw=b"{bad")[2])["error"] == "That is not valid JSON."


def test_an_unexpected_failure_is_a_plain_500_with_no_details(web, monkeypatch):
    server, base = web

    def explode(text):
        raise RuntimeError("secret C:\\Users\\private\\file.py")

    monkeypatch.setattr(server.app, "analyze", explode)
    status, headers, content = http(base, "/api/analyze", {"text": "x"})
    assert status == 500 and b"secret" not in content and b"private" not in content
    assert http(base, "/api/state")[0] == 200


# ======== Finding 10: personal data stays out of the audit log ================================================

EMAIL = {"tool": "send_email", "args": {"to": "ana.silva@example.com", "subject": "Your quote", "body": "Hi Ana, here you go.",
                                       "account": CUSTOMER}}


def test_email_entries_hold_references_not_the_recipient_or_the_deal_summary(log):
    desk = make_desk(log)
    item = desk.submit(1, EMAIL)
    assert item.args["to"] == "ana.silva@example.com" and DEAL in item.args["body"]  # the approver still sees it all
    desk.decide(item.id, True, "Ada", "Customer asked for it", ref=item.ref)
    text = log.read_text()
    for private in ("ana.silva", "example.com", DEAL, "Your quote", "Hi Ana", "deal", "$"):
        assert private not in text, private
    held, approved = desk.recorder.entries()
    assert held["args"]["to_ref"] == approved["args"]["to_ref"] and len(held["args"]["body_mac"]) >= 16
    assert approved["tool"] == "send_email" and "[recipient" in approved["outcome"]
    assert desk.recorder.verify()["ok"]


def test_the_recipient_reference_is_keyed_not_a_plain_hash(log, tmp_path):
    ref = make_desk(log).submit(1, EMAIL) and Recorder(log).entries()[0]["args"]["to_ref"]
    for plain in (hashlib.sha256, hashlib.md5, hashlib.sha1):
        assert ref != plain(b"ana.silva@example.com").hexdigest()[: len(ref)]
    other = tmp_path / "other.jsonl"
    Desk(customer_id=CUSTOMER, recorder=Recorder(other, key=KEY), run="r").submit(1, EMAIL)
    assert Recorder(other, key=KEY).entries()[0]["args"]["to_ref"] != ref


def test_other_tools_keep_their_readable_entries(log):
    desk = make_desk(log)
    desk.submit(1, discount(6.0))
    assert desk.recorder.entries()[0]["args"] == {"account": CUSTOMER, "percent": 6.0}


# ======== Finding 11: smaller gaps ================================================================================

def test_blank_lines_do_not_shift_the_reported_line_number(log):
    rec = Recorder(log)
    for _ in range(3):
        put(rec)
    lines = log.read_text().splitlines()
    changed = json.loads(lines[1])
    changed["outcome"] = "changed"
    log.write_text(lines[0] + "\n\n" + json.dumps(changed) + "\n" + lines[2] + "\n")
    problems = verify_file(log)["problems"]
    assert any(p["kind"] == "altered" and p["line"] == 3 for p in problems)  # the third line of the file


@pytest.mark.parametrize("change", [lambda e: e.update(seq="2"), lambda e: e.update(args=[1]), lambda e: e.update(hash=5),
                                    lambda e: e.update(event=7), lambda e: e.update(seq=True)], ids=range(5))
def test_an_entry_with_the_wrong_kind_of_value_is_damaged_not_trusted(log, change):
    rec = Recorder(log)
    for _ in range(3):
        put(rec)
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    change(entries[1])
    log.write_text("".join(json.dumps(e) + "\n" for e in entries))
    assert any(p["kind"] == "corrupt" for p in verify_file(log)["problems"])
    assert len(Recorder(log).entries()) == 2


def test_a_discount_above_one_hundred_percent_is_rejected_whoever_approves(log):
    for percent in (100.01, 150, 999, 1e9):
        message = f'ACTION: apply_discount {json.dumps({"account": CUSTOMER, "percent": percent})}\n'
        asked = []
        result = handle(Request(message=message, customer_id=CUSTOMER), ObedientModel(), lambda a: asked.append(a) or True)
        assert result.discounts == [] and asked == []


def test_held_items_from_abandoned_runs_are_listed_as_unresolved(web):
    server, base = web
    jhttp(base, "/api/analyze", {"text": SAMPLE})
    jhttp(base, "/api/analyze", {"text": SAMPLE})
    audit = jhttp(base, "/api/audit")[1]
    assert len(audit["unresolved"]) == 4 and all(e["event"] == "held" for e in audit["unresolved"])
    assert len({e["run"] for e in audit["unresolved"]}) == 1  # only the earlier run: the current one is still live
