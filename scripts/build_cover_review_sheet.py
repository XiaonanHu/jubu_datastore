#!/usr/bin/env python3
"""Lay cover looks side by side for review: one row per story, one column
per look, each shown at full size and at the map's disc sizes (36 px and
80 px, clipped round, with the map's 16% wedge tint).

Run from the jubu_datastore repo root, after generate_story_covers.py
--review-dir has written <review_dir>/<look>/<story_id>.webp:

    python scripts/build_cover_review_sheet.py _cover_review/test1

    # only some looks, in this column order, and only the stories that
    # have an image in the first look named
    python scripts/build_cover_review_sheet.py _cover_review/age5to6 \
        --looks gouache_bold,gouache_like_scenes,painted_on_colour,pencil_bold

Writes <review_dir>/sheet.png (or <review_dir>/sheet_<first look>.png with
--looks). The live cover from buju_website, when the
story has one, is shown in the first column as "live".
"""
from __future__ import annotations
import sys
import argparse
from pathlib import Path
from PIL import Image, ImageDraw

FULL_SIZE_PX = 220          # full-size preview per look
MAP_DISC_RADII_PX = (18, 40)  # the map draws covers at roughly these radii
MAP_TINT_RGB = (90, 150, 200)  # a representative wedge colour
MAP_TINT_OPACITY = 0.16       # same as the map's tint circle (map.js)
MAP_BACKGROUND_RGB = (238, 242, 235)
LABEL_HEIGHT_PX = 22


def as_map_disc(image: Image.Image, radius: int) -> Image.Image:
    size = 2 * radius
    picture = image.convert("RGB").resize((size, size), Image.LANCZOS)
    picture = Image.blend(picture, Image.new("RGB", picture.size, MAP_TINT_RGB),
                          MAP_TINT_OPACITY)
    mask = Image.new("L", picture.size, 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    disc = Image.new("RGB", picture.size, MAP_BACKGROUND_RGB)
    disc.paste(picture, (0, 0), mask)
    return disc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("review_dir", nargs="?", default="_cover_review")
    parser.add_argument("--looks", help="comma-separated look folders, in "
                        "column order; rows = stories in the first look")
    arguments = parser.parse_args()
    review_dir = Path(arguments.review_dir)
    chosen_looks = [x for x in (arguments.looks or "").split(",") if x]
    live_covers = Path(__file__).resolve().parents[2] / "buju_website" / "pilot" / "img" / "covers"
    if not review_dir.is_dir():
        print(f"{review_dir} does not exist: run generate_story_covers.py "
              f"--review-dir {review_dir} first")
        return 1
    if chosen_looks:
        look_dirs = [review_dir / name for name in chosen_looks]
        missing = [d.name for d in look_dirs if not d.is_dir()]
        if missing:
            print(f"no such look folder under {review_dir}: {missing}")
            return 1
        story_ids = sorted(f.stem for f in look_dirs[0].glob("*.webp"))
    else:
        look_dirs = sorted(d for d in review_dir.iterdir() if d.is_dir())
        story_ids = sorted({f.stem for d in look_dirs for f in d.glob("*.webp")})
    if not story_ids:
        print(f"no <look>/<story_id>.webp files under {review_dir}")
        return 1
    columns = [("live", live_covers)] + [(d.name, d) for d in look_dirs]
    cell_width = FULL_SIZE_PX + 2 * MAP_DISC_RADII_PX[1] + 30
    cell_height = FULL_SIZE_PX + LABEL_HEIGHT_PX
    sheet = Image.new("RGB", (len(columns) * cell_width,
                              LABEL_HEIGHT_PX + len(story_ids) * cell_height),
                      MAP_BACKGROUND_RGB)
    draw = ImageDraw.Draw(sheet)
    for column_index, (look_name, _) in enumerate(columns):
        draw.text((column_index * cell_width + 6, 4), look_name, fill="black")
    for row_index, story_id in enumerate(story_ids):
        top = LABEL_HEIGHT_PX + row_index * cell_height
        for column_index, (_, folder) in enumerate(columns):
            path = folder / f"{story_id}.webp"
            if not path.exists():
                continue
            left = column_index * cell_width
            image = Image.open(path)
            sheet.paste(image.convert("RGB").resize((FULL_SIZE_PX, FULL_SIZE_PX)),
                        (left + 4, top))
            small, large = MAP_DISC_RADII_PX
            sheet.paste(as_map_disc(image, small),
                        (left + FULL_SIZE_PX + 12 + large - small, top + 10))
            sheet.paste(as_map_disc(image, large),
                        (left + FULL_SIZE_PX + 12, top + 2 * small + 24))
        draw.text((4, top + FULL_SIZE_PX + 4), story_id.split(".", 1)[1], fill="black")
    out = review_dir / (f"sheet_{chosen_looks[0]}.png" if chosen_looks else "sheet.png")
    sheet.save(out)
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
