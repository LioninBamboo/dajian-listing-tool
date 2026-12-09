"""Policy for the per-category ``defaults`` in ``EbayPublisher.CATEGORY_REQUIRED_ASPECTS``.

Those defaults are templates for a typical product in the category
("Number of Lights": "6", "Color": "Gold", "Cutting Width": "14 in"...).
Writing one onto a listing whose source never said so invents a product fact
(2026-12-08: an audit-fix dry run would have stamped "Number of Lights: 6"
onto a 5-light chandelier).

Rule: a category default may only be applied when

* it is a placeholder eBay accepts for "no specific value" (Brand=Unbranded,
  "Does Not Apply"), or
* the source text (title / description) itself carries that value, or
* the value can be derived from the source text (e.g. "5-Light" -> 5).

Otherwise the aspect stays unset and the publish / audit gate blocks the
listing instead of shipping an invented fact.  Every consumer of the table
must go through :func:`resolve_category_default`.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional

# Placeholders that assert nothing about the product.  Only values eBay
# accepts as "no specific value" belong here.
PLACEHOLDER_VALUES = {
    "unbranded",
    "does not apply",
}

_WORD_RE = re.compile(r"[a-z0-9]+")
# Words that carry no evidence on their own.
_STOP_WORDS = {"and", "or", "the", "a", "an", "of", "with", "for", "in", "to"}

_LIGHT_COUNT_RES = (
    re.compile(r"\b(\d{1,2})\s*[- ]?\s*lights?\b", re.IGNORECASE),
    re.compile(r"\b(\d{1,2})\s*[- ]?\s*(?:bulbs?|heads?|lamps?)\b", re.IGNORECASE),
)
_WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12,
}
_LIGHT_COUNT_WORD_RE = re.compile(
    r"\b(" + "|".join(_WORD_NUMBERS) + r")\s*[- ]?\s*lights?\b", re.IGNORECASE
)
_REPELLENT_TREATED_RE = re.compile(
    r"\b(?:permethrin|insect[\s-]*shield|(?:insect|bug|mosquito)[\s-]*repellent[\s-]*(?:treated|treatment|coated|coating|fabric)"
    r"|repellent[\s-]*(?:treated|treatment|coated|coating))\b",
    re.IGNORECASE,
)
_VOLTAGE_RE = re.compile(r"(?<![\w.])(\d{2,3})\s*(?:v|volts?)\b(?!\s*battery)", re.IGNORECASE)


def _text_of(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return " ".join(str(v) for v in value if v is not None)
    return "" if value is None else str(value)


def is_placeholder_default(value: Any) -> bool:
    """True when ``value`` is a non-factual placeholder (Unbranded / Does Not Apply)."""
    text = _text_of(value).strip().lower()
    return bool(text) and text in PLACEHOLDER_VALUES


def _has_digit(value: str) -> bool:
    return any(ch.isdigit() for ch in value)


def _stem(word: str) -> str:
    if len(word) > 3 and word.endswith("es") and word[:-2].endswith(("ch", "sh", "x", "s")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def value_evidenced_in_text(value: Any, text: str) -> bool:
    """True when every significant word of a *textual* default appears in ``text``.

    Values containing digits ("6", "14 in", "110V/220V") are never accepted by word evidence: a stray digit in a title is not
    proof of a count or a measurement.  Those go through
    :func:`derive_aspect_from_text`.
    """
    value_text = _text_of(value).strip().lower()
    if not value_text or _has_digit(value_text):
        return False
    words = [_stem(w) for w in _WORD_RE.findall(value_text) if w not in _STOP_WORDS]
    if not words:
        return False
    haystack = {_stem(w) for w in _WORD_RE.findall((text or "").lower())}
    return all(w in haystack for w in words)


def derive_aspect_from_text(aspect_name: str, text: str) -> Optional[str]:
    """Derive a numeric/factual aspect directly from the source text, if stated."""
    text = text or ""
    name = (aspect_name or "").strip().lower()
    if name == "number of lights":
        counts = set()
        for pattern in _LIGHT_COUNT_RES:
            counts.update(int(m) for m in pattern.findall(text))
        counts.update(_WORD_NUMBERS[m.lower()] for m in _LIGHT_COUNT_WORD_RE.findall(text))
        counts.discard(0)
        if len(counts) == 1:
            return str(counts.pop())
        return None  # none stated, or ambiguous ("5-Light ... 6 bulbs")
    if name == "voltage":
        volts = sorted({int(v) for v in _VOLTAGE_RE.findall(text) if 12 <= int(v) <= 480})
        if len(volts) == 1:
            return f"{volts[0]}V"
        if len(volts) == 2:
            return f"{volts[0]}V/{volts[1]}V"
        return None
    if name == "insect repellent treated":
        # Required Yes/No in Tents (179010), no "Does Not Apply". "Yes" is a
        # product claim (chemically treated fabric); an unclaimed treatment is
        # "No". Mesh / "insect-proof" netting is not a treatment.
        return "Yes" if _REPELLENT_TREATED_RE.search(text) else "No"
    return None


def resolve_category_default(
    aspect_name: str,
    default_value: Any,
    *,
    title: str = "",
    description: str = "",
) -> Optional[Any]:
    """Return the value that may be filled for a missing aspect, or ``None``.

    ``None`` means "leave it unset" so the gate blocks the listing.
    """
    if default_value is None:
        return None
    if is_placeholder_default(default_value):
        return default_value
    source_text = f"{title or ''}\n{description or ''}"
    derived = derive_aspect_from_text(aspect_name, source_text)
    if derived:
        return derived
    if value_evidenced_in_text(default_value, source_text):
        return default_value
    return None


def safe_category_defaults(
    category_config: Optional[Mapping[str, Any]],
    *,
    title: str = "",
    description: str = "",
    only: Optional[Iterable[str]] = None,
) -> dict:
    """The subset of a category's defaults that is safe to apply to this product."""
    defaults = (category_config or {}).get("defaults") or {}
    wanted = set(only) if only is not None else None
    out: dict = {}
    for aspect_name, default_value in defaults.items():
        if wanted is not None and aspect_name not in wanted:
            continue
        value = resolve_category_default(
            aspect_name, default_value, title=title, description=description
        )
        if value is not None:
            out[aspect_name] = value
    return out


def contradicts_source(aspect_name: str, live_value: Any, text: str) -> Optional[str]:
    """If the source text states a different value for ``aspect_name``, return it.

    Used by the read-only live scan: a listing whose aspect equals a template
    default while its title/description says otherwise.
    """
    derived = derive_aspect_from_text(aspect_name, text)
    if not derived:
        return None
    live = _text_of(live_value).strip().lower().replace(" ", "")
    if live and live != derived.lower().replace(" ", ""):
        return derived
    return None
