#!/usr/bin/env python3
"""Three portraits for the buju.ai homepage section "How a Buju story is made":
the Erudite, the Psychologist and the Storyteller, in the cast's style.

They are the three points of view a story is written from, not story
characters, so they have no cards. Their looks keep the old homepage line
art (images/char_*.png in buju_website) and change only the painting style.

Run from the jubu_datastore repo root as a script (never `python -m`):

    python scripts/generate_role_portraits.py --prompt-only     # spend nothing
    python scripts/generate_role_portraits.py --variants 2      # 6 images

    # change one thing in a picture Xia picked, keeping the face
    python scripts/generate_role_portraits.py --roles storyteller \
        --edit-from storyteller__v1.webp --change "her skin a little more tan"

Output: story_definitions/preview/role_portraits/<role>__bust__v<n>.webp
(square, 1024 px, transparent background). The model is asked for a plain
white background, and the white that touches the top corners is then made
transparent, so the website can place the bust on any colour. Look at every
picture before copying one into buju_website/images/.

Changes after the first run (2026-11-19, Xia): the first pictures were pale
("the watercolour is washed off"), had a coloured wash behind the figure, and
one was full length. The prompt now asks for a bust only, strong opaque
colour, and a plain white background.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import generate_character_refs as character_refs  # noqa: E402
import generate_story_images as story_images  # noqa: E402

ROLE_LOOKS = {
    "erudite": (
        "A man in his seventies with tufty white hair, thick white eyebrows and "
        "small round glasses. A brown cardigan over a white collared shirt. He "
        "holds a small stack of closed books against his chest; the "
        "covers and spines are blank. A calm, kind, attentive look."),
    "psychologist": (
        "A woman in her thirties with shoulder-length curly brown hair. A "
        "mustard-yellow cardigan over a blue-grey top with small white stars. "
        "A small orange fox hand puppet (a soft toy, not a real animal) is on one hand, held up beside her. "
        "A warm, listening look and a small smile."),
    "storyteller": (
        "A woman in her seventies with soft, wavy grey hair. A cream woven "
        "shawl with a simple coloured border and short fringe over her "
        "shoulders. She holds an open picture book; its pages show only "
        "simple shapes of hills and a moon, no words. A lively, warm look, "
        "as if about to read aloud."),
}

VIEW = ("bust portrait: head and shoulders, cut off at the middle of the chest, "
        "facing the viewer, centred, with a clear margin above the head. The "
        "object named above is held up at chest height so it is inside the "
        "frame. One figure only. Nothing else in frame.")

# The shared style's background rule asks for a coloured wash; the homepage
# needs the figure alone, so that rule is cut and replaced.
BACKGROUND_RULE = (
    "BACKGROUND: plain, flat, pure white (#FFFFFF) behind the figure: no "
    "wash, no paper texture, no shadow, no vignette, nothing behind the figure.")

COLOUR_RULE = (
    "COLOUR STRENGTH: the figure is painted in strong, saturated, opaque "
    "colour, like the boldest gouache in a picture book: deep browns, rich "
    "yellows, clear blues. Not pale, not washed out, not faded, no thin "
    "watery washes on the figure. The darker painted edge around the figure "
    "is clearly visible.")

# How close to white a background pixel may be (0-255 per channel distance)
# and still be removed. Structural: tuned to the model's off-white.
WHITE_THRESHOLD = 28
SIZE_PX = 1024


def figure_style(root: Path) -> str:
    style = character_refs.WATERCOLOR_GOUACHE_STYLE.split("THE BACKGROUND:")[0].strip()
    style = style.replace("Everyone wears shoes. ", "")
    style = style.replace(", and the background colour is chosen to suit the skin tone", "")
    style += character_refs.SMOOTH_FORWARD
    return f"{style} {COLOUR_RULE} No text, no letters, no numbers anywhere."


def save_transparent(blob: bytes, destination: Path) -> Path:
    """Square crop, then make the white background transparent."""
    import io
    from PIL import Image, ImageDraw, ImageFilter
    image = Image.open(io.BytesIO(blob)).convert("RGB")
    side = min(image.size)
    left, top = (image.width - side) // 2, (image.height - side) // 2
    image = image.crop((left, top, left + side, top + side)).resize((SIZE_PX, SIZE_PX), Image.LANCZOS)
    # Flood from the two top corners and the top middle only: the bust's
    # clothes reach the bottom edge and may be light (a white shirt).
    marker = (255, 0, 255)
    flooded = image.copy()
    for seed in [(0, 0), (SIZE_PX - 1, 0), (SIZE_PX // 2, 0), (0, SIZE_PX // 3), (SIZE_PX - 1, SIZE_PX // 3)]:
        if flooded.getpixel(seed) != marker:
            ImageDraw.floodfill(flooded, seed, marker, thresh=WHITE_THRESHOLD)
    alpha = Image.new("L", image.size, 255)
    alpha_pixels, flooded_pixels = alpha.load(), flooded.load()
    for y in range(SIZE_PX):
        for x in range(SIZE_PX):
            if flooded_pixels[x, y] == marker:
                alpha_pixels[x, y] = 0
    alpha = alpha.filter(ImageFilter.GaussianBlur(1.2))
    result = image.copy()
    result.putalpha(alpha)
    destination.parent.mkdir(parents=True, exist_ok=True)
    result.save(destination, "WEBP", quality=90, method=6)
    return destination


def build_prompt(role: str, root: Path) -> str:
    return "\n\n".join([
        "CHARACTER: " + ROLE_LOOKS[role],
        "VIEW: " + VIEW,
        "STYLE: " + figure_style(root),
        BACKGROUND_RULE,
        character_refs.CONSTRAINTS,
    ])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--roles", nargs="+", choices=list(ROLE_LOOKS), default=list(ROLE_LOOKS))
    parser.add_argument("--variants", type=int, default=2)
    parser.add_argument("--prompt-only", action="store_true")
    parser.add_argument("--redraw", action="store_true")
    parser.add_argument("--edit-from", help="a picture in role_portraits/ to change (one role only)")
    parser.add_argument("--change", help="the one change to make, in plain words")
    parser.add_argument("--model", default=story_images.DEFAULT_MODEL)
    parser.add_argument("--project", default=story_images.DEFAULT_PROJECT)
    parser.add_argument("--location", default=story_images.DEFAULT_LOCATION)
    arguments = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    out_root = root / "story_definitions" / "preview" / "role_portraits"
    story_images.ASPECT = character_refs.REFERENCE_ASPECT
    if arguments.edit_from:
        if len(arguments.roles) != 1 or not arguments.change:
            raise SystemExit("--edit-from needs exactly one role in --roles and a --change")
        role = arguments.roles[0]
        source = out_root / arguments.edit_from
        if not source.exists():
            raise SystemExit(f"no such picture: {source}")
        # Only the look is sent as reference: the picked picture already
        # fixes the framing and background, and the edit keeps them.
        prompt = "CHARACTER: " + ROLE_LOOKS[role]
        if arguments.prompt_only:
            print(character_refs.EDIT_INSTRUCTION.format(change=arguments.change) + "\n\n" + prompt)
            return 0
        stem = source.stem
        for variant in range(1, arguments.variants + 1):
            destination = out_root / f"{stem}_edited__v{variant}.webp"
            if destination.exists() and not arguments.redraw:
                print(f"  {destination.relative_to(root)} exists (--redraw redoes it)")
                continue
            print(f"{role} · edit of {source.name} · v{variant} ...")
            blob = character_refs.edit_from_picture(source, arguments.change, prompt, arguments)
            if not blob:
                print("  ! the model returned no image")
                continue
            print(f"  wrote {character_refs.save_square(blob, destination).relative_to(root)}")
        return 0
    for role in arguments.roles:
        prompt = build_prompt(role, root)
        if arguments.prompt_only:
            print(f"\n===== {role} =====\n{prompt}")
            continue
        for variant in range(1, arguments.variants + 1):
            destination = out_root / f"{role}__bust__v{variant}.webp"
            if destination.exists() and not arguments.redraw:
                print(f"  {destination.relative_to(root)} exists (--redraw redoes it)")
                continue
            print(f"{role} · v{variant} ...")
            blobs = story_images.generate(prompt, arguments.model, arguments.project, arguments.location)
            if not blobs:
                print("  ! the model returned no image")
                continue
            print(f"  wrote {save_transparent(blobs[0], destination).relative_to(root)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
