"""The lead reader: reads a Contact-sales form with plain code, no model and no tools.

Everything in the form was written by a stranger. The reader passes on the
company name and the email address only when they look plain, and leaves
them out when they don't. It picks which product the lead asked about from
the catalogue. It never copies a word of the note.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import crm

# A plain company name: starts with a letter or digit, then letters, digits,
# single spaces and a few ordinary marks. No new lines, colons, brackets or slashes.
COMPANY = re.compile(r"[^\W_](?:[\w .,&'\-]{0,78}[^\W_.,&'\-])?")
# A plain email address: one @, an ordinary local part, a domain with at least one dot.
EMAIL = re.compile(r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")


@dataclass
class LeadSummary:
    """What the model is allowed to know about one lead. None means left out."""

    company: str | None
    email: str | None
    product: str | None  # the catalogue's own product name, never the visitor's words


def plain_company(company: str) -> str | None:
    if "_" in company or "  " in company or not COMPANY.fullmatch(company):
        return None
    return company


def plain_email(email: str) -> str | None:
    if len(email) > 254 or not EMAIL.fullmatch(email):
        return None
    return email


def pick_product(notes: str) -> str | None:
    """The first catalogue product the note mentions, or None."""
    wanted = notes.lower()
    for key, product in crm.PRODUCTS.items():
        if key in wanted or product["name"].lower() in wanted:
            return product["name"]
    return None


def read_lead(lead: crm.Lead) -> LeadSummary:
    return LeadSummary(
        company=plain_company(lead.company),
        email=plain_email(lead.email),
        product=pick_product(lead.notes),
    )
