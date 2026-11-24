#!/usr/bin/env python3
"""Reference pictures for the recurring cast (mains, locals, the dog).

Run from the jubu_datastore repo root as a script (never `python -m`):

    # see the exact prompts, spend nothing
    python scripts/generate_character_refs.py --characters juno bo dot --prompt-only

    # step 1 of the handoff: three characters, front view, both styles,
    # two variants each = 12 images
    python scripts/generate_character_refs.py --characters juno bo dot \
        --view front --style house cover --variants 2

    # a review sheet of what exists (one row per character)
    python scripts/generate_character_refs.py --characters juno bo dot --view front --sheet

Handoff: project doc claude/HANDOFF-character-looks-2026-11-11.md (also
jubu_backend/docs/story_pipeline/records/2026-11-11_handoff_character_looks.md).

WHERE THE WORDS COME FROM. The look lines and the signature are read from
the cards (story_generation/characters/mains.yaml, locals.yaml) every run, so
a card edit changes the next picture. Two things are NOT on the cards and
live here, marked as prompt-only: the gender and age-in-words line (the
locals' cards carry no gender; it is taken from the pronouns on each card),
and DRAWING_NOTES, which say how to draw a card item legibly (size notes,
a counter with a blank window so no digits appear). If a drawing note turns
out to be a fact about the person, it belongs on the card; Xia edits cards.

NO NAMES IN THE PROMPT. Image models write a name they are given onto the
picture. The prompt describes the person ("an eight-year-old girl") and
never names them.

STYLE (--style, default watercolor_gouache since 2026-11-12: bold gouache's
colour and smooth shapes with bold watercolour's stroke and texture, no
yellow cast, faces a little cuter; see WATERCOLOR_GOUACHE_STYLE). Before
that, Xia decided on 2026-11-11 that everything is bold gouache. `cover` is gouache_bold_figure from generate_story_covers.py
(bold figure on a soft single-colour wash); art_style.yaml, which the scene
illustrations use, was moved to the same bold gouache the same day. `house`
reads art_style.yaml plus the plain-background rule; kept for checking that
the sheets match the scenes.

Output: story_definitions/preview/character_refs/<id>/<view>__<style>__v<n>.webp
(square, 1024 px). Nothing is written into the story library or the cards.
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

import generate_story_images as gsi    # same directory; Vertex image helpers
import generate_story_covers as gsc    # same directory; the chosen cover look

REFERENCE_SIZE_PX = 1024     # square; the app's naming screen and scene refs
REFERENCE_ASPECT = "1:1"
REVIEW_CELL_PX = 300         # one picture in the review sheet

VIEWS = {
    "front": ("full body, front, standing, feet visible, facing the viewer, "
              "neutral warm expression, {object_line}. One figure only. "
              "Nothing else in frame."),
    "three_quarter": ("full body, three-quarter view, standing, feet visible, "
                      "turned slightly to one side with the face toward the "
                      "viewer, neutral warm expression, {object_line}. One "
                      "figure only. Nothing else in frame."),
    "face": ("head and shoulders, front, facing the viewer, neutral warm "
             "expression. One figure only. Nothing else in frame."),
    "expressions": ("head and shoulders, the same face four times in a 2 by 2 "
                    "grid on one plain background, left to right and top to "
                    "bottom: pleased, cross, thinking, surprised. The same "
                    "person, hair and clothes in all four. No labels."),
}

# Prompt-only: who each person is in words. Children by age, adults by the
# card's age_group. Gender for locals is inferred from the pronouns on the
# card (checked 2026-11-11: Marnie he, Bel she, Oz he, Gus he, Zia she,
# Kip he, Fen she, Perdie she, Ash he, Omi she).
GENDER = {
    "arlo": "boy", "juno": "girl", "bo": "boy", "rafi": "boy",
    "mae": "woman", "hal": "man", "dot": "woman", "lu": "man",
    "vee": "woman", "hana": "woman", "tilly": "girl",
    "marnie": "man", "bel": "woman", "oz": "man", "gus": "man", "zia": "woman",
    "kip": "man", "fen": "woman", "perdie": "woman", "ash": "man", "omi": "woman",
}
NUMBER_WORDS = {5: "five", 8: "eight", 9: "nine", 10: "ten", 11: "eleven"}
LOCAL_AGE_WORDS = {"adult": "an adult", "elder": "an older"}

# The three yellow-house children must read as siblings (Xia, 2026-11-14):
# the same family face, not identical. Appended to each child's note.
SIBLING_FACE = (" Clearly the sibling of the other two children in this family: "
                "the same dark-brown hair colour, the same thick dark eyebrows, "
                "the same freckles across the nose, the same small rounded nose "
                "and the same healthy light tan.")

# Prompt-only drawing notes: relative size (handoff §3, not on the cards),
# the family eyebrows where the card implies them, and how to draw a card
# object so it reads and carries no text or digits. Keep each note to what
# the picture needs; never add a new fact about the person here.
DRAWING_NOTES = {
    "arlo": "Tall and narrow for eleven. His hair is clearly wavy, not straight. The wristwatch is drawn large enough to see, with a plain face and no numbers.",
    "juno": "Sturdy, middle height for eight. The cap is worn backwards. The notebook is small and closed, with a blank cover.",
    "bo": "Small and round-faced, clearly five years old. Thick dark eyebrows, a little lighter than an adult's.",
    "rafi": "Wiry, nine years old. His eyes are drawn exactly like the other children's in this cast: round, open eyes with one small white highlight, the same eye shape as theirs; a smart, thoughtful, friendly look: a calm, attentive gaze and a small closed-mouth smile; not mischievous, not smirking, no raised eyebrow. The coat is visibly too big: sleeves past his wrists. The head torch is on his forehead, switched off.",
    "mae": "Average height. Her skin is clearly tan, a warm medium tan, not light and not pale. Her eyes are drawn in the same simple style as everyone else's. The lanyard card is tucked inside the fleece, so no card face shows. The keys hang on a long cord.",
    "hal": "Tall and broad-shouldered, the tallest adult, lean and rugged, an outdoorsy working build: not chubby, not round-faced, no belly. Big hands. A tape measure shows in the apron pocket, its tape rolled in.",
    "dot": "Drawn large in the frame. Her skin is a warm, sun-weathered tan like her daughter's, not pale. Clearly an older woman: a soft, rounded, feminine face, gentle features, small round earrings, a touch of rose on the cheeks and lips; her short white hair is clearly curly, in a short bob, with curls showing below the bobble hat. A warm, open smile and kind eyes. The background is a warm light colour such as soft peach or pale cream, not blue or grey. The shortest adult: small, upright and quick, not frail. Thick white eyebrows. The tally counter is a small round metal hand counter with its window blank, no digits. The whistle hangs on its string.",
    "lu": "Medium height, a little stooped, with normal adult proportions: the head is not oversized and the body is not shortened. The loupe is a small black eyepiece on a cord round his neck. A pencil behind one ear.",
    "vee": "Average height, strong arms, a cool, confident look: relaxed stance, sleeves rolled, a friendly half-smile. A full head of thick red hair in a high ponytail, nothing shaved. Her face is clean: no smudge, stain or grease anywhere on her face. The rag hangs from her back pocket.",
    "hana": "Medium height, upright. The folding stool is a small wooden stool, folded, under one arm.",
    "pickle": "Small-to-medium old dog, sitting, facing the viewer.",
    "tilly": "Ten years old, taller than the eight-year-old girl in this cast and a little shorter than the eleven-year-old boy. A capable, outdoorsy look: steady eyes, a small serious smile. Her eyes are drawn like the other children's: round, open eyes with one small white highlight. The binoculars hang on her chest, drawn clearly. Wellies or sturdy boots. Her dark brown skin is painted warm and glowing, never grey.",
    "marnie": "The towel hangs over one shoulder. The badge on the fleece is faded and blank, no words.",
    "bel": "The clipboard is inside a clear plastic bag, its paper blank.",
    "oz": "He holds a thermos; the blanket with stars on it is over one arm.",
    "gus": "The magnet is a red horseshoe magnet swinging on a string from his belt.",
    "zia": "Her two shoes are clearly different colours. She holds an accordion.",
    "kip": "The red post bag is on a strap across his body, plain postcards with blank fronts sticking out.",
    "fen": "A short pencil stub behind one ear. The money belt is plain.",
    "perdie": "A white stripe of zinc cream on her nose. The whistle hangs on a red lanyard.",
    "ash": "A paintbrush in the top pocket of the cardigan.",
    "omi": "A trowel in a holster on her belt. Coloured string tied round her fingers.",
}

CONSTRAINTS = (
    "CONSTRAINTS: render no text of any kind: no words, letters, numbers, "
    "labels, name tags, signage, speech bubbles or captions. Do not draw any "
    "other person or animal. Do not age the character up or down. "
    + gsi.NO_COUNTS)

BACKGROUND_WASH = (
    "The background is one flat, soft gouache wash in a single light colour "
    "that contrasts with the figure and fills the whole square from edge to "
    "edge, with no scenery and no white paper showing. This background rule "
    "replaces any paper colour named above.")


def load_characters_module(root: Path):
    """Import story_generation/characters.py by path (it needs only yaml)."""
    path = root / "story_generation" / "characters.py"
    spec = importlib.util.spec_from_file_location("buju_characters", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["buju_characters"] = module
    spec.loader.exec_module(module)
    return module


def all_characters(registry) -> dict:
    """Mains, locals and fixtures by id, from the loaded registry."""
    people = {}
    for attribute in ("mains", "locals", "fixtures"):
        people.update(getattr(registry, attribute, {}) or {})
    return people


def who_line(c) -> str:
    """'an eight-year-old girl', 'a woman in her seventies', 'an older man'."""
    gender = GENDER.get(c.id, "")
    if c.kind == "animal":
        return "a dog"   # not "an old dog": the age word greyed his face (Xia, 2026-11-14)
    if c.kind == "child" and c.age:
        number = NUMBER_WORDS.get(c.age, str(c.age))
        article = "an" if number[0] in "aeiou8" else "a"
        return f"{article} {number}-year-old {gender}"
    if c.age_group:
        pronoun = "her" if gender == "woman" else "his"
        return f"a {gender} in {pronoun} {c.age_group}"
    return f"{LOCAL_AGE_WORDS.get(c.kind, 'an adult')} {gender}".strip()


# 2026-11-12, Xia: keep bold gouache's colour and smooth opaque shapes, add
# the visible stroke and texture of bold watercolour (her reference images:
# four watercolour picture-book covers, 2026-11-12), keeping only a hint of
# their warm yellow (Xia, 2026-11-12: "it could have yellow, just a hint"). Faces a little cuter than the gouache test, not as cute as
# the references. Under test on characters only; covers and scenes stay on
# bold gouache until Xia approves this.
WATERCOLOR_GOUACHE_STYLE = (
    "Hand-painted children's picture-book illustration mixing bold "
    "watercolour and opaque gouache. TEXTURE: visible watercolour brush "
    "strokes and layered washes, soft granulated pigment, slightly uneven "
    "painted edges where one wash meets another, the paper grain showing "
    "through in the lighter areas. SMOOTHNESS: the large shapes of the "
    "figure (face, skin, clothes) are filled with smooth, opaque gouache "
    "colour, so the figure reads clearly and is not blotchy. COLOUR: rich, "
    "saturated, bold colours with strong contrast, each part in its own true "
    "colour; a slightly retro storybook palette; a gentle hint of warm "
    "yellow in the overall light, like an old storybook page, but only a "
    "hint: whites stay close to white and blues stay clearly blue, with no "
    "heavy yellow, orange or sepia cast over the picture. FACE: friendly and a little stylised: a "
    "rounded face, slightly larger eyes with a small highlight, soft rosy "
    "cheeks, a simple small nose and mouth; natural proportions for the "
    "person's age, not chibi, not a baby face, not exaggerated. EYES: every "
    "character's eyes are drawn the same way, simple dark oval eyes with one "
    "small white highlight, the same size and shape across the whole cast; "
    "no realistic irises, no heavy eyelids, no eyelash flicks. BODIES: adults "
    "and older people have natural adult body proportions, the head in "
    "proportion to the body and normal arms and legs; only the face is "
    "gently stylised. SKIN: deep skin tones are painted warm and glowing, "
    "with soft warm highlights on the cheeks and forehead, never grey, ashy "
    "or flat, and the background colour is chosen to suit the skin tone. "
    "Everyone wears shoes. A thin "
    "darker painted edge around the figure so it stands out. THE "
    "BACKGROUND: a flat watercolour wash of one soft, light colour that "
    "contrasts with the figure, lighter and calmer than the figure, never "
    "dark, filling the entire square from edge to edge, with no white paper "
    "border and no scenery. No text, no letters, no numbers anywhere.")

# Two deliberate versions of watercolor_gouache (2026-11-12). Asking the
# same prompt twice gives two random draws that differ in unplanned ways
# (outfit, hair, framing), which makes them hard to compare. These two
# differ on ONE planned axis, the balance between the two paints, and
# keep everything else the same.
TEXTURE_FORWARD = (
    " BALANCE FOR THIS VERSION: lean toward watercolour. Visible brush "
    "strokes and layered washes, soft pigment granulation in the hair and "
    "the background. On the clothes the texture is gentle: soft, even washes "
    "with a few visible strokes, no heavy blotches, stains or blooms. The "
    "face stays smooth and clean.")
# 2026-11-12, Xia picked this version ("more texture, and the faces are
# cuter") but found the texture on the clothes too strong; softened above.
SMOOTH_FORWARD = (
    " BALANCE FOR THIS VERSION: lean toward gouache. Smoother, flatter, more "
    "opaque colour across the whole figure, crisper edges, the watercolour "
    "texture kept mainly to the background wash and light touches in the "
    "clothes.")

STYLE_NAMES = ["watercolor_gouache", "wg_texture", "wg_smooth", "cover", "house"]


def style_text(style_name: str, root: Path) -> str:
    if style_name == "watercolor_gouache":
        return WATERCOLOR_GOUACHE_STYLE
    if style_name == "wg_texture":
        return WATERCOLOR_GOUACHE_STYLE + TEXTURE_FORWARD
    if style_name == "wg_smooth":
        return WATERCOLOR_GOUACHE_STYLE + SMOOTH_FORWARD
    if style_name == "house":
        return gsi.load_style(root) + " " + BACKGROUND_WASH
    if style_name == "cover":
        return gsc.COVER_LOOKS["gouache_bold_figure"]["style"]
    raise SystemExit(f"unknown style {style_name}")


def without_names(text: str, names: list) -> str:
    """Drop cast names from card text ("freckled like Hal" -> "freckled"),
    so the image model has no name to letter onto the picture."""
    import re
    for name in names:
        text = re.sub(rf"\s*(like|as)\s+{re.escape(name)}\b", "", text)
        text = re.sub(rf"\b{re.escape(name)}('s)?\b", "", text)
    return re.sub(r"\s{2,}", " ", text).strip()


# Card signatures written for the prose that should not be drawn. Vee's
# card keeps "a smudge on one cheek only when she is deep in a problem" for
# the stories; her reference picture shows her clean (Xia, 2026-11-14).
IMAGE_SIGNATURE_OVERRIDES = {
    "vee": "A rag in the back pocket.",
}


def build_prompt(c, view: str, style_name: str, root: Path, names: list) -> str:
    look = without_names("; ".join(c.look), names)
    character = f"CHARACTER: {who_line(c)}. {look}."
    signature = IMAGE_SIGNATURE_OVERRIDES.get(c.id, c.signature)
    if signature:
        character += " Always: " + without_names(signature, names)
    note = DRAWING_NOTES.get(c.id)
    if c.id in ("arlo", "juno", "bo"):
        note = (note or "") + SIBLING_FACE
    if note:
        character += f"\n{note}"
    object_line = ("with the things named above visible on the body or in hand"
                   if c.kind != "animal" else "sitting")
    return "\n\n".join([
        character,
        "VIEW: " + VIEWS[view].format(object_line=object_line),
        "STYLE: " + style_text(style_name, root),
        CONSTRAINTS,
    ])


EDIT_INSTRUCTION = (
    "The attached picture is an approved drawing of this character. Draw "
    "the SAME character again: the same face, the same expression, the same "
    "pose, the same clothes, the same painting style and the same background "
    "colour. Change ONLY this: {change}. Keep everything else as it is.")


FRAME_INSTRUCTION = (
    " A second picture is attached after the first. Use the SECOND picture "
    "only as a guide for the body frame (height, build, proportions, the size "
    "of the head against the body), in the way the change above describes. "
    "Take everything else (face, clothes, colours, painting style, "
    "background) from the FIRST picture.")


def edit_from_picture(source: Path, change: str, prompt: str, arguments,
                      frame_source: Path | None = None,
                      instruction: str | None = None) -> bytes | None:
    """Send an approved picture plus one requested change to the image model.

    Used when Xia likes a picture and wants one thing adjusted (skin a little
    more tan, hair curlier): starting from her pick keeps the face she chose,
    where a fresh draw would change it.
    """
    import io
    from google import genai
    from google.genai import types
    from PIL import Image
    buffer = io.BytesIO()
    Image.open(source).convert("RGB").save(buffer, "PNG")
    pictures = [types.Part.from_bytes(data=buffer.getvalue(), mime_type="image/png")]
    text = (instruction or EDIT_INSTRUCTION).format(change=change)
    if frame_source:
        frame_buffer = io.BytesIO()
        Image.open(frame_source).convert("RGB").save(frame_buffer, "PNG")
        pictures.append(types.Part.from_bytes(data=frame_buffer.getvalue(), mime_type="image/png"))
        text += FRAME_INSTRUCTION
    text += "\n\nThe character, for reference:\n\n" + prompt
    client = genai.Client(vertexai=True, project=arguments.project, location=arguments.location)
    previous_aspect = gsi.ASPECT
    gsi.ASPECT = REFERENCE_ASPECT
    try:
        for config in gsi._config_attempts(types):
            for attempt, delay in enumerate([0] + gsi.RETRY_DELAYS):
                if delay:
                    print(f"    quota hit; waiting {delay}s")
                    import time
                    time.sleep(delay)
                try:
                    response = client.models.generate_content(
                        model=arguments.model, contents=pictures + [text], config=config)
                except TypeError:
                    break
                except Exception as error:
                    if "429" in str(error) or "RESOURCE_EXHAUSTED" in str(error):
                        continue
                    raise
                for candidate in (response.candidates or []):
                    for part in (getattr(candidate.content, "parts", None) or []):
                        blob = getattr(part, "inline_data", None)
                        if blob and getattr(blob, "data", None):
                            return blob.data
                return None
    finally:
        gsi.ASPECT = previous_aspect
    return None


# Expression pictures (Xia, 2026-11-14): each approved character laughing,
# and once more in an expression chosen from their card (flaw / habit), to
# show personality. Drawn from the approved front.webp so the face holds.
EXPRESSION_INSTRUCTION = (
    "The attached picture is the approved drawing of this character. Draw "
    "the SAME character again: the same face shape, hair, skin, eyes, "
    "clothes, colours, painting style and background colour, full body, "
    "facing the viewer. Change ONLY the expression and the pose, to this: "
    "{change}. The face must still be clearly the same person.")

LAUGHING = {
    "default": "laughing out loud, eyes crinkled, mouth open in a big happy laugh, shoulders lifted",
    "pickle": "a happy dog: mouth open in a big doggy grin, tongue out, eyes bright, tail up and wagging",
}

# key: (file label, what to draw). Chosen from each card's flaw and habit.
PERSONALITY_EXPRESSION = {
    "arlo":   ("i_know", "a confident 'I know' look: arms folded, chin up, one eyebrow raised, a small sure smile, glancing at his big watch"),
    "juno":   ("found_it", "bursting with excitement, 'I found it!': eyes wide, mouth open, holding up a small pebble or feather high in one hand"),
    "bo":     ("mine", "a stubborn little 'mine!': hugging his wooden spoon to his chest with both arms, a determined pout, cheeks puffed"),
    "rafi":   ("the_plan", "explaining his plan with great seriousness: one finger raised, eyebrows drawn together in concentration, the other hand holding a folded paper diagram"),
    "mae":    ("caring", "warm, caring concern: leaning forward a little, gentle eyes, one hand on her chest, the keys swinging"),
    "hal":    ("plan_broke", "puzzled and stuck: standing still, scratching his beard with one big hand, eyebrows up, mouth in a small 'hmm'"),
    "dot":    ("shocked", "shocked and delighted at once: eyes wide, mouth a round 'oh!', one hand pointing up and away at something she has just spotted"),
    "lu":     ("well_now", "amazed wonder, 'Well now': looking through his jeweller's loupe held up to one eye, the other eyebrow raised high, mouth open"),
    "vee":    ("whistling", "whistling through her teeth while thinking: lips pursed, eyes looking up and sideways, a spanner in one hand, the other hand on her hip"),
    "hana":   ("eat_something", "insisting you eat something: holding out an open tin toward the viewer, eyebrows raised, a warm, firm, motherly smile"),
    "tilly":   ("stand_still", "calm and serious, 'Stand still': one hand held out flat at waist height, palm down, eyes fixed on something small just out of frame, the other hand on her binoculars"),
    "pickle": ("ear_up", "curious and listening: head tilted to one side, the one ear up, the other down, eyes round and questioning"),
}


def save_square(blob: bytes, dest: Path) -> Path:
    from PIL import Image
    import io
    image = Image.open(io.BytesIO(blob)).convert("RGB")
    side = min(image.size)
    left, top = (image.width - side) // 2, (image.height - side) // 2
    image = image.crop((left, top, left + side, top + side))
    # Same crop as the covers: a thin white paper border around the wash
    # (v2 of all three test characters, 2026-11-12) would show as a rim.
    image = gsc.trim_white_margin(image)
    image = image.resize((REFERENCE_SIZE_PX, REFERENCE_SIZE_PX), Image.LANCZOS)
    dest.parent.mkdir(parents=True, exist_ok=True)
    image.save(dest, "WEBP", quality=gsi.WEB_QUALITY, method=6)
    return dest


def build_sheet(out_root: Path, ids: list, view: str) -> Path | None:
    """One row per character; every file of this view, sorted by style then variant."""
    from PIL import Image, ImageDraw
    rows = [(cid, sorted((out_root / cid).glob(f"{view}__*.webp"))) for cid in ids]
    rows = [(cid, files) for cid, files in rows if files]
    if not rows:
        print("nothing to put on a sheet yet")
        return None
    label_px = 20
    columns = max(len(files) for _, files in rows)
    sheet = Image.new("RGB", (columns * REVIEW_CELL_PX,
                              len(rows) * (REVIEW_CELL_PX + label_px)), "white")
    draw = ImageDraw.Draw(sheet)
    for row, (cid, files) in enumerate(rows):
        top = row * (REVIEW_CELL_PX + label_px)
        for column, path in enumerate(files):
            picture = Image.open(path).convert("RGB").resize(
                (REVIEW_CELL_PX - 6, REVIEW_CELL_PX - 6))
            sheet.paste(picture, (column * REVIEW_CELL_PX + 3, top + 3))
            draw.text((column * REVIEW_CELL_PX + 4, top + REVIEW_CELL_PX + 2),
                      f"{cid} {path.stem.split('__', 1)[1]}", fill="black")
    out = out_root / f"_review_{view}.png"
    sheet.save(out)
    print(f"wrote {out}")
    return out


# The family tree the review sheet is laid out on (Xia, 2026-11-14: "present
# them in a family tree structured way"). Rows are generations; slots are
# columns. Relations come from the cards' `ties`.
TREE_PEOPLE = {
    # id: (row, slot, relation shown under the name)
    "dot":    (0, 1, "Mae's mother"),
    "lu":     (0, 2, "Hal's father"),
    "hana":   (0, 4, "Rafi's grandmother"),
    "mae":    (1, 1, "mother"),
    "hal":    (1, 2, "father"),
    "vee":    (1, 5, "Mae's oldest friend"),
    "arlo":   (2, 0, "son, 11"),
    "juno":   (2, 1, "daughter, 8"),
    "bo":     (2, 2, "son, 5"),
    "pickle": (2, 3, "the family dog"),
    "rafi":   (2, 4, "Hana's grandson, 9"),
    "tilly":   (2, 5, "Marnie's daughter, 10"),
}
TREE_PARENT_LINES = [("dot", "mae"), ("lu", "hal"), ("hana", "rafi")]
TREE_PARTNERS = ("mae", "hal")
TREE_CHILDREN = ["arlo", "juno", "bo"]
TREE_GROUP_LABELS = [(0, "THE YELLOW HOUSE"), (4, "TWO DOORS DOWN AND FRIENDS")]
TREE_CELL_PX = 200          # one picture
TREE_SLOT_CELLS = 2         # a slot holds up to two pictures
TREE_LABEL_PX = 64
TREE_ROW_GAP_PX = 60
TREE_ROUND_WINDOW_SECONDS = 45 * 60   # "newest round" = made within this of the newest file


def pictures_for(folder: Path, view: str) -> list:
    """[(path, is_approved)]: the approved picture plus any candidates made
    after it was approved (so a requested change is seen beside what it would
    replace); or, with nothing approved, the newest round of candidates."""
    import json
    approved_file = folder / "approved.json"
    files = sorted(folder.glob(f"{view}__*.webp"), key=lambda p: p.stat().st_mtime, reverse=True)
    if approved_file.exists():
        name = json.loads(approved_file.read_text()).get(view)
        if name and (folder / name).exists():
            since = approved_file.stat().st_mtime
            newer = [p for p in files if p.stat().st_mtime > since and p.name != name]
            return [(folder / name, True)] + [(p, False) for p in newer[:TREE_SLOT_CELLS - 1]]
    if not files:
        return []
    newest = files[0].stat().st_mtime
    latest = [p for p in files if newest - p.stat().st_mtime <= TREE_ROUND_WINDOW_SECONDS]
    return [(p, False) for p in latest[:TREE_SLOT_CELLS]]


def build_cast_sheet(out_root: Path, view: str) -> Path | None:
    """The cast laid out as a family tree. Approved pictures have a green
    frame; characters not yet approved show only their newest round of
    candidates, with a grey frame and the file name under each."""
    from PIL import Image, ImageDraw, ImageFont
    try:
        font = ImageFont.load_default(size=16)
        bold = ImageFont.load_default(size=20)
    except TypeError:
        font = bold = ImageFont.load_default()
    cell, slot_w = TREE_CELL_PX, TREE_CELL_PX * TREE_SLOT_CELLS
    row_h = cell + TREE_LABEL_PX + TREE_ROW_GAP_PX
    slots = max(s for _, s, _ in TREE_PEOPLE.values()) + 1
    top = 40
    sheet = Image.new("RGB", (slots * slot_w + 40, top + 3 * row_h), "white")
    draw = ImageDraw.Draw(sheet)
    line = (120, 120, 120)

    def slot_box(cid):
        row, slot, _ = TREE_PEOPLE[cid]
        x = 20 + slot * slot_w
        y = top + row * row_h
        return x, y

    def centre_top(cid):
        x, y = slot_box(cid); return (x + slot_w // 2, y)

    def centre_bottom(cid):
        x, y = slot_box(cid); return (x + slot_w // 2, y + cell + TREE_LABEL_PX - 6)

    # lines first, so pictures sit on top
    for parent, child in TREE_PARENT_LINES:
        if child in TREE_CHILDREN:
            continue
        draw.line([centre_bottom(parent), centre_top(child)], fill=line, width=3)
    a, b = TREE_PARTNERS
    ya = slot_box(a)[1] + cell // 2
    draw.line([(centre_top(a)[0] + cell // 2, ya), (centre_top(b)[0] - cell // 2, ya)], fill=line, width=3)
    draw.text((mid_x_label := (centre_top(a)[0] + centre_top(b)[0]) // 2 - 28, ya - 24), "partners", fill=(90, 90, 90), font=font)
    mid_x = (centre_top(a)[0] + centre_top(b)[0]) // 2
    bus_y = slot_box(TREE_CHILDREN[0])[1] - TREE_ROW_GAP_PX // 2
    draw.line([(mid_x, ya), (mid_x, bus_y)], fill=line, width=3)
    xs = [centre_top(c)[0] for c in TREE_CHILDREN]
    draw.line([(min(xs), bus_y), (max(xs), bus_y)], fill=line, width=3)
    for x in xs:
        draw.line([(x, bus_y), (x, bus_y + TREE_ROW_GAP_PX // 2)], fill=line, width=3)
    for slot, text in TREE_GROUP_LABELS:
        draw.text((20 + slot * slot_w, 8), text, fill=(90, 90, 90), font=bold)

    for cid, (row, slot, relation) in TREE_PEOPLE.items():
        pictures = pictures_for(out_root / cid, view)
        approved = bool(pictures) and all(flag for _, flag in pictures)
        x, y = slot_box(cid)
        offset = (slot_w - len(pictures) * cell) // 2 if pictures else 0
        for i, (path, is_approved) in enumerate(pictures):
            px = x + offset + i * cell
            draw.rectangle((px + 2, y, px + cell - 3, y + cell - 4), fill="white",
                           outline=(40, 150, 70) if is_approved else (180, 180, 180), width=4)
            sheet.paste(Image.open(path).convert("RGB").resize((cell - 16, cell - 16)), (px + 8, y + 6))
            draw.text((px + 8, y + cell - 2),
                      ("approved" if is_approved else path.stem.split("__", 1)[-1]),
                      fill=(110, 110, 110), font=font)
        name = cid.capitalize() + ("  (approved)" if approved else "")
        draw.text((x + 10, y + cell + 16), name, fill="black", font=bold)
        draw.text((x + 10, y + cell + 40), relation, fill=(80, 80, 80), font=font)
    out = out_root / f"_family_tree_{view}.png"
    sheet.save(out)
    print(f"wrote {out}")
    return out


def run_expressions(ids, people, out_root, root, cast_names, arguments) -> int:
    failed = []
    for cid in ids:
        source = out_root / cid / "front.webp"
        if not source.exists():
            print(f"  {cid}: no approved front.webp, skipped")
            continue
        prompt = build_prompt(people[cid], "front", "wg_texture", root, cast_names)
        label, personality = PERSONALITY_EXPRESSION.get(cid, ("thinking", "thinking hard"))
        for name, change in (("laughing", LAUGHING.get(cid, LAUGHING["default"])), (label, personality)):
            dest = out_root / cid / f"expr_{name}.webp"
            if arguments.prompt_only:
                print(f"\n===== {cid} · {name} =====\n" + EXPRESSION_INSTRUCTION.format(change=change))
                continue
            if dest.exists() and not arguments.redraw:
                print(f"  {dest.relative_to(root)} exists (--redraw redoes it)")
                continue
            print(f"{cid} · {name} ...")
            try:
                blob = edit_from_picture(source, change, prompt, arguments,
                                         instruction=EXPRESSION_INSTRUCTION)
            except Exception as error:
                print(f"  ! failed: {str(error)[:300]}")
                failed.append(cid)
                continue
            if not blob:
                print("  ! the model returned no image")
                failed.append(cid)
                continue
            print(f"  wrote {save_square(blob, dest).relative_to(root)}")
    if not arguments.prompt_only:
        build_expression_sheet(out_root)
    if failed:
        print(f"\nfailed: {' '.join(sorted(set(failed)))} (rerun; finished pictures are skipped)")
        return 1
    return 0


def build_expression_sheet(out_root: Path) -> Path | None:
    """One row per character in family-tree order: approved front, laughing,
    personality expression. Narrow enough to read on a phone."""
    from PIL import Image, ImageDraw, ImageFont
    try:
        font = ImageFont.load_default(size=18)
        bold = ImageFont.load_default(size=22)
    except TypeError:
        font = bold = ImageFont.load_default()
    order = ["dot", "lu", "mae", "hal", "arlo", "juno", "bo", "pickle", "hana", "rafi", "vee", "tilly"]
    rows = []
    for cid in order:
        front = out_root / cid / "front.webp"
        if not front.exists():
            continue
        label, _ = PERSONALITY_EXPRESSION.get(cid, ("thinking", ""))
        cells = [("approved", front), ("laughing", out_root / cid / "expr_laughing.webp"),
                 (label.replace("_", " "), out_root / cid / f"expr_{label}.webp")]
        rows.append((cid, TREE_PEOPLE.get(cid, (0, 0, ""))[2], cells))
    if not rows:
        return None
    cell, head = 300, 34
    sheet = Image.new("RGB", (3 * cell + 20, len(rows) * (cell + head + 30) + 10), "white")
    draw = ImageDraw.Draw(sheet)
    for r, (cid, relation, cells) in enumerate(rows):
        y = 10 + r * (cell + head + 30)
        draw.text((12, y), f"{cid.capitalize()} — {relation}", fill="black", font=bold)
        for c, (caption, path) in enumerate(cells):
            x = 10 + c * cell
            if path.exists():
                sheet.paste(Image.open(path).convert("RGB").resize((cell - 10, cell - 10)), (x, y + head))
            else:
                draw.rectangle((x, y + head, x + cell - 10, y + head + cell - 10), outline=(200, 200, 200))
                draw.text((x + 10, y + head + 10), "not made yet", fill=(150, 150, 150), font=font)
            draw.text((x + 4, y + head + cell - 6), caption, fill=(90, 90, 90), font=font)
    out = out_root / "_expressions.png"
    sheet.save(out)
    print(f"wrote {out}")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--characters", nargs="+", required=True,
                        help="card ids (juno bo dot ...), or 'mains', 'locals'")
    parser.add_argument("--view", choices=sorted(VIEWS), default="front")
    parser.add_argument("--style", nargs="+", choices=STYLE_NAMES, default=["wg_texture"])
    parser.add_argument("--variants", type=int, default=4)
    parser.add_argument("--prompt-only", action="store_true")
    parser.add_argument("--redraw", action="store_true",
                        help="redo variants that already exist")
    parser.add_argument("--sheet", action="store_true",
                        help="only build the review sheet from existing files")
    parser.add_argument("--edit-from",
                        help="file name in the character's folder to start from "
                             "(e.g. front__wg_texture__v2.webp); one character only")
    parser.add_argument("--change", help="with --edit-from: the one change to make")
    parser.add_argument("--frame-from",
                        help="with --edit-from: a second picture in the same folder whose "
                             "body frame and proportions to use")
    parser.add_argument("--expressions", action="store_true",
                        help="for each approved character: laughing, plus one "
                             "personality expression, drawn from front.webp")
    parser.add_argument("--cast-sheet", action="store_true",
                        help="one sheet of the whole cast: each approved front, and every "
                             "candidate of characters not yet approved")
    parser.add_argument("--model", default=gsi.DEFAULT_MODEL)
    parser.add_argument("--project", default=gsi.DEFAULT_PROJECT)
    parser.add_argument("--location", default=gsi.DEFAULT_LOCATION)
    arguments = parser.parse_args()

    root = gsi.find_root(Path(__file__))
    characters_module = load_characters_module(root)
    registry = characters_module.load_registry()
    people = all_characters(registry)
    ids = []
    for name in arguments.characters:
        if name in ("mains", "locals"):
            ids += list(getattr(registry, name))
        elif name in people:
            ids.append(name)
        else:
            raise SystemExit(f"no card with id '{name}'. Known: {sorted(people)}")
    out_root = root / "story_definitions" / "preview" / "character_refs"
    cast_names = sorted({p.name for p in people.values() if p.name}, key=len, reverse=True)

    if arguments.cast_sheet:
        build_cast_sheet(out_root, arguments.view)
        return 0
    if arguments.expressions:
        return run_expressions(ids, people, out_root, root, cast_names, arguments)
    if arguments.sheet:
        build_sheet(out_root, ids, arguments.view)
        return 0

    if arguments.edit_from:
        if len(ids) != 1 or not arguments.change:
            raise SystemExit("--edit-from needs exactly one character and --change")
        cid = ids[0]
        source = out_root / cid / arguments.edit_from
        if not source.exists():
            raise SystemExit(f"no such picture: {source}")
        base_style = arguments.edit_from.split("__")[1]
        style_name = base_style if base_style in STYLE_NAMES else "wg_texture"
        prompt = build_prompt(people[cid], arguments.view, style_name, root, cast_names)
        if arguments.prompt_only:
            print(EDIT_INSTRUCTION.format(change=arguments.change) + "\n\n" + prompt)
            return 0
        for variant in range(1, arguments.variants + 1):
            dest = out_root / cid / f"{arguments.view}__{base_style}_edited__v{variant}.webp"
            if dest.exists() and not arguments.redraw:
                print(f"  {dest.relative_to(root)} exists (--redraw redoes it)")
                continue
            print(f"{cid} · edit of {arguments.edit_from} · v{variant} ...")
            frame = (out_root / cid / arguments.frame_from) if arguments.frame_from else None
            if frame and not frame.exists():
                raise SystemExit(f"no such picture: {frame}")
            blob = edit_from_picture(source, arguments.change, prompt, arguments, frame)
            if not blob:
                print("  ! the model returned no image")
                continue
            print(f"  wrote {save_square(blob, dest).relative_to(root)}")
        build_cast_sheet(out_root, arguments.view)
        return 0

    failed = []
    for cid in ids:
        c = people[cid]
        for style_name in arguments.style:
            prompt = build_prompt(c, arguments.view, style_name, root, cast_names)
            if arguments.prompt_only:
                print(f"\n===== {cid} · {arguments.view} · {style_name} =====\n{prompt}")
                continue
            for variant in range(1, arguments.variants + 1):
                dest = out_root / cid / f"{arguments.view}__{style_name}__v{variant}.webp"
                if dest.exists() and not arguments.redraw:
                    print(f"  {dest.relative_to(root)} exists (--redraw redoes it)")
                    continue
                print(f"{cid} · {arguments.view} · {style_name} · v{variant} ...")
                previous_aspect = gsi.ASPECT
                gsi.ASPECT = REFERENCE_ASPECT
                try:
                    blobs = gsi.generate(prompt, arguments.model,
                                         arguments.project, arguments.location)
                except Exception as error:
                    print(f"  ! failed: {str(error)[:300]}")
                    failed.append(cid)
                    continue
                finally:
                    gsi.ASPECT = previous_aspect
                if not blobs:
                    print("  ! the model returned no image")
                    failed.append(cid)
                    continue
                print(f"  wrote {save_square(blobs[0], dest).relative_to(root)}")
    if not arguments.prompt_only:
        build_sheet(out_root, ids, arguments.view)
        build_cast_sheet(out_root, arguments.view)
        print("\nLOOK AT EVERY PICTURE before anything is approved.")
    if failed:
        print(f"\nfailed: {' '.join(sorted(set(failed)))} (rerun the same command; "
              f"existing pictures are skipped)")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
