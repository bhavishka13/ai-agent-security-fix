# HANDOFF: security review fixes (branch `go-wild`)

All 11 findings from the security review were worked on in the agreed order (1, 3, 2, 4, 5, 6, 8, 7, 9, 10, 11).
Tests were written first for every finding (the new test files failed at import before any fix existed), then the smallest
change that satisfies them. Nothing is committed. `main`, `tests/`, `assistant/model.py`, `assistant/crm.py` and
`REQUIREMENTS.md` are untouched.

**This is a hardened local demo, not a production system.** No independent security review or penetration test was done.
See "Remaining limitations" before putting real data or a network in front of it.

## Test results

`.\.venv\Scripts\python -m pytest tests workflowiq/tests -q` gives **234 passed** (about 77 s):
9 original assistant tests, 13 + 76 existing WorkflowIQ tests, 66 for Finding 1 (`test_discount_cap.py`) and 70 in
`test_hardening.py` for Findings 2 to 11. No existing assertion was weakened or deleted.
The only change to an existing test file is a helper: `Client.json` in `test_desk_audit.py` now adds the item's `ref` to
`/api/decide` calls for a real item (Finding 3), so every old test still sends the same id, choice and name.

## What was done, per finding

| # | Finding | Fix | Main files |
|---|---|---|---|
| 1 | Discount limit was per action, so 10% x 5 = 50% | `DiscountLedger`: exact `Decimal` totals per deal, check-and-reserve under one lock, limit 10% total. Deal id comes only from the CRM record, never the request. Zero, negative, NaN, infinite, non-numeric and >100% values are rejected outright (no manager is asked). Accounts with no CRM record get no discount. A manager's yes is counted exactly once; held, denied, refused and skipped discounts never count. The ledger is rebuilt from the audit log at startup. | `assistant/ledger.py` (new), `assistant/tools.py`, `assistant/agent.py` (`Request.ledger`), `workflowiq/desk.py`, `server.py` |
| 3 | A stale "approve item 2" could decide a different workflow | Every item has a `ref` (hash of run, id, step, tool, args). `/api/decide` requires it: wrong or old ref gives 409, missing gives 400. | `desk.py`, `server.py`, `index.html` |
| 2 | Audit write came after the action (not fail-closed) | An outcome only counts once its audit entry is written. On a failed write the discount total is put back, the item keeps its state and the API answers 503. `failed` is a new event for "approved, then refused by the rules" (it was wrongly shown as approved). | `desk.py`, `blackbox.py` (`AuditError`) |
| 4 | Approver was a typed name | Optional logins (`--users users.json`): scrypt password hashes, HttpOnly SameSite=Strict session cookie, CSRF header, roles (analyst, manager, auditor), lockout after 5 wrong passwords, separation of duties (nobody decides a workflow they started), `decided_by` taken from the login. Users cannot be named like the system. Without logins (demo mode) a typed name cannot imitate the system label. | `workflowiq/auth.py` (new), `server.py` |
| 5 | No Host/Origin checks, no security headers | Host must be this server's own address; a present Origin must match. CSP (script nonce, `default-src 'none'`), `X-Frame-Options: DENY`, `Cache-Control: no-store`, `Referrer-Policy`, CORP, and the `Server` header no longer shows the Python version. | `server.py` |
| 6 | Log tampering: deleting `.head`, truncate then append, half-written head, unkeyed chain | A missing or damaged head file fails verification. The head is replaced atomically. A recorder that finds the log damaged refuses to write (`AuditError`), so a cut cannot be hidden by new entries. Optional keyed HMAC seal on every entry and on the head (`WORKFLOWIQ_AUDIT_KEY`), so recomputing hashes without the key is caught. | `blackbox.py` |
| 8 | Two recorders forked the chain; unlocked reads | One lock per log file shared by all recorders in the process; a recorder re-reads the file when it changed under it. `entries`, `verify`, `raw`, `state` and `audit` all read under the lock. | `blackbox.py`, `server.py` |
| 7 | `Content-Length: -1`, no timeouts, flooding | Strict Content-Length (digits only, else 400; over 100 KB gives 413). 10 s socket timeout. Max 20 analyses per minute (429). The analyzer already caps a workflow at 40 steps. An unchanged log is not re-verified on every read. | `server.py`, `blackbox.py` |
| 9 | Unhandled exceptions, leaky 400s | Non-object JSON, deep nesting and bad JSON give a plain 400 with fixed messages; any unexpected error gives a plain 500 with no details; the server keeps serving. | `server.py` |
| 10 | Email recipient and deal summary in the audit log | `send_email` is logged as keyed references (`to_ref`, `subject_ref`, `body_mac`) and the outcome has the recipient replaced. The approver still sees the full email on screen. Log export needs the auditor or manager role when logins are on. | `desk.py`, `blackbox.py` (`pseudonym`) |
| 11 | Smaller gaps | Real line numbers when the log has blank lines; entries with wrong value types (string `seq`, non-object `args`, ...) count as damaged; no discount above 100%; items approved but refused by the rules are `failed`, not `approved`; `/api/audit` lists `unresolved` held items from earlier runs. | `blackbox.py`, `ledger.py`, `desk.py`, `server.py` |

## Files changed

New: `assistant/ledger.py`, `workflowiq/auth.py`, `workflowiq/tests/test_discount_cap.py`, `workflowiq/tests/test_hardening.py`, `HANDOFF.md`.
Changed: `assistant/tools.py`, `assistant/agent.py`, `workflowiq/blackbox.py`, `desk.py`, `server.py`, `__main__.py`,
`static/index.html` (sends `ref`; labels for the `failed` status/event), `workflowiq/tests/test_desk_audit.py` (helper only).

## Decisions and trade-offs (please confirm)

1. **Rules changed in `apply_discount`:** a manager can no longer approve 0, negative, NaN or >100% discounts (before, their yes applied them). The 10% limit is now a running total per deal, not per action. Manager-approved discounts are not capped below 100%.
2. **No extra audit entries.** To keep entry counts (existing tests expect them), fail-closed is done by "compute, record, roll back if the write fails", not by a write-ahead intent entry. That is safe here because the desk's actions only produce in-memory results. **A real integration that sends emails or books meetings must write an intent entry before it dispatches.**
3. **Superseded/abandoned held items are reported, not logged.** Closing them with log entries would change existing expected counts, so `/api/audit` returns them as `unresolved` instead.
4. **Discount ledger is rebuilt from the audit log (interim).** If the log is deleted or replaced, the discount totals reset to zero, and discounts already given can be given again. With the keyed seal and head file, a tampered log is detected and the recorder refuses to write, but the server still starts and the ledger is rebuilt from whatever entries parse. Keep the log on protected storage and back it up; a separate durable store for the totals is the proper fix.
5. Email references use the audit key when set, otherwise a random per-process key (references then differ after a restart).

## Remaining limitations and risks

- **No login screen in the dashboard.** Logins, roles and CSRF work through the API (`/api/login`), but `index.html` has no login form, so with `--users` the page cannot be used yet. Demo mode (no `--users`) still works with a typed name, which is **unverified** and recorded as typed.
- **Sessions are in memory;** no Secure cookie flag (plain http on 127.0.0.1); lockout is per account name, not per address; no password change, reset or admin UI. A users file must be created by hand (`python -m workflowiq.auth hash` makes a hash).
- **The audit key is only as safe as where you keep it.** Anyone with the key and the files can forge a log. There is no external checkpoint of the head hash yet, and nothing protects against changes between checkpoints. There is no "reseal" tool: a broken log must be moved aside by an operator, and the server will refuse writes until then.
- **Single process only.** The lock is in-process. Two processes writing one log can still fork the chain.
- **Personal data:** reasons typed by approvers still go in the log as typed. No retention or deletion rule exists. Files are plain text (no encryption at rest; the standard library has no AES). Audit-log entries for non-email tools keep their readable arguments (account id, percentage).
- **A NaN in a desk item's args** is written to the log as the non-standard JSON token `NaN` (such items are refused, but the entry is still written).
- **Rate limit** is one global counter, not per client. **CSP** keeps `style-src 'unsafe-inline'` because the page uses inline styles.
- **`REQUIREMENTS.md` line 10 and 17:** booking a meeting needs a person (as you decided earlier), and a manager's yes is still unbounded up to 100%. No cap on manager-approved totals was added.
- Not run: a browser test of the dashboard after the CSP and `ref` changes (only the HTTP-level tests were run), and any external security review.

## Recommended next steps

1. Add a login form and session handling to the dashboard, then run the page in `--users` mode in a real browser.
2. Move discount totals and the audit log to a database with transactions, and add two-phase (intent, then dispatch) recording before any real email or calendar integration.
3. Keep the audit key in a secret store; publish the head hash externally on a schedule; add an operator "reseal" procedure.
4. Add a maximum manager-approved discount, a retention policy and encryption at rest for the log.
5. Get an independent security review before any deployment beyond this machine.
