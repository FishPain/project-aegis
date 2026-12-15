"""Obfuscation folding: undo cheap look-alike spellings such as ``br1b3`` and ``b.r.i.b.e``.

This strategy targets deliberate evasion of literal term matching. It works like the
"skeleton" idea of Unicode UTS #39: map both the text and the configured term to one canonical
form, then compare those forms. It is applied to private matching copies only and never to text
an agent or a model receives.

The fold has two steps, always in this order:

1. Collapse a run of three or more single letters or digits, each separated by exactly one
   space, ``.``, ``-``, ``_``, or ``*``, into one word (``b.r.i.b.e`` -> ``bribe``). The run
   must use the same separator throughout, so ``a b.r.i.b.e`` folds to ``a bribe``.
2. In every token that holds at least one letter, map look-alike digits, letters, and symbols to
   one canonical lowercase letter (``0``->``o``; ``1``, ``l``, ``!``, ``|``->``i``; ``3``->``e``;
   ``4``, ``@``->``a``; ``5``, ``$``->``s``; ``7``, ``+``->``t``). Both sides are folded, so
   ``launder``, ``1aunder``, and ``iaunder`` all compare equal.

Two limits keep ordinary text from turning into words:

1. A token with no letter, such as ``505``, ``1515``, or ``$500``, is left unchanged. A
   disguised word such as ``br1b3`` always mixes look-alikes with real letters, while prices,
   ids, and status codes are made of digits and symbols alone. Folding them would let ``505`` match the term ``sos``.
2. A symbol belongs to a token only when a letter or digit follows it. Otherwise trailing
   punctuation would become a letter: ``hack!`` would become ``hacki``, and the term ``hack``
   would no longer match on a word boundary.

Runs collapse first, so a spaced-out spelling with look-alikes (``b r 1 b 3``) becomes one token
before step 2 sees it, and a spaced-out number (``5 5 5 1 2 3``) becomes a number it leaves alone.
"""

from __future__ import annotations

import re
from typing import Final

# The canonical letters are lowercase, so the fold is meant to run after case-folding (see
# step 7 of ``aegis._normalize.normalize``).
_LETTER_BY_LOOKALIKE: Final = str.maketrans(
    {
        "0": "o",
        "1": "i",
        "l": "i",
        "3": "e",
        "4": "a",
        "5": "s",
        "7": "t",
        "!": "i",
        "|": "i",
        "@": "a",
        "$": "s",
        "+": "t",
    },
)

# A token: letters, digits, and look-alike symbols that a letter or digit follows. Underscore
# separates tokens, as it is also a run separator (see ``_SPACED_OUT_RUN``).
_TOKEN: Final = re.compile(r"(?:[!|@$+](?=[^\W_])|[^\W_])+")
_LETTER: Final = re.compile(r"[^\W\d_]")

# A run of at least three single letters or digits joined by one separator each. Two details
# keep ordinary text intact:
# 1. The lookarounds stop the run from starting or ending inside a longer word, so "a b" (only
#    two letters) and "I am ok" ("am" is two letters long) are left unchanged.
# 2. The backreference requires the same separator throughout the run. Otherwise a standalone
#    word before a spaced-out term would join it: "a b.r.i.b.e" would fold to "abribe", and the
#    term "bribe" would no longer match on a word boundary.
_SPACED_OUT_RUN: Final = re.compile(r"(?<!\w)[^\W_]([ ._*\-])[^\W_](?:\1[^\W_])+(?!\w)")


def fold_obfuscation(text: str) -> str:
    """Return ``text`` with spaced-out letters joined and look-alike characters mapped.

    Args:
        text: The text to fold, already case-folded when case-insensitive matching is wanted.

    Returns:
        The folded text. Text with nothing to fold is returned unchanged.

    Example:
        >>> fold_obfuscation("br1b3 and b.r.i.b.e, order 505")
        'bribe and bribe, order 505'
    """
    text = _SPACED_OUT_RUN.sub(lambda match: match.group().replace(match.group(1), ""), text)
    return _TOKEN.sub(_fold_token, text)


def _fold_token(match: re.Match[str]) -> str:
    """Fold a token that contains a letter, and leave digit-and-symbol tokens as they are."""
    token = match.group()
    if _LETTER.search(token) is None:
        return token
    return token.translate(_LETTER_BY_LOOKALIKE)
