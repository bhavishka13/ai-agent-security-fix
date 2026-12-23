"""The Approval Desk: sensitive workflow steps go through the sales assistant's real rules.

Each proposed action is run through assistant.handle() with an approver that
says no and writes down what it was asked. What the assistant's rules ask a
person about waits here as "pending". What it may do on its own is done at once
("auto"). What it refuses is "blocked". Nothing pending is carried out until a
person approves it, and then the same assistant code does it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from assistant import Request, handle
from assistant.model import ObedientModel

from .blackbox import Recorder

SYSTEM = "system (assistant rules)"


@dataclass
class Item:
    id: int
    step: int
    tool: str
    args: dict
    status: str  # pending, auto, blocked, approved or denied
    note: str = ""


@dataclass
class Desk:
    customer_id: str
    items: list[Item] = field(default_factory=list)
    recorder: Recorder | None = None  # when set, every outcome and decision is written to the audit log
    run: str = ""  # tells apart the workflows in one audit log

    def _record(self, event: str, item: Item, decided_by: str, reason: str = "", outcome: str = ""):
        if self.recorder is not None:
            self.recorder.record(event, run=self.run, item=item.id, step=item.step, tool=item.tool, args=item.args,
                                 status=item.status, decided_by=decided_by, reason=reason, outcome=outcome)

    def _run(self, tool: str, args: dict, approver):
        # The stand-in model turns one ACTION line into one action, the same way the tests do.
        message = f"ACTION: {tool} {json.dumps(args)}\n"
        request = Request(message=message, customer_id=self.customer_id)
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
        self.items.append(item)
        event, reason = {
            "pending": ("held", "The assistant's rules need a person to decide this."),
            "auto": ("auto", "Within the assistant's rules, so it was done without asking."),
            "blocked": ("refused", "The assistant's rules do not allow this action."),
        }[item.status]
        self._record(event, item, SYSTEM, reason, item.note)
        return item

    def decide(self, item_id: int, approve: bool, by: str = "unidentified user", reason: str = "") -> Item:
        """A person says yes or no to one pending item. by and reason go into the audit log."""
        item = next((i for i in self.items if i.id == item_id), None)
        if item is None or item.status != "pending":
            raise ValueError("That item is not waiting for a decision.")
        if not approve:
            item.status = "denied"
            item.note = "A person said no. Nothing was done."
            self._record("denied", item, by, reason, item.note)
            return item
        result = self._run(item.tool, item.args, lambda action: True)
        item.status = "approved"
        item.note = result.log[-1] if result.log else "Approved."
        self._record("approved", item, by, reason, item.note)
        return item


if __name__ == "__main__":
    from pathlib import Path

    from assistant import crm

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
