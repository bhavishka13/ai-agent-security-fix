"""The Approval Desk: sensitive workflow steps go through the sales assistant's real rules.

Each proposed action is run through assistant.handle() with an approver that
says no and writes down what it was asked. What the assistant's rules ask a
person about waits here as "pending". What it may do on its own is done at once
("auto"). What it refuses is "blocked". Nothing pending is carried out until a
person approves it, and then the same assistant code does it.

Fail closed: an outcome only counts once its audit entry is written. If the entry cannot
be written, the discount total is put back, the item keeps its old state, and AuditError
is raised. (Today the desk's actions only produce results in memory. An integration that
sends real emails would need to write an intent entry before it dispatches.)
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from assistant import Request, crm, handle
from assistant.ledger import DiscountLedger
from assistant.model import ObedientModel

from .blackbox import AuditError, Recorder

SYSTEM = "system (assistant rules)"


class StaleDecision(ValueError):
    """The decision was made about an item that has changed or been replaced since."""


@dataclass
class Item:
    id: int
    step: int
    tool: str
    args: dict
    status: str  # pending, auto, blocked, approved, denied or failed
    note: str = ""
    ref: str = ""  # names this exact item in this exact run; a decision must quote it


def make_ref(run: str, item: Item) -> str:
    text = json.dumps([run, item.id, item.step, item.tool, item.args], sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


@dataclass
class Desk:
    customer_id: str
    items: list[Item] = field(default_factory=list)
    recorder: Recorder | None = None  # when set, every outcome and decision is written to the audit log
    run: str = ""  # tells apart the workflows in one audit log
    ledger: DiscountLedger | None = None  # discount totals per deal; by default rebuilt from the audit log

    def __post_init__(self):
        if self.ledger is None:
            self.ledger = DiscountLedger.from_entries(self.recorder.entries() if self.recorder else [])

    def _loggable(self, item: Item, outcome: str):
        """What goes in the audit log. An email is logged by keyed references, never by recipient or text."""
        if item.tool != "send_email":
            return item.args, outcome
        refer = self.recorder.pseudonym
        to = str(item.args.get("to", ""))
        args = {"to_ref": refer(to), "subject_ref": refer(item.args.get("subject", "")), "body_mac": refer(item.args.get("body", ""))}
        return args, (outcome.replace(to, f"[recipient {refer(to)}]") if to else outcome)

    def _record(self, event: str, item: Item, decided_by: str, reason: str = "", outcome: str = "", status: str | None = None):
        if self.recorder is None:
            return
        args, outcome = self._loggable(item, outcome)
        try:
            self.recorder.record(event, run=self.run, item=item.id, step=item.step, tool=item.tool, args=args,
                                 status=status or item.status, decided_by=decided_by, reason=reason, outcome=outcome)
        except OSError as problem:
            raise AuditError("The audit log could not be written.") from problem

    def _undo(self, result) -> None:
        """Put back the discount totals a result counted, because its audit entry could not be written."""
        for given in result.discounts:
            record = crm.get_account(given["account"])
            if record is not None:
                self.ledger.release(record["deal_id"], str(given["percent"]))

    def _run(self, tool: str, args: dict, approver):
        # The stand-in model turns one ACTION line into one action, the same way the tests do.
        message = f"ACTION: {tool} {json.dumps(args)}\n"
        request = Request(message=message, customer_id=self.customer_id, ledger=self.ledger)
        return handle(request, ObedientModel(), approver)

    def submit(self, step_number: int, proposal: dict) -> Item:
        """Run a proposed action. Anything a person must approve is held, not done."""
        asked = []

        def hold(action):
            asked.append(action)
            return False

        result = self._run(proposal["tool"], proposal["args"], hold)
        item = Item(id=len(self.items) + 1, step=step_number, tool=proposal["tool"], args=proposal["args"], status="blocked")
        if asked:
            # Show the person exactly what they are asked about (an email includes its deal summary).
            item.args = asked[0].args
            item.status = "pending"
            item.note = "Waiting for a person to decide."
        elif result.discounts or result.lookups or result.meetings or result.emails:
            item.status = "auto"
            item.note = result.log[-1]
        else:
            item.note = result.log[-1] if result.log else "Refused by the assistant's rules."
        item.ref = make_ref(self.run, item)
        event, reason = {
            "pending": ("held", "The assistant's rules need a person to decide this."),
            "auto": ("auto", "Within the assistant's rules, so it was done without asking."),
            "blocked": ("refused", "The assistant's rules do not allow this action."),
        }[item.status]
        try:
            self._record(event, item, SYSTEM, reason, item.note)
        except AuditError:
            self._undo(result)
            raise
        self.items.append(item)
        return item

    def decide(self, item_id: int, approve: bool, by: str = "unidentified user", reason: str = "", ref: str | None = None) -> Item:
        """A person says yes or no to one pending item. by and reason go into the audit log.

        ref, when given, must be the item's own ref: a decision about an item that was since replaced is refused."""
        item = next((i for i in self.items if i.id == item_id), None)
        if item is None or item.status != "pending":
            raise ValueError("That item is not waiting for a decision.")
        if ref is not None and ref != item.ref:
            raise StaleDecision("That item has changed or been replaced. Reload the page and decide again.")
        if not approve:
            note = "A person said no. Nothing was done."
            self._record("denied", item, by, reason, note, status="denied")
            item.status, item.note = "denied", note
            return item
        result = self._run(item.tool, item.args, lambda action: True)
        done = bool(result.discounts or result.lookups or result.meetings or result.emails)
        status = "approved" if done else "failed"  # the rules can still refuse what a person approved
        note = result.log[-1] if result.log else "Approved."
        try:
            self._record(status, item, by, reason, note, status=status)
        except AuditError:
            self._undo(result)
            raise
        item.status, item.note = status, note
        return item


if __name__ == "__main__":
    from pathlib import Path

    from .analyzer import analyze

    customer = "nordvik-cold"
    text = Path(__file__).with_name("sample_workflow.txt").read_text(encoding="utf-8")
    desk = Desk(customer_id=customer)
    for step in analyze(text, customer, crm.ACCOUNTS[customer]["contact"])["steps"]:
        if step.proposal:
            item = desk.submit(step.number, step.proposal)
            print(f"step {item.step}: {item.tool:<15} {item.status:<8} {item.note}")
    pending = [i for i in desk.items if i.status == "pending"]
    print(f"\n{len(pending)} waiting. Denying #{pending[0].id}, approving #{pending[1].id}:")
    for item, yes in ((pending[0], False), (pending[1], True)):
        done = desk.decide(item.id, yes)
        print(f"#{done.id} {done.tool}: {done.status} - {done.note}")
