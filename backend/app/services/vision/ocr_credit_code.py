"""Deterministic helpers for 统一社会信用代码 (unified social credit code).

The code has a fixed national shape (GB 32100-2015): exactly 18 characters
from a 31-character alphabet that omits I/O/S/V/Z. The small HaS NER pass can
both miss it on a long page and hallucinate label / page-number fragments into
the CREDIT_CODE bucket, so this module owns the deterministic half:

* normalize_credit_code_candidate() validates a model-returned value before it
  can reach the matcher — label prefixes are stripped, OCR confusables are
  folded into the official alphabet, and everything that is not an 18-character
  code is rejected so it never becomes a redaction box;
* extract_labeled_credit_codes() reads the value straight from OCR text after
  a 统一社会信用代码 label, keeping recall independent of the model.
"""
from __future__ import annotations

import re

USCC_ALPHABET = "0123456789ABCDEFGHJKLMNPQRTUWXY"

_CREDIT_CODE_LABEL = "统一社会信用代码"
# Covers label variants such as /纳税人识别号（...）： before the value while
# keeping an unrelated code later in the same block out.
_LABEL_TO_CODE_MAX_GAP = 12
# Any 18-char run; fold confusables afterwards so an OCR-read O/I/S/V/Z does
# not hide a real code.
_ALNUM18_RE = re.compile(r"(?<![0-9A-Z])([0-9A-Z]{18})(?![0-9A-Z])")
_CONFUSABLES = str.maketrans({
    "I": "1",
    "O": "0",
    "S": "5",
    "V": "U",
    "Z": "2",
})


def _compact(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def _fold_candidate(token: str) -> str | None:
    folded = token.translate(_CONFUSABLES)
    if len(folded) == 18 and all(ch in USCC_ALPHABET for ch in folded):
        return folded
    return None


def normalize_credit_code_candidate(value: str) -> str | None:
    """Return the credit code carried by a model value, or None.

    Accepts an exact 18-character code, a value with the label / punctuation
    around it, and codes whose OCR confusables fold back into the official
    alphabet. Rejects labels, page numbers and case-number sentences.
    """
    compact = _compact(value)
    if not compact:
        return None
    for match in _ALNUM18_RE.finditer(compact):
        code = _fold_candidate(match.group(1))
        if code:
            return code
    return None


def extract_labeled_credit_codes(text: str) -> list[str]:
    """Return codes that directly follow a 统一社会信用代码 label in text.

    Whitespace is removed first, so a code split by OCR spacing or a line wrap
    still reads as one token. The label→code gap is capped to keep a code
    elsewhere in the same block from being claimed as this label's value.
    """
    compact = _compact(text)
    if not compact or _CREDIT_CODE_LABEL not in compact:
        return []
    codes: list[str] = []
    cursor = 0
    while True:
        label_at = compact.find(_CREDIT_CODE_LABEL, cursor)
        if label_at < 0:
            break
        tail_start = label_at + len(_CREDIT_CODE_LABEL)
        tail = compact[tail_start: tail_start + _LABEL_TO_CODE_MAX_GAP + 18]
        for match in _ALNUM18_RE.finditer(tail):
            if match.start() > _LABEL_TO_CODE_MAX_GAP:
                break
            code = _fold_candidate(match.group(1))
            if code:
                if code not in codes:
                    codes.append(code)
                break
        cursor = tail_start
    return codes
