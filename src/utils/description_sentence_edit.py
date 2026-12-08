"""Sentence-level edits for live listing description HTML.

The audit auto-fixers used to delete a claim word in place
(``re.sub(pattern, "", description)``), which left buyer-visible fragments such
as "It is , , and moisture-resistant" or "combine to be , , 4 seater".  The
helpers here edit at the list-item or sentence level instead, repair the
punctuation, and report failure (``None``) when the result still is not clean,
so callers can fail closed and skip the listing.

Only text between tags is edited; tags are never rewritten.  When every
sentence of an ``<li>``/``<p>`` block is dropped (or only a short label such as
"Ready-to-Use:" or "【Easy to install】" remains), the whole block is removed.
"""

from __future__ import annotations

import html as _html
import re
from typing import Callable, Iterable, Optional

# Marks a dropped sentence so the block cleanup can tell edited blocks apart.
_DROP_MARK = "⁣"
# Marks a dropped label sentence: the enclosing <li>/<p> is removed entirely.
_DROP_BLOCK_MARK = "⁤"

_TAG_SPLIT_RE = re.compile(r"(<[^>]+>)")
# Sentence boundary: terminal punctuation followed by whitespace and an
# uppercase letter, digit, quote or bracketed label.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])(\s+)(?=[A-Z0-9\"'“【\[(])")

# Text that is unmistakably broken after an in-place deletion.
BROKEN_TEXT_PATTERNS: tuple[str, ...] = (
    r",\s*,",
    r"\w\s+,",
    r"(?:^|[\s(])(?:and|or|nor)\s*[,.;:!?)]",
    r"\b(?:such\s+as|like|is|are|be|was|were|of|with|including|includes|offers?)\s*[,.;:!?)]",
    r"\b(?:such\s+as|like|be|are|including|includes)\s+(?:and|or)\b",
    r",\s*(?:and|or)\s*$",
    r"(?:^|[.;:!?]\s+),",
    r"\(\s*\)",
    r"\b(?:a|an|the)\s*[,.;:!?]",
    r"\b(\w+)\s+\1\b",
)

_LABEL_ONLY_RE = re.compile(
    r"^\s*(?:[\[【(][^.!?\]】]{0,80}[\]】)]\s*[:：\-–—]?|[^.!?:：]{0,80}[:：])\s*$"
)


def broken_text_count(text: str) -> int:
    """Count broken-punctuation artefacts in plain text (for before/after checks)."""
    plain = _plain(text)
    total = 0
    for pattern in BROKEN_TEXT_PATTERNS:
        if pattern == r"\b(\w+)\s+\1\b":
            total += sum(
                1
                for m in re.finditer(pattern, plain, flags=re.IGNORECASE)
                if not m.group(1).isdigit()
            )
        else:
            total += len(re.findall(pattern, plain, flags=re.IGNORECASE))
    return total


def _plain(value: str) -> str:
    text = re.sub(r"<[^>]+>", " ", value or "")
    text = _html.unescape(text).replace(_DROP_MARK, "").replace(_DROP_BLOCK_MARK, "")
    return re.sub(r"\s+", " ", text).strip()


def _sentence_is_clean(sentence: str) -> bool:
    return broken_text_count(sentence) == 0


def _expand_to_token(sentence: str, start: int, end: int) -> tuple[int, int]:
    """Grow a match to the whole word token (hyphen-joined, e.g. ``3-seater``)."""
    while start > 0 and re.match(r"[\w\-]", sentence[start - 1]):
        start -= 1
    while end < len(sentence) and re.match(r"[\w\-]", sentence[end]):
        end += 1
    # "2 seater" / "4 seat": keep a leading count with the counted noun.
    lead = re.search(r"(\d+(?:\.\d+)?)\s+$", sentence[:start])
    if lead and not re.match(r"\d", sentence[start:end]):
        start = lead.start(1)
    return start, end


_CONJ_BEFORE_RE = re.compile(r"(,?\s+)(and|or)\s+$", re.IGNORECASE)
_CONJ_AFTER_RE = re.compile(r"^(,?\s+)(and|or)\s+", re.IGNORECASE)
_COMMA_BEFORE_RE = re.compile(r",\s*$")
_COMMA_AFTER_RE = re.compile(r"^,\s*")
_ITEM_RE = r"[^\s,.;:!?]+(?:\s+[^\s,.;:!?]+){0,2}"


def _has_earlier_item(left: str) -> bool:
    """True when ``left`` (text up to an item) shows a comma-separated item before it."""
    return bool(re.search(r",\s*" + _ITEM_RE + r"\s*$", left))


def remove_list_item(sentence: str, start: int, end: int) -> Optional[str]:
    """Remove the list item covering ``sentence[start:end]`` and repair the list.

    Returns ``None`` when the span is not a clean member of a comma/and/or list;
    the caller should then drop the whole sentence.
    """
    start, end = _expand_to_token(sentence, start, end)
    left, right = sentence[:start], sentence[end:]

    comma_before = _COMMA_BEFORE_RE.search(left)
    conj_before = _CONJ_BEFORE_RE.search(left)
    comma_after = _COMMA_AFTER_RE.match(right)
    conj_after = _CONJ_AFTER_RE.match(right)

    if conj_before and not conj_after and not comma_after:
        # Last item: "a, b, and X—rest" -> "a and b—rest" / "a, b and c" style.
        head = left[: conj_before.start()]
        conj = conj_before.group(2)
        last_comma = head.rfind(",")
        if last_comma < 0:
            # "a and X" -> "a"
            result = head + right
        else:
            before_last = head[:last_comma]
            tail = head[last_comma + 1 :].strip()
            if not tail or not re.fullmatch(_ITEM_RE, tail):
                return None
            sep = f", {conj} " if _has_earlier_item(before_last) else f" {conj} "
            result = before_last + sep + tail + right
    elif comma_before and (comma_after or conj_after):
        if comma_after:
            # Middle item: drop "X, ".
            new_left = left
            rest = right[comma_after.end() :]
            result = new_left + rest
            # "a, and c" with only two items left -> "a and c".
            if _CONJ_AFTER_RE.match(" " + rest) and not _has_earlier_item(left[: comma_before.start()]):
                result = left[: comma_before.start()] + " " + rest
        else:
            # "a, X and c" -> "a and c" / "a, b, X and c" -> "a, b and c".
            result = left[: comma_before.start()] + right
    elif not comma_before and not conj_before and (comma_after or conj_after):
        # First item.
        if comma_after:
            rest = right[comma_after.end() :]
            result = left + rest
            nxt = re.match(r"(" + _ITEM_RE + r")(,?\s+)(and|or)\s+", rest)
            if nxt and nxt.group(2).startswith(","):
                # Only two items left: drop the Oxford comma.
                between = rest[: nxt.end(1)]
                if "," not in between:
                    result = left + nxt.group(1) + f" {nxt.group(3)} " + rest[nxt.end() :]
        else:
            result = left + right[conj_after.end() :]
    else:
        return None

    result = re.sub(r"[ \t]{2,}", " ", result)
    if not result.strip() or not _sentence_is_clean(result):
        return None
    return result


def _split_sentences(chunk: str) -> list[str]:
    parts = _SENTENCE_SPLIT_RE.split(chunk)
    sentences: list[str] = []
    for index in range(0, len(parts), 2):
        sentence = parts[index]
        if index + 1 < len(parts):
            sentence += parts[index + 1]
        sentences.append(sentence)
    return sentences


SentenceEditor = Callable[[str], Optional[str]]


def edit_description_sentences(description: str, editor: SentenceEditor) -> Optional[str]:
    """Apply ``editor`` to every sentence of every text node.

    ``editor`` returns the (possibly rewritten) sentence, ``""`` to drop it, or
    ``None`` to abort; this function then returns ``None`` (fail closed).
    """
    if not description:
        return description
    pieces = _TAG_SPLIT_RE.split(description)
    for index, piece in enumerate(pieces):
        if not piece or piece.startswith("<") or not piece.strip():
            continue
        out: list[str] = []
        for sentence in _split_sentences(piece):
            if not sentence.strip():
                out.append(sentence)
                continue
            edited = editor(sentence)
            if edited is None:
                return None
            if edited == sentence:
                out.append(sentence)
            elif not edited.strip():
                trailing_ws = re.search(r"\s*$", sentence).group(0)
                # A dropped bullet label ("Zero Assembly:") means the whole
                # bullet is about the removed claim: drop its block too.
                mark = _DROP_BLOCK_MARK if _LABEL_ONLY_RE.match(_plain(sentence)) else _DROP_MARK
                out.append(mark + (trailing_ws if out else ""))
            else:
                out.append(edited)
        pieces[index] = "".join(out)
    return _cleanup_dropped_blocks("".join(pieces))


def _cleanup_dropped_blocks(description: str) -> str:
    """Remove blocks emptied by sentence drops, then the drop marks."""

    def _block_cleaner(tag: str) -> Callable[[re.Match[str]], str]:
        def _block(match: re.Match[str]) -> str:
            block = match.group(0)
            if tag in ("li", "p") and _DROP_BLOCK_MARK in block:
                return ""
            if _DROP_MARK not in block and _DROP_BLOCK_MARK not in block:
                return block
            text = _plain(block)
            if not text or _LABEL_ONLY_RE.match(text):
                return ""
            return block

        return _block

    def _row(match: re.Match[str]) -> str:
        row = match.group(0)
        if _DROP_MARK not in row and _DROP_BLOCK_MARK not in row:
            return row
        cells = re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", row, flags=re.IGNORECASE | re.DOTALL)
        if not cells or any(not _plain(cell) for cell in cells):
            return ""
        return row

    description = re.sub(r"<tr\b[^>]*>.*?</tr>", _row, description, flags=re.IGNORECASE | re.DOTALL)
    previous = None
    while previous != description:
        previous = description
        for tag in ("li", "p", "h2", "h3", "h4", "h5", "span", "strong", "b"):
            description = re.sub(
                rf"<{tag}\b[^>]*>(?:(?!<{tag}\b).)*?</{tag}>",
                _block_cleaner(tag),
                description,
                flags=re.IGNORECASE | re.DOTALL,
            )
    description = description.replace(_DROP_MARK, "").replace(_DROP_BLOCK_MARK, "")
    # Leading whitespace left inside a block by a dropped first sentence.
    description = re.sub(r"(<(?:li|p|td)\b[^>]*>)[ \t]+", r"\1", description, flags=re.IGNORECASE)
    description = re.sub(r"(<ul\b[^>]*>)\s*(</ul>)", "", description, flags=re.IGNORECASE)
    return description


def remove_claim_from_description(
    description: str,
    patterns: Iterable[str],
) -> Optional[str]:
    """Remove every match of ``patterns`` at list-item or sentence level.

    A matched token that is a clean list member is removed with list grammar
    repaired; otherwise the sentence is dropped.  Returns ``None`` when the
    result is not clean (new broken punctuation, or a match remains).
    """
    pattern_list = [p for p in patterns if p]
    if not description or not pattern_list:
        return description
    combined = re.compile("(?:" + "|".join(f"(?:{p})" for p in pattern_list) + ")", re.IGNORECASE)

    def _editor(sentence: str) -> Optional[str]:
        if not combined.search(sentence):
            return sentence
        if not _sentence_is_clean(sentence):
            # Already damaged by an earlier in-place removal ("such as ,
            # 3-seater"): list repair cannot be trusted, drop the sentence.
            return ""
        current = sentence
        for _ in range(12):
            match = combined.search(current)
            if not match:
                return current
            edited = remove_list_item(current, match.start(), match.end())
            if edited is None:
                return ""
            current = edited
        return ""

    updated = edit_description_sentences(description, _editor)
    if updated is None:
        return None
    if combined.search(_plain(updated)):
        return None
    if broken_text_count(updated) > broken_text_count(description):
        return None
    return updated


def drop_sentences_matching(
    description: str,
    should_drop: Callable[[str], bool],
) -> Optional[str]:
    """Drop every sentence for which ``should_drop(plain_sentence)`` is true."""

    def _editor(sentence: str) -> Optional[str]:
        return "" if should_drop(_plain(sentence)) else sentence

    updated = edit_description_sentences(description, _editor)
    if updated is None:
        return None
    if broken_text_count(updated) > broken_text_count(description):
        return None
    return updated
