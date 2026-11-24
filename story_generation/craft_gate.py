"""
The craft gate — the one place the mechanical story rules live.

Imported by the generation pipeline (jubu_backend, per segment as it is
written and once over the whole braid) and by the library audit
(scripts/audit_story_craft.py). The knowledge-graph validator derives its
banned-language list from BANNED_EVALUATION below. Change a rule here and
every consumer changes with it; there is deliberately no second copy.

Three findings BLOCK, because they are exact: a segment over its age band's
word ceiling, banned evaluation language, and a markdown asterisk (nothing
renders it, so the narrator reads it aloud). Everything else WARNS for
human eyes. A blocking threshold on a judgment call is how arbitrary rules
creep back in (writing prompt, section 0), so craft findings never fail a
build on their own.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass
from typing import Any, Dict, List

# Word CEILINGS per segment, per age band. Never targets: padding is a
# failure, so there is deliberately no minimum. A new band needs an entry
# here, plus audio_voices.json, BANDS in the pilot's stories.js and a stop
# on the slider in stories.html.
SEGMENT_WORD_CEILING: Dict[str, int] = {
    "3-4": 130,
    "5-6": 200,
    "7-8": 280,
    "9-10": 360,
    "11-12": 440,
}

# A segment this long that arrives as ONE paragraph is almost always a
# writer that forgot to break it, not a choice. Paragraphs are load-bearing:
# the audio pipeline makes one clip per paragraph, so a single-paragraph
# segment is one long clip with no way to resume partway.
SINGLE_PARAGRAPH_MIN_WORDS = 60

ABSTRACT_MOOD_WORDS = (
    "cozy",
    "cosy",
    "magical",
    "wondrous",
    "serene",
    "peaceful",
    "delightful",
    "beautiful",
)
# Evaluation language that frames a CHILD in developmental-report terms. These
# are never innocent in a children's story, so a match BLOCKS the build.
BANNED_EVALUATION = (
    r"\bassessment\b",
    r"\bmastery\b",
    r"\bmilestone(s)?\b",
    r"\bdelayed\b",
    r"\bgifted\b",
    r"\bgrade\s+level\b",
)
# Comparative phrases that are almost always literal in a story ("the boat
# ahead of us", "the rock behind him") and only rarely slip into
# developmental comparison. Far too false-positive-prone to BLOCK — across
# every generation run they were the #1 spurious blocker — so they only WARN.
BANNED_EVALUATION_SOFT = (
    r"\bahead\s+of\b",
    r"\b(is|are|fall(s|ing)?|lag(s|ging)?)\s+behind\b",
)
NARRATOR_ASK = re.compile(r"^\s*(should we|shall we|do we|what should)", re.IGNORECASE)
ACTION_VERBS = (
    "walk",
    "run",
    "climb",
    "push",
    "pull",
    "sit",
    "stand",
    "hold",
    "reach",
    "touch",
    "lift",
    "listen",
    "look",
    "watch",
    "press",
    "dig",
    "jump",
    "crouch",
    "point",
    "carry",
    "open",
    "close",
    "step",
    "lean",
    "wait",
    "put",
    "take",
    "turn",
    "come",
    "go",
    "swim",
    "fly",
    "land",
    "hop",
)

FLAT_RHYTHM_SPREAD = 5.0  # stdev of sentence lengths below this reads flat
SAME_LENGTH_RUN = 4  # this many near-identical sentences in a row is a hum
SHORT_SENTENCE_WORDS = 6  # words or fewer counts as a punch sentence
DIALOGUE_ACTION_SHARE = 0.40


@dataclass(frozen=True)
class Finding:
    """One gate result, addressed to a segment or a choice point."""

    severity: str  # "block" or "warn"
    rule: str
    where: str
    detail: str

    def as_note(self) -> str:
        return f"[{self.where}] {self.rule}: {self.detail}"


def ceiling_for_band(age_band: str) -> int:
    try:
        return SEGMENT_WORD_CEILING[age_band]
    except KeyError:
        raise ValueError(
            f"no word ceiling for age band {age_band!r}; add it to "
            "jubu_datastore.story_generation.craft_gate.SEGMENT_WORD_CEILING"
        ) from None


def normalize_prose(text: str) -> str:
    """
    Mechanical cleanup applied to every segment the writer returns, before
    any check runs. Removes markdown emphasis (the narrator would read the
    asterisks aloud), normalizes line endings, trims each paragraph, and
    collapses runs of blank lines to one — so the paragraph split the audio
    pipeline and the player both perform sees exactly one break per
    paragraph.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("*", "")
    paragraphs = [line.strip() for line in text.split("\n")]
    out: List[str] = []
    for paragraph in paragraphs:
        if paragraph:
            out.append(paragraph)
        elif out and out[-1] != "":
            out.append("")
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)


def paragraphs(text: str) -> List[str]:
    """The paragraph split — identical to story_audio_chunks.paragraph_chunks."""
    return [p.strip() for p in text.split("\n") if p.strip()]


def split_sentences(text: str) -> List[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [part.strip() for part in parts if part.strip()]


QUOTE_MARKS = ('"', "\u201c", "\u201d")  # straight and curly double quotes


def has_spoken_line(text: str) -> bool:
    return any(mark in text for mark in QUOTE_MARKS)


def sentence_carries_speech_or_action(sentence: str) -> bool:
    if has_spoken_line(sentence):
        return True
    lowered = sentence.lower()
    return any(re.search(rf"\b{verb}(s|ed|ing)?\b", lowered) for verb in ACTION_VERBS)


# The semantic bow: a realisation sentence in the last paragraphs of an
# ending ("she knew then that some things don't last"). The explained ending
# is the pipeline's most persistent fault; the prose prompt forbids these
# phrases in the final paragraph and the builder re-asks once. Here it is a
# warning so library audits can count it. Added 2026-10-02 (pipeline
# session; mechanics, not content).
ENDING_SEGMENT_IDS = ("s4", "s4a", "s4b")
REALIZATION_RE = re.compile(
    r"\b(realis\w*|realiz\w*|knew (then|now)|understood|learned that|remembered that|after all|meant that|"
    r"that was enough|didn'?t (really )?matter|didn'?t need to|it was never about|what mattered)\b",
    re.IGNORECASE,
)


def realization_phrases(text: str, last_paragraphs: int = 2) -> List[str]:
    paras = [p for p in text.strip().split("\n\n") if p.strip()]
    tail = "\n\n".join(paras[-last_paragraphs:]) if paras else text
    return sorted({m.group(0).lower() for m in REALIZATION_RE.finditer(tail)})


# A word repeated three times for effect ("out, out, out"), or a stretched
# spelling ("sooo"): the narration is synthetic speech and both are read
# badly. Warning, 2026-10-04.
TRIPLED_RE = re.compile(r"\b(\w+)\b[,!]?\s+\1\b[,!]?\s+\1\b", re.IGNORECASE)
STRETCHED_RE = re.compile(r"\b\w*([aeiou])\1\1\w*\b", re.IGNORECASE)


# The narrator is never "we" (founder decision, 2026-10-06: "Gus laughs. We
# laugh too." — who are we?). Speech inside quotation marks is exempt, and so
# is a story whose teller legitimately says "I"/"we" (WE_TELLERS). Warning:
# the pipeline's read-through removes these; what is left is for human eyes.
NARRATOR_WE_RE = re.compile(r"\b(we|us|our|ours|ourselves|let's|let’s)\b", re.IGNORECASE)
WE_TELLERS = ("storyteller_tale", "we_adventure")
_QUOTED_RE = re.compile(r"\"[^\"]*\"|“[^”]*”|“[^”]*$", re.MULTILINE)


def narration_only(text: str) -> str:
    """The text with everything inside double quotation marks removed."""
    return "\n".join(_QUOTED_RE.sub(" ", paragraph) for paragraph in text.split("\n"))


def narrator_we(text: str) -> List[str]:
    """Sentences of narration (not speech) that say we, us, our or let's."""
    hits: List[str] = []
    for sentence in split_sentences(narration_only(text)):
        if NARRATOR_WE_RE.search(sentence):
            hits.append(sentence.strip())
    return hits


def check_segment(segment_id: str, text: str, word_ceiling: int) -> List[Finding]:
    """Every per-segment rule, run on one segment."""
    findings: List[Finding] = []
    if segment_id == "s1":
        # The first sentence is short and plain (guide §3): one fact, not a run-on.
        first = re.split(r"(?<=[.!?])\s+", text.strip(), maxsplit=1)[0]
        n_words = len(first.split())
        n_and = len(re.findall(r"\band\b", first, re.IGNORECASE))
        if n_words > 22 or n_and >= 3:
            findings.append(
                Finding(
                    "warn",
                    "opening sentence",
                    segment_id,
                    f"first sentence is {n_words} words with {n_and} 'and': it should be short and plain",
                )
            )
    tripled = sorted({m.group(0) for m in TRIPLED_RE.finditer(text)})
    stretched = sorted({m.group(0) for m in STRETCHED_RE.finditer(text)})
    if tripled or stretched:
        findings.append(
            Finding(
                "warn",
                "read-aloud device",
                segment_id,
                "tripled or stretched word, read badly by the synthetic voice: " + ", ".join(tripled + stretched),
            )
        )
    if segment_id in ENDING_SEGMENT_IDS:
        bow = realization_phrases(text)
        if bow:
            findings.append(
                Finding(
                    "warn",
                    "explained ending",
                    segment_id,
                    "realisation phrase in the last paragraphs: " + ", ".join(bow),
                )
            )
    words = len(text.split())
    if words > word_ceiling:
        # The ceiling is a band, not a cliff (2026-10-05): up to 5% over is a
        # warning the next prompt sees; beyond that the segment is blocked.
        # Before this, one word over failed a whole story.
        over = words - word_ceiling
        severity = "warn" if over <= max(1, int(round(word_ceiling * 0.05))) else "block"
        findings.append(
            Finding(
                severity,
                "length ceiling",
                segment_id,
                f"{words} words, {over} over the {word_ceiling} ceiling" + (" (inside the 5% band)" if severity == "warn" else ""),
            )
        )
    if "*" in text:
        findings.append(
            Finding(
                "block",
                "markdown asterisk",
                segment_id,
                "asterisk in prose; nothing renders it and the narrator reads it",
            )
        )
    for pattern in BANNED_EVALUATION:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            findings.append(
                Finding("block", "banned language", segment_id, repr(match.group(0)))
            )
    for pattern in BANNED_EVALUATION_SOFT:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            findings.append(
                Finding(
                    "warn",
                    "evaluation-ish phrase",
                    segment_id,
                    repr(match.group(0)) + " (usually literal; check it isn't a "
                    "developmental comparison)",
                )
            )

    if words >= SINGLE_PARAGRAPH_MIN_WORDS and len(paragraphs(text)) == 1:
        findings.append(
            Finding(
                "warn",
                "single paragraph",
                segment_id,
                f"{words} words in one paragraph; one clip, no resume point",
            )
        )

    sentences = split_sentences(text)
    lengths = [len(sentence.split()) for sentence in sentences]
    if len(lengths) > 1:
        spread = statistics.pstdev(lengths)
        if spread < FLAT_RHYTHM_SPREAD:
            findings.append(
                Finding(
                    "warn",
                    "flat rhythm",
                    segment_id,
                    f"sentence lengths vary little (spread {spread:.1f})",
                )
            )
        run = 1
        for previous, current in zip(lengths, lengths[1:]):
            run = run + 1 if abs(previous - current) <= 2 else 1
            if run >= SAME_LENGTH_RUN:
                findings.append(
                    Finding(
                        "warn",
                        "flat rhythm",
                        segment_id,
                        f"{run} sentences in a row of near-identical length",
                    )
                )
                break
    if lengths and not any(length <= SHORT_SENTENCE_WORDS for length in lengths):
        findings.append(
            Finding(
                "warn", "no punch sentence", segment_id, "no short landing sentence"
            )
        )
    if not has_spoken_line(text):
        findings.append(
            Finding("warn", "no voices", segment_id, "segment carries no spoken line")
        )
    if sentences:
        share = sum(
            1 for sentence in sentences if sentence_carries_speech_or_action(sentence)
        ) / len(sentences)
        if share < DIALOGUE_ACTION_SHARE:
            findings.append(
                Finding(
                    "warn",
                    "narration heavy",
                    segment_id,
                    f"only {share:.0%} of sentences carry speech or action",
                )
            )
    for word in ABSTRACT_MOOD_WORDS:
        if re.search(rf"\b{word}\b", text, re.IGNORECASE):
            findings.append(
                Finding(
                    "warn",
                    "abstract mood word",
                    segment_id,
                    f"{word!r} usually means a feeling was told, not given",
                )
            )
    return findings


def check_choice_point(choice: Dict[str, Any]) -> List[Finding]:
    """A character should ask the question, in their own voice."""
    findings: List[Finding] = []
    question = choice.get("question", "")
    choice_id = choice.get("id", "choice")
    if "*" in question:
        findings.append(
            Finding("block", "markdown asterisk", choice_id, "asterisk in question")
        )
    if not has_spoken_line(question):
        findings.append(
            Finding(
                "warn",
                "narrator asks the choice",
                choice_id,
                "no spoken line; a character should pose the question",
            )
        )
    elif NARRATOR_ASK.match(question):
        findings.append(
            Finding(
                "warn",
                "narrator asks the choice",
                choice_id,
                "question opens in narrator voice",
            )
        )
    if TRIPLED_RE.search(question) or STRETCHED_RE.search(question):
        findings.append(
            Finding("warn", "read-aloud device", choice_id, "a tripled word or a stretched spelling in the question")
        )
    options = choice.get("options", [])
    say_words = {str(option.get("say_word", "")).strip().lower() for option in options}
    if len(say_words) != len(options):
        findings.append(
            Finding("warn", "say-words alike", choice_id, "say-words are not distinct")
        )
    return findings


def expected_endings(story: Dict[str, Any]) -> int:
    """How many endings the story's shape calls for: 2 for the pilot braid,
    1 for a linear story (top-level "shape": "linear"; a story with no
    choice points at all is also read as linear)."""
    shape = story.get("shape")
    if shape == "linear":
        return 1
    if shape is None and not story.get("choice_points"):
        return 1
    return 2


def check_story(story: Dict[str, Any], word_ceiling: int) -> List[Finding]:
    """The whole story — braid or linear — including structure and slots."""
    findings: List[Finding] = []
    for segment in story.get("segments", []):
        findings.extend(check_segment(segment["id"], segment["text"], word_ceiling))
    for choice in story.get("choice_points", []):
        findings.extend(check_choice_point(choice))

    segments = {segment["id"]: segment for segment in story.get("segments", [])}
    endings = [s for s in story.get("segments", []) if s.get("next") is None]
    wanted = expected_endings(story)
    if len(endings) != wanted:
        findings.append(
            Finding(
                "block",
                "braid" if wanted == 2 else "linear",
                "story",
                f"expected {wanted} ending(s), found {len(endings)}",
            )
        )
    for segment in story.get("segments", []):
        nxt = segment.get("next")
        if isinstance(nxt, dict) and nxt.get("kind") == "segment":
            if nxt.get("id") not in segments:
                findings.append(
                    Finding(
                        "block",
                        "braid" if wanted == 2 else "linear",
                        segment["id"],
                        f"next points at unknown segment {nxt.get('id')}",
                    )
                )
    if story.get("teller") not in WE_TELLERS:
        for segment in story.get("segments", []):
            hits = narrator_we(segment["text"])
            if hits:
                findings.append(
                    Finding(
                        "warn",
                        "narrator says we",
                        segment["id"],
                        f"{len(hits)} sentence(s) of narration use we/us/our, e.g. {hits[0][:80]!r}",
                    )
                )
    band = story.get("age_band")
    if band:
        from jubu_datastore.story_generation.vocabulary import uncommon_words

        prose = "\n".join(segment["text"] for segment in story.get("segments", []))
        rare = uncommon_words(prose, band, known=list(story.get("slots", {})))
        if rare:
            findings.append(
                Finding(
                    "warn",
                    "uncommon words",
                    "story",
                    f"{len(rare)} word(s) uncommon for {band}; check each is shown or explained: "
                    + ", ".join(rare[:20]),
                )
            )
    declared = set(story.get("slots", {}))
    used: set[str] = set()
    for segment in story.get("segments", []):
        used.update(re.findall(r"\{(\w+)\}", segment["text"]))
    unknown = used - declared
    if unknown:
        findings.append(
            Finding(
                "block", "slots", "story", f"undeclared slots used: {sorted(unknown)}"
            )
        )
    unused = declared - used
    if unused:
        findings.append(
            Finding(
                "warn", "slots", "story", f"declared but never used: {sorted(unused)}"
            )
        )
    for choice in story.get("choice_points", []):
        for option in choice.get("options", []):
            if option.get("next_segment") not in segments:
                findings.append(
                    Finding(
                        "block",
                        "braid",
                        choice.get("id", "choice"),
                        f"option points at unknown segment {option.get('next_segment')}",
                    )
                )
    return findings


def blocking(findings: List[Finding]) -> List[Finding]:
    return [finding for finding in findings if finding.severity == "block"]


def summarize(findings: List[Finding]) -> str:
    blocks = len(blocking(findings))
    warns = len(findings) - blocks
    return f"{blocks} blocking, {warns} warning"
