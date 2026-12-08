#!/usr/bin/env python3
"""Publish approved story media (covers, scenes, characters) to GCS and update manifests.

Run from the jubu_datastore repo root as a script (never `python -m`,
never PYTHONPATH=.):

    python scripts/publish_story_media.py
    python scripts/publish_story_media.py --dry-run

Layout under story_definitions/preview/story_media/ (mirrors gs://buju-story-media/):
    covers/<story_id>.webp
    scenes/<story_id>/<segment_id>.webp
    characters/<character_id>/<view>.webp

Order matters: files reach GCS BEFORE covers.json / media_manifest.json are
updated, so clients never request an image that is not in the bucket yet.
Each cover entry in covers.json stores an 8-char SHA-256 content hash
("{story_id}": "<hash>") appended as ?v=<hash> for reliable cache-busting on
redraws.

REVIEW TODO (public vs. private bucket access):
  `gs://buju-story-media` was set up as a PRIVATE bucket (public-access-prevention
  enforced) because the `buju-backend` GCP organization enforces Domain Restricted
  Sharing, which blocks granting `allUsers` on GCS IAM. Currently `buju_website`
  serves covers publicly through `api/story-media.js` (302 to a V4 signed URL via
  `pilot-audio-signer@buju-backend.iam.gserviceaccount.com`). Before public launch:
  1. Decide whether covers should stay un-gated while future scenes/unreleased art
     are cookie-gated (or split into separate buckets/paths).
  2. Decide whether to keep signed-URL redirects or put Cloud CDN / a custom media
     domain in front of the bucket if direct public caching is desired.

Does NOT commit or push git repos; review diffs and commit manually.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCAL_MEDIA_DIR = REPO_ROOT / "story_definitions" / "preview" / "story_media"
LOCAL_COVERS_DIR = LOCAL_MEDIA_DIR / "covers"
MEDIA_MANIFEST_PATH = REPO_ROOT / "story_definitions" / "media_manifest.json"
DEFAULT_WEBSITE_ROOT = REPO_ROOT.parent / "buju_website"
DEFAULT_MEDIA_BUCKET = os.environ.get("BUJU_STORY_MEDIA_BUCKET", "buju-story-media")

ALLOWED_MEDIA_EXTENSIONS = {".webp"}
ALLOWED_TOP_LEVEL_DIRS = {"covers", "scenes", "characters"}
CONTENT_HASH_LENGTH = 8
UPLOAD_MAX_ATTEMPTS = 3
UPLOAD_RETRY_DELAY_SECONDS = 5
WEBSITE_TEST_DIR = Path("tests") / "pilot"


class PublishMediaError(Exception):
    """User-facing failure during media publishing."""


def print_step(step_number: int, total_steps: int, title: str) -> None:
    print(f"\n[{step_number}/{total_steps}] {title}")


def run_subprocess(
    command: list[str],
    cwd: Path,
    dry_run: bool,
    capture: bool = False,
) -> str:
    printable = " ".join(command)
    if dry_run:
        print(f"    would run: {printable}  (in {cwd})")
        return ""
    result = subprocess.run(
        command,
        cwd=str(cwd),
        text=True,
        capture_output=capture,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() if capture else ""
        raise PublishMediaError(
            f"command failed (exit {result.returncode}): {printable}"
            + (f"\n{detail}" if detail else "")
        )
    return result.stdout if capture else ""


def file_content_hash(path: Path) -> str:
    """Short SHA-256 hex digest used as a ?v=<hash> cache-buster."""
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest[:CONTENT_HASH_LENGTH]


def validate_staging_tree(dry_run: bool) -> list[Path]:
    if not LOCAL_COVERS_DIR.is_dir():
        raise PublishMediaError(
            f"missing staging directory: {LOCAL_COVERS_DIR}"
        )

    for ds_store in sorted(LOCAL_MEDIA_DIR.rglob(".DS_Store")):
        if dry_run:
            print(f"    would remove {ds_store.relative_to(REPO_ROOT)}")
        else:
            ds_store.unlink()
            print(f"    removed {ds_store.relative_to(REPO_ROOT)}")

    unexpected_top = [
        entry.name
        for entry in sorted(LOCAL_MEDIA_DIR.iterdir())
        if entry.name != ".DS_Store" and entry.name not in ALLOWED_TOP_LEVEL_DIRS
    ]
    if unexpected_top:
        raise PublishMediaError(
            f"unexpected entries under {LOCAL_MEDIA_DIR}: {unexpected_top} "
            f"(expected only {sorted(ALLOWED_TOP_LEVEL_DIRS)})"
        )

    stray_files = [
        path
        for path in sorted(LOCAL_MEDIA_DIR.rglob("*"))
        if path.is_file()
        and path.name != ".DS_Store"
        and path.suffix.lower() not in ALLOWED_MEDIA_EXTENSIONS
    ]
    if stray_files:
        raise PublishMediaError(
            f"{len(stray_files)} non-webp file(s) under {LOCAL_MEDIA_DIR}, "
            f"e.g. {stray_files[0].relative_to(LOCAL_MEDIA_DIR)}"
        )

    cover_files = sorted(LOCAL_COVERS_DIR.glob("*.webp"))
    if not cover_files:
        raise PublishMediaError(f"no .webp covers found under {LOCAL_COVERS_DIR}")
    print(f"    staged covers: {len(cover_files)}")
    return cover_files


def upload_media(bucket: str, dry_run: bool) -> None:
    command = [
        "gcloud",
        "storage",
        "rsync",
        "--recursive",
        str(LOCAL_MEDIA_DIR),
        f"gs://{bucket}",
    ]
    for attempt in range(1, UPLOAD_MAX_ATTEMPTS + 1):
        try:
            run_subprocess(command, cwd=REPO_ROOT, dry_run=dry_run)
            return
        except PublishMediaError:
            if attempt == UPLOAD_MAX_ATTEMPTS:
                raise
            print(
                f"    upload interrupted; retrying ({attempt}/{UPLOAD_MAX_ATTEMPTS - 1})"
            )
            time.sleep(UPLOAD_RETRY_DELAY_SECONDS)


def verify_bucket_covers(
    bucket: str,
    cover_files: list[Path],
    dry_run: bool,
) -> None:
    if dry_run:
        print(f"    would verify {len(cover_files)} covers exist in gs://{bucket}/covers/")
        return
    listing = run_subprocess(
        ["gcloud", "storage", "ls", f"gs://{bucket}/covers/*.webp"],
        cwd=REPO_ROOT,
        dry_run=False,
        capture=True,
    )
    prefix = f"gs://{bucket}/covers/"
    in_bucket = {
        line.strip().removeprefix(prefix)
        for line in listing.splitlines()
        if line.strip().startswith(prefix)
    }
    expected = {path.name for path in cover_files}
    missing = sorted(expected - in_bucket)
    if missing:
        raise PublishMediaError(
            f"{len(missing)} cover(s) missing from gs://{bucket}/covers/: {missing[:5]}"
        )
    print(f"    verified all {len(expected)} cover(s) present in gs://{bucket}/covers/")


def build_manifests(
    bucket: str,
    cover_files: list[Path],
    website_root: Path,
    dry_run: bool,
) -> dict[str, str]:
    cover_hashes = {
        path.stem: file_content_hash(path)
        for path in sorted(cover_files)
    }
    website_manifest_path = website_root / "pilot" / "data" / "covers.json"
    datastore_manifest = {
        "bucket": bucket,
        "covers": cover_hashes,
    }
    if dry_run:
        print(f"    would write {len(cover_hashes)} hashes to {MEDIA_MANIFEST_PATH}")
        print(f"    would write {len(cover_hashes)} hashes to {website_manifest_path}")
        return cover_hashes

    MEDIA_MANIFEST_PATH.write_text(
        json.dumps(datastore_manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    website_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    website_manifest_path.write_text(
        json.dumps(cover_hashes, indent=1, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"    wrote {len(cover_hashes)} cover hashes to {MEDIA_MANIFEST_PATH.name} and {website_manifest_path}")
    return cover_hashes


def run_website_tests(website_root: Path, dry_run: bool) -> None:
    test_dir = website_root / WEBSITE_TEST_DIR
    test_files = sorted(test_dir.glob("test_*.js"))
    if not test_files:
        raise PublishMediaError(f"no pilot tests found under {test_dir}")
    for test_file in test_files:
        output = run_subprocess(
            ["node", str(test_file)],
            cwd=website_root,
            dry_run=dry_run,
            capture=True,
        )
        if not dry_run:
            last_line = output.strip().splitlines()[-1] if output.strip() else "OK"
            print(f"    {test_file.name}: {last_line}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--bucket",
        default=DEFAULT_MEDIA_BUCKET,
        help=f"target GCS bucket (default: {DEFAULT_MEDIA_BUCKET})",
    )
    parser.add_argument(
        "--website",
        default=str(DEFAULT_WEBSITE_ROOT),
        help=f"path to buju_website checkout (default: {DEFAULT_WEBSITE_ROOT})",
    )
    parser.add_argument("--dry-run", action="store_true", help="print actions without changing anything")
    parser.add_argument("--skip-tests", action="store_true", help="skip running buju_website pilot tests")
    args = parser.parse_args()

    website_root = Path(args.website).resolve()
    if not (website_root / "pilot").is_dir():
        print(f"ERROR: buju_website not found at {website_root}", file=sys.stderr)
        return 1

    total_steps = 4 if args.skip_tests else 5
    try:
        print_step(1, total_steps, "Validate local story_media staging tree")
        cover_files = validate_staging_tree(args.dry_run)

        print_step(2, total_steps, f"Sync staged media to gs://{args.bucket}")
        upload_media(args.bucket, args.dry_run)

        print_step(3, total_steps, f"Verify cover objects in gs://{args.bucket}/covers/")
        verify_bucket_covers(args.bucket, cover_files, args.dry_run)

        print_step(4, total_steps, "Write content-hashed manifests (media_manifest.json + covers.json)")
        build_manifests(args.bucket, cover_files, website_root, args.dry_run)

        if not args.skip_tests:
            print_step(5, total_steps, "Run buju_website pilot test suite")
            run_website_tests(website_root, args.dry_run)
    except PublishMediaError as error:
        print(f"\nERROR: {error}", file=sys.stderr)
        return 1

    print("\nDone. Review git status in jubu_datastore and buju_website before committing/pushing.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
