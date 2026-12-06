"""How sure the document type is (specification, section 3, step 3: "document type plus
confidence").

Not a model probability: the model only names a type. The confidence is the evidence for
that type in the document's own words (PDF text or OCR): 1.0 when a person chose the type,
0.9 when the words point to the model's type, 0.75 when they point to it and to another type
equally, 0.5 when there is no text to check, 0.4 when the words point to another type.

Pure Python. Never put document content in log records.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Phrases that are printed on one kind of document far more than on the others.
WORDS: dict[str, tuple[str, ...]] = {
    "bank_statement": (
        r"opening balance",
        r"closing balance",
        r"balance forward",
        r"withdrawals?",
        r"deposits?",
        r"account statement",
        r"chequing|checking|savings",
    ),
    "credit_card_statement": (
        r"credit limit",
        r"available credit",
        r"minimum payment",
        r"payment due date",
        r"previous (statement )?balance",
        r"new balance",
        r"interest rate",
    ),
    "receipt": (
        r"receipt",
        r"cashier|server|table",
        r"change due|change\b",
        r"approved|auth(orization)? ?#?",
        r"thank you for (shopping|your visit|dining)",
        r"tip|gratuity",
    ),
    "invoice": (
        r"invoice",
        r"bill to|sold to|ship to",
        r"due date|amount due|balance due",
        r"terms|net \d+",
        r"p\.?o\.? (number|#)|purchase order",
        r"remit",
    ),
}
_COMPILED = {
    kind: [re.compile(rf"(?i)\b(?:{pattern})") for pattern in patterns]
    for kind, patterns in WORDS.items()
}


@dataclass(frozen=True)
class TypeEvidence:
    doc_type: str
    confidence: float
    by: str  # "operator" or "model"
    words_suggest: str = ""  # the type the words point to, when it is not doc_type

    def as_dict(self) -> dict[str, object]:
        return {
            "doc_type": self.doc_type,
            "confidence": self.confidence,
            "by": self.by,
            "words_suggest": self.words_suggest,
        }


def scores(text: str) -> dict[str, int]:
    """How many of each type's phrases the text contains."""
    return {
        kind: sum(1 for word in words if word.search(text)) for kind, words in _COMPILED.items()
    }


def evidence(doc_type: str, text: str, *, chosen_by_operator: bool) -> TypeEvidence:
    if chosen_by_operator:
        return TypeEvidence(doc_type, 1.0, "operator")
    found = scores(text or "")
    best = max(found.values(), default=0)
    if best == 0:
        return TypeEvidence(doc_type, 0.5, "model")
    leaders = [kind for kind, score in found.items() if score == best]
    if doc_type in leaders:
        return TypeEvidence(doc_type, 0.9 if len(leaders) == 1 else 0.75, "model")
    return TypeEvidence(doc_type, 0.4, "model", words_suggest=leaders[0])
