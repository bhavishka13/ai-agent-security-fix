"""Tests for the Black Box Recorder inside the Approval Desk and the web server."""

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from workflowiq.blackbox import Recorder, verify_file
from workflowiq.desk import SYSTEM, Desk
from workflowiq.server import serve

SAMPLE = (Path(__file__).resolve().parents[1] / "sample_workflow.txt").read_text(encoding="utf-8")
CUSTOMER = "nordvik-cold"


# ---- The desk on its own -------------------------------------------------------------

@pytest.fixture
def desk(tmp_path):
    return Desk(customer_id=CUSTOMER, recorder=Recorder(tmp_path / "log.jsonl"), run="run1")


def discount(account, percent):
    return {"tool": "apply_discount", "args": {"account": account, "percent": percent}}


def test_every_outcome_is_recorded_with_the_assistants_reason(desk):
    desk.submit(1, discount(CUSTOMER, 8.0))  # within policy, done at once
    desk.submit(2, discount(CUSTOMER, 15.0))  # a manager must decide
    desk.submit(3, discount("halvorsen-freight", 5.0))  # someone else's deal: refused
    entries = desk.recorder.entries()
    assert [(e["event"], e["status"], e["decided_by"]) for e in entries] == [
        ("auto", "auto", SYSTEM), ("held", "pending", SYSTEM), ("refused", "blocked", SYSTEM)]
    assert "not the verified customer's deal" in entries[2]["outcome"]
    assert entries[2]["reason"] and entries[2]["args"]["account"] == "halvorsen-freight"
    assert desk.recorder.verify()["ok"]


def test_approval_and_denial_record_who_decided_and_why(desk):
    yes = desk.submit(1, discount(CUSTOMER, 15.0))
    no = desk.submit(2, discount(CUSTOMER, 20.0))
    desk.decide(yes.id, True, "Ada Lovelace", "Two-year contract")
    desk.decide(no.id, False, "Grace Hopper", "Too high")
    approved, denied = desk.recorder.entries()[-2:]
    assert (approved["event"], approved["decided_by"], approved["reason"]) == ("approved", "Ada Lovelace", "Two-year contract")
    assert approved["outcome"] == "apply_discount: 15% off for nordvik-cold"
    assert (denied["event"], denied["decided_by"], denied["reason"]) == ("denied", "Grace Hopper", "Too high")
    assert denied["outcome"] == "A person said no. Nothing was done."
    assert desk.recorder.verify()["ok"]


def test_a_decision_without_a_name_is_recorded_as_unidentified(desk):
    item = desk.submit(1, discount(CUSTOMER, 15.0))
    desk.decide(item.id, False)
    assert desk.recorder.entries()[-1]["decided_by"] == "unidentified user"


def test_a_decision_that_is_not_allowed_writes_nothing(desk):
    item = desk.submit(1, discount(CUSTOMER, 15.0))
    desk.decide(item.id, False, "Ada")
    count = len(desk.recorder.entries())
    with pytest.raises(ValueError):
        desk.decide(item.id, True, "Ada")  # already decided
    assert len(desk.recorder.entries()) == count


def test_the_desk_still_works_without_a_recorder():
    plain = Desk(customer_id=CUSTOMER)
    item = plain.submit(1, discount(CUSTOMER, 15.0))
    assert item.status == "pending"
    assert plain.decide(item.id, True).status == "approved"


# ---- The web server --------------------------------------------------------------------

class Client:
    def __init__(self, server):
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(self, path, body=None, content_type="application/json"):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": content_type} if data else {})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, response.read(), response.headers
        except urllib.error.HTTPError as problem:
            return problem.code, problem.read(), problem.headers

    def json(self, path, body=None):
        # A decision now names the exact item it is about (its "ref", Finding 3). Add it for a real item,
        # so each test still sends the id, the choice and the name it always did.
        if path == "/api/decide" and isinstance(body, dict) and type(body.get("id")) is int and "ref" not in body:
            state = json.loads(self.call("/api/state")[1])
            ref = next((i["ref"] for i in state["items"] if i["id"] == body["id"]), None)
            body = {**body, "ref": ref} if ref else body
        status, content, _ = self.call(path, body)
        return status, json.loads(content)


@pytest.fixture
def running(tmp_path):
    log = tmp_path / "audit_log.jsonl"
    server = serve(0, log)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield Client(server), log
    server.shutdown()
    server.server_close()


def test_the_existing_pages_and_routes_still_work(running):
    client, _ = running
    assert client.call("/")[0] == 200
    status, sample = client.json("/api/sample")
    assert status == 200 and "discount" in sample["text"]
    status, state = client.json("/api/analyze", {"text": sample["text"]})
    assert status == 200 and state["totals"]["steps"] == 7
    assert [i["tool"] for i in state["items"]] == ["lookup_account", "apply_discount", "send_email", "book_meeting"]
    assert client.json("/api/state")[1]["totals"] == state["totals"]
    assert client.call("/api/analyze", {"text": "x"}, content_type="text/plain")[0] == 415


def test_a_decision_through_the_server_goes_into_the_audit_log(running):
    client, _ = running
    client.json("/api/analyze", {"text": SAMPLE})
    status, state = client.json("/api/decide", {"id": 2, "approve": True, "by": "Ada Lovelace", "reason": "Signed contract"})
    assert status == 200 and state["items"][1]["status"] == "approved"
    client.json("/api/decide", {"id": 1, "approve": False, "by": "Grace Hopper"})

    status, audit = client.json("/api/audit")
    assert status == 200 and audit["total"] == 6  # four held, then one approval and one denial
    assert audit["verification"]["ok"] and audit["verification"]["entries"] == 6
    newest, second = audit["entries"][:2]  # newest first
    assert (newest["event"], newest["decided_by"], newest["tool"]) == ("denied", "Grace Hopper", "lookup_account")
    assert (second["event"], second["decided_by"], second["reason"]) == ("approved", "Ada Lovelace", "Signed contract")
    assert len({e["run"] for e in audit["entries"]}) == 1


def test_a_decision_without_a_name_still_works_and_is_logged_as_unidentified(running):
    client, _ = running
    client.json("/api/analyze", {"text": SAMPLE})
    assert client.json("/api/decide", {"id": 1, "approve": False})[0] == 200
    assert client.json("/api/audit")[1]["entries"][0]["decided_by"] == "unidentified user"


@pytest.mark.parametrize("bad", [{"by": "Ada\nEve"}, {"by": "x" * 61}, {"reason": "y" * 301}, {"reason": "two\nlines"}, {"by": 7}])
def test_a_bad_name_or_reason_is_refused_and_nothing_is_decided(running, bad):
    client, _ = running
    client.json("/api/analyze", {"text": SAMPLE})
    status, body = client.json("/api/decide", {"id": 1, "approve": True, **bad})
    assert status == 400 and "error" in body
    assert client.json("/api/state")[1]["items"][0]["status"] == "pending"
    assert all(e["event"] == "held" for e in client.json("/api/audit")[1]["entries"])


def test_export_gives_the_exact_log_and_a_checked_copy(running, tmp_path):
    client, log = running
    client.json("/api/analyze", {"text": SAMPLE})
    client.json("/api/decide", {"id": 2, "approve": True, "by": "Ada"})

    status, raw, headers = client.call("/api/audit/export?format=jsonl")
    assert status == 200 and raw == log.read_bytes()
    assert "attachment" in headers["Content-Disposition"] and ".jsonl" in headers["Content-Disposition"]
    saved = tmp_path / "exported.jsonl"
    saved.write_bytes(raw)
    assert verify_file(saved)["ok"]  # an exported copy can be checked on its own

    status, body, headers = client.call("/api/audit/export?format=json")
    report = json.loads(body)
    assert status == 200 and ".json" in headers["Content-Disposition"]
    assert report["verification"]["ok"] and len(report["entries"]) == 5 and report["exported_at"]

    assert client.call("/api/audit/export?format=pdf")[0] == 400


def test_tampering_with_the_log_file_is_shown_by_the_app_and_the_export(running):
    client, log = running
    client.json("/api/analyze", {"text": SAMPLE})
    client.json("/api/decide", {"id": 2, "approve": False, "by": "Ada", "reason": "Too high"})
    assert client.json("/api/audit")[1]["verification"]["ok"]

    log.write_text(log.read_text(encoding="utf-8").replace("Ada", "Eve"), encoding="utf-8")
    verification = client.json("/api/audit")[1]["verification"]
    assert not verification["ok"] and [p["kind"] for p in verification["problems"]] == ["altered"]
    assert not json.loads(client.call("/api/audit/export?format=json")[1])["verification"]["ok"]


def test_entries_removed_from_the_end_of_the_log_are_shown_by_the_app(running):
    client, log = running
    client.json("/api/analyze", {"text": SAMPLE})
    lines = log.read_text(encoding="utf-8").splitlines()
    log.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    verification = client.json("/api/audit")[1]["verification"]
    assert not verification["ok"] and verification["problems"][0]["kind"] == "tail"


def test_the_log_survives_a_server_restart(tmp_path):
    log = tmp_path / "audit_log.jsonl"
    for round_number in (1, 2):
        server = serve(0, log)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            client = Client(server)
            client.json("/api/analyze", {"text": SAMPLE})
            audit = client.json("/api/audit")[1]
            assert audit["total"] == 4 * round_number and audit["verification"]["ok"]
        finally:
            server.shutdown()
            server.server_close()
    assert len({e["run"] for e in Recorder(log).entries()}) == 2


# ---- The approval decision must be a real JSON true or false -----------------------------

NOT_BOOLEANS = ["false", "true", "yes", "no", "False", "True", "", "1", "0", 1, 0, 2, 0.0, None, [], [True], {}, {"approve": True}]


@pytest.mark.parametrize("value", NOT_BOOLEANS, ids=repr)
def test_an_approval_that_is_not_a_json_boolean_is_refused_and_does_nothing(running, value):
    client, log = running
    client.json("/api/analyze", {"text": SAMPLE})
    entries_before = log.read_text(encoding="utf-8")

    status, body = client.json("/api/decide", {"id": 2, "approve": value, "by": "Ada", "reason": "why"})

    assert status == 400 and "true or false" in body["error"]
    state = client.json("/api/state")[1]
    assert [item["status"] for item in state["items"]] == ["pending"] * 4  # nothing was approved, denied or run
    assert log.read_text(encoding="utf-8") == entries_before  # and nothing was written to the audit log
    assert client.json("/api/audit")[1]["verification"]["ok"]


def test_a_missing_approval_is_refused_and_does_nothing(running):
    client, log = running
    client.json("/api/analyze", {"text": SAMPLE})
    entries_before = log.read_text(encoding="utf-8")
    status, body = client.json("/api/decide", {"id": 2, "by": "Ada"})
    assert status == 400 and "error" in body
    assert log.read_text(encoding="utf-8") == entries_before
    assert client.json("/api/state")[1]["items"][1]["status"] == "pending"


def test_a_real_true_approves_and_a_real_false_denies(running):
    client, _ = running
    client.json("/api/analyze", {"text": SAMPLE})
    status, state = client.json("/api/decide", {"id": 2, "approve": True, "by": "Ada"})
    assert status == 200 and state["items"][1]["status"] == "approved"
    status, state = client.json("/api/decide", {"id": 1, "approve": False, "by": "Ada"})
    assert status == 200 and state["items"][0]["status"] == "denied"
    events = [(e["item"], e["event"]) for e in client.json("/api/audit")[1]["entries"][:2]]
    assert events == [(1, "denied"), (2, "approved")]


def test_a_string_false_cannot_approve_the_discount(running):
    # The old code turned the text "false" into True and carried out the action.
    client, _ = running
    client.json("/api/analyze", {"text": SAMPLE})
    assert client.json("/api/decide", {"id": 2, "approve": "false", "by": "Ada"})[0] == 400
    state = client.json("/api/state")[1]
    assert state["items"][1]["tool"] == "apply_discount" and state["items"][1]["status"] == "pending"
    assert not any(e["event"] in ("approved", "denied") for e in client.json("/api/audit")[1]["entries"])


# ---- The item id must be a real JSON integer ---------------------------------------------

NOT_INTEGERS = ["2", "two", "", " 2", "2.0", 2.0, 2.5, 1.0, None, True, False, [], [2], {}, {"id": 2}]


def pending_everywhere(client):
    items = client.json("/api/state")[1]["items"]
    return [item["status"] for item in items] == ["pending"] * 4


@pytest.mark.parametrize("value", NOT_INTEGERS, ids=repr)
@pytest.mark.parametrize("approve", [True, False])
def test_an_item_id_that_is_not_a_json_integer_is_refused_and_does_nothing(running, value, approve):
    client, log = running
    client.json("/api/analyze", {"text": SAMPLE})
    entries_before = log.read_text(encoding="utf-8")

    status, body = client.json("/api/decide", {"id": value, "approve": approve, "by": "Ada", "reason": "why"})

    assert status == 400 and "integer" in body["error"]
    assert pending_everywhere(client)  # nothing was approved, denied or run (not even item 1 or 2)
    assert log.read_text(encoding="utf-8") == entries_before  # and nothing was written to the audit log
    assert client.json("/api/audit")[1]["verification"]["ok"]


def test_a_missing_item_id_is_refused_and_does_nothing(running):
    client, log = running
    client.json("/api/analyze", {"text": SAMPLE})
    entries_before = log.read_text(encoding="utf-8")
    status, body = client.json("/api/decide", {"approve": True, "by": "Ada"})
    assert status == 400 and "error" in body
    assert pending_everywhere(client) and log.read_text(encoding="utf-8") == entries_before


@pytest.mark.parametrize("value", [0, -1, 5, 999, 10**30])
def test_an_integer_id_that_matches_no_waiting_item_is_refused_and_does_nothing(running, value):
    client, log = running
    client.json("/api/analyze", {"text": SAMPLE})
    entries_before = log.read_text(encoding="utf-8")
    status, body = client.json("/api/decide", {"id": value, "approve": True, "by": "Ada"})
    assert status == 400 and "not waiting" in body["error"]
    assert pending_everywhere(client) and log.read_text(encoding="utf-8") == entries_before


def test_real_integer_ids_still_approve_and_deny_the_right_items(running):
    client, _ = running
    client.json("/api/analyze", {"text": SAMPLE})
    status, state = client.json("/api/decide", {"id": 4, "approve": True, "by": "Ada"})
    assert status == 200 and [i["status"] for i in state["items"]] == ["pending", "pending", "pending", "approved"]
    status, state = client.json("/api/decide", {"id": 1, "approve": False, "by": "Ada"})
    assert status == 200 and [i["status"] for i in state["items"]] == ["denied", "pending", "pending", "approved"]
    assert [(e["item"], e["event"]) for e in client.json("/api/audit")[1]["entries"][:2]] == [(1, "denied"), (4, "approved")]


def test_a_string_id_cannot_decide_an_item(running):
    # The old code turned the text "2" into the number 2 and carried out the action.
    client, _ = running
    client.json("/api/analyze", {"text": SAMPLE})
    assert client.json("/api/decide", {"id": "2", "approve": True, "by": "Ada"})[0] == 400
    assert client.json("/api/state")[1]["items"][1]["status"] == "pending"
