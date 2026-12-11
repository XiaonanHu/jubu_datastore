"""Story lifecycle rules and automatic retirement for pilot stories.

Single source of truth for which stories are active vs. retired:
  - Active pilot stories live in `story_definitions/stories/pilot/`.
  - Retired stories live in `story_definitions/stories/retired/` with
    `status: "retired"`, `retired_at`, and optional `replaced_by`.

Moving retired stories out of `stories/pilot/` guarantees every downstream tool
(explorer, pilot site builder, TTS audio generator, cover generator, craft
audit) automatically ignores them without relying on every script remembering
to filter by status. `is_retired_story()` provides defense-in-depth if a
retired file ever remains inside `stories/pilot/`.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PILOT_STORIES_DIR = REPO_ROOT / "story_definitions" / "stories" / "pilot"
RETIRED_STORIES_DIR = REPO_ROOT / "story_definitions" / "stories" / "retired"

STORY_STATUS_RETIRED = "retired"
TOPIC_AXES_PRIORITY = (
    "knowledge_domain",
    "story_element",
    "sel_theme",
    "value_lesson",
)
# Filename convention: {topic}__age{band}__d{depth}__{provenance}__{hash6}.json
FILENAME_PART_COUNT = 5


def is_retired_story(story: dict[str, Any]) -> bool:
    """True when a story record is explicitly marked retired."""
    return str(story.get("status") or "").strip().lower() == STORY_STATUS_RETIRED


def primary_topic_id(story: dict[str, Any]) -> str | None:
    """Resolve the story's primary topic across all four knowledge-graph axes."""
    topics = story.get("topics") or {}
    for axis in TOPIC_AXES_PRIORITY:
        value = topics.get(axis)
        if isinstance(value, str) and value.strip():
            return value.strip()
    request_topic = ((story.get("build_record") or {}).get("request") or {}).get("topic")
    if isinstance(request_topic, str) and request_topic.strip():
        return request_topic.strip()
    return None


def story_ingested_at(story: dict[str, Any]) -> str | None:
    """Return an ISO-8601 timestamp string for recency ordering, if present."""
    build_record = story.get("build_record") or {}
    library_ingest = build_record.get("library_ingest") or {}
    for candidate in (
        library_ingest.get("ingested_at"),
        build_record.get("built_at"),
        build_record.get("generated_at"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def active_pilot_story_paths(pilot_dir: Path = PILOT_STORIES_DIR) -> list[Path]:
    """All non-retired story JSON files currently in `stories/pilot/`."""
    if not pilot_dir.is_dir():
        return []
    active_paths: list[Path] = []
    for path in sorted(pilot_dir.glob("*.json")):
        try:
            story = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            active_paths.append(path)
            continue
        if not is_retired_story(story):
            active_paths.append(path)
    return active_paths


def active_pilot_story_ids(pilot_dir: Path = PILOT_STORIES_DIR) -> set[str]:
    """Story IDs of all active (non-retired) stories in `stories/pilot/`."""
    active_ids: set[str] = set()
    for path in active_pilot_story_paths(pilot_dir):
        try:
            story = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        story_id = story.get("id")
        if isinstance(story_id, str) and story_id:
            active_ids.add(story_id)
    return active_ids


def all_known_story_hashes(
    pilot_dir: Path = PILOT_STORIES_DIR,
    retired_dir: Path = RETIRED_STORIES_DIR,
) -> set[str]:
    """All 6-hex story tokens across both active and retired directories so
    IDs are never accidentally reused after a story is retired."""
    found: set[str] = set()
    for directory in (pilot_dir, retired_dir):
        if not directory.is_dir():
            continue
        for path in directory.glob("*.json"):
            parts = path.stem.split("__")
            if len(parts) == FILENAME_PART_COUNT:
                found.add(parts[-1])
    return found


def active_stories_in_slot(
    topic_id: str,
    age_band: str,
    exclude_story_id: str | None = None,
    pilot_dir: Path = PILOT_STORIES_DIR,
) -> list[tuple[Path, dict[str, Any]]]:
    """Return active (path, story) pairs currently occupying `(topic_id, age_band)`."""
    if not pilot_dir.is_dir():
        return []
    matches: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(pilot_dir.glob("*.json")):
        try:
            story = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if is_retired_story(story):
            continue
        if exclude_story_id and story.get("id") == exclude_story_id:
            continue
        if primary_topic_id(story) == topic_id and story.get("age_band") == age_band:
            matches.append((path, story))
    return matches


def retire_story_file(
    story_path: Path,
    replaced_by: str | None = None,
    retired_dir: Path = RETIRED_STORIES_DIR,
    dry_run: bool = False,
) -> tuple[str, Path]:
    """Mark one pilot story retired and move it into `stories/retired/`.

    Returns `(retired_story_id, destination_path)`.
    """
    story = json.loads(story_path.read_text(encoding="utf-8"))
    story_id = str(story.get("id") or story_path.stem)
    destination = retired_dir / story_path.name
    if dry_run:
        return story_id, destination

    story["status"] = STORY_STATUS_RETIRED
    story["retired_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if replaced_by:
        story["replaced_by"] = replaced_by

    retired_dir.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(story, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if story_path.resolve() != destination.resolve():
        story_path.unlink()
    return story_id, destination


def retire_existing_in_slot(
    topic_id: str,
    age_band: str,
    new_story_id: str,
    pilot_dir: Path = PILOT_STORIES_DIR,
    retired_dir: Path = RETIRED_STORIES_DIR,
    dry_run: bool = False,
) -> list[tuple[str, Path]]:
    """Automatically retire every existing active story in `(topic_id, age_band)`
    superseded by `new_story_id`."""
    retired: list[tuple[str, Path]] = []
    for existing_path, _existing_story in active_stories_in_slot(
        topic_id=topic_id,
        age_band=age_band,
        exclude_story_id=new_story_id,
        pilot_dir=pilot_dir,
    ):
        retired.append(
            retire_story_file(
                existing_path,
                replaced_by=new_story_id,
                retired_dir=retired_dir,
                dry_run=dry_run,
            )
        )
    return retired
