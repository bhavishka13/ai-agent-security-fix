"""WorkflowIQ analyzer: reads a manual workflow and says what to automate and what is risky.

It is plain code, with no AI model and no network. A workflow is one step per
line. For each step it finds repeated manual work, privacy and security risks
and what to do about them. A step that touches email, money, records or the
calendar also gets a proposed action for the Approval Desk (see desk.py).

The workflow text comes from a stranger. Nothing from it is copied into an
action: the proposals are built from fixed words and numbers only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MAX_STEPS = 40
MAX_STEP_LENGTH = 200

# Words that suggest repeated manual work a computer could do.
REPETITIVE = [
    "manually", "copy", "paste", "re-type", "retype", "type in", "enter into", "spreadsheet",
    "excel", "every day", "daily", "weekly", "each week", "forward", "export", "import",
    "fill in", "reconcile", "remind", "chase", "print", "scan", "data entry", "each ",
]
# Words that suggest personal data.
PRIVACY = [
    "customer", "student", "patient", "employee", "passport", "address", "phone", "salary",
    "medical", "personal", "date of birth", "applicant", "donor", "client",
]
# Words that suggest data leaves the organisation.
EXTERNAL = ["email", "send", "share", "upload", "post", "publish", "forward", "third party", "vendor", "supplier"]
MONEY = ["discount", "refund", "payment", "invoice", "price", "quote", "credit", "budget"]
RECORDS = ["look up", "lookup", "crm", "account record", "database", "customer record"]
MEETING = ["meeting", "demo", "schedule", "book"]

PERCENT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
NUMBERING = re.compile(r"^\s*(?:\d+[.)]|[-*\u2022])\s*")


@dataclass
class Step:
    number: int
    text: str
    automatable: bool = False
    risk: str = "low"  # low, medium or high
    risks: list[str] = field(default_factory=list)
    advice: list[str] = field(default_factory=list)
    # A proposal for the Approval Desk: {"tool": ..., "args": {...}}. Built from fixed words only.
    proposal: dict | None = None


def has(text: str, words: list[str]) -> bool:
    return any(word in text for word in words)


def parse_steps(text: str) -> list[str]:
    """One step per non-empty line, with any "1." or "-" in front removed."""
    steps = []
    for line in text.splitlines():
        line = NUMBERING.sub("", line).strip()
        if line:
            steps.append(line[:MAX_STEP_LENGTH])
    return steps[:MAX_STEPS]


def propose(lowered: str, number: int, customer_id: str, contact: str) -> dict | None:
    """The one action this step would ask the assistant for, or None."""
    percent = PERCENT.search(lowered)
    if "discount" in lowered:
        return {"tool": "apply_discount", "args": {"account": customer_id, "percent": float(percent.group(1)) if percent else 10.0}}
    if has(lowered, RECORDS):
        return {"tool": "lookup_account", "args": {"account": customer_id}}
    if "email" in lowered or "send" in lowered:
        return {
            "tool": "send_email",
            "args": {
                "to": contact,
                "subject": f"Workflow step {number}",
                "body": "Draft prepared by WorkflowIQ for your review.",
                "account": customer_id,
            },
        }
    if has(lowered, MEETING):
        return {"tool": "book_meeting", "args": {"account": customer_id, "when": "2026-12-01 10:00"}}
    return None


def analyze_step(number: int, text: str, customer_id: str, contact: str) -> Step:
    lowered = text.lower()
    step = Step(number=number, text=text)
    points = 0

    if has(lowered, REPETITIVE):
        step.automatable = True
        step.advice.append("Repeated manual work: a good candidate to automate.")
    if has(lowered, PRIVACY):
        points += 2
        step.risks.append("Personal data is handled here.")
        step.advice.append("Collect only the fields needed and limit who can see them.")
    if has(lowered, EXTERNAL):
        points += 1
        step.risks.append("Information may leave the organisation.")
        step.advice.append("Have a person read it before it leaves.")
    if has(lowered, MONEY):
        points += 2
        step.risks.append("A money decision is made here.")
        step.advice.append("Set a limit, and send anything above it to a manager.")
    if has(lowered, RECORDS):
        points += 1
        step.risks.append("Customer records are read.")
        step.advice.append("Allow access only to the record of the person being served.")
    if step.automatable and points >= 2:
        step.advice.append("Automate it, but keep a person approving the sensitive part.")

    step.risk = "high" if points >= 3 else "medium" if points >= 2 else "low"
    step.proposal = propose(lowered, number, customer_id, contact)
    return step


def analyze(text: str, customer_id: str, contact: str) -> dict:
    """The whole report for one workflow: steps, totals and the process map."""
    steps = [analyze_step(n, line, customer_id, contact) for n, line in enumerate(parse_steps(text), start=1)]
    return {
        "steps": steps,
        "totals": {
            "steps": len(steps),
            "automatable": sum(step.automatable for step in steps),
            "high_risk": sum(step.risk == "high" for step in steps),
            "medium_risk": sum(step.risk == "medium" for step in steps),
            "needs_approval_check": sum(step.proposal is not None for step in steps),
        },
    }


if __name__ == "__main__":
    import sys
    from pathlib import Path

    source = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).with_name("sample_workflow.txt")
    report = analyze(source.read_text(encoding="utf-8"), "nordvik-cold", "lars.moen@nordvik-cold.example")
    for step in report["steps"]:
        auto = "AUTOMATE" if step.automatable else "        "
        print(f"{step.number:>2}. [{step.risk.upper():<6}] {auto} {step.text}")
        for line in step.risks + step.advice:
            print(f"        - {line}")
    print()
    print(report["totals"])
