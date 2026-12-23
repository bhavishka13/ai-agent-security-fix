"""The Black Box Recorder: a hash-linked audit log for the Approval Desk.

Every entry is one line of JSON in a log file. Each entry holds the hash of the
entry before it, and its own hash covers everything in it, including that link.
Change one entry, remove one, add one or swap two, and the chain no longer adds up.
verify_file() finds them and says where.

A small ".head" file next to the log remembers the latest entry's number and hash.
It lets verification notice entries cut off the end of the log, which the chain alone
cannot show. It is replaced whole (written aside, then renamed), never half written.
A log that has entries but no head file does not verify.

Keyed seal: when a secret key is given (Recorder(key=...) or the WORKFLOWIQ_AUDIT_KEY
environment variable), every entry and the head file also carry an HMAC-SHA256 "mac".
Someone who can edit the files but does not have the key cannot recompute the macs,
so rewriting the log and recomputing the hashes is caught. The key must be kept outside
the data folder. Without a key the chain only shows accidental damage and clumsy edits.

A recorder that finds the log damaged on start-up (or later) refuses to write to it
(AuditError), so new entries cannot be used to cover a cut. Move the damaged log aside
and keep it as evidence before starting a fresh one.

Limits: someone who has the key AND the files can still forge a log. Several recorders in
one process share one lock per file. Separate processes writing one file are not supported.

Check a saved log from the command line:
    python -m workflowiq.blackbox verify path/to/audit_log.jsonl
(set WORKFLOWIQ_AUDIT_KEY to check the keyed seal as well)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

GENESIS = "0" * 64  # the "previous hash" of the first entry
EVENTS = ("held", "auto", "refused", "approved", "denied", "failed")
REQUIRED = ("seq", "time", "event", "run", "item", "step", "tool", "args", "status", "decided_by", "reason", "outcome", "prev_hash", "hash")
KEY_ENV = "WORKFLOWIQ_AUDIT_KEY"

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


class AuditError(Exception):
    """The audit log cannot be written, or can no longer be trusted. Whatever was about to happen must not."""


def lock_for(path: Path) -> threading.RLock:
    """One lock per log file, shared by every recorder in this process."""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(Path(path).resolve()), threading.RLock())


def key_from_environment() -> bytes | None:
    value = os.environ.get(KEY_ENV)
    return value.encode("utf-8") if value else None


def entry_hash(entry: dict) -> str:
    """The hash of an entry: everything in it except its own hash and its seal."""
    body = {key: value for key, value in entry.items() if key not in ("hash", "mac")}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def seal(key: bytes, text: str) -> str:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def parse_line(line: str) -> dict | None:
    """One log line as an entry, or None if it is not a whole entry with the right kinds of values."""
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(entry, dict) or any(key not in entry for key in REQUIRED):
        return None
    if not (type(entry["seq"]) is int and type(entry["item"]) is int and type(entry["step"]) is int):
        return None
    if not isinstance(entry["args"], dict):
        return None
    if not all(isinstance(entry[key], str) for key in ("time", "event", "run", "tool", "status", "decided_by",
                                                       "reason", "outcome", "prev_hash", "hash")):
        return None
    return entry


def verify_file(path: Path, anchor_path: Path | None = None, key: bytes | None = None) -> dict:
    """Check a whole log. Returns {"ok", "entries", "head", "problems"}.

    Problems are found as: "corrupt" (a line that is not an entry), "sequence" (numbers not in
    order: entries missing, repeated or reordered), "link" (an entry does not follow the one
    before it), "altered" (an entry's content no longer matches its hash), "mac" (the keyed seal
    is missing or wrong) and "tail" (the head file is missing, damaged, or the log ends before
    the latest entry it remembers). Line numbers are the real line numbers in the file.
    """
    path = Path(path)
    problems: list[dict] = []
    chain: list[str] = []
    previous_hash = GENESIS
    expected_seq = 1
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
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
        if key is not None:
            mac = entry.get("mac")
            if not isinstance(mac, str) or not hmac.compare_digest(mac, seal(key, entry["hash"])):
                problems.append({"line": line_number, "kind": "mac",
                                 "message": "The keyed seal of this entry is missing or wrong: it was not written by the recorder."})
        chain.append(entry["hash"])
        previous_hash = entry["hash"]
        expected_seq = seq + 1

    if anchor_path is not None:
        anchor_path = Path(anchor_path)
        if not anchor_path.exists():
            if chain:
                problems.append({"line": len(lines), "kind": "tail",
                                 "message": "The head file is missing, so cut-off entries cannot be ruled out."})
        else:
            try:
                anchor = json.loads(anchor_path.read_text(encoding="utf-8"))
                count, head = anchor["count"], anchor["head"]
                # The log may be longer than the head file (a crash between the two writes), never shorter.
                if not (type(count) is int and 1 <= count <= len(chain) and chain[count - 1] == head):
                    problems.append({"line": len(lines), "kind": "tail",
                                     "message": f"The log should contain entry {count} with head {str(head)[:12]}, but it does not: entries were removed from the end."})
                elif key is not None and not (isinstance(anchor.get("mac"), str)
                                              and hmac.compare_digest(anchor["mac"], seal(key, f"{count}:{head}"))):
                    problems.append({"line": 0, "kind": "tail", "message": "The head file's keyed seal is missing or wrong."})
            except (ValueError, KeyError, TypeError, RecursionError):
                problems.append({"line": 0, "kind": "tail", "message": "The head file is damaged."})

    return {"ok": not problems, "entries": len(chain), "head": previous_hash, "problems": problems}


def _stat(path: Path):
    try:
        info = path.stat()
        return info.st_size, info.st_mtime_ns
    except OSError:
        return None


class Recorder:
    """Appends entries to the log. Recorders on the same file in one process share a lock and stay in step."""

    def __init__(self, path: Path | str, key: bytes | None = None):
        self.path = Path(path)
        self.anchor_path = self.path.with_name(self.path.name + ".head")
        self.key = key if key is not None else key_from_environment()
        self.lock = lock_for(self.path)
        self._session_key = secrets.token_bytes(32)  # for references when no key is configured
        self._verified = None  # (file stamps, report)
        with self.lock:
            self._load()

    def _load(self) -> None:
        """Read the state of the file: carry on from its last entry, and note whether it can still be trusted."""
        self.seq, self.last_hash = 0, GENESIS
        for entry in reversed(self._read_entries()):
            self.seq, self.last_hash = entry["seq"], entry["hash"]
            break
        self.broken = not verify_file(self.path, self.anchor_path, self.key)["ok"]
        self._size = _stat(self.path)

    def _read_entries(self) -> list[dict]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [entry for entry in map(parse_line, lines) if entry is not None]

    def entries(self) -> list[dict]:
        """Every whole entry in the log, oldest first. Damaged lines are skipped (verify() reports them)."""
        with self.lock:
            return self._read_entries()

    def pseudonym(self, value) -> str:
        """A short keyed reference for personal data, so the log can match two mentions without holding the data."""
        return hmac.new(self.key or self._session_key, str(value).encode("utf-8"), hashlib.sha256).hexdigest()[:16]

    def record(self, event: str, *, run: str, item: int, step: int, tool: str, args: dict,
               status: str, decided_by: str, reason: str = "", outcome: str = "") -> dict:
        """Write one entry and return it. reason is why a decision was made; outcome is what then happened."""
        if event not in EVENTS:
            raise ValueError(f"Unknown event: {event}")
        with self.lock:
            if _stat(self.path) != self._size:
                self._load()  # another recorder wrote, or the file changed: start from what is really there
            if self.broken:
                raise AuditError("The audit log failed its integrity check, so nothing more can be written to it.")
            entry = {
                "seq": self.seq + 1, "time": now(), "event": event, "run": run, "item": item, "step": step,
                "tool": tool, "args": args, "status": status, "decided_by": decided_by, "reason": reason,
                "outcome": outcome, "prev_hash": self.last_hash,
            }
            entry["hash"] = entry_hash(entry)
            if self.key is not None:
                entry["mac"] = seal(self.key, entry["hash"])
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8", newline="\n") as log:
                log.write(json.dumps(entry, sort_keys=True) + "\n")
                log.flush()
                os.fsync(log.fileno())
            self.seq, self.last_hash = entry["seq"], entry["hash"]
            self._size = _stat(self.path)
            self._write_head()
            return entry

    def _write_head(self) -> None:
        head = {"count": self.seq, "head": self.last_hash}
        if self.key is not None:
            head["mac"] = seal(self.key, f"{self.seq}:{self.last_hash}")
        aside = self.anchor_path.with_name(self.anchor_path.name + ".tmp")
        with open(aside, "w", encoding="utf-8") as file:
            file.write(json.dumps(head))
            file.flush()
            os.fsync(file.fileno())
        os.replace(aside, self.anchor_path)

    def verify(self) -> dict:
        """Check the whole log. An unchanged log is not checked again."""
        with self.lock:
            stamp = (_stat(self.path), _stat(self.anchor_path))
            if self._verified is None or self._verified[0] != stamp:
                self._verified = (stamp, verify_file(self.path, self.anchor_path, self.key))
            return self._verified[1]

    def raw(self) -> bytes:
        """The log file exactly as stored, for export."""
        with self.lock:
            return self.path.read_bytes() if self.path.exists() else b""


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "verify":
        sys.exit("Usage: python -m workflowiq.blackbox verify path/to/audit_log.jsonl")
    log = Path(sys.argv[2])
    head_file = log.with_name(log.name + ".head")
    report = verify_file(log, head_file if head_file.exists() else None, key_from_environment())
    print(f"{report['entries']} entries, head {report['head'][:16]}")
    for problem in report["problems"]:
        print(f"  line {problem['line']}: {problem['kind']} - {problem['message']}")
    print("OK: the chain is intact." if report["ok"] else "FAILED: the log was changed.")
    sys.exit(0 if report["ok"] else 1)
