"""
The character registry — the recurring cast, and the rules that pick from it.

Lives in the datastore beside the craft guide and the gate because the cast
is content that gets reviewed, not mechanics. The pipeline (jubu_backend,
jubu_chat.story_generation) imports this module; nothing here calls a model.

What is here:

    load_registry()      mains.yaml, locals.yaml, world.yaml, selection.yaml,
                         ledger.json from story_generation/characters/
    validate()           the checks `--check` runs (unique ids and names, no
                         two names that sound alike, every field a card needs)
    select_cast()        the seeded dice: lead, maybe a second main, maybe the
                         region's local, maybe a fixture; returns the pick and
                         a rules record for the build trace
    character_card()     the text a planner or a prose call receives for one
                         character, scaled to the listener's age band
    cast_block()         the whole cast as one prompt block, plus the slots
                         the story must declare for renameable mains
    registered_names()   for echo_context / metrics_echo: these names are
                         intended recurrence, not echo
    find_strangers()     named humans in prose who are not in the cast
    ledger_append()      one arc step per main per story, behind a flag

Design and rationale: jubu_backend/docs/story_pipeline/CHARACTERS.md.

Run from the datastore repo root:
    python story_generation/characters.py --check
    python story_generation/characters.py --pick knowledge_domain.beaches_and_sand 5 0
    python story_generation/characters.py --cards knowledge_domain.axolotls 8 3
"""

from __future__ import annotations

import argparse
import json
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

import yaml

REGISTRY_DIR = Path(__file__).resolve().parent / "characters"

AGE_BANDS = ("3-4", "5-6", "7-8", "9-10", "11-12")

# Names the library's disposable cast drifted to. A registry name must not
# collide with them, or a recurring character reads as one more Pip.
LIBRARY_DRIFT_NAMES = {
    "pip", "maya", "mara", "nico", "kai", "dev", "sam", "nina", "marina", "rae",
    "wren", "mina", "theo", "okafor", "milo", "ember", "pearl", "ocho", "bex",
    "nib", "jasper", "marcus", "ada", "priya", "marisol", "nell", "bea",
}


def band_for_age(age: int) -> str:
    if age <= 4:
        return "3-4"
    if age <= 6:
        return "5-6"
    if age <= 8:
        return "7-8"
    if age <= 10:
        return "9-10"
    return "11-12"


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------


@dataclass
class Character:
    id: str
    name: str
    role: str                      # main | local | fixture
    kind: str                      # child | adult | elder | animal
    name_slot: Optional[str] = None
    age: Optional[int] = None
    age_group: Optional[str] = None
    household: Optional[str] = None
    region: Optional[str] = None
    place: Optional[str] = None
    job: Optional[str] = None
    one_line: str = ""
    ties: str = ""                 # who they are to the others, in words (printed on the card)
    want: str = ""
    flaw: str = ""
    contradiction: str = ""
    habit: str = ""
    facets: List[str] = field(default_factory=list)
    voice_note: str = ""
    voice_lines: List[str] = field(default_factory=list)
    signature: str = ""
    look: List[str] = field(default_factory=list)
    by_band: Dict[str, str] = field(default_factory=dict)
    band_weight: Dict[str, float] = field(default_factory=dict)
    tier: str = "core"                 # core | edge (mains)
    fields: List[str] = field(default_factory=list)      # KG regions this person fits
    interests: List[str] = field(default_factory=list)   # KG topic labels this person fits
    interests_note: str = ""
    expertise: str = ""
    expertise_shows: str = ""
    knows: List[str] = field(default_factory=list)
    gifts: List[str] = field(default_factory=list)       # locals: keepsakes the child may take home
    teller_roles: Dict[str, str] = field(default_factory=dict)
    storyteller_of: Optional[str] = None
    safety_beat: Optional[str] = None
    never: List[str] = field(default_factory=list)
    relations: Dict[str, List[str]] = field(default_factory=dict)
    note: str = ""

    @property
    def is_main(self) -> bool:
        return self.role == "main"

    def related_ids(self) -> Set[str]:
        out: Set[str] = set()
        for ids in self.relations.values():
            out.update(ids)
        return out

    def weight_for_band(self, band: str) -> float:
        return float(self.band_weight.get(band, 1.0))


@dataclass
class Registry:
    mains: Dict[str, Character]
    locals: Dict[str, Character]
    fixtures: Dict[str, Character]
    households: Dict[str, Dict[str, Any]]
    places: Dict[str, str]
    selection: Dict[str, Any]
    ledger: Dict[str, Any]
    status: str = "draft"

    def get(self, char_id: str) -> Character:
        for pool in (self.mains, self.locals, self.fixtures):
            if char_id in pool:
                return pool[char_id]
        raise KeyError(char_id)

    def locals_for_region(self, region: Optional[str]) -> List[Character]:
        if not region:
            return []
        return [c for c in self.locals.values() if c.region == region]

    def fixtures_for_household(self, household: Optional[str]) -> List[Character]:
        if not household:
            return []
        ids = self.households.get(household, {}).get("fixtures", []) or []
        return [self.fixtures[i] for i in ids if i in self.fixtures]

    def all_names(self) -> Set[str]:
        return {c.name for pool in (self.mains, self.locals, self.fixtures) for c in pool.values()}

    @property
    def fixed_names(self) -> bool:
        """
        selection.yaml naming.fixed_names. True (the current decision,
        2026-09-29): mains appear under their registry names, no naming slot is
        declared, and the recorded audio can carry the whole story. False: the
        pre-recorded-audio question is reopened and mains write as {x_name}.
        """
        return bool((self.selection.get("naming") or {}).get("fixed_names", True))

    def storytellers(self) -> Set[str]:
        """Ids of everyone who can carry the storyteller_tale teller."""
        return {
            c.id
            for pool in (self.mains, self.locals)
            for c in pool.values()
            if c.storyteller_of or c.teller_roles.get("storyteller_tale") == "storyteller"
        }


def _char_from(raw: Dict[str, Any], role: str) -> Character:
    voice = raw.get("voice") or {}
    return Character(
        id=raw["id"],
        name=raw.get("default_name") or raw.get("name"),
        role=role,
        kind=raw.get("kind", ""),
        name_slot=raw.get("name_slot"),
        age=raw.get("age"),
        age_group=raw.get("age_group"),
        household=raw.get("household"),
        region=raw.get("region"),
        place=raw.get("place"),
        job=raw.get("job"),
        one_line=raw.get("one_line", ""),
        ties=raw.get("ties", "") or "",
        want=raw.get("want", ""),
        flaw=raw.get("flaw", ""),
        contradiction=raw.get("contradiction", ""),
        habit=raw.get("habit", ""),
        facets=list(raw.get("facets", []) or []),
        voice_note=voice.get("note", "") if isinstance(voice, dict) else str(voice),
        voice_lines=list(voice.get("lines", [])) if isinstance(voice, dict) else [],
        signature=raw.get("signature", ""),
        look=list(raw.get("look", []) or []),
        by_band=dict(raw.get("by_band", {}) or {}),
        band_weight=dict(raw.get("band_weight", {}) or {}),
        tier=raw.get("tier", "core"),
        fields=list(raw.get("fields", raw.get("affinities", [])) or []),
        interests=list(raw.get("interests", []) or []),
        interests_note=raw.get("interests_note", "") or "",
        expertise=raw.get("expertise", "") or "",
        expertise_shows=raw.get("expertise_shows", "") or "",
        knows=list(raw.get("knows", []) or []),
        gifts=list(raw.get("gifts", []) or []),
        teller_roles=dict(raw.get("teller_roles", {}) or {}),
        storyteller_of=raw.get("storyteller_of"),
        safety_beat=raw.get("safety_beat"),
        never=list(raw.get("never", []) or []),
        relations=dict(raw.get("relations", {}) or {}),
        note=raw.get("note", "") or raw.get("what", ""),
    )


def load_registry(root: Optional[Path] = None) -> Registry:
    root = Path(root) if root else REGISTRY_DIR
    mains_doc = yaml.safe_load((root / "mains.yaml").read_text(encoding="utf-8")) or {}
    locals_doc = yaml.safe_load((root / "locals.yaml").read_text(encoding="utf-8")) or {}
    world_doc = yaml.safe_load((root / "world.yaml").read_text(encoding="utf-8")) or {}
    selection = yaml.safe_load((root / "selection.yaml").read_text(encoding="utf-8")) or {}
    ledger_path = root / "ledger.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else {"version": 1, "mains": {}}
    return Registry(
        mains={c["id"]: _char_from(c, "main") for c in mains_doc.get("mains", [])},
        locals={c["id"]: _char_from(c, "local") for c in locals_doc.get("locals", [])},
        fixtures={c["id"]: _char_from(c, "fixture") for c in mains_doc.get("fixtures", []) or []},
        households=mains_doc.get("households", {}) or {},
        places=world_doc.get("places", {}) or {},
        selection=selection,
        ledger=ledger,
        status=mains_doc.get("status", "draft"),
    )


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

_REQUIRED_MAIN = ("one_line", "ties", "want", "flaw", "contradiction", "habit", "voice_note", "signature")
_REQUIRED_LOCAL = ("one_line", "want", "flaw", "voice_note", "signature", "region", "place")


def _sound_key(name: str) -> str:
    """Crude 'sounds alike' key: first consonant cluster + vowel skeleton."""
    n = name.lower()
    vowels = re.sub(r"[^aeiou]", "", n)
    first = re.match(r"[^aeiou]*", n).group(0)
    return f"{first}|{vowels}"


def validate(registry: Registry) -> List[str]:
    problems: List[str] = []
    everyone = list(registry.mains.values()) + list(registry.locals.values()) + list(registry.fixtures.values())

    ids = [c.id for c in everyone]
    if len(ids) != len(set(ids)):
        problems.append(f"duplicate ids: {sorted(i for i in ids if ids.count(i) > 1)}")
    names = [c.name.lower() for c in everyone]
    if len(names) != len(set(names)):
        problems.append(f"duplicate names: {sorted(n for n in names if names.count(n) > 1)}")
    for c in everyone:
        if c.name.lower() in LIBRARY_DRIFT_NAMES:
            problems.append(f"{c.id}: name {c.name!r} collides with a library drift name")
        if c.role != "fixture" and len(c.name) > 6:
            problems.append(f"{c.id}: name {c.name!r} is long for a 3-4 listener (>6 letters)")

    # Names that rhyme or share a sound skeleton confuse a listener when they
    # land in one breath ("Bo and Mo").
    seen: Dict[str, str] = {}
    for c in everyone:
        key = _sound_key(c.name)
        if key in seen and seen[key] != c.name:
            problems.append(f"names sound alike: {seen[key]!r} / {c.name!r}")
        seen.setdefault(key, c.name)
    rhymes: Dict[str, List[str]] = {}
    for c in everyone:
        rhymes.setdefault(c.name.lower()[-2:], []).append(c.name)
    for tail, group in rhymes.items():
        if len(group) > 1 and len(tail) == 2 and tail[0] not in "aeiou":
            problems.append(f"names may rhyme: {group}")

    for c in registry.mains.values():
        for f in _REQUIRED_MAIN:
            if not getattr(c, f):
                problems.append(f"{c.id}: missing {f}")
        if not c.name_slot:
            problems.append(f"{c.id}: main needs a name_slot")
        elif not re.fullmatch(r"[a-z][a-z0-9_]*_name", c.name_slot):
            problems.append(f"{c.id}: name_slot {c.name_slot!r} should look like '<id>_name'")
        if c.kind not in ("child", "adult", "elder"):
            problems.append(f"{c.id}: kind must be child|adult|elder")
        if c.kind == "child" and not isinstance(c.age, int):
            problems.append(f"{c.id}: child main needs an integer age")
        for band in AGE_BANDS:
            if band not in c.by_band:
                problems.append(f"{c.id}: by_band missing {band}")
            if band not in c.band_weight:
                problems.append(f"{c.id}: band_weight missing {band}")
        if len(c.look) < 3:
            problems.append(f"{c.id}: look needs at least 3 lines for the illustrator")
        if c.household and c.household != "none" and c.household not in registry.households:
            problems.append(f"{c.id}: unknown household {c.household}")
        for rel, others in c.relations.items():
            for o in others:
                if o not in registry.mains:
                    problems.append(f"{c.id}: relation {rel} -> unknown main {o}")
        if c.teller_roles.get("storyteller_tale") == "storyteller" and not c.storyteller_of:
            problems.append(f"{c.id}: a storyteller needs storyteller_of")
        if c.tier not in ("core", "edge"):
            problems.append(f"{c.id}: tier must be core|edge")
        if not c.fields:
            problems.append(f"{c.id}: needs fields (KG regions)")
        if not c.interests:
            problems.append(f"{c.id}: needs interests (KG topic labels)")
        if c.kind in ("adult", "elder"):
            if not c.expertise_shows:
                problems.append(f"{c.id}: an adult or elder needs expertise_shows (how they share what they know)")
            if not c.never:
                problems.append(f"{c.id}: an adult or elder needs at least one never line")
        for k in c.knows:
            if k not in registry.locals and k not in registry.mains:
                problems.append(f"{c.id}: knows unknown character {k}")

    for c in registry.locals.values():
        for f in _REQUIRED_LOCAL:
            if not getattr(c, f):
                problems.append(f"{c.id}: missing {f}")
        if c.name_slot:
            problems.append(f"{c.id}: locals have fixed names, no name_slot")
        if not c.gifts:
            problems.append(f"{c.id}: a local needs gifts (keepsakes the child may take home)")

    regions = {c.region for c in registry.locals.values()}
    for r in sorted(regions):
        if len(registry.locals_for_region(r)) > 2:
            problems.append(f"region {r} has more than 2 locals")

    cores = [c for c in registry.mains.values() if c.tier == "core"]
    if len(cores) != 11:
        problems.append(f"expected 11 core mains, found {len(cores)}")

    for h, spec in registry.households.items():
        for m in spec.get("members", []) or []:
            if m not in registry.mains:
                problems.append(f"household {h}: unknown member {m}")
        for fx in spec.get("fixtures", []) or []:
            if fx not in registry.fixtures:
                problems.append(f"household {h}: unknown fixture {fx}")
    return problems


# --------------------------------------------------------------------------
# Selection — the dice
# --------------------------------------------------------------------------


@dataclass
class CastPick:
    lead: Character
    second: Optional[Character]
    local: Optional[Character]
    fixture: Optional[Character]
    rules: Dict[str, Any]

    def members(self) -> List[Character]:
        return [c for c in (self.lead, self.second, self.local, self.fixture) if c]

    def main_ids(self) -> List[str]:
        return [c.id for c in (self.lead, self.second) if c]

    def names(self) -> List[str]:
        return [c.name for c in self.members()]


def _weighted_choice(rng: random.Random, items: Sequence[Character], weights: Sequence[float]) -> Optional[Character]:
    if not items or sum(weights) <= 0:
        return None
    return rng.choices(list(items), weights=list(weights), k=1)[0]


def _ledger_entries(registry: Registry, char_id: str) -> List[Dict[str, Any]]:
    return list((registry.ledger.get("mains") or {}).get(char_id, []) or [])


def p_child_for_band(lead_cfg: Dict[str, Any], band: str) -> float:
    """
    selection.yaml lead.p_child: a single number, or a table by listener band
    ({"3-4": 0.85, ..., "default": 0.6}). A 3-year-old should nearly always
    follow a child; an 11-year-old can follow an adult who wants something.
    """
    raw = lead_cfg.get("p_child", 0.7)
    if isinstance(raw, dict):
        return float(raw.get(band, raw.get("default", 0.7)))
    return float(raw)


def select_cast(
    topic_id: str,
    age: int,
    seed: int,
    registry: Registry,
    region: Optional[str] = None,
    shelf_recent_casts: Optional[List[List[str]]] = None,
    library_recent_casts: Optional[List[List[str]]] = None,
    stories_since_step: Optional[Dict[str, int]] = None,
    family_root: Optional[str] = None,
    rng: Optional[random.Random] = None,
) -> CastPick:
    """
    Deal the cast for one story. Seeded like the resolution draw.

    shelf_recent_casts:   main ids per story on this topic's shelf, most recent
                          first. Mains in the last `avoid.shelf_recent_stories`
                          of these are excluded.
    library_recent_casts: main ids per story anywhere, most recent first. Mains
                          in the last `avoid.library_recent_stories` are
                          down-weighted.
    stories_since_step:   per main id, how many stories since their ledger
                          last moved (None = unknown, no nudge).
    family_root:          the topic's family root id, so a deep dive also
                          matches interests listed by the parent topic.
    """
    band = band_for_age(age)
    cfg = registry.selection
    rng = rng or random.Random(f"cast|{topic_id}|{age}|{seed}")
    avoid = cfg.get("avoid", {})
    ledger_cfg = cfg.get("ledger", {})

    shelf_recent = set()
    for cast in (shelf_recent_casts or [])[: int(avoid.get("shelf_recent_stories", 2))]:
        shelf_recent.update(cast)
    library_recent = set()
    for cast in (library_recent_casts or [])[: int(avoid.get("library_recent_stories", 6))]:
        library_recent.update(cast)

    tier_cfg = cfg.get("tier", {})
    field_cfg = cfg.get("field", {})
    topic_labels = {topic_id.split(".")[-1]}
    if family_root:
        topic_labels.add(family_root.split(".")[-1])

    def field_match(c: Character) -> str:
        if topic_labels & set(c.interests):
            return "topic"
        if region and region in c.fields:
            return "region"
        return ""

    def weight(c: Character) -> float:
        if c.id in shelf_recent:
            return 0.0
        w = c.weight_for_band(band)
        w *= float(tier_cfg.get(c.tier, 1.0))
        match = field_match(c)
        if match == "topic":
            w *= float(field_cfg.get("region_match", 2.5)) * float(field_cfg.get("topic_match", 2.0))
        elif match == "region":
            w *= float(field_cfg.get("region_match", 2.5))
        if c.id in library_recent:
            w *= float(avoid.get("library_recent_multiplier", 0.4))
        if stories_since_step and stories_since_step.get(c.id, 0) >= int(ledger_cfg.get("due_after_stories", 8)):
            w *= float(ledger_cfg.get("due_multiplier", 1.5))
        return max(w, float(avoid.get("min_weight", 0.05))) if w > 0 else 0.0

    rules: Dict[str, Any] = {
        "seed_key": f"cast|{topic_id}|{age}|{seed}",
        "band": band,
        "region": region,
        "topic_labels": sorted(topic_labels),
        "field_match": {c.id: field_match(c) for c in registry.mains.values() if field_match(c)},
    }

    # 1. lead
    lead_cfg = cfg.get("lead", {})
    roll_child = rng.random()
    p_child = p_child_for_band(lead_cfg, band)
    want_child = roll_child < p_child
    pool = [c for c in registry.mains.values() if (c.kind == "child") == want_child]
    if want_child:
        pool = [c for c in pool if not (c.id == "bo" and band in ("9-10", "11-12"))]
        raw_min = lead_cfg.get("min_age_offset")
        raw_max = lead_cfg.get("max_age_offset")
        min_offset = raw_min.get(band, raw_min.get("default")) if isinstance(raw_min, dict) else raw_min
        max_offset = raw_max.get(band, raw_max.get("default")) if isinstance(raw_max, dict) else raw_max
        gap = lead_cfg.get("max_age_gap")
        aged = [c for c in pool if isinstance(c.age, int)]
        if aged and (min_offset is not None or max_offset is not None):
            low = age + int(min_offset if min_offset is not None else -3)
            high = age + int(max_offset if max_offset is not None else 3)
            close = [c for c in aged if low <= c.age <= high]
            if not close:
                nearest = min(abs(c.age - age) for c in aged)
                close = [c for c in aged if abs(c.age - age) == nearest]
            pool = close
        elif gap is not None and aged:
            close = [c for c in aged if abs(c.age - age) <= int(gap)]
            if not close:
                nearest = min(abs(c.age - age) for c in aged)
                close = [c for c in aged if abs(c.age - age) == nearest]
            pool = close
    weights = [weight(c) for c in pool]
    lead = _weighted_choice(rng, pool, weights)
    if lead is None:
        # Shelf exclusion emptied the age-eligible pool: relax shelf exclusion
        # while staying strictly inside the age-eligible pool (never fall back
        # to adults or wrong-age children).
        fallback_pool = pool or list(registry.mains.values())
        weights = [c.weight_for_band(band) for c in fallback_pool]
        if sum(weights) <= 0:
            weights = [max(c.weight_for_band(band), 0.05) for c in fallback_pool]
        pool = fallback_pool
        lead = _weighted_choice(rng, pool, weights)
    rules["lead"] = {
        "roll_child": round(roll_child, 3),
        "p_child": p_child,
        "want_child": want_child,
        "min_age_offset": min_offset if want_child else None,
        "max_age_offset": max_offset if want_child else None,
        "max_age_gap": lead_cfg.get("max_age_gap") if want_child else None,
        "candidates": {c.id: round(w, 3) for c, w in zip(pool, weights)},
        "chosen": lead.id,
        "shelf_excluded": sorted(shelf_recent),
    }

    # 2. second main
    sec_cfg = cfg.get("second_main", {})
    roll_second = rng.random()
    second: Optional[Character] = None
    if roll_second < float(sec_cfg.get("p", 0.35)):
        pool2 = [c for c in registry.mains.values() if c.id != lead.id]
        w2: List[float] = []
        for c in pool2:
            base = weight(c)
            if c.household and c.household == lead.household:
                base *= float(sec_cfg.get("weight_same_household", 3.0))
            elif c.id in lead.related_ids():
                base *= float(sec_cfg.get("weight_related", 2.0))
            else:
                base *= float(sec_cfg.get("weight_other", 1.0))
            w2.append(base)
        second = _weighted_choice(rng, pool2, w2)
        rules["second"] = {"roll": round(roll_second, 3), "candidates": {c.id: round(w, 3) for c, w in zip(pool2, w2)}, "chosen": second.id if second else None}
    else:
        rules["second"] = {"roll": round(roll_second, 3), "chosen": None}

    # 3. local — the region's local, plus any local whose `interests` name
    # this topic (a deep dive can sit in another region: swimming_and_floating
    # is under oceans/nature_and_earth, but it is the lifeguard's subject).
    loc_cfg = cfg.get("local", {})
    roll_local = rng.random()
    local: Optional[Character] = None
    candidates = registry.locals_for_region(region)
    by_interest = [c for c in registry.locals.values() if topic_labels & set(c.interests) and c not in candidates]
    candidates = candidates + by_interest
    if candidates and roll_local < float(loc_cfg.get("p", 0.7)):
        w3 = [
            c.weight_for_band(band) * (float(field_cfg.get("topic_match", 2.0)) if topic_labels & set(c.interests) else 1.0)
            for c in candidates
        ]
        local = _weighted_choice(rng, candidates, w3)
    rules["local"] = {
        "roll": round(roll_local, 3),
        "region_locals": [c.id for c in registry.locals_for_region(region)],
        "interest_locals": [c.id for c in by_interest],
        "chosen": local.id if local else None,
    }

    # 4. fixture
    fx_cfg = cfg.get("fixture", {})
    roll_fx = rng.random()
    fixture: Optional[Character] = None
    fxs = registry.fixtures_for_household(lead.household)
    if fxs and roll_fx < float(fx_cfg.get("p", 0.25)):
        fixture = rng.choice(fxs)
    rules["fixture"] = {"roll": round(roll_fx, 3), "chosen": fixture.id if fixture else None}

    # 5. a lone lead gets one person from their own household or family
    # (pipeline rule, 2026-11-20). When the dice deal the lead alone, the
    # writer borrowed people from the lead's card anyway (7 of 16 v4d stories
    # named registry people who were not dealt), and the soul planner declined
    # a theme for want of anyone to share it with. Drawn after every other
    # roll, so the earlier dice are unchanged.
    lone_cfg = cfg.get("lone_lead_companion", {}) or {}
    if second is None and local is None and lone_cfg.get("enabled", True):
        kin = [
            c for c in registry.mains.values()
            if c.id != lead.id and ((c.household and c.household == lead.household) or c.id in lead.related_ids())
        ]
        wk = [weight(c) * (2.0 if c.household and c.household == lead.household else 1.0) for c in kin]
        second = _weighted_choice(rng, kin, wk)
        rules["lone_lead_companion"] = {
            "candidates": {c.id: round(w, 3) for c, w in zip(kin, wk)},
            "chosen": second.id if second else None,
        }

    return CastPick(lead=lead, second=second, local=local, fixture=fixture, rules=rules)


# --------------------------------------------------------------------------
# Cards — what the model reads
# --------------------------------------------------------------------------


def _name_token(c: Character, fixed_names: bool = True) -> str:
    return c.name if fixed_names or not c.name_slot else f"{{{c.name_slot}}}"


# Number of personality facets sampled per story from a character's `facets` list
# so the planner chooses the expression that fits THIS topic best without collapsing
# into the same stereotype on every story.
SAMPLED_FACETS_PER_STORY = 2


def sample_character_facets(c: Character, seed: int, count: int = SAMPLED_FACETS_PER_STORY) -> List[str]:
    """Deterministically sample `count` distinct facets for this character and story seed."""
    if not c.facets:
        return []
    if len(c.facets) <= count:
        return list(c.facets)
    # Mix character id deterministically into seed so sibling characters in the
    # same story draw independently and rotate smoothly across seeds.
    char_offset = sum((idx + 1) * ord(ch) for idx, ch in enumerate(c.id))
    rng = random.Random(int(seed) * 1009 + char_offset)
    return rng.sample(list(c.facets), count)


def _filter_ties_for_cast(
    ties: str,
    dealt_names: Optional[Sequence[str]],
    all_registered_names: Optional[Sequence[str]],
) -> str:
    """
    Keep only sentences/clauses in `ties` that do not name undealt registered
    characters, preventing character-card background names (e.g. Marnie or Pickle
    when undealt) from leaking into plans.
    """
    if not ties or dealt_names is None or all_registered_names is None:
        return ties
    allowed = {n.strip() for n in dealt_names if n and n.strip()}
    forbidden = [n.strip() for n in all_registered_names if n and n.strip() and n.strip() not in allowed]
    if not forbidden:
        return ties
    pattern = re.compile(r"\b(" + "|".join(re.escape(n) for n in forbidden) + r")\b")
    kept_clauses: List[str] = []
    for clause in re.split(r"(?<=[.;])\s+", ties.strip()):
        if clause and not pattern.search(clause):
            kept_clauses.append(clause)
    return " ".join(kept_clauses).strip()


def pick_companion_for_lone_lead(
    pick: CastPick,
    age_band: str,
    registry: Registry,
    seed: int = 0,
) -> Optional[Character]:
    """
    Pick an eligible second main character when dropping a town local (e.g. for
    wonder_leap) would otherwise leave the lead completely alone. Prefers
    household/related mains, then age-band-compatible child peers.
    """
    if pick.second is not None or pick.local is not None:
        return pick.second
    rng = random.Random(f"lone_companion|{pick.lead.id}|{age_band}|{seed}")
    related = pick.lead.related_ids()
    kin = [
        c for c in registry.mains.values()
        if c.id != pick.lead.id
        and ((c.household and c.household == pick.lead.household) or c.id in related)
    ]
    pool = kin or [
        c for c in registry.mains.values()
        if c.id != pick.lead.id and c.kind == "child"
    ]
    if not pool:
        return None
    weights = [
        max(c.weight_for_band(age_band), 0.1)
        * (2.0 if c.household and c.household == pick.lead.household else 1.0)
        for c in pool
    ]
    return _weighted_choice(rng, pool, weights)


def character_card(
    c: Character,
    age_band: str,
    purpose: str = "plan",
    role_in_story: Optional[str] = None,
    ledger_entries: Optional[List[Dict[str, Any]]] = None,
    entries_shown: int = 3,
    fixed_names: bool = True,
    want_here: Optional[str] = None,
    seed: int = 0,
    dealt_names: Optional[Sequence[str]] = None,
    all_registered_names: Optional[Sequence[str]] = None,
    story_mode: str = "",
    include_flaw: bool = True,
) -> str:
    """
    One character as prompt text.

    purpose: "plan"  — everything the planner needs to stage this person
             "prose" — what a segment call needs to write them true (no look)
             "image" — the illustrator's fixed look only
    want_here: the planner's decision for THIS story (prose cards only), so
             the segment writer sees the standing want and today's want side
             by side.
    story_mode: when "wonder_leap" on plan cards, omit local job/place/gifts/
             storyteller_of so a character's town workplace never hijacks an
             off-town wonder setting.
    include_flaw: when False on plan cards (world-driven stakes), omit the
             standing `flaw:` bullet so the planner builds tension from the
             topic's world instead of a recurring character-blunder arc.
    """
    token = _name_token(c, fixed_names)
    if purpose == "image":
        lines = [f"{c.name}: " + "; ".join(c.look)]
        if c.signature:
            lines.append(f"  always: {c.signature}")
        return "\n".join(lines)

    off_town_plan = purpose == "plan" and story_mode == "wonder_leap" and c.role != "local"
    head = f"{token}"
    if c.kind == "child" and c.age:
        head += f", {c.age}"
    elif c.age_group:
        head += f", {c.kind}, {c.age_group}"
    elif c.kind:
        head += f", {c.kind}"
    if role_in_story:
        head += f" — {role_in_story}"
    lines = [head]
    if c.name_slot and not fixed_names:
        lines.append(f"  write the name as the token {token} every time (a family may rename); default {c.name}")
    if c.job and not off_town_plan:
        lines.append(f"  {c.job}")
    if c.ties and purpose == "plan":
        filtered_ties = _filter_ties_for_cast(c.ties, dealt_names, all_registered_names)
        if filtered_ties:
            lines.append(f"  who they are to the others: {filtered_ties}")
    if c.place and purpose == "plan" and not off_town_plan:
        lines.append(f"  usually works at: {c.place} (may also appear elsewhere if the story travels)")
    if c.expertise:
        lines.append(f"  knows about: {c.expertise}")
    if c.expertise_shows:
        lines.append(f"  how they share it: {c.expertise_shows}")
    lines.append(f"  temperament: {c.want}")
    if want_here:
        lines.append(f"  wants in THIS story: {want_here}")
    if c.flaw and (include_flaw or purpose != "plan"):
        lines.append(f"  flaw: {c.flaw}")
    if c.contradiction:
        lines.append(f"  but also: {c.contradiction}")
    if c.facets and purpose == "plan":
        sampled = sample_character_facets(c, seed=seed)
        lines.append("  personality expressions dealt for THIS story (pick whichever ONE fits this topic's world best; ignore the other):")
        for facet in sampled:
            lines.append(f"    - {facet}")
    if c.voice_note:
        lines.append(f"  voice: {c.voice_note}")
    seen = c.by_band.get(age_band)
    if seen and (include_flaw or purpose != "plan"):
        lines.append(f"  at {age_band}: {seen}")
    if c.safety_beat and purpose == "plan":
        lines.append(f"  safety beat: {c.safety_beat}")
    if c.gifts and purpose == "plan" and not off_town_plan:
        lines.append("  optional keepsake from their place: " + "; ".join(c.gifts))
    if c.storyteller_of and purpose == "plan" and not off_town_plan:
        lines.append(f"  if they tell the tale: {c.storyteller_of}")
    for n in c.never:
        if n.lower().startswith("is the lead at"):
            continue
        lines.append(f"  never: {n}")
    if ledger_entries and purpose == "plan":
        recent = ledger_entries[-entries_shown:]
        lines.append("  where this person is (from earlier stories, most recent last):")
        for e in recent:
            lines.append(f"    - {e.get('step', '')} (still lacks: {e.get('still_lacks', '')})")
        lines.append("  this story moves them ONE small step, not the whole want; nothing here contradicts the lines above")
    return "\n".join(lines)


CAST_RULES = (
    "Rules: the lead MUST appear and the story is about what they want. The others are AVAILABLE: use them if "
    "the story needs them, leave them out if it does not; never add a person just because they were offered. "
    "Invent no new named humans. Unnamed people (a big kid, the woman at the till) are fine and stay unnamed. "
    "Animals and objects may be named. The grown-ups here know things and share them. A grown-up answers when "
    "the child asks, says something when the child looks confused, and helps after the child has tried and not "
    "managed; they may explain why a thing happens, in their own voice, and show that they find it wonderful. "
    "What stays out: an explanation nobody asked for, before the child has looked or tried; a long speech in one "
    "turn; facts listed for their own sake; and restating what the child has already worked out. HOW each grown-up shares is on their "
    "card (how they share it) and differs from person to person; follow the card, not a lesson plan. "
    "When a grown-up asks the child a question or hands them a thing, the child's look, try, answer or guess "
    "takes its own paragraph before the grown-up speaks again; the grown-up never answers inside the same turn. "
    "Grown-ups are grown-ups: they know what any adult knows (wet sand holds, the tide comes in, water is "
    "cold) and they know their own field; they do not do the child's activity for the child or compete with the "
    "child at it. A grown-up MAY be wrong once, about the kind of thing grown-ups get wrong: a plan, how long "
    "something takes, what a child is feeling or can manage, which way is quicker, what an animal will do next. "
    "Never about a plain fact of the world, never inside their own field, and not in every story. The child is "
    "the one who finds out about the topic. Keep each person's voice and signature detail; do not describe their "
    "looks. want_here is what this person wants TODAY, in new words: do not paste the card's standing want or "
    "its phrases ('without help', 'to be believed') into it. Names: use a person's name at most once per "
    "paragraph, and never in two sentences in a row; after that, he, she, or what they are to the lead (Mum, "
    "Grandad, the postie). Speech: grown-ups talk in complete sentences a child can follow; a card's 'clipped' "
    "or 'short' manner is one short line per scene, not a way of talking, and anything a child this age may "
    "not know is said plainly in the same breath. The cards tell YOU who these people are; the listener has "
    "not read them. The first time a habit or a history shows, the sentence explains it; a habit that makes "
    "no sense in this scene stays out. A listener may start with this story: the first time a GROWN-UP appears, "
    "say in a few words who they are (a tag after the name, such as 'who drives the ferry', or what they are "
    "plainly doing at their own place), once, before they do anything that depends on it. Children need no "
    "introduction. The narration never says we, us or our; only people in the story do, inside their speech."
)

CAST_RULES_PLAN = (
    "Cast rules: the lead MUST appear and drives what happens; others are AVAILABLE only if needed. "
    "No new named humans (unnamed world people—cook, teacher, pilot—are welcome; animals/creatures may be named while keeping real biology). "
    "Never mention anyone from a card's 'who they are' line who has no card above. Grown-ups share knowledge when the child asks or tries first, never taking over or lecturing. "
    "Write each person's want_here fresh for THIS scene — every prop, creature, or activity must belong organically to this setting and be clearly introduced for a first-time listener."
)

CAST_RULES_PROSE = (
    "Cast rules: use only the named humans above (unnamed world people are fine; named animals must keep real biology). "
    "Never mention anyone without a card above. Write fresh, natural dialogue true to each person's temperament without repeating mechanical catchphrases or describing looks. "
    "Introduce any prop, grown-up, or group naturally on first mention so a first-time audio listener immediately pictures the scene. "
    "Use a person's name at most once per paragraph, follow each grown-up's sharing manner, and give the child their own paragraph to act or answer."
)


def cast_block(
    pick: CastPick,
    age_band: str,
    registry: Registry,
    purpose: str = "plan",
    wants_here: Optional[Dict[str, str]] = None,
    used_ids: Optional[Sequence[str]] = None,
    seed: int = 0,
    story_mode: str = "",
    include_flaw: bool = True,
) -> str:
    """
    The cast as one prompt block, with the rule that closes the door on strangers.

    purpose "plan":  every dealt character, marked lead / available.
    purpose "prose": the characters the planner actually staged (used_ids, from
                     the plan's cast list; None = everyone dealt), each with the
                     planner's want for this story (wants_here, by id).
    """
    cfg = registry.selection.get("ledger", {})
    shown = int(cfg.get("entries_shown", 3))
    fixed = registry.fixed_names
    wants_here = wants_here or {}
    keep = set(used_ids) if used_ids is not None else None

    def wanted(c: Optional[Character]) -> bool:
        return c is not None and (keep is None or c.id in keep or c is pick.lead)

    lead_role = "the lead" if purpose == "prose" else "the lead: MUST appear; the story is about what THEY want"
    second_role = "companion" if purpose == "prose" else "available: also in the story if it needs them, with a want of their own"
    local_role = "local" if purpose == "prose" else "available: familiar town grown-up; stage only if the story fits them, not a guide or teacher"

    dealt_members = [m for m in (pick.lead, pick.second, pick.local, pick.fixture) if wanted(m)]
    dealt_names = [m.name for m in dealt_members]
    all_registered_names = [
        *(c.name for c in registry.mains.values()),
        *(c.name for c in registry.locals.values()),
        *(f.name for f in registry.fixtures.values()),
    ]

    parts: List[str] = ["--- THE CAST (these people, and no other named humans) ---"]
    parts.append(character_card(
        pick.lead, age_band, purpose, lead_role,
        _ledger_entries(registry, pick.lead.id), shown, fixed, wants_here.get(pick.lead.id), seed=seed,
        dealt_names=dealt_names, all_registered_names=all_registered_names,
        story_mode=story_mode, include_flaw=include_flaw,
    ))
    if wanted(pick.second):
        parts.append(character_card(
            pick.second, age_band, purpose, second_role,
            _ledger_entries(registry, pick.second.id), shown, fixed, wants_here.get(pick.second.id), seed=seed,
            dealt_names=dealt_names, all_registered_names=all_registered_names,
            story_mode=story_mode, include_flaw=include_flaw,
        ))
    if wanted(pick.local):
        parts.append(character_card(
            pick.local, age_band, purpose, local_role,
            None, shown, fixed, wants_here.get(pick.local.id), seed=seed,
            dealt_names=dealt_names, all_registered_names=all_registered_names,
            story_mode=story_mode, include_flaw=include_flaw,
        ))
    if wanted(pick.fixture):
        parts.append(f"{pick.fixture.name}: {pick.fixture.note} Available; may appear; never the subject.")
    if purpose == "prose":
        parts.append(CAST_RULES_PROSE)
    else:
        parts.append(CAST_RULES_PLAN)
        parts.append(
            "Record in \"cast\" exactly the people from this block you stage, by registry id, each with "
            "role_in_story, want_here (one concrete thing they want in THIS story), a function (what the story "
            "needs them for) and the segment they first enter. A staged person is never a silent prop: if you "
            "cannot name their function, do not stage them. Every person from this block you do NOT stage goes "
            "in \"left_out\" with one plain reason."
        )
    return "\n\n".join(parts)


def slots_for(pick: CastPick, registry: Optional[Registry] = None) -> Dict[str, Dict[str, Any]]:
    """
    The naming slots a story must declare for the renameable mains it uses.

    Empty when the registry runs with fixed names (selection.yaml
    naming.fixed_names, the current decision). Otherwise ask_child comes from
    `naming.ask_child` (true: the app asks the child at first meeting; the
    family record keeps the answer keyed by `registry_id`, so every later
    story reads the same name).
    """
    ask = True
    if registry is not None:
        if registry.fixed_names:
            return {}
        ask = bool((registry.selection.get("naming") or {}).get("ask_child", True))
    out: Dict[str, Dict[str, Any]] = {}
    for c in (pick.lead, pick.second):
        if c and c.name_slot:
            out[c.name_slot] = {
                "role": f"{c.one_line.rstrip('.')} ({c.kind})",
                "kind": "naming",
                "ask_child": ask,
                "default": c.name,
                "registry_id": c.id,
            }
    return out


def registered_names(registry: Registry) -> List[str]:
    """Every default name in the registry; pass to echo_context.build_echo_context(registered_names=...)."""
    return sorted(registry.all_names())


# --------------------------------------------------------------------------
# Stranger check — for the gate
# --------------------------------------------------------------------------

_TITLES = r"(?:Aunt|Auntie|Uncle|Mr|Mrs|Ms|Miss|Dr|Doctor|Grandma|Grandpa|Granny|Gran|Nana|Nan|Grandad|Captain|Ranger|Professor|Officer|Nurse|Coach)"
_SPEECH = r"(?:said|says|asked|asks|whispered|whispers|called|calls|laughed|laughs|shouted|shouts|muttered|mutters|sang|sings|replied|replies)"
_COMMON_CAPS = {
    "I", "We", "You", "He", "She", "It", "They", "The", "A", "An", "And", "But", "Then", "So", "Or", "If", "When",
    "Mum", "Mom", "Dad", "Mummy", "Daddy", "Grandma", "Grandpa", "Gran", "Nana", "Look", "Wait", "No", "Yes",
    "Okay", "Oh", "Well", "Come", "Now", "Here", "There", "Right", "Fine", "Sit", "Stop", "Go", "Bloop", "Rumble",
}


def find_strangers(text: str, allowed: Sequence[str]) -> List[str]:
    """
    Named humans in prose who are not in the cast. A warning, not a block:
    the heuristic catches titles ('Aunt Sol') and dialogue tags ('said Nell')
    and misses names that only appear in narration.
    """
    allowed_lower = {a.lower() for a in allowed}
    found: Set[str] = set()
    for m in re.finditer(rf"\b{_TITLES}\.?\s+([A-Z][a-z]+)", text):
        found.add(m.group(1))
    for m in re.finditer(rf"\b{_SPEECH}\s+([A-Z][a-z]+)\b", text):
        found.add(m.group(1))
    for m in re.finditer(rf"\b([A-Z][a-z]+)\s+{_SPEECH}\b", text):
        found.add(m.group(1))
    strangers = sorted(n for n in found if n not in _COMMON_CAPS and n.lower() not in allowed_lower)
    return strangers


# --------------------------------------------------------------------------
# Ledger
# --------------------------------------------------------------------------


def ledger_append(root: Optional[Path], char_id: str, entry: Dict[str, Any]) -> None:
    """Append one arc step. The builder calls this after a gate pass, behind a flag."""
    root = Path(root) if root else REGISTRY_DIR
    path = root / "ledger.json"
    ledger = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"version": 1, "mains": {}}
    ledger.setdefault("mains", {}).setdefault(char_id, []).append(entry)
    path.write_text(json.dumps(ledger, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _topic_lookup(topic_id: str, datastore_root: Path) -> Dict[str, Optional[str]]:
    """Region and family root for a topic, from the knowledge-graph packs (no graph loader needed)."""
    kg = datastore_root / "knowledge_graph_definitions" / "knowledge_domain"
    out: Dict[str, Optional[str]] = {"region": None, "family_root": None}
    if not kg.is_dir():
        return out
    for path in kg.glob("*.yaml"):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for node in doc.get("nodes", []):
            if node.get("id") == topic_id or node.get("label") == topic_id.split(".")[-1]:
                out["region"] = node.get("region")
                out["family_root"] = node.get("subtopic_of")
                return out
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Character registry: check, pick, cards")
    ap.add_argument("--root", type=Path, default=None, help="registry directory (default: story_generation/characters)")
    ap.add_argument("--check", action="store_true", help="validate the registry")
    ap.add_argument("--pick", nargs=3, metavar=("TOPIC", "AGE", "SEED"), help="deal a cast and print the rules record")
    ap.add_argument("--cards", nargs=3, metavar=("TOPIC", "AGE", "SEED"), help="deal a cast and print the planner block")
    ap.add_argument("--region", default=None, help="override the topic's region")
    ap.add_argument("--purpose", default="plan", choices=("plan", "prose", "image"))
    args = ap.parse_args(argv)

    registry = load_registry(args.root)
    datastore_root = (args.root or REGISTRY_DIR).resolve().parents[1]

    if args.check or not (args.pick or args.cards):
        problems = validate(registry)
        print(f"{len(registry.mains)} mains, {len(registry.locals)} locals, {len(registry.fixtures)} fixtures, status={registry.status}")
        regions = sorted({c.region for c in registry.locals.values()})
        print(f"regions with a local: {', '.join(regions)}")
        if problems:
            print("PROBLEMS:")
            for p in problems:
                print("  -", p)
            return 1
        print("ok")
        if not (args.pick or args.cards):
            return 0

    spec = args.pick or args.cards
    topic, age, seed = spec[0], int(spec[1]), int(spec[2])
    info = _topic_lookup(topic, datastore_root)
    region = args.region or info["region"]
    pick = select_cast(topic, age, seed, registry, region=region, family_root=info["family_root"])
    if args.pick:
        print(json.dumps({"cast": [c.id for c in pick.members()], "slots": slots_for(pick, registry), "rules": pick.rules}, indent=2))
    if args.cards:
        print(cast_block(pick, band_for_age(age), registry, purpose=args.purpose))
        print()
        print("slots:", json.dumps(slots_for(pick, registry), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
