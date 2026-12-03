#!/usr/bin/env python3
"""Dependency-free SEARCH/REPLACE matcher for the replace_in_file tool.

Why this exists
    Small local models garble tool-call JSON when asked to emit a whole file, but
    handle short targeted diffs well. This parses one or more SEARCH/REPLACE blocks
    and applies them to a file's text, without needing the app host, so it is unit
    testable on its own.

Block format (one or more, applied top to bottom)::

    <<<<<<< SEARCH
    exact current lines
    =======
    replacement lines
    >>>>>>> REPLACE

Matching is two-tier, per block:
    1. exact: the search lines must appear verbatim as consecutive lines.
    2. on a miss, retry comparing each line with leading/trailing whitespace stripped
       (catches the common "right code, wrong indentation" failure). Such a match is
       recorded in `notes` so the caller can tell the human it matched loosely.
There is deliberately NO fuzzy / block-anchor tier: it can silently patch the wrong
region in a file with repeated structure.

Failures raise ReplaceError (a ValueError) with a message that tells the model what
went wrong so it can re-read the file and retry. Nothing is applied partially: the
whole diff either produces new text or raises.
"""
import difflib
import re

__all__ = ["apply_search_replace", "ReplaceError"]

_SEARCH_RE = re.compile(r"^<{5,}\s*SEARCH\s*$")
_DIVIDER_RE = re.compile(r"^={5,}\s*$")
_REPLACE_RE = re.compile(r"^>{5,}\s*REPLACE\s*$")


class ReplaceError(ValueError):
    """A SEARCH/REPLACE edit could not be applied. Message is safe to show the model."""


def _parse_blocks(diff_text):
    """Return a list of (search_lines, replace_lines). Raises ReplaceError if malformed."""
    lines = str(diff_text or "").split("\n")
    blocks = []
    i, n = 0, len(lines)
    while i < n:
        if not _SEARCH_RE.match(lines[i]):
            # Only whitespace is allowed between blocks; anything else is a stray marker/text.
            if lines[i].strip():
                raise ReplaceError(
                    "Malformed diff: expected a '<<<<<<< SEARCH' line. Each edit must be "
                    "<<<<<<< SEARCH / lines / ======= / lines / >>>>>>> REPLACE."
                )
            i += 1
            continue
        # collect search lines up to the divider
        i += 1
        search = []
        while i < n and not _DIVIDER_RE.match(lines[i]):
            if _SEARCH_RE.match(lines[i]) or _REPLACE_RE.match(lines[i]):
                raise ReplaceError("Malformed diff: missing '=======' divider before the replacement.")
            search.append(lines[i])
            i += 1
        if i >= n:
            raise ReplaceError("Malformed diff: a SEARCH block has no '=======' divider.")
        # skip the divider, collect replacement up to the REPLACE marker
        i += 1
        replace = []
        while i < n and not _REPLACE_RE.match(lines[i]):
            if _SEARCH_RE.match(lines[i]) or _DIVIDER_RE.match(lines[i]):
                raise ReplaceError("Malformed diff: missing '>>>>>>> REPLACE' marker to close the block.")
            replace.append(lines[i])
            i += 1
        if i >= n:
            raise ReplaceError("Malformed diff: a block is missing its '>>>>>>> REPLACE' marker.")
        i += 1  # consume the REPLACE marker
        blocks.append((search, replace))
    return blocks


def _find(lines, search, start):
    """Index of the first run of `search` in `lines[start:]`, exact first then stripped.

    Returns (index, loose) or (-1, False). `loose` is True when only the stripped
    comparison matched.
    """
    width = len(search)
    if width == 0:
        return start, False
    # exact
    for idx in range(start, len(lines) - width + 1):
        if lines[idx:idx + width] == search:
            return idx, False
    # whitespace-tolerant
    stripped = [s.strip() for s in search]
    for idx in range(start, len(lines) - width + 1):
        if [l.strip() for l in lines[idx:idx + width]] == stripped:
            return idx, True
    return -1, False


def _closest(lines, search):
    """Tell the model where to look: the file line most like the first real line of its SEARCH block."""
    target = next((s.strip() for s in search if s.strip()), "")
    fallback = " Re-read the file and copy the exact current lines into the SEARCH section, then retry."
    if not target or len(lines) > 20000:
        return fallback
    stripped = [ln.strip() for ln in lines]
    best = difflib.get_close_matches(target, [s for s in stripped if s], n=1, cutoff=0.6)
    if not best:
        return fallback
    number = stripped.index(best[0]) + 1
    return (f" The closest text is at line {number}: \"{best[0][:120]}\". Call read_workspace_file with "
            f"start_line={max(1, number - 5)} and copy the exact lines into the SEARCH section.")


def apply_search_replace(old_content, diff_text):
    """Apply SEARCH/REPLACE blocks to `old_content`. Returns (new_content, notes).

    Blocks are applied top to bottom; each search is located at or after the end of the
    previous block's replacement, so repeated blocks map to successive regions. Raises
    ReplaceError on a malformed diff, a search that cannot be located, an empty diff, or
    a net no-op (result identical to input).
    """
    old_content = "" if old_content is None else str(old_content)
    blocks = _parse_blocks(diff_text)
    if not blocks:
        raise ReplaceError("No SEARCH/REPLACE blocks found in the diff. Provide at least one edit.")

    lines = old_content.split("\n")
    original = list(lines)
    cursor = 0
    notes = []
    for n, (search, replace) in enumerate(blocks, 1):
        idx, loose = _find(lines, search, cursor)
        if idx < 0:
            snippet = (search[0].strip() if search else "")[:80]
            raise ReplaceError(
                f"SEARCH block {n} not found in the file (near \"{snippet}\"). Nothing was written."
                + _closest(original, search)  # the file as it is on disk: nothing was written
            )
        if loose:
            notes.append(f"block {n} matched ignoring indentation/whitespace")
        lines[idx:idx + len(search)] = replace
        cursor = idx + len(replace)

    new_content = "\n".join(lines)
    if new_content == old_content:
        raise ReplaceError("The edit changes nothing (SEARCH and REPLACE are identical). Nothing was written.")
    return new_content, notes
