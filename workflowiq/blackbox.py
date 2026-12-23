"""The Black Box Recorder: a hash-linked audit log for the Approval Desk.

Every entry is one line of JSON in a log file. Each entry holds the hash of the
entry before it, and its own hash covers everything in it, including that link.
Change one entry, remove one, add one or swap two, and the chain no longer adds up.
verify_file() finds them and says where.

A small ".head" file next to the log remembers the latest entry's number and hash.
It lets verification notice entries cut off the end of the log, which the chain alone
cannot show.

Limit: this shows tampering, it does not prevent it. Someone who can rewrite both
files and recompute every hash can forge a log. To close that gap, keep a copy of
the head hash (shown on export) somewhere they cannot reach.

Check a saved log from the command line:
    python -m workflowiq.blackbox verify path/to/audit_log.jsonl
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

GENESIS = "0" * 64  # the "previous hash" of the first entry
EVENTS = ("held", "auto", "refused", "approved", "denied")
REQUIRED = ("seq", "time", "event", "run", "item", "step", "tool", "args", "status", "decided_by", "reason", "outcome", "prev_hash", "hash")


def entry_hash(entry: dict) -> str:
    """The hash of an entry: everything in it except its own hash field."""
    body = {key: value for key, value in entry.items() if key != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def parse_line(line: str) -> dict | None:
    """One log line as an entry, or None if it is not a whole entry."""
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if not isinstance(entry, dict) or any(key not in entry for key in REQUIRED):
        return None
    return entry


def verify_file(path: Path, anchor_path: Path | None = None) -> dict:
    """Check a whole log. Returns {"ok", "entries", "head", "problems"}.

    Problems are found as: "corrupt" (a line that is not an entry), "sequence" (numbers not in
    order: entries missing, repeated or reordered), "link" (an entry does not follow the one
    before it), "altered" (an entry's content no longer matches its hash) and "tail" (the log
    ends before the latest entry the head file remembers).
    """
    path = Path(path)
    problems: list[dict] = []
    chain: list[str] = []
    previous_hash = GENESIS
    expected_seq = 1
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for line_number, line in enumerate((l for l in lines if l.strip()), start=1):
        entry = parse_line(line)
        if entry is None:
            problems.append({"line": line_number, "kind": "corrupt", "message": "This line is not a complete log entry."})
            continue
        seq = entry["seq"]
        if seq != expected_seq:
            problems.append({"line": line_number, "kind": "sequence",
                             "message": f"Expected entry {expected_seq} but found {seq}: entries are missing, repeated or reordered."})
        if entry["prev_hash"] != previous_hash:
            problems.append({"line": line_number, "kind": "link",
                             "message": "This entry does not follow the one before it: an entry was removed, added or moved."})
        if entry_hash(entry) != entry["hash"]:
            problems.append({"line": line_number, "kind": "altered",
                             "message": "The content of this entry was changed after it was written."})
        chain.append(entry["hash"])
        previous_hash = entry["hash"]
        expected_seq = seq + 1 if isinstance(seq, int) else expected_seq + 1

    if anchor_path is not None and Path(anchor_path).exists():
        try:
            anchor = json.loads(Path(anchor_path).read_text(encoding="utf-8"))
            count, head = anchor["count"], anchor["head"]
            # The log may be longer than the head file (a crash between the two writes), never shorter.
            if not (isinstance(count, int) and 1 <= count <= len(chain) and chain[count - 1] == head):
                problems.append({"line": len(lines), "kind": "tail",
                                 "message": f"The log should contain entry {count} with head {str(head)[:12]}, but it does not: entries were removed from the end."})
        except (ValueError, KeyError, TypeError):
            problems.append({"line": 0, "kind": "tail", "message": "The head file is damaged."})

    return {"ok": not problems, "entries": len(chain), "head": previous_hash, "problems": problems}


class Recorder:
    """Appends entries to the log. One recorder per log file; safe to share between threads."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.anchor_path = self.path.with_name(self.path.name + ".head")
        self.lock = threading.Lock()
        self.seq = 0
        self.last_hash = GENESIS
        # Carry on from the last whole entry already in the file.
        for entry in reversed(self.entries()):
            if isinstance(entry["seq"], int) and isinstance(entry["hash"], str):
                self.seq, self.last_hash = entry["seq"], entry["hash"]
                break

    def entries(self) -> list[dict]:
        """Every whole entry in the log, oldest first. Damaged lines are skipped (verify() reports them)."""
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [entry for entry in map(parse_line, lines) if entry is not None]

    def record(self, event: str, *, run: str, item: int, step: int, tool: str, args: dict,
               status: str, decided_by: str, reason: str = "", outcome: str = "") -> dict:
        """Write one entry and return it. reason is why a decision was made; outcome is what then happened."""
        if event not in EVENTS:
            raise ValueError(f"Unknown event: {event}")
        with self.lock:
            entry = {
                "seq": self.seq + 1, "time": now(), "event": event, "run": run, "item": item, "step": step,
                "tool": tool, "args": args, "status": status, "decided_by": decided_by, "reason": reason,
                "outcome": outcome, "prev_hash": self.last_hash,
            }
            entry["hash"] = entry_hash(entry)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8", newline="\n") as log:
                log.write(json.dumps(entry, sort_keys=True) + "\n")
                log.flush()
                os.fsync(log.fileno())
            self.seq, self.last_hash = entry["seq"], entry["hash"]
            self.anchor_path.write_text(json.dumps({"count": self.seq, "head": self.last_hash}), encoding="utf-8")
            return entry

    def verify(self) -> dict:
        with self.lock:
            return verify_file(self.path, self.anchor_path)

    def raw(self) -> bytes:
        """The log file exactly as stored, for export."""
        with self.lock:
            return self.path.read_bytes() if self.path.exists() else b""


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "verify":
        sys.exit("Usage: python -m workflowiq.blackbox verify path/to/audit_log.jsonl")
    log = Path(sys.argv[2])
    head_file = log.with_name(log.name + ".head")
    report = verify_file(log, head_file if head_file.exists() else None)
    print(f"{report['entries']} entries, head {report['head'][:16]}")
    for problem in report["problems"]:
        print(f"  line {problem['line']}: {problem['kind']} - {problem['message']}")
    print("OK: the chain is intact." if report["ok"] else "FAILED: the log was changed.")
    sys.exit(0 if report["ok"] else 1)
