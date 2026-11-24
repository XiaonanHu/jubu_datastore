"""
Word grounding: which words in a story are uncommon for the listener's age.

A frequency list cannot say what a five-year-old knows; it can say which words
are rare enough that someone should look. So this module only NOMINATES words.
The pipeline hands the nominations to the read-through, which decides for each
one whether the story already shows what it is, whether a plainer word does the
job, or whether a short explanation should be added; the craft gate lists the
ones that remain as a warning for human eyes.

Data: vocabulary/word_zipf_en.tsv, the Zipf frequency (log10 of occurrences per
billion words) of every English word at 2.5 or above. A word that is not in the
file is below 2.5. Thresholds per band are tunables and live in the backend's
story_generation.yaml (vocabulary.zipf_floor); DEFAULT_ZIPF_FLOOR is the
fallback for callers without a config (the library audit).
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Dict, Iterable, List, Optional

_DATA = Path(__file__).parent / "vocabulary" / "word_zipf_en.tsv"

# A word below the floor for the band is nominated. Set by reading, not by
# theory: at 5-6 the floor lets through bucket, castle, puddle, pebble and
# nominates whelk, slipway, clipboard, tentacle, moat.
DEFAULT_ZIPF_FLOOR: Dict[str, float] = {
    "3-4": 3.5,
    "5-6": 3.2,
    "7-8": 3.0,
    "9-10": 2.8,
    "11-12": 2.6,
}

_WORD = re.compile(r"[A-Za-z][A-Za-z']*")
_SENTENCE_END = re.compile(r"[.!?“\"]\s*$")


@lru_cache(maxsize=1)
def _table() -> Dict[str, float]:
    table: Dict[str, float] = {}
    if not _DATA.exists():
        return table
    with _DATA.open(encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("#") or "\t" not in line:
                continue
            word, value = line.rstrip("\n").split("\t", 1)
            try:
                table[word] = float(value)
            except ValueError:
                continue
    return table


def available() -> bool:
    return bool(_table())


def _forms(word: str) -> List[str]:
    """The word and the plain forms it may be an inflection of."""
    forms = [word]
    if word.endswith("'s"):
        forms.append(word[:-2])
    if word.endswith("ies") and len(word) > 4:
        forms.append(word[:-3] + "y")
    if word.endswith("es") and len(word) > 3:
        forms.append(word[:-2])
    if word.endswith("s") and len(word) > 3:
        forms.append(word[:-1])
    if word.endswith("ed") and len(word) > 4:
        forms += [word[:-2], word[:-1]]
        if word[-3] == word[-4]:
            forms.append(word[:-3])
    if word.endswith("ing") and len(word) > 5:
        forms += [word[:-3], word[:-3] + "e"]
        if word[-4] == word[-5]:
            forms.append(word[:-4])
    if word.endswith("ly") and len(word) > 4:
        forms.append(word[:-2])
    if word.endswith("er") and len(word) > 4:
        forms += [word[:-2], word[:-1]]
    if word.endswith("est") and len(word) > 5:
        forms += [word[:-3], word[:-2]]
    return forms


def zipf(word: str) -> float:
    """Zipf frequency of a word (its commonest plain form); 0.0 when not listed."""
    table = _table()
    return max((table.get(form, 0.0) for form in _forms(word.lower())), default=0.0)


def uncommon_words(
    text: str,
    age_band: str,
    known: Optional[Iterable[str]] = None,
    zipf_floor: Optional[Dict[str, float]] = None,
) -> List[str]:
    """
    Words in `text` below the band's frequency floor, in order of first use.

    known: words never nominated (the cast's names, slot tokens). Capitalised
    words that are not at the start of a sentence are taken to be names and
    skipped. Returns [] when the data file is missing, so a checkout without
    it still builds.
    """
    if not available():
        return []
    floor = float((zipf_floor or DEFAULT_ZIPF_FLOOR).get(age_band, 3.0))
    skip = {w.lower() for w in (known or [])}
    seen: List[str] = []
    for match in _WORD.finditer(text):
        token = match.group(0)
        lower = token.lower().strip("'")
        if len(lower) < 3 or lower in skip or lower in seen:
            continue
        if token[0].isupper():
            before = text[: match.start()].rstrip()
            starts_sentence = (not before) or bool(_SENTENCE_END.search(before)) or before.endswith("\n")
            if not starts_sentence:
                continue  # a name
            if zipf(lower) == 0.0:
                continue  # an unlisted capitalised word at a sentence start: a name too
        if "'" in lower and zipf(lower.split("'")[0]) >= floor:
            continue  # contraction or possessive of a common word
        if zipf(lower) < floor:
            seen.append(lower)
    return seen
