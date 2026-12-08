#!/usr/bin/env python3
"""One square cover image per story, for the parent map's topic discs.

Run from the jubu_datastore repo root as a script (never `python -m`,
never PYTHONPATH=.):

    # step 1 only: derive + print the cover direction, spend no image quota
    python scripts/generate_story_covers.py --stories ants --direction-only

    # see the EXACT prompts both calls would send, spend nothing at all
    python scripts/generate_story_covers.py --stories ants --prompt-only

    # generate for named stories (there is deliberately no --all)
    python scripts/generate_story_covers.py --stories ants bees

    # redo one after editing cover_direction on the story file
    python scripts/generate_story_covers.py --stories ants --force

TWO STEPS, SAME PATTERN AS THE SCENE ILLUSTRATOR.

  Step 1 (text model): turn the story + its metadata into ONE drawable
  cover moment — {"scene", "mood"} — written back onto the story file as
  `cover_direction`, so it is reviewable, editable and stable across
  reruns. When the story already carries an `art_direction` (from
  generate_story_images.py), its CAST and ANCHOR paragraphs are reused
  VERBATIM in the cover prompt, so the cover shows the same characters as
  the scene pictures.

  Step 2 (image model): draw it, square, through the shared generate()
  helper in generate_story_images.py.

WHERE COVERS GO. The webp lands in the buju_website repo:
pilot/img/covers/<story_id>.webp, and pilot/data/covers.json lists every
story that has one — that manifest is what makes the map show the cover.
Commit both. LOOK AT EVERY IMAGE before committing — same rule as audio.

COVERS ARE THUMBNAILS FIRST. On the map a cover is a 30-60px disc that
grows on hover. The prompt therefore asks for one bold central subject
and a calm background — a busy wide shot turns to mud at that size.
"""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path

import generate_story_images as gsi  # same directory; shared helpers

COVER_ASPECT = "1:1"       # topic discs are round; a square crops cleanly
COVER_MAX_PX = 800         # plenty for a hover-grown disc, small on the wire

COVER_INSTRUCTIONS = """You are the art director for a children's picture-book series.
You will be given a branching story and its TOPIC. Choose the single moment that belongs on its COVER — the image a child points to and says "that one!".

THE COVER'S JOB: a child glancing at this small picture should instantly guess what the story is about. The story's topic is given in the `topic` field. Pick the moment where the topic is most VISIBLE on screen — the ocean creature, the cape, the volcano, the paint colours — not the moment that is merely most dramatic. When the story's most iconic moment and its most topic-revealing moment differ, the topic wins.

Return ONLY a valid JSON object matching this schema, with no markdown formatting or extra text:

THE FORMAT: this is NOT a full illustration. It is one simple drawing that
will be shown very small — ONE subject, mid-action, drawn on plain paper.
No scenery, no room, no landscape, no supporting characters. Every detail
that is not the subject and its action makes the drawing harder to read at
a glance. Never mention shapes of the display (no circles, badges,
stickers, frames) in your output — describe only the subject.

{
  "scene": "One sentence. ONE subject that embodies the TOPIC, mid-action, with at most ONE distinguishing prop from the story. Nothing else — no setting, no other characters, no frames or borders. The subject and action must separate this story from other stories on the same topic.",
  "mood": "Specific emotional expression on the subject's face and posture (e.g., warm, curious, inviting). Include explicit negative constraints (e.g., 'excited, not scary or intense').",
  "stroke": "One line describing the coloured-pencil stroke treatment, matched to the story's emotional register. DEFAULT to soft, feathery strokes with light layering — most of these stories are gentle. Choose bold, energetic, directional strokes with stronger pressure ONLY when the story is truly fast and adventurous (a volcano, a rocket, a storm) — joy, play and discovery are NOT reasons to go bold."
}

RULES
- ONE subject in ONE moment, plus at most ONE prop. No montages, split screens, or multi-panel layouts.
- The subject must make the topic recognisable at a glance to a young child.
- The moment must be VISUAL. If the story's charm is a sound, a smell, or a feeling, translate it into something a camera could show — the curtain about to open, the glowing colour wash, the swirl of paint — never a device whose whole point is the noise it makes.
- Prefer a moment from the shared story spine, before major branching paths diverge.
- The cover should feel inviting to a child.
- Describe only visible elements. Never invent characters outside the provided text.
- Do not describe text, logos, labels, book titles, or speech bubbles.
- Avoid countable numbers or quantities (use 'a few', 'a cluster', or 'a group' instead of exact numbers).
- Ensure the subject is centered, with clear margin on every side.
- No background of any kind: the subject sits on plain white paper. Never write "blurred" or "soft-focus" — pencil has no camera blur.
"""

# Covers are coloured-pencil, deliberately distinct from the gouache scene
# art — on the map they read as little drawings pinned to the topics. The
# per-story stroke treatment (soft vs dramatic) comes from step 1.
# Overridable in course_definitions/art_style.yaml under `cover_style:`.
DEFAULT_COVER_STYLE = (
    "Simple children's coloured-pencil drawing: one subject drawn with a "
    "few confident hand-drawn strokes, visible pencil grain, warm colours, "
    "minimal detail, bold readable shapes. The paper behind the subject is "
    "pure white, with at most a barely perceptible warm tint — NEVER gray, "
    "NEVER cool-toned or blue-gray, NEVER cream or yellow. No background "
    "scene. No text, no letters, no numbers anywhere.")


# Framing for COVERS, replacing the scene illustrator's TELLER_FRAMING.
# The scene rule "draw the child from behind" protects 'any child can be
# the hero' in full illustrations, but on a coin-sized badge a turned back
# is a dead picture. Covers solve it differently: the child is simply not
# the subject.
COVER_FRAMING = {
    "we_adventure": (
        "The subject must NOT be the listening child. Choose the topic "
        "object, animal, or a companion character as the single subject, "
        "facing the viewer, open and welcoming. Never draw a child as the "
        "hero of this cover."),
    "named_hero": (
        "Draw the hero as the subject, facing the viewer, warm and "
        "welcoming. Never write their name anywhere."),
    "storyteller_tale": (
        "Draw the remembered tale's central character or object as the "
        "subject, facing the viewer, warmly lit."),
}


# Cover looks under test (2026-11-03). The original look (pale pencil, small
# subject, wide white margin) turned faint inside the map's 36-80 px discs:
# the subject filled about 40% of the disc and the white paper went pale blue
# under the wedge tint. Each look below is a full STYLE + COMPOSITION pair;
# pick one with --cover-look, compare in a --review-dir, then make the winner
# the default (or copy its style into art_style.yaml `cover_style:`).
#
# Every look shares two rules the map needs: the subject fills most of the
# square, and it stays clear of the corners, because the map clips the
# corners off.
SUBJECT_FILLS_DISC = (
    "COMPOSITION: ONE bold subject, large: it fills about 80% of the "
    "picture's width and height, centred. Keep every part of the subject "
    "away from the four corners of the square, because the corners are "
    "cropped off. Strong simple silhouette, clear readable shape. Nothing "
    "is drawn around the subject: no outline shape, no frame, no border, no "
    "vignette. NO scene, NO landscape, NO room. It must stay readable when "
    "shown 40 pixels wide.")
# Never write the word "circle", "ring" or "badge" in this rule: on
# 2026-11-04 "stays inside the circle that touches the square's edges" made
# the model draw that circle around a dinosaur.

COVER_LOOKS = {
    # A: the current coloured-pencil look, made legible at small size.
    "pencil_bold": {
        # 2026-11-04 test: the first version came out pale and almost
        # one-colour (orange/brown). Causes in that prompt: the per-story
        # STROKES line said "soft, feathery strokes with light layering"
        # for all six stories; "saturated warm colours" limited the palette
        # to warm hues; "minimal detail" and "never blue" (meant for the
        # paper) let the model leave the subject mostly uncoloured.
        "style": (
            "Children's coloured-pencil drawing, coloured in fully: every "
            "part of the subject is filled with dense, heavily layered "
            "pencil colour, pressed hard, with no white paper showing "
            "through the subject. Use the full range of bright, true "
            "colours, each part in its own colour (green leaves, blue "
            "water, red shovel, grey stone), with darker layered shading on "
            "one side. A confident dark pencil outline around the subject, "
            "visible pencil grain, simple bold shapes. The paper around the "
            "subject is plain white. No text, no letters, no numbers "
            "anywhere."),
        "composition": SUBJECT_FILLS_DISC,
        "use_stroke_line": False,
    },
    # B: a painted subject on one flat colour ground, so the disc is never
    # an empty pale circle on the map.
    "painted_on_colour": {
        "style": (
            "Bright children's picture-book painting: flat, saturated colour "
            "shapes with soft painted edges, a clear dark outline, friendly "
            "rounded forms. The whole background is ONE flat, solid, medium-"
            "light colour that contrasts with the subject (for example warm "
            "yellow behind a blue creature, soft teal behind an orange one), "
            "with no gradient, no pattern and no scenery. No text, no "
            "letters, no numbers anywhere."),
        "composition": SUBJECT_FILLS_DISC,
        "use_stroke_line": False,
    },
    # C: the house gouache style of the scene illustrations
    # (art_style.yaml `style`), so the cover matches the pictures inside.
    "gouache_like_scenes": {
        "style": (
            "Warm hand-painted children's picture-book illustration in "
            "gouache: visible brush texture, rounded friendly shapes, warm "
            "terracotta, sage and sky-blue palette with one strong accent "
            "colour on the subject, soft even light. The background is a "
            "flat wash of one soft colour that contrasts with the subject, "
            "with no scenery. No text, no letters, no numbers anywhere."),
        "composition": SUBJECT_FILLS_DISC,
        "use_stroke_line": False,
    },
    # D (2026-11-10, Xia's request): the gouache look with a coloured-pencil
    # signature on top, so the cover keeps gouache's soft painted body and
    # gains the pencil's visible strokes and outline.
    "gouache_with_pencil": {
        "style": (
            "Mixed-media children's picture-book illustration: the subject is "
            "first painted in opaque gouache with soft, flat colour areas and "
            "visible brush texture, then drawn over with coloured pencil. The "
            "coloured pencil is clearly visible: a confident darker pencil "
            "outline around every shape, and short hatched pencil strokes "
            "layered over the paint for shading and texture, in colours a "
            "little darker or brighter than the paint beneath. True, bright "
            "colours, each part in its own colour, rounded friendly shapes. "
            "The background is one flat, soft gouache wash in a single colour "
            "that contrasts with the subject, with faint pencil grain and no "
            "scenery. No text, no letters, no numbers anywhere."),
        "composition": SUBJECT_FILLS_DISC,
        "use_stroke_line": False,
    },
    # E (2026-11-10, Xia's request): gouache_like_scenes with bolder colour.
    # Xia preferred gouache over the pencil and mixed looks but found it a
    # little soft; at 36 px its muted colours ran together. Two more fixes
    # from the 20-story run: 3 of 20 gouache covers came back as a framed
    # picture on white (an inset with a white border, or a painted disc), so
    # this look says the background colour fills the whole square.
    "gouache_bold": {
        "style": (
            "Hand-painted children's picture-book illustration in opaque "
            "gouache with rich, saturated pigment: bold, clear colours with "
            "strong contrast, each part of the subject in its own true colour "
            "(not muted, not pastel, not washed out). Deeper painted shading "
            "on one side of each shape, a thin darker painted edge around the "
            "subject so it stands out, visible brush texture, rounded "
            "friendly shapes. The background is one flat, solid gouache "
            "colour that contrasts strongly with the subject and fills the "
            "entire square from edge to edge, with no white paper showing "
            "anywhere and no scenery. No text, no letters, no numbers "
            "anywhere."),
        "composition": SUBJECT_FILLS_DISC,
        "use_stroke_line": False,
    },
    # F (2026-11-10, Xia's request): gouache_bold's figure on
    # gouache_like_scenes' background. gouache_bold made the figure stand out
    # but 10 of 12 backgrounds came back dark teal or blue; Xia wants the
    # figure bold and the background as in the first gouache look (a soft
    # wash, which came back varied: peach, sky blue, sage, coral).
    "gouache_bold_figure": {
        "style": (
            "Hand-painted children's picture-book illustration in opaque "
            "gouache. THE FIGURE: rich, saturated pigment, bold clear colours "
            "with strong contrast, each part in its own true colour (not "
            "muted, not pastel, not washed out); deeper painted shading on "
            "one side of each shape; a thin darker painted edge around the "
            "figure so it stands out; visible brush texture; rounded friendly "
            "shapes. THE BACKGROUND: a flat wash of one soft, light colour "
            "that contrasts with the figure (for example peach, sky blue, "
            "sage or soft coral), lighter and calmer than the figure, never "
            "dark. The background colour fills the entire square from edge "
            "to edge, with no white paper showing anywhere and no scenery. "
            "No text, no letters, no numbers anywhere."),
        "composition": SUBJECT_FILLS_DISC,
        "use_stroke_line": False,
    },
}

DEFAULT_COVER_LOOK = "gouache_bold_figure"  # Xia's chosen cover look (2026-11-10)
ORIGINAL_LOOK_NAME = "original"             # legacy pale-pencil look

# The composition the original look used; kept for --cover-look original.
ORIGINAL_COMPOSITION = (
    "COMPOSITION: ONE bold subject centered in the square frame with "
    "clear margin on every side, strong simple silhouette, minimal "
    "interior detail, sitting directly on the plain paper. NO circle, "
    "NO ring, NO badge shape, NO frame, NO border, NO outline around "
    "the drawing, NO vignette — the drawing simply ends where the "
    "subject ends and the paper continues. NO background scene, NO "
    "landscape, NO room. It must stay readable when displayed very "
    "small.")


def load_cover_style(root: Path) -> str:
    f = root / "course_definitions" / "art_style.yaml"
    if f.exists():
        try:
            import yaml
            style = (yaml.safe_load(f.read_text()) or {}).get("cover_style")
            if style:
                return style
        except Exception as e:
            print(f"! could not read {f.name} ({e}); using the built-in cover style.")
    return DEFAULT_COVER_STYLE


def build_cover_prompt(story: dict, style: str, look: dict | None = None) -> str:
    """Mood, scene, then the same verbatim anchors the scene images use."""
    art = gsi.art_for(story)
    cd = story.get("cover_direction") or {}
    parts = []
    if cd.get("mood"):
        parts.append(f"CHARACTER EXPRESSION AND BODY LANGUAGE: {cd['mood']}")
    if cd.get("scene"):
        parts.append(f"SCENE: {gsi.resolve_slots(cd['scene'], story)}")
    if cd.get("stroke") and (look is None or look["use_stroke_line"]):
        parts.append(f"STROKES: {cd['stroke']}")
    # No SETTING block on purpose: covers are badges, not scenes. The cast
    # paragraph rides along only so a recurring character keeps its look.
    if art.get("cast"):
        parts.append("SUBJECT LOOK (only if the subject is one of these "
                     f"characters — draw ONLY the subject, not the others): {art['cast']}")
    parts += [
        f"STYLE: {look['style'] if look else style}",
        COVER_FRAMING.get(story.get("teller", ""), ""),
        look["composition"] if look else ORIGINAL_COMPOSITION,
        f"CONSTRAINTS: draw ONLY what the SCENE line names, and NOTHING "
        f"else. If the scene names one object, the image contains exactly "
        f"that one object alone on the paper — no toys, no teddy bears, no "
        f"animals, no people, no furniture added to keep it company. An "
        f"empty-looking image is correct; an added companion is wrong. "
        f"Render no text of any kind — no title, words, letters, numbers, "
        f"labels, signage, speech bubbles or captions. {gsi.NO_COUNTS}",
    ]
    return "\n\n".join(x for x in parts if x)


def derive_cover_direction(story: dict, model: str, project: str,
                           location: str, style: str) -> dict:
    """One text call: the story in, one drawable cover moment out."""
    import re
    from google import genai
    from google.genai import types
    client = genai.Client(vertexai=True, project=project, location=location)
    prompt = step_one_payload(story, style)
    last = None
    for m in ([model] if model else gsi.TEXT_MODELS):
        try:
            resp = client.models.generate_content(
                model=m, contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json", temperature=0.4))
        except Exception as e:
            print(f"    ! {m} failed: {str(e)[:200]}")
            last = e
            continue
        raw = (resp.text or "").strip()
        try:
            cd = json.loads(raw)
        except json.JSONDecodeError:
            mm = re.search(r"\{.*\}", raw, re.S)
            if not mm:
                last = ValueError(f"{m} returned no JSON")
                continue
            cd = json.loads(mm.group(0))
        cd["derived_by"] = m
        return cd
    raise RuntimeError(f"could not derive cover direction: {last}")


def step_one_payload(story: dict, style: str) -> str:
    """The exact text sent to the art-direction model — printable for review."""
    art = gsi.art_for(story)
    roles = [c.get("role", "") for c in (story.get("build_record") or {}).get("cast", [])]
    body = {
        "title": story.get("title"),
        "age_band": story.get("age_band"),
        "topic": (story.get("topics") or {}).get("knowledge_domain"),
        "teller": story.get("teller"),
        "tone": story.get("tone"),
        "cast_roles_from_build_record": roles,
        "existing_art_direction_cast": art.get("cast") or "",
        # The WHOLE story, same as the scene illustrator's derive step. The
        # rules steer the model toward the hook, but it can only judge what
        # the hook builds toward — and where the topic actually lands — by
        # seeing every segment. One text call either way; a story is a few KB.
        "segments": {s["id"]: gsi.resolve_slots(s.get("text", ""), story)
                     for s in story.get("segments") or []},
    }
    framing = COVER_FRAMING.get(story.get("teller", ""), "")
    return (COVER_INSTRUCTIONS
            + f"\n\nSUBJECT FRAMING (obey this):\n{framing}\n"
            + f"\nCOVER STYLE the image will use (do not repeat it back):\n{style}\n"
            + "\nTHE STORY:\n" + json.dumps(body, ensure_ascii=False, indent=1))


# A painted cover sometimes comes back as a picture inset on white paper
# (7 of 32 gouache_bold_figure covers, 2026-11-10). On the map that white
# margin shows as a thin white rim. Crop it off when it is thin enough to be
# a margin and not part of the picture.
WHITE_MARGIN_LEVEL = 235           # a pixel is "paper" when all channels exceed this
WHITE_MARGIN_MAX_FRACTION = 0.15   # never crop more than this much from a side


def trim_white_margin(image):
    """Crop a near-white margin around a painted picture; leave the image
    alone when there is no margin or the 'margin' is too wide to be one."""
    from PIL import Image
    gray = image.convert("L").point(lambda v: 0 if v > WHITE_MARGIN_LEVEL else 255)
    box = gray.getbbox()
    if not box:
        return image
    left, top, right, bottom = box
    width, height = image.size
    margins = (left / width, top / height, (width - right) / width, (height - bottom) / height)
    if max(margins) == 0 or max(margins) > WHITE_MARGIN_MAX_FRACTION:
        return image
    # Keep it square: crop the same inset on every side (the largest margin).
    inset = int(max(left, top, width - right, height - bottom)) + 2
    return image.crop((inset, inset, width - inset, height - inset))


def to_square_web(blob: bytes, dest: Path) -> Path:
    """Centre-crop to square, downscale, webp. The map crops to a circle, so
    anything outside the centre square would never be seen anyway."""
    try:
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(blob)).convert("RGB")
        side = min(im.width, im.height)
        left = (im.width - side) // 2
        top = (im.height - side) // 2
        im = im.crop((left, top, left + side, top + side))
        im = trim_white_margin(im)
        side = im.width
        if side > COVER_MAX_PX:
            im = im.resize((COVER_MAX_PX, COVER_MAX_PX), Image.LANCZOS)
        web = dest.with_suffix(".webp")
        im.save(web, "WEBP", quality=gsi.WEB_QUALITY, method=6)
        return web
    except ImportError:
        dest.write_bytes(blob)
        print("    (pillow not installed — wrote the raw image; the site "
              "expects .webp, so pip install pillow and re-run)")
        return dest


def website_paths(root: Path, a) -> tuple[Path, Path]:
    """Cover dir + manifest in the sibling buju_website repo (overridable)."""
    site = Path(a.site).resolve() if a.site else root.parent / "buju_website"
    if not (site / "pilot").is_dir():
        raise SystemExit(
            f"buju_website not found at {site} — pass --site /path/to/buju_website")
    return site / "pilot" / "img" / "covers", site / "pilot" / "data" / "covers.json"


COVER_HASH_LENGTH = 8  # short SHA-256 prefix stored in covers.json for ?v=<hash> cache-busting


def update_manifest(manifest: Path, story_id: str, cover_path: Path | None = None) -> None:
    """covers.json is {story_id: "<8-char sha256>" | true, ...} — json in, json out."""
    import hashlib
    entries: dict = {}
    if manifest.is_file():
        entries = json.loads(manifest.read_text(encoding="utf-8"))
    if cover_path and cover_path.is_file():
        entries[story_id] = hashlib.sha256(cover_path.read_bytes()).hexdigest()[:COVER_HASH_LENGTH]
    else:
        entries[story_id] = True
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        json.dumps(dict(sorted(entries.items())), indent=1) + "\n",
        encoding="utf-8")


def resolve_cover_look(look_name: str | None) -> dict | None:
    """Return the COVER_LOOKS entry, or None for the legacy 'original' look."""
    if not look_name or look_name == ORIGINAL_LOOK_NAME:
        return None
    return COVER_LOOKS[look_name]


def do_story(story_path: Path, a, style: str, cover_dir: Path, manifest: Path) -> int:
    story = json.loads(story_path.read_text())
    sid = story["id"]
    print(f"\n{sid}")
    look = resolve_cover_look(a.cover_look)

    if a.prompt_only:
        print("\n--- step 1: exact payload for the cover-direction call ---\n")
        print(step_one_payload(story, style))
        if story.get("cover_direction"):
            print("\n--- step 2: exact image prompt (from stored cover_direction) ---\n")
            print(build_cover_prompt(story, style, look))
        else:
            print("\n(no cover_direction stored yet — the step-2 prompt appears "
                  "here after --direction-only or a full run)")
        return 0

    if a.force or not story.get("cover_direction"):
        print(f"  deriving cover direction ({a.text_model or gsi.TEXT_MODELS[0]}) ...")
        story["cover_direction"] = derive_cover_direction(
            story, a.text_model, a.project, a.location, style)
        story_path.write_text(
            json.dumps(story, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"  cover_direction written onto {story_path.name} "
              f"(via {story['cover_direction'].get('derived_by')})")
    else:
        print("  using stored cover_direction (pass --force to re-derive)")

    if a.direction_only:
        print("\n--- cover direction (edit it on the story file, then rerun) ---\n")
        print(json.dumps({k: v for k, v in story["cover_direction"].items()
                          if k != "derived_by"}, ensure_ascii=False, indent=1))
        return 0

    if a.review_dir:
        # Review run: write beside the other looks, never touch the site.
        out_dir = Path(a.review_dir) / (a.cover_look or ORIGINAL_LOOK_NAME)
        dest = out_dir / f"{sid}.png"
    else:
        out_dir = cover_dir
        dest = cover_dir / f"{sid}.png"
    web = dest.with_suffix(".webp")
    if web.exists() and not (a.force or a.redraw):
        print(f"  {web.name} already exists (--redraw redoes the image, "
              f"--force also re-derives the direction)")
        return 0
    prompt = build_cover_prompt(story, style, look)
    print(f"  generating cover ({a.model}) ...")
    # The shared generate() reads the aspect ratio from the illustrator's
    # module global — set it for covers, restore after. Ugly, but it keeps
    # one image path instead of two.
    prev_aspect = gsi.ASPECT
    gsi.ASPECT = COVER_ASPECT
    try:
        blobs = gsi.generate(prompt, a.model, a.project, a.location)
    finally:
        gsi.ASPECT = prev_aspect
    if not blobs:
        print("  ! model returned no image")
        return 1
    out_dir.mkdir(parents=True, exist_ok=True)
    out = to_square_web(blobs[0], dest)
    if a.review_dir:
        print(f"  wrote {out} (review only: not listed in {manifest.name})")
    else:
        update_manifest(manifest, sid, out)
        print(f"  wrote {out} and listed it in {manifest.name}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--story", help="full path to one story json")
    ap.add_argument("--stories", nargs="+", default=[],
                    help="substring match on story filenames")
    ap.add_argument("--prompt-only", action="store_true",
                    help="print the exact prompts, call nothing, spend nothing")
    ap.add_argument("--direction-only", action="store_true",
                    help="run step 1 only (one text call), print the result")
    ap.add_argument("--force", action="store_true",
                    help="re-derive the direction AND redo the image — "
                         "OVERWRITES hand-edited cover_direction")
    ap.add_argument("--redraw", action="store_true",
                    help="redo the image using the STORED cover_direction — "
                         "the safe choice after hand-editing a direction")
    ap.add_argument("--cover-look",
                    choices=sorted([*COVER_LOOKS, ORIGINAL_LOOK_NAME]),
                    default=DEFAULT_COVER_LOOK,
                    help=f"cover look to draw (default: {DEFAULT_COVER_LOOK}; "
                         f"pass {ORIGINAL_LOOK_NAME} for the legacy pale-pencil look)")
    ap.add_argument("--review-dir",
                    help="write images to <dir>/<look>/ for comparison; "
                         "does not touch the website or covers.json")
    ap.add_argument("--site", help="path to the buju_website repo "
                                   "(default: sibling of this repo)")
    ap.add_argument("--model", default=gsi.DEFAULT_MODEL)
    ap.add_argument("--text-model", default=None,
                    help=f"cover-direction model; default tries {gsi.TEXT_MODELS}")
    ap.add_argument("--project", default=gsi.DEFAULT_PROJECT)
    ap.add_argument("--location", default=gsi.DEFAULT_LOCATION)
    a = ap.parse_args()
    # select() treats a.all two ways: with --stories it allows one substring
    # to match SEVERAL files, which covers need — one topic has a story per
    # age band, and each gets its own cover. Without --stories it must stay
    # False, or the whole library would be selected.
    a.all = bool(a.stories)

    root = gsi.find_root(Path(__file__))
    style = load_cover_style(root)
    picked = gsi.select(root, a)
    if not picked:
        print("Nothing selected. Name stories with --stories or --story — "
              "there is deliberately no --all for image generation.")
        return 1
    cover_dir, manifest = website_paths(root, a)
    rc = 0
    failed = []
    for p in picked:
        try:
            rc |= do_story(p, a, style, cover_dir, manifest)
        except Exception as e:
            # One story's error (expired login, model refusal) must not stop
            # a 20-story run; it is listed at the end and can be rerun alone.
            print(f"  ! failed: {str(e)[:300]}")
            failed.append(p.stem)
            rc = 1
    if failed:
        print(f"\n{len(failed)} failed, rerun with --stories {' '.join(f.split('__')[-1] for f in failed)}")
    if not a.prompt_only and not a.direction_only:
        print("\nLOOK AT THE IMAGES before committing — same rule as audio.")
    return rc


if __name__ == "__main__":
    sys.exit(main())
