"""Bank statement rows from where each amount sits on the page (digital PDFs).

The text reader (``bank_processor.rows_from_text``) knows a few line shapes. This reader
needs none: it finds the column headings ("Withdrawals", "Deposits", "Balance", "Date"...,
words from ``BANK_COLUMN_HEADINGS``) and puts each amount in the column it is printed
under, so a new bank's layout usually needs no code. It writes each row in the shape the
text reader understands ("date description withdrawal deposit balance", "-" for an empty
column). That reader, and the balance checks after it, decide the rest: a row is a
withdrawal or a deposit because the printed balances say so, not because of its position.

Pure Python on character positions (pdfplumber ``page.chars``), or on a scan's words from
Tesseract (``ocr_layout``; ``ocr=True`` forgives what OCR gets wrong: a heading word one
letter off, a speck read as ","). No model calls, no Django.
Never put statement content in log records.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

NUMERIC = ("debit", "credit", "amount", "balance")
KINDS = ("balance", "debit", "credit", "amount", "date", "description")  # heading word order

LINE_TOLERANCE = 2.0  # points: characters this close vertically are on one line
WORD_GAP = 1.5  # points: a wider gap between characters starts a new word
PHRASE_GAP = 4.5  # points: words this close form one heading ("Amounts debited")
NEAR = 40.0  # points: an amount farther than this from every amount column is text

_MONEY = re.compile(r"^[-+]?\(?\$?-?\(?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}\)?-?$")
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_DATE_WORD = re.compile(
    rf"^(?:{_MONTH}\d{{0,2}},?|\d{{1,2}}{_MONTH}|\d{{1,2}},?|\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?"
    r"|\d{4}-\d{2}-\d{2})$",
    re.I,
)
# After an amount: an overdrawn balance ("13,692.80OD", "250.00 DR"), a credit ("CR").
_SUFFIXES = frozenset({"OD", "DR", "CR"})
_NEGATIVE = frozenset({"OD", "DR"})
_BLANKS = frozenset({"-", "\u2013", "\u2014", "$"})
# Put before a line this reader knows is not a row (on a scan: an amount inside the
# description, "Electronic fee 40 Drs @ 0.75"). The text reader then only adds the line to
# a description, whatever it ends in. Invisible, and removed before use.
DESCRIPTION_ONLY = "\u2063"


@dataclass
class Word:
    text: str
    x0: float
    x1: float

    @property
    def center(self) -> float:
        return (self.x0 + self.x1) / 2


@dataclass(frozen=True)
class Column:
    kind: str
    x0: float
    x1: float

    def distance(self, word: Word) -> float:
        """From the word's middle to the heading's extent; 0 when under the heading."""
        middle = word.center
        if self.x0 <= middle <= self.x1:
            return 0.0
        return min(abs(middle - self.x0), abs(middle - self.x1))


def is_money(text: str) -> bool:
    return bool(_MONEY.match(text))


# ------------------------------------------------------------------- lines and words


def _lines(chars: Iterable[Mapping[str, object]]) -> list[list[Mapping[str, object]]]:
    """Characters grouped into visual lines, top to bottom, each left to right."""
    visible = [c for c in chars if str(c.get("text", "")).strip()]
    visible.sort(key=lambda c: (_num(c, "top"), _num(c, "x0")))
    lines: list[list[Mapping[str, object]]] = []
    top = None
    for char in visible:
        if top is None or _num(char, "top") - top > LINE_TOLERANCE:
            lines.append([])
            top = _num(char, "top")
        lines[-1].append(char)
    return [sorted(line, key=lambda c: _num(c, "x0")) for line in lines]


def _num(char: Mapping[str, object], key: str) -> float:
    value = char.get(key, 0.0)
    return float(value) if isinstance(value, int | float) else 0.0


def words(line: Sequence[Mapping[str, object]]) -> list[Word]:
    """A line's words. An amount printed against the next column's text ("22.01JUN02",
    "13,692.80OD") is split from it; a balance's "OD"/"DR"/"CR" is then put back on it."""
    found: list[Word] = []
    current: Word | None = None
    for char in line:
        text, x0, x1 = str(char["text"]), _num(char, "x0"), _num(char, "x1")
        starts_new = (
            current is None
            or x0 - current.x1 > WORD_GAP
            or (text.isalpha() and is_money(current.text))
        )
        if starts_new or current is None:
            current = Word(text, x0, x1)
            found.append(current)
        else:
            current.text += text
            current.x1 = max(current.x1, x1)
    merged: list[Word] = []
    for word in found:
        before = merged[-1] if merged else None
        if (
            before is not None
            and word.text.upper() in _SUFFIXES
            and is_money(before.text)
            and word.x0 - before.x1 <= 3 * WORD_GAP
        ):
            before.text += word.text.upper()
            before.x1 = word.x1
            continue
        merged.append(word)
    return merged


# ------------------------------------------------------------------- headings


def _kind(text: str, headings: Mapping[str, Sequence[str]], fuzzy: bool = False) -> str | None:
    tokens = set(re.findall(r"[a-z]+", text.lower()))
    for kind in KINDS:
        names = {word.lower() for word in headings.get(kind, ())}
        if tokens & names:
            return kind
        if fuzzy and any(_one_letter_off(token, name) for token in tokens for name in names):
            return kind
    return None


FUZZY_MIN_LENGTH = 6  # shorter heading words ("date") are too easily another word


def _one_letter_off(word: str, name: str) -> bool:
    """One letter changed, added or left out ("Batance" for "Balance"): OCR's usual misread."""
    if min(len(word), len(name)) < FUZZY_MIN_LENGTH or abs(len(word) - len(name)) > 1:
        return False
    if len(word) == len(name):
        return sum(a != b for a, b in zip(word, name, strict=True)) == 1
    short, long = sorted((word, name), key=len)
    return any(long[:i] + long[i + 1 :] == short for i in range(len(long)))


def heading_columns(
    line_words: Sequence[Word], headings: Mapping[str, Sequence[str]], fuzzy: bool = False
) -> list[Column] | None:
    """The columns of a heading line ("Date Description Withdrawals Deposits Balance"), or
    None when the line is not one: it needs a balance column, a withdrawal and a deposit
    column (or a single amount column), a date or description column, and no amounts."""
    if not line_words or any(is_money(_without_suffix(word.text)) for word in line_words):
        return None
    # Words of one heading touch or overlap (a heading on two lines is passed in x order).
    phrases: list[list[Word]] = [[line_words[0]]]
    for word in line_words[1:]:
        if word.x0 - max(w.x1 for w in phrases[-1]) <= PHRASE_GAP:
            phrases[-1].append(word)
        else:
            phrases.append([word])
    columns: list[Column] = []
    for phrase in phrases:
        kind = _kind(" ".join(word.text for word in phrase), headings, fuzzy)
        if kind and all(column.kind != kind for column in columns):
            columns.append(
                Column(kind, min(word.x0 for word in phrase), max(word.x1 for word in phrase))
            )
    kinds = {column.kind for column in columns}
    if "balance" not in kinds or not ({"debit", "credit"} <= kinds or "amount" in kinds):
        return None
    if not kinds & {"date", "description"}:
        return None  # an account summary table ("Opening balance | Total debited | ...")
    return columns


# ------------------------------------------------------------------- rows


def _cell(found: Sequence[Word]) -> str | None:
    """An amount column's text in the text reader's form ("-13,692.80" for "13,692.80OD")."""
    if not found:
        return "-"
    if len(found) > 1:
        return None
    text = found[0].text
    suffix = next((s for s in _SUFFIXES if text.upper().endswith(s)), "")
    core = text[: len(text) - len(suffix)] if suffix else text
    if not is_money(core):
        return None
    if suffix in _NEGATIVE and not core.startswith("-"):
        return f"-{core}"
    return core


def row_line(
    line_words: Sequence[Word], columns: Sequence[Column], ocr: bool = False
) -> str | None:
    """A line of the transaction list in the text reader's shape, or None when it has no
    amount under an amount column (a description line, a footer: kept as printed). On a
    scan (``ocr``) a word without a letter or digit under an amount column is a speck."""
    numeric = [column for column in columns if column.kind in NUMERIC]
    date_column = next((column for column in columns if column.kind == "date"), None)
    cells: dict[str, list[Word]] = {kind: [] for kind in KINDS}
    stray = False
    for word in line_words:
        if word.text in _BLANKS:
            continue  # an empty column printed as "-", or a currency sign on its own
        if is_money(_without_suffix(word.text)) and numeric:
            column = min(numeric, key=lambda c: c.distance(word))
            if column.distance(word) <= NEAR:
                cells[column.kind].append(word)
                continue
        if (
            date_column is not None
            and _DATE_WORD.match(word.text)
            and date_column.distance(word) <= NEAR
        ):
            cells["date"].append(word)
            continue
        if any(column.distance(word) == 0 for column in numeric):
            if ocr and not any(ch.isalnum() for ch in word.text):
                continue  # a speck on the scan read as "," or "."
            stray = True  # text right under an amount heading: not a row this reader trusts
            continue
        text_columns = [column for column in columns if column.kind not in NUMERIC]
        nearest = min(text_columns, key=lambda c: c.distance(word)) if text_columns else None
        cells["date" if nearest and nearest.kind == "date" else "description"].append(word)
    if not any(cells[kind] for kind in NUMERIC) or stray:
        return None
    date = " ".join(word.text for word in cells["date"])
    description = " ".join(word.text for word in cells["description"])
    kinds = (
        ("amount", "balance")
        if "amount" in {c.kind for c in numeric}
        else (
            "debit",
            "credit",
            "balance",
        )
    )
    amounts = [_cell(cells[kind]) for kind in kinds]
    if any(amount is None for amount in amounts):
        return None
    return " ".join(part for part in (date, description, *amounts) if part)


def _without_suffix(text: str) -> str:
    upper = text.upper()
    for suffix in _SUFFIXES:
        if upper.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return text


HEADING_LINE = "Date Description Withdrawals Deposits Balance"


def pages_from_positions(
    pages: Sequence[Sequence[Mapping[str, object]]],
    headings: Mapping[str, Sequence[str]],
    ocr: bool = False,
) -> list[str] | None:
    """Each page's transaction list rewritten line by line for the text reader, or None when
    no page has a heading line. Lines before the first heading are left out (the summary is
    read from the PDF text). A heading may be printed on two lines. ``ocr``: the words are
    a scan's, read by Tesseract (see the module docstring)."""
    columns: list[Column] | None = None
    out: list[str] = []
    for chars in pages:
        lines: list[str] = []
        above: list[Word] = []
        for line in _lines(chars):
            line_words = words(line)
            found = heading_columns(line_words, headings, ocr)
            if found is None and above:
                # A heading printed on two lines ("Amounts debited" over "from your account").
                stacked = sorted([*above, *line_words], key=lambda word: word.x0)
                found = heading_columns(stacked, headings, ocr)
            above = [] if found is not None else line_words
            if found is not None:
                columns = found
                lines.append(HEADING_LINE)
                continue
            if columns is None:
                continue
            # A page without its own heading keeps the last page's columns; as in the text
            # reader, its list starts only at a dated row (cheque images do not).
            row = row_line(line_words, columns, ocr)
            text = " ".join(word.text for word in line_words)
            if row is None and ocr and _amount_in_description(line_words, columns):
                text = DESCRIPTION_ONLY + text  # "Electronic fee 40 Drs @ 0.75": not a row
            lines.append(row if row is not None else text)
        out.append("\n".join(lines))
    return out if columns is not None else None


def _amount_in_description(line_words: Sequence[Word], columns: Sequence[Column]) -> bool:
    """The line has an amount, and every amount is far from the amount columns: it is part
    of the description ("40 Drs @ 0.75"), which the text reader must not take for a row."""
    numeric = [column for column in columns if column.kind in NUMERIC]
    amounts = [word for word in line_words if is_money(_without_suffix(word.text))]
    return bool(amounts and numeric) and all(
        min(column.distance(word) for column in numeric) > NEAR for word in amounts
    )
