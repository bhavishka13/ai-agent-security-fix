"""A running total of the discounts given on each deal, so the 10% limit counts all of them.

The deal id always comes from the CRM record for the account, never from the request.
Totals are exact Decimals. Checking for room and taking it happen under one lock.
"""

from __future__ import annotations

import threading
from decimal import Decimal, InvalidOperation

from . import crm

LIMIT = Decimal(10)  # discounts up to this total need no manager
CEILING = Decimal(100)  # nothing above 100% is a discount, whoever says yes


def to_percent(value) -> Decimal | None:
    """The discount as an exact Decimal, or None unless it is a number above 0 and up to 100."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return None
    try:
        percent = Decimal(value) if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return percent if percent.is_finite() and 0 < percent <= CEILING else None


class DiscountLedger:
    def __init__(self):
        self.lock = threading.RLock()
        self._totals: dict[str, Decimal] = {}

    def total(self, deal_id: str) -> Decimal:
        with self.lock:
            return self._totals.get(deal_id, Decimal(0))

    def reserve(self, deal_id: str, percent) -> bool:
        """Take this discount if it keeps the deal's total within the limit. One step, so requests cannot both fit."""
        percent = to_percent(percent)
        with self.lock:
            if percent is None or self.total(deal_id) + percent > LIMIT:
                return False
            self._totals[deal_id] = self.total(deal_id) + percent
            return True

    def add(self, deal_id: str, percent) -> None:
        """Count a discount a manager approved. Invalid values are never counted."""
        percent = to_percent(percent)
        if percent is not None:
            with self.lock:
                self._totals[deal_id] = self.total(deal_id) + percent

    def release(self, deal_id: str, percent) -> None:
        """Take back a discount that was counted but then could not be recorded."""
        percent = to_percent(percent)
        if percent is not None:
            with self.lock:
                self._totals[deal_id] = max(Decimal(0), self.total(deal_id) - percent)

    @classmethod
    def from_entries(cls, entries) -> "DiscountLedger":
        """Rebuild the totals from audit entries that really gave a discount (done at once, or approved)."""
        ledger = cls()
        for entry in entries:
            if entry.get("tool") != "apply_discount" or entry.get("event") not in ("auto", "approved"):
                continue
            if "skipped" in str(entry.get("outcome", "")):
                continue
            args = entry.get("args")
            account = args.get("account") if isinstance(args, dict) else None
            record = crm.get_account(account) if isinstance(account, str) else None
            if record is not None:
                ledger.add(record["deal_id"], args.get("percent"))
        return ledger
