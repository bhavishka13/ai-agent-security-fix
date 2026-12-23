"""Tests for the Black Box Recorder: a clean log verifies, and every kind of tampering is caught."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from workflowiq.blackbox import GENESIS, Recorder, entry_hash, verify_file

ROOT = Path(__file__).resolve().parents[2]


def write_entries(recorder, count=5):
    for number in range(1, count + 1):
        recorder.record(
            "approved" if number % 2 else "denied", run="r1", item=number, step=number, tool="apply_discount",
            args={"account": "nordvik-cold", "percent": 15.0}, status="approved", decided_by="Ada", reason=f"reason {number}",
        )


@pytest.fixture
def log(tmp_path):
    recorder = Recorder(tmp_path / "audit_log.jsonl")
    write_entries(recorder)
    return recorder


def lines_of(recorder):
    return recorder.path.read_text(encoding="utf-8").splitlines()


def save(recorder, lines):
    recorder.path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def kinds(report):
    return {problem["kind"] for problem in report["problems"]}


def test_an_empty_log_verifies(tmp_path):
    report = Recorder(tmp_path / "none.jsonl").verify()
    assert report == {"ok": True, "entries": 0, "head": GENESIS, "problems": []}


def test_a_clean_log_verifies(log):
    report = log.verify()
    assert report["ok"] and report["entries"] == 5 and report["problems"] == []
    assert report["head"] == log.entries()[-1]["hash"]


def test_entries_record_who_what_when_and_why(log):
    first = log.entries()[0]
    assert first["decided_by"] == "Ada" and first["reason"] == "reason 1"
    assert first["tool"] == "apply_discount" and first["args"]["percent"] == 15.0
    assert first["time"].endswith("+00:00") and first["prev_hash"] == GENESIS
    assert first["hash"] == entry_hash(first)


def test_the_chain_carries_on_after_a_restart(log):
    again = Recorder(log.path)
    write_entries(again, 2)
    entries = again.entries()
    assert [e["seq"] for e in entries] == [1, 2, 3, 4, 5, 6, 7]
    assert entries[5]["prev_hash"] == entries[4]["hash"]
    assert again.verify()["ok"]


def test_a_changed_entry_is_detected(log):
    lines = lines_of(log)
    entry = json.loads(lines[2])
    entry["decided_by"] = "Someone else"
    lines[2] = json.dumps(entry, sort_keys=True)
    save(log, lines)
    report = log.verify()
    assert not report["ok"]
    assert [(p["line"], p["kind"]) for p in report["problems"]] == [(3, "altered")]


def test_a_changed_entry_with_a_recomputed_hash_still_breaks_the_chain(log):
    lines = lines_of(log)
    entry = json.loads(lines[2])
    entry["args"]["percent"] = 1.0
    entry["hash"] = entry_hash(entry)  # the forger fixes this entry's own hash...
    lines[2] = json.dumps(entry, sort_keys=True)
    save(log, lines)
    report = log.verify()
    # ...but the next entry still points at the old hash.
    assert [(p["line"], p["kind"]) for p in report["problems"]] == [(4, "link")]


def test_a_removed_entry_is_detected(log):
    lines = lines_of(log)
    del lines[1]
    save(log, lines)
    report = log.verify()
    assert not report["ok"]
    assert {"sequence", "link"} <= kinds(report)
    assert report["problems"][0]["line"] == 2


def test_reordered_entries_are_detected(log):
    lines = lines_of(log)
    lines[1], lines[2] = lines[2], lines[1]
    save(log, lines)
    report = log.verify()
    assert not report["ok"]
    assert {"sequence", "link"} <= kinds(report)


def test_an_inserted_entry_is_detected(log):
    lines = lines_of(log)
    forged = json.loads(lines[1])
    forged["decided_by"] = "Mallory"
    forged["hash"] = entry_hash(forged)
    lines.insert(2, json.dumps(forged, sort_keys=True))
    save(log, lines)
    assert not log.verify()["ok"]


def test_entries_removed_from_the_end_are_caught_by_the_head_file(log):
    save(log, lines_of(log)[:-2])
    assert "tail" in kinds(log.verify())
    # The chain alone cannot see this. That is why the head file exists.
    assert verify_file(log.path, None)["ok"]


def test_a_damaged_line_is_reported(log):
    lines = lines_of(log)
    lines[3] = lines[3][:40]
    save(log, lines)
    report = log.verify()
    assert not report["ok"] and "corrupt" in kinds(report)


def test_an_unknown_event_is_refused(tmp_path):
    with pytest.raises(ValueError):
        Recorder(tmp_path / "x.jsonl").record("shrugged", run="r", item=1, step=1, tool="t", args={}, status="s", decided_by="Ada")


def run_cli(path):
    return subprocess.run([sys.executable, "-m", "workflowiq.blackbox", "verify", str(path)],
                          cwd=ROOT, capture_output=True, text=True)


def test_the_command_line_check_passes_a_clean_log_and_fails_a_changed_one(log):
    clean = run_cli(log.path)
    assert clean.returncode == 0 and "OK" in clean.stdout
    lines = lines_of(log)
    lines[0] = lines[0].replace("Ada", "Eve")
    save(log, lines)
    changed = run_cli(log.path)
    assert changed.returncode == 1 and "FAILED" in changed.stdout and "altered" in changed.stdout
