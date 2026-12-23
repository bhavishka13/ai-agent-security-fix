"""Local accounts, roles and sessions for the Approval Desk (standard library only).

Who decided something comes from a login, never from text the person typed.

A users file is JSON:  {"users": [{"name": "mia", "display": "Mia Manager", "roles": ["manager"],
                                    "password_hash": "scrypt$..."}]}
Create the hashes with:  python -m workflowiq.auth hash        (it asks for the password)

Roles:  analyst (start a workflow), manager (decide held items), auditor (read and export the log).
A manager may also start workflows and read the log, but never decides one they started themselves.

Limits: accounts live in a file on this machine, sessions are in memory (a restart logs everyone out),
the cookie has no Secure flag because the app serves plain http on 127.0.0.1, and failed logins are
throttled per account name, not per address.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import unicodedata
from pathlib import Path

ROLES = ("analyst", "manager", "auditor")
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
SESSION_SECONDS = 3600
MAX_FAILURES = 5
LOCKOUT_SECONDS = 300
MAX_TRACKED_NAMES = 10_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = bytes.fromhex(expected)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                                dklen=len(expected))
    except (ValueError, AttributeError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def is_reserved(name: str) -> bool:
    """True for any name that could pass for the system's own label, however it is spaced or punctuated."""
    plain = re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", name)).casefold().strip()
    return plain.startswith("system")


class Throttled(Exception):
    """Too many wrong passwords for this account name. Try again later."""


class Auth:
    def __init__(self, path: Path | str):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.users: dict[str, dict] = {}
        for entry in data["users"]:
            name, display, roles, stored = entry["name"], entry["display"], entry["roles"], entry["password_hash"]
            if not (isinstance(name, str) and name.strip() and isinstance(display, str) and display.strip()
                    and isinstance(stored, str) and isinstance(roles, list) and roles and set(roles) <= set(ROLES)):
                raise ValueError("The users file has an account with a missing or invalid field.")
            if is_reserved(name) or is_reserved(display):
                raise ValueError("A user's name cannot imitate the system's own name.")
            if name in self.users:
                raise ValueError("The users file names the same account twice.")
            self.users[name] = {"name": name, "display": display, "roles": list(roles), "password_hash": stored,
                                "label": f"{display} ({name})"}
        self._dummy = hash_password("not a real password")  # so an unknown name takes as long as a known one
        self._sessions: dict[str, dict] = {}
        self._failures: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def login(self, name, password) -> dict | None:
        """A new session for a correct name and password, None for a wrong one. Raises Throttled after repeated failures."""
        if not isinstance(name, str) or not isinstance(password, str):
            return None
        now = time.time()
        with self._lock:
            if self._failures.get(name, (0, 0.0))[1] > now:
                raise Throttled()
        user = self.users.get(name)
        correct = check_password(password, user["password_hash"] if user else self._dummy)
        with self._lock:
            if not (user and correct):
                if len(self._failures) >= MAX_TRACKED_NAMES:
                    self._failures.clear()
                count = self._failures.get(name, (0, 0.0))[0] + 1
                self._failures[name] = (count, now + LOCKOUT_SECONDS if count >= MAX_FAILURES else 0.0)
                return None
            self._failures.pop(name, None)
            token = secrets.token_urlsafe(32)
            session = {"token": token, "csrf": secrets.token_urlsafe(24), "expires": now + SESSION_SECONDS, "user": user}
            self._sessions = {t: s for t, s in self._sessions.items() if s["expires"] > now}
            self._sessions[token] = session
            return session

    def session(self, token) -> dict | None:
        with self._lock:
            found = self._sessions.get(token)
            if found and found["expires"] > time.time():
                return found
            self._sessions.pop(token, None)
            return None

    def logout(self, token) -> None:
        with self._lock:
            self._sessions.pop(token, None)


if __name__ == "__main__":
    import getpass
    import sys

    if sys.argv[1:] != ["hash"]:
        sys.exit("Usage: python -m workflowiq.auth hash")
    print(hash_password(getpass.getpass("Password: ")))
