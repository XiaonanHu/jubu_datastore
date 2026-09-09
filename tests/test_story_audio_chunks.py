"""
Pins the paragraph split every part of the pilot must agree on.

The same split is implemented THREE times — here in
scripts/story_audio_chunks.py (paragraph_chunks), in the player
(buju_website/pilot/js/stories.js, renderProse) and in the name-audio endpoint
(buju_website/api/pilot-name-audio.js). One clip is generated per paragraph, so
if the copies disagree the clip indices drift between the mp3s and what the
player asks for.

These fixtures ARE the contract. The canonical algorithm is:

    split on "\n"  ->  strip each piece  ->  drop the empty ones

The JS copies (owned by the audio session) must produce the same list for each
`text` below. This Python test locks the Python copy; keep it and the fixtures
in sync with any change to the split.

Run as a script, not `python -m` (the package's logging/ subpackage shadows
stdlib logging when the repo root is sys.path[0]).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import story_audio_chunks as sac  # noqa: E402

CASES = [
    # name, input text, expected paragraphs
    ("single line", "One paragraph only.", ["One paragraph only."]),
    (
        "two paragraphs",
        "First beat here.\nSecond beat here.",
        ["First beat here.", "Second beat here."],
    ),
    (
        "blank-line separated",
        "First.\n\nSecond.\n\nThird.",
        ["First.", "Second.", "Third."],
    ),
    (
        "runs of blank lines collapse",
        "A.\n\n\n\nB.",
        ["A.", "B."],
    ),
    (
        "leading and trailing blank lines dropped",
        "\n\n  Middle.  \n\n",
        ["Middle."],
    ),
    (
        "each line trimmed",
        "  spaced out  \n\t tabbed \n",
        ["spaced out", "tabbed"],
    ),
    (
        "sound-word on its own line stays its own paragraph",
        "Rumble.\nRumble.\nThen quiet.",
        ["Rumble.", "Rumble.", "Then quiet."],
    ),
]


def test_paragraph_chunks():
    failures = []
    for name, text, expected in CASES:
        got = sac.paragraph_chunks(text)
        if got != expected:
            failures.append(f"  {name}: expected {expected!r}, got {got!r}")
    assert not failures, "paragraph_chunks drifted from the contract:\n" + "\n".join(
        failures
    )


if __name__ == "__main__":
    test_paragraph_chunks()
    print(f"ok: paragraph_chunks matches all {len(CASES)} fixtures")
