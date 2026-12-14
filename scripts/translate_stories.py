#!/usr/bin/env python3
"""Two-stage multilingual translation + native editorial revision for pilot stories.

Run from the jubu_datastore repo root as a plain script (never `python -m`,
never PYTHONPATH=. — jubu_datastore/logging/ shadows stdlib logging):

    # Full two-stage pipeline (translate -> native editorial revision)
    python scripts/translate_stories.py --lang zh --stories 935ada 807e43

    # Run ONLY the native editorial revision pass on already-translated stories
    python scripts/translate_stories.py --lang zh --revise-only --stories 935ada 807e43

    # Preview revisions + write review diff report without modifying story files
    python scripts/translate_stories.py --lang zh --revise-only --dry-run --stories 935ada

    # Force a specific provider/model (e.g. Option A: Vertex Gemini for revise)
    python scripts/translate_stories.py --lang zh --revise-only --revise-provider vertex --stories 935ada

Architecture:
  Stage 1 (Translate): Full-story contextual translation using the language's
      rubric and shared character glossary from translation_config.json.
  Stage 2 (Native Editorial Revision): Independent native children's editor
      pass that inspects the draft AND every expanded {slot} callback sentence
      (with all finite allowed_values substituted) to fix unnatural phrasing,
      measure words / quantifiers, translationese syntax, slot grammar, age
      register, and read-aloud rhythm.
  Stage 3 (Deterministic Validator + Auto-Repair): Enforces 1:1 paragraph count
      parity, exact {slot} token alignment, complete slot_variants, zero
      markdown asterisks, and rebuilds callback_sentences cleanly.

Supports both Vertex AI Gemini (`provider: "vertex"`, using GCP credits/ADC)
and OpenRouter (`provider: "openrouter"`, using OPENROUTER_API_KEY from env or
../jubu_backend/.env.local / .env), with automatic credit/quota fallback chains
configured per language and per stage in story_definitions/translation_config.json.
"""

from __future__ import annotations

import argparse
from datetime import date
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

import requests

import build_story_explorer as bse
import story_audio_chunks

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "story_definitions" / "translation_config.json"
REVIEW_DIR = REPO_ROOT / "story_definitions" / "preview" / "translation_reviews"
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"

BACKEND_ENV_FILES = [
    REPO_ROOT.parent / "jubu_backend" / ".env.local",
    REPO_ROOT.parent / "jubu_backend" / ".env",
]

VALID_PROVIDERS = ("vertex", "openrouter")
RETRY_ATTEMPTS = 3
INITIAL_RETRY_DELAY = 2.0


class ProviderUnavailable(RuntimeError):
    """Raised when a provider/model cannot serve (credits, auth, 404, quota)
    so the runner can cleanly fall back to the next configured candidate."""


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        raise SystemExit(f"missing translation config: {CONFIG_PATH}")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def resolve_backend_api_key(env_var_name: str) -> str:
    value = os.getenv(env_var_name)
    if value:
        return value
    for env_file in BACKEND_ENV_FILES:
        if not env_file.is_file():
            continue
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if line.startswith(f"{env_var_name}="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    return val
    raise ProviderUnavailable(
        f"{env_var_name} not found in environment or {BACKEND_ENV_FILES[0]} / {BACKEND_ENV_FILES[1]}"
    )


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError(f"model returned no JSON object: {text[:240]!r}")
        parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError(f"expected JSON object, got {type(parsed).__name__}")
    return parsed


def _call_vertex(
    system_prompt: str,
    user_prompt: str,
    model: str,
    temperature: float,
    project: str,
    location: str,
    max_output_tokens: int = 16384,
    timeout_seconds: int = 180,
) -> dict[str, Any]:
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise ProviderUnavailable(f"google-genai not installed: {exc}") from exc

    try:
        client = genai.Client(
            vertexai=True,
            project=project,
            location=location,
            http_options=types.HttpOptions(timeout=int(timeout_seconds) * 1000),
        )
    except Exception as exc:
        raise ProviderUnavailable(f"Vertex client init failed: {exc}") from exc

    delay = INITIAL_RETRY_DELAY
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            resp = client.models.generate_content(
                model=model,
                contents=user_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    response_mime_type="application/json",
                    temperature=temperature,
                    max_output_tokens=max_output_tokens,
                ),
            )
            return _extract_json_object(resp.text or "")
        except Exception as exc:
            msg = str(exc)
            # Auth, billing, model-not-found, or exhausted quota -> fail over immediately.
            non_retryable = any(
                marker in msg
                for marker in (
                    "Reauthentication",
                    "application-default login",
                    "DefaultCredentialsError",
                    "402",
                    "403",
                    "404",
                    "NOT_FOUND",
                    "PERMISSION_DENIED",
                    "RESOURCE_EXHAUSTED",
                )
            )
            if non_retryable:
                raise ProviderUnavailable(f"vertex/{model}: {msg[:240]}") from exc
            if attempt == RETRY_ATTEMPTS:
                raise ProviderUnavailable(f"vertex/{model} failed after {RETRY_ATTEMPTS} attempts: {msg[:240]}") from exc
            print(f"    vertex/{model} transient error ({type(exc).__name__}); retry {attempt}/{RETRY_ATTEMPTS - 1} in {delay:.0f}s")
            time.sleep(delay)
            delay *= 2
    raise RuntimeError("unreachable")


def _call_openrouter(
    system_prompt: str,
    user_prompt: str,
    model: str,
    temperature: float,
    timeout_seconds: int,
    max_output_tokens: int = 16384,
    reasoning_effort: str | None = "low",
) -> dict[str, Any]:
    api_key = resolve_backend_api_key("OPENROUTER_API_KEY")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": model,
        "temperature": temperature,
        "max_tokens": max_output_tokens,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if reasoning_effort:
        payload["reasoning"] = {"effort": reasoning_effort}

    delay = INITIAL_RETRY_DELAY
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        deadline = time.monotonic() + float(timeout_seconds)
        try:
            with requests.post(
                OPENROUTER_CHAT_URL,
                headers=headers,
                json=payload,
                timeout=(30, min(60, timeout_seconds)),
                stream=True,
            ) as resp:
                status_code = resp.status_code
                ok = resp.ok
                chunks: list[bytes] = []
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        chunks.append(chunk)
                    if time.monotonic() > deadline:
                        raise requests.Timeout(
                            f"exceeded total wall-clock deadline of {timeout_seconds}s"
                        )
                raw_text = b"".join(chunks).decode("utf-8", errors="replace")
        except requests.RequestException as exc:
            if attempt == RETRY_ATTEMPTS:
                raise ProviderUnavailable(f"openrouter/{model} network error: {exc}") from exc
            print(f"    openrouter/{model} network error ({type(exc).__name__}); retry {attempt}/{RETRY_ATTEMPTS - 1} in {delay:.0f}s")
            time.sleep(delay)
            delay *= 2
            continue

        # Credit depletion, auth failure, or missing model -> fail over cleanly to next candidate.
        if status_code in (401, 402, 403, 404):
            raise ProviderUnavailable(f"openrouter/{model} HTTP {status_code}: {raw_text[:240]}")
        # Some models reject response_format or reasoning params with 400; strip and retry.
        if status_code == 400:
            if "reasoning" in payload:
                payload.pop("reasoning", None)
                continue
            if "response_format" in payload:
                payload.pop("response_format", None)
                continue
        if status_code == 429 or status_code >= 500:
            if attempt == RETRY_ATTEMPTS:
                raise ProviderUnavailable(f"openrouter/{model} HTTP {status_code}: {raw_text[:240]}")
            print(f"    openrouter/{model} HTTP {status_code}; retry {attempt}/{RETRY_ATTEMPTS - 1} in {delay:.0f}s")
            time.sleep(delay)
            delay *= 2
            continue
        if not ok:
            raise ProviderUnavailable(f"openrouter/{model} HTTP {status_code}: {raw_text[:300]}")

        try:
            body = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            if attempt == RETRY_ATTEMPTS:
                raise ProviderUnavailable(f"openrouter/{model} non-JSON response: {raw_text[:240]}") from exc
            print(f"    openrouter/{model} non-JSON response; retry {attempt}/{RETRY_ATTEMPTS - 1} in {delay:.0f}s")
            time.sleep(delay)
            delay *= 2
            continue
        choices = body.get("choices") or []
        if not choices:
            raise ProviderUnavailable(f"openrouter/{model} returned no choices: {str(body)[:240]}")
        finish_reason = choices[0].get("finish_reason")
        content = (choices[0].get("message") or {}).get("content") or ""
        try:
            return _extract_json_object(content)
        except (json.JSONDecodeError, ValueError) as exc:
            reason_note = f" (finish_reason={finish_reason})" if finish_reason else ""
            if attempt == RETRY_ATTEMPTS:
                raise ProviderUnavailable(
                    f"openrouter/{model} invalid/truncated JSON{reason_note}: {exc}"
                ) from exc
            print(f"    openrouter/{model} malformed JSON{reason_note}; retry {attempt}/{RETRY_ATTEMPTS - 1} in {delay:.0f}s")
            time.sleep(delay)
            delay *= 2
    raise RuntimeError("unreachable")


def call_with_fallbacks(
    candidates: list[dict[str, str]],
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    defaults: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    """Try each (provider, model) candidate in order, falling back cleanly on
    credit exhaustion, auth expiry, or quota errors."""
    errors: list[str] = []
    max_tokens = int(defaults.get("max_output_tokens", 16384))
    reasoning_effort = defaults.get("openrouter_reasoning_effort", "low")
    for idx, cand in enumerate(candidates):
        provider = cand["provider"]
        model = cand["model"]
        label = f"{provider}/{model}"
        try:
            if provider == "vertex":
                out = _call_vertex(
                    system_prompt,
                    user_prompt,
                    model,
                    temperature,
                    defaults.get("vertex_project", "buju-backend"),
                    defaults.get("vertex_location", "global"),
                    max_output_tokens=max_tokens,
                    timeout_seconds=int(defaults.get("request_timeout_seconds", 180)),
                )
            elif provider == "openrouter":
                out = _call_openrouter(
                    system_prompt,
                    user_prompt,
                    model,
                    temperature,
                    int(defaults.get("request_timeout_seconds", 300)),
                    max_output_tokens=max_tokens,
                    reasoning_effort=reasoning_effort,
                )
            else:
                raise ProviderUnavailable(f"unsupported provider {provider!r}")
            return out, label
        except ProviderUnavailable as exc:
            errors.append(str(exc))
            if idx + 1 < len(candidates):
                nxt = f"{candidates[idx + 1]['provider']}/{candidates[idx + 1]['model']}"
                print(f"    FALLBACK: {label} unavailable ({str(exc)[:140]}) -> trying {nxt}")
            continue
    raise SystemExit("All configured LLM candidates failed:\n  - " + "\n  - ".join(errors))


def build_candidates(
    stage_cfg: dict[str, Any],
    provider_override: str | None,
    model_override: str | None,
) -> list[dict[str, str]]:
    if provider_override or model_override:
        prov = provider_override or stage_cfg["provider"]
        if prov not in VALID_PROVIDERS:
            raise SystemExit(f"unsupported provider {prov!r}; expected one of {VALID_PROVIDERS}")
        if model_override:
            mod = model_override
        elif prov == stage_cfg["provider"]:
            mod = stage_cfg["model"]
        else:
            # Find first fallback matching the requested override provider.
            matching = [c["model"] for c in (stage_cfg.get("fallbacks") or []) if c["provider"] == prov]
            mod = matching[0] if matching else ("gemini-3.5-flash" if prov == "vertex" else "deepseek/deepseek-v3.2")
        return [{"provider": prov, "model": mod}]
    cands = [{"provider": stage_cfg["provider"], "model": stage_cfg["model"]}]
    cands.extend(stage_cfg.get("fallbacks") or [])
    return cands


# ---------------------------------------------------------------------------
# Wire format conversion (segments & multi-paragraph units as list[str])
# ---------------------------------------------------------------------------

def story_source_wire(story: dict[str, Any]) -> dict[str, Any]:
    """Extract English story content in paragraph-array wire format."""
    return {
        "id": story["id"],
        "age_band": story["age_band"],
        "pattern": story.get("pattern"),
        "teller": story.get("teller"),
        "tone": story.get("tone"),
        "title": story["title"],
        "spine": story["spine"],
        "slots": {
            name: {
                "role": s.get("role", ""),
                "default": s["default"],
                **({"allowed_values": s["allowed_values"]} if s.get("allowed_values") else {}),
            }
            for name, s in (story.get("slots") or {}).items()
        },
        "segments": {
            seg["id"]: story_audio_chunks.paragraph_chunks(seg["text"])
            for seg in story["segments"]
        },
        "choice_points": {
            cp["id"]: story_audio_chunks.paragraph_chunks(cp["question"])
            for cp in story["choice_points"]
        },
        "choice_options": {
            cp["id"]: [
                {
                    "say_word": opt["say_word"],
                    "spoken_sentence": opt.get("spoken_sentence", ""),
                    "match_keywords": opt.get("match_keywords", []),
                    "label": opt["label"],
                }
                for opt in cp["options"]
            ]
            for cp in story["choice_points"]
        },
        "micro_interactions": {
            m["id"]: {
                "kind": m.get("kind"),
                "after_segment": m.get("after_segment"),
                "prompt": story_audio_chunks.paragraph_chunks(m["prompt"]),
                "options": [
                    {
                        "spoken_sentence": opt.get("spoken_sentence", ""),
                        "match_keywords": opt.get("match_keywords", []),
                        "label": opt.get("label", ""),
                        "sets_slots": opt.get("sets_slots", {}),
                        "reaction": story_audio_chunks.paragraph_chunks(opt["reaction"]),
                    }
                    for opt in m["options"]
                ],
            }
            for m in (story.get("micro_interactions") or [])
        },
    }


def existing_narration_to_wire(story: dict[str, Any], lang: str) -> dict[str, Any]:
    """Convert an on-disk story['narration'][lang] into paragraph-array wire format."""
    raw = (story.get("narration") or {}).get(lang)
    if not raw:
        raise SystemExit(f"{story['id']} has no existing narration['{lang}'] to revise")
    wire: dict[str, Any] = {
        "title": raw.get("title", ""),
        "spine": raw.get("spine", ""),
        "slots": dict(raw.get("slots") or {}),
        "slot_variants": {
            k: dict(v) for k, v in (raw.get("slot_variants") or {}).items()
        },
        "segments": {
            seg["id"]: story_audio_chunks.paragraph_chunks((raw.get("segments") or {}).get(seg["id"], ""))
            for seg in story["segments"]
        },
        "choice_points": {
            cp["id"]: story_audio_chunks.paragraph_chunks((raw.get("choice_points") or {}).get(cp["id"], ""))
            for cp in story["choice_points"]
        },
        "choice_options": {
            cp["id"]: list((raw.get("choice_options") or {}).get(cp["id"], []))
            for cp in story["choice_points"]
        },
        "micro_interactions": {},
    }
    raw_micros = raw.get("micro_interactions") or {}
    for m in story.get("micro_interactions") or []:
        mid = m["id"]
        rm = raw_micros.get(mid) or {}
        wire["micro_interactions"][mid] = {
            "prompt": story_audio_chunks.paragraph_chunks(rm.get("prompt", "")),
            "options": [
                {
                    "spoken_sentence": opt.get("spoken_sentence", ""),
                    "match_keywords": list(opt.get("match_keywords") or []),
                    "label": opt.get("label", ""),
                    "reaction": story_audio_chunks.paragraph_chunks(opt.get("reaction", "")),
                }
                for opt in (rm.get("options") or [])
            ],
        }
    return wire


def expand_slot_paragraphs(
    story: dict[str, Any], wire: dict[str, Any]
) -> list[dict[str, Any]]:
    """Expand every translated paragraph containing a {slot} across ALL finite
    allowed_values so the native editor reads every finished sentence aloud."""
    raw_slots = story.get("slots") or {}
    if not raw_slots:
        return []
    slot_variants = wire.get("slot_variants") or {}
    slots_default = wire.get("slots") or {}
    out: list[dict[str, Any]] = []
    for seg in story["segments"]:
        sid = seg["id"]
        paras = (wire.get("segments") or {}).get(sid) or []
        for idx, para in enumerate(paras):
            tokens = story_audio_chunks.declared_slot_tokens(para, raw_slots)
            if not tokens:
                continue
            for token in tokens:
                allowed = raw_slots[token].get("allowed_values") or [raw_slots[token]["default"]]
                expanded: dict[str, str] = {}
                for val in allowed:
                    loc = (slot_variants.get(token) or {}).get(val) or slots_default.get(token, val)
                    expanded[val] = para.replace("{" + token + "}", loc)
                out.append(
                    {
                        "unit": sid,
                        "paragraph_index": idx,
                        "slot": token,
                        "template_paragraph": para,
                        "expanded_variants": expanded,
                    }
                )
    return out


# ---------------------------------------------------------------------------
# Hard Deterministic Validator
# ---------------------------------------------------------------------------

def _as_para_list(val: Any) -> list[str] | None:
    if isinstance(val, list) and all(isinstance(x, str) for x in val):
        return [x.strip() for x in val]
    if isinstance(val, str):
        return story_audio_chunks.paragraph_chunks(val)
    return None


def normalize_wire(wire: dict[str, Any], story: dict[str, Any]) -> dict[str, Any]:
    """Normalize minor LLM shape variations (e.g. string vs 1-item list) before validating."""
    out = json.loads(json.dumps(wire))
    out.setdefault("choice_points", {})
    out.setdefault("choice_options", {})
    out.setdefault("micro_interactions", {})
    out.setdefault("slots", {})
    out.setdefault("slot_variants", {})

    # Normalize paragraph lists
    for seg in story["segments"]:
        sid = seg["id"]
        if sid in out.get("segments", {}):
            pl = _as_para_list(out["segments"][sid])
            if pl is not None:
                out["segments"][sid] = pl
    for cp in story["choice_points"]:
        cid = cp["id"]
        if cid in out.get("choice_points", {}):
            pl = _as_para_list(out["choice_points"][cid])
            if pl is not None:
                out["choice_points"][cid] = pl
    for m in story.get("micro_interactions") or []:
        mid = m["id"]
        mi = (out.get("micro_interactions") or {}).get(mid)
        if isinstance(mi, dict):
            pl = _as_para_list(mi.get("prompt"))
            if pl is not None:
                mi["prompt"] = pl
            for opt in mi.get("options") or []:
                if isinstance(opt, dict):
                    rl = _as_para_list(opt.get("reaction"))
                    if rl is not None:
                        opt["reaction"] = rl

    # Keep slots[name] synced with slot_variants[name][default] when allowed_values exists
    for slot_name, slot_def in (story.get("slots") or {}).items():
        sv = (out.get("slot_variants") or {}).get(slot_name)
        if isinstance(sv, dict) and slot_def["default"] in sv and sv[slot_def["default"]]:
            out["slots"][slot_name] = sv[slot_def["default"]]
    return out


def validate_wire(story: dict[str, Any], wire: dict[str, Any]) -> list[str]:
    """Return list of structural errors; empty list means 100% valid."""
    errors: list[str] = []
    declared_slots = set(story.get("slots") or {})

    for key in ("title", "spine"):
        val = wire.get(key)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"missing or empty {key!r}")
        elif "*" in val:
            errors.append(f"{key!r} contains forbidden markdown '*'")

    # 1. Slots & slot_variants
    raw_slots = story.get("slots") or {}
    w_slots = wire.get("slots") if isinstance(wire.get("slots"), dict) else {}
    w_variants = wire.get("slot_variants") if isinstance(wire.get("slot_variants"), dict) else {}
    for slot_name, slot_def in raw_slots.items():
        if not isinstance(w_slots.get(slot_name), str) or not w_slots[slot_name].strip():
            errors.append(f"slots.{slot_name} missing or empty")
        allowed = slot_def.get("allowed_values") or []
        if allowed:
            sv = w_variants.get(slot_name)
            if not isinstance(sv, dict):
                errors.append(f"slot_variants.{slot_name} must be an object mapping {allowed}")
            else:
                for val in allowed:
                    if not isinstance(sv.get(val), str) or not sv[val].strip():
                        errors.append(f"slot_variants.{slot_name}[{val!r}] missing or empty")
                    elif "*" in sv[val]:
                        errors.append(f"slot_variants.{slot_name}[{val!r}] contains '*'")

    # 2. Segments: exact IDs, exact paragraph counts, exact {slot} indices
    w_segs = wire.get("segments") if isinstance(wire.get("segments"), dict) else {}
    en_seg_ids = [s["id"] for s in story["segments"]]
    if set(w_segs) != set(en_seg_ids):
        errors.append(f"segment keys mismatch: expected {en_seg_ids}, got {sorted(w_segs)}")
    for seg in story["segments"]:
        sid = seg["id"]
        en_paras = story_audio_chunks.paragraph_chunks(seg["text"])
        tr_paras = w_segs.get(sid)
        if not isinstance(tr_paras, list) or len(tr_paras) != len(en_paras):
            got = len(tr_paras) if isinstance(tr_paras, list) else type(tr_paras).__name__
            errors.append(f"segments.{sid}: expected {len(en_paras)} paragraph(s), got {got}")
            continue
        for idx, (ep, tp) in enumerate(zip(en_paras, tr_paras)):
            if not isinstance(tp, str) or not tp.strip():
                errors.append(f"segments.{sid}[{idx}] is empty")
                continue
            if "\n" in tp:
                errors.append(f"segments.{sid}[{idx}] contains embedded newline; keep one paragraph per array item")
            if "*" in tp:
                errors.append(f"segments.{sid}[{idx}] contains forbidden markdown '*'")
            en_toks = story_audio_chunks.declared_slot_tokens(ep, raw_slots)
            tr_toks = story_audio_chunks.declared_slot_tokens(tp, raw_slots)
            if set(en_toks) != set(tr_toks):
                errors.append(
                    f"segments.{sid}[{idx}]: slot tokens mismatch (English has {en_toks}, translation has {tr_toks})"
                )
            # Check for any stray/translated {braces} that aren't declared slots
            for m in re.finditer(r"\{([^}]+)\}", tp):
                if m.group(1) not in declared_slots:
                    errors.append(f"segments.{sid}[{idx}]: undeclared slot token {{{m.group(1)}}}")

    # 3. Choice points & options
    w_cps = wire.get("choice_points") if isinstance(wire.get("choice_points"), dict) else {}
    w_copts = wire.get("choice_options") if isinstance(wire.get("choice_options"), dict) else {}
    for cp in story["choice_points"]:
        cid = cp["id"]
        en_paras = story_audio_chunks.paragraph_chunks(cp["question"])
        tr_paras = w_cps.get(cid)
        if not isinstance(tr_paras, list) or len(tr_paras) != len(en_paras):
            got = len(tr_paras) if isinstance(tr_paras, list) else type(tr_paras).__name__
            errors.append(f"choice_points.{cid}: expected {len(en_paras)} paragraph(s), got {got}")
        else:
            for idx, tp in enumerate(tr_paras):
                if not tp.strip() or "\n" in tp or "*" in tp:
                    errors.append(f"choice_points.{cid}[{idx}] invalid (empty, newline, or '*')")
        opts = w_copts.get(cid)
        if not isinstance(opts, list) or len(opts) != len(cp["options"]):
            errors.append(f"choice_options.{cid}: expected {len(cp['options'])} options")
        else:
            for oi, opt in enumerate(opts):
                if not isinstance(opt, dict):
                    errors.append(f"choice_options.{cid}[{oi}] must be object")
                    continue
                for fk in ("say_word", "spoken_sentence", "label"):
                    if not isinstance(opt.get(fk), str) or not opt[fk].strip():
                        errors.append(f"choice_options.{cid}[{oi}].{fk} missing or empty")
                kws = opt.get("match_keywords")
                if not isinstance(kws, list) or not kws or not all(isinstance(k, str) and k.strip() for k in kws):
                    errors.append(f"choice_options.{cid}[{oi}].match_keywords must be non-empty list of strings")

    # 4. Micro-interactions
    w_micros = wire.get("micro_interactions") if isinstance(wire.get("micro_interactions"), dict) else {}
    for m in story.get("micro_interactions") or []:
        mid = m["id"]
        wm = w_micros.get(mid)
        if not isinstance(wm, dict):
            errors.append(f"micro_interactions.{mid} missing")
            continue
        en_pp = story_audio_chunks.paragraph_chunks(m["prompt"])
        tr_pp = wm.get("prompt")
        if not isinstance(tr_pp, list) or len(tr_pp) != len(en_pp):
            errors.append(f"micro_interactions.{mid}.prompt: expected {len(en_pp)} paragraph(s)")
        elif any((not p.strip() or "\n" in p or "*" in p) for p in tr_pp):
            errors.append(f"micro_interactions.{mid}.prompt contains empty/newline/'*'")
        w_opts = wm.get("options")
        if not isinstance(w_opts, list) or len(w_opts) != len(m["options"]):
            errors.append(f"micro_interactions.{mid}.options: expected {len(m['options'])} options")
            continue
        for oi, (eo, wo) in enumerate(zip(m["options"], w_opts)):
            if not isinstance(wo, dict):
                errors.append(f"micro_interactions.{mid}.options[{oi}] must be object")
                continue
            for fk in ("spoken_sentence", "label"):
                if not isinstance(wo.get(fk), str) or not wo[fk].strip():
                    errors.append(f"micro_interactions.{mid}.options[{oi}].{fk} missing or empty")
            kws = wo.get("match_keywords")
            if not isinstance(kws, list) or not kws or not all(isinstance(k, str) and k.strip() for k in kws):
                errors.append(f"micro_interactions.{mid}.options[{oi}].match_keywords must be non-empty list of strings")
            en_rp = story_audio_chunks.paragraph_chunks(eo["reaction"])
            tr_rp = wo.get("reaction")
            if not isinstance(tr_rp, list) or len(tr_rp) != len(en_rp):
                errors.append(f"micro_interactions.{mid}.options[{oi}].reaction: expected {len(en_rp)} paragraph(s)")
            elif any((not p.strip() or "\n" in p or "*" in p) for p in tr_rp):
                errors.append(f"micro_interactions.{mid}.options[{oi}].reaction invalid (empty/newline/'*')")

    return errors


def wire_to_narration(
    story: dict[str, Any],
    wire: dict[str, Any],
    translator_note: str,
    revision_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert validated paragraph-array wire format into on-disk story['narration'][lang]."""
    raw_slots = story.get("slots") or {}
    slot_variants = wire.get("slot_variants") or {}
    segments = {
        seg["id"]: "\n\n".join(wire["segments"][seg["id"]])
        for seg in story["segments"]
    }
    choice_points = {
        cp["id"]: "\n\n".join(wire["choice_points"][cp["id"]])
        for cp in story["choice_points"]
    }
    choice_options = {
        cp["id"]: wire["choice_options"][cp["id"]]
        for cp in story["choice_points"]
    }
    micro_interactions: dict[str, Any] = {}
    for m in story.get("micro_interactions") or []:
        mid = m["id"]
        wm = wire["micro_interactions"][mid]
        micro_interactions[mid] = {
            "prompt": "\n\n".join(wm["prompt"]),
            "options": [
                {
                    "spoken_sentence": opt["spoken_sentence"],
                    "match_keywords": opt["match_keywords"],
                    "label": opt["label"],
                    "reaction": "\n\n".join(opt["reaction"]),
                }
                for opt in wm["options"]
            ],
        }

    # Deterministically rebuild callback_sentences from the validated prose & slot_variants
    callback_sentences: list[dict[str, Any]] = []
    for seg in story["segments"]:
        sid = seg["id"]
        for para in wire["segments"][sid]:
            for token in story_audio_chunks.declared_slot_tokens(para, raw_slots):
                allowed = raw_slots[token].get("allowed_values") or []
                if not allowed:
                    continue
                sv = slot_variants.get(token) or {}
                callback_sentences.append(
                    {
                        "segment_id": sid,
                        "slot": token,
                        "template": para,
                        "variants": {
                            val: para.replace("{" + token + "}", sv[val])
                            for val in allowed
                        },
                    }
                )

    out: dict[str, Any] = {
        "title": wire["title"].strip(),
        "spine": wire["spine"].strip(),
        "slots": dict(wire.get("slots") or {}),
        "slot_variants": {k: dict(v) for k, v in slot_variants.items()},
        "segments": segments,
        "choice_points": choice_points,
        "choice_options": choice_options,
        "micro_interactions": micro_interactions,
        "callback_sentences": callback_sentences,
        "translator": translator_note,
    }
    if revision_meta:
        out["revision_meta"] = revision_meta
    return out


# ---------------------------------------------------------------------------
# Prompts (Stage 1: Translate, Stage 2: Native Editorial Revision, Repair)
# ---------------------------------------------------------------------------

def _glossary_text(lang_cfg: dict[str, Any]) -> str:
    names = lang_cfg.get("character_names") or {}
    if not names:
        return "(none)"
    return "\n".join(f"  - {en} -> {tr}" for en, tr in names.items())


def _rules_text(lang_cfg: dict[str, Any]) -> str:
    rules = lang_cfg.get("style_rules") or []
    return "\n".join(f"{i + 1}. {rule}" for i, rule in enumerate(rules))


def build_translate_prompts(
    story: dict[str, Any], lang: str, lang_cfg: dict[str, Any]
) -> tuple[str, str]:
    src = story_source_wire(story)
    system_prompt = f"""You are an award-winning children's picture-book translator into {lang_cfg['name']}.
Register: {lang_cfg['register']}.

You translate interactive children's read-aloud stories so they sound as if they were originally written in {lang_cfg['name']} by a beloved children's author — never literal, never stiff, never translationese.

LANGUAGE STYLE RULES (OBEY EVERY RULE):
{_rules_text(lang_cfg)}

CANONICAL CHARACTER NAMES (use consistently whenever these characters appear):
{_glossary_text(lang_cfg)}

HARD STRUCTURAL CONTRACT (MUST BE 100% EXACT):
1. Return ONLY a valid JSON object matching the exact output schema below.
2. Every segment, choice_point, micro_interaction.prompt, and micro_interaction.options[*].reaction is a JSON array of paragraph strings. You MUST preserve the EXACT SAME number of paragraphs in every single array as the English source. Never merge or split paragraphs, and never put newline characters inside any array item.
3. Preserve every declared {{slot_name}} placeholder verbatim (exact ASCII name inside curly braces) in the EXACT SAME paragraph index where it appears in English. NEVER translate the placeholder name inside {{...}}.
4. For every slot with allowed_values, provide natural localized strings in slot_variants[slot_name][canonical_english_value] (keeping the English allowed_values as the JSON keys!) and set slots[slot_name] to slot_variants[slot_name][default]. Design the surrounding sentence AND both slot_variants together so BOTH substituted sentences sound 100% native when read aloud!
5. Never use markdown emphasis asterisks (*).

OUTPUT JSON SCHEMA:
{{
  "title": "...",
  "spine": "...",
  "slots": {{"<slot_name>": "<localized default>"}},
  "slot_variants": {{"<slot_name>": {{"<english_allowed_val_0>": "<localized_0>", "<english_allowed_val_1>": "<localized_1>"}}}},
  "segments": {{"s1": ["para0", "para1", ...], ...}},
  "choice_points": {{"c1": ["question para0", ...]}},
  "choice_options": {{"c1": [{{"say_word": "...", "spoken_sentence": "...", "match_keywords": ["..."], "label": "..."}}]}},
  "micro_interactions": {{
    "m1": {{
      "prompt": ["prompt para0", ...],
      "options": [
        {{"spoken_sentence": "...", "match_keywords": ["..."], "label": "...", "reaction": ["reaction para0", ...]}}
      ]
    }}
  }}
}}"""

    user_prompt = (
        f"Translate this ages {story['age_band']} story into {lang_cfg['name']} (`{lang}`).\n\n"
        f"ENGLISH SOURCE:\n{json.dumps(src, ensure_ascii=False, indent=2)}"
    )
    return system_prompt, user_prompt


def build_revise_prompts(
    story: dict[str, Any],
    draft_wire: dict[str, Any],
    lang: str,
    lang_cfg: dict[str, Any],
) -> tuple[str, str]:
    src = story_source_wire(story)
    expanded = expand_slot_paragraphs(story, draft_wire)

    system_prompt = f"""You are a senior native {lang_cfg['name']} children's picture-book editor and read-aloud director.
Register: {lang_cfg['register']}.

Your job is to perform a thorough, ruthless native-idiom revision pass on a draft translation of a children's read-aloud story (ages {story['age_band']}). Read EVERY single sentence out loud in your head as a parent reading to a {story['age_band']}-year-old child!

WHAT YOU MUST HUNT FOR AND FIX:
{_rules_text(lang_cfg)}

CANONICAL CHARACTER NAMES (keep consistent):
{_glossary_text(lang_cfg)}

SPECIAL ATTENTION CHECKLIST:
- Check EVERY quantifier / classifier / measure word (e.g. Chinese 量词) — replace generic or unnatural classifiers with the exact idiomatic word a native children's author uses.
- Check EVERY sentence structure — eliminate English syntax calques, awkward passive/relative clauses, stacked modifiers, repeated adjectives/adverbs in the same clause, and redundant pronouns.
- Check EVERY expanded {{slot}} callback sentence in EXPANDED_SLOT_SENTENCES_TO_CHECK — read BOTH variant A and variant B aloud! If EITHER variant has an unnatural verb-object pairing, doubled word, bad classifier, or broken gender/number agreement, fix the template paragraph AND/OR slot_variants (and update the corresponding micro_interaction prompt/options/reactions so wording stays 100% consistent!).
- Check micro_interaction prompts, spoken_sentence options, labels, reactions, and choice questions — make them sound warm, lively, and natural for a child to hear and repeat aloud.
- Keep faithful to the story's plot, facts, science concepts, emotional beats, and tone — polish naturalness without inventing plot events or dropping science facts.

HARD STRUCTURAL CONTRACT (MUST BE 100% EXACT):
1. Return ONLY a valid JSON object with two top-level keys: "issues" and "revised".
2. "issues" is a concise list of the concrete edits you made (keep each item brief — do NOT repeat whole paragraphs in before/after):
   {{"where": "s2[1]", "category": "quantifier|wording|syntax|slot_grammar|age_register|rhythm|accuracy", "why": "one-line reason"}}
3. "revised" MUST have the exact same schema as DRAFT_TRANSLATION:
   - Exact same segment/choice/micro keys.
   - Exact same paragraph array lengths everywhere (never merge/split paragraphs, never embed newlines inside array items).
   - Exact same {{slot_name}} ASCII placeholders in the exact same paragraph indices.
   - Exact same canonical English keys inside slot_variants[slot_name].
   - Zero markdown asterisks (*).

OUTPUT JSON SHAPE:
{{
  "issues": [ ... ],
  "revised": {{
    "title": "...",
    "spine": "...",
    "slots": {{ ... }},
    "slot_variants": {{ ... }},
    "segments": {{ ... }},
    "choice_points": {{ ... }},
    "choice_options": {{ ... }},
    "micro_interactions": {{ ... }}
  }}
}}"""

    user_prompt = (
        f"Revise this `{lang}` draft translation for ages {story['age_band']}.\n\n"
        f"ENGLISH_SOURCE:\n{json.dumps(src, ensure_ascii=False, indent=2)}\n\n"
        f"DRAFT_TRANSLATION:\n{json.dumps(draft_wire, ensure_ascii=False, indent=2)}\n\n"
        f"EXPANDED_SLOT_SENTENCES_TO_CHECK:\n{json.dumps(expanded, ensure_ascii=False, indent=2)}"
    )
    return system_prompt, user_prompt


def build_repair_prompts(
    bad_wire: dict[str, Any], errors: list[str], story: dict[str, Any]
) -> tuple[str, str]:
    src = story_source_wire(story)
    system_prompt = (
        "You are fixing structural JSON schema errors in a story translation. "
        "Keep the prose wording intact; fix ONLY the listed structural errors. "
        "Return ONLY the repaired JSON object (same shape as BAD_TRANSLATION)."
    )
    user_prompt = (
        "Fix these exact validation errors:\n"
        + "\n".join(f"- {e}" for e in errors)
        + f"\n\nENGLISH_STRUCTURE_REFERENCE (exact paragraph counts & slots):\n"
        + json.dumps(src, ensure_ascii=False, indent=2)
        + f"\n\nBAD_TRANSLATION:\n{json.dumps(bad_wire, ensure_ascii=False, indent=2)}"
    )
    return system_prompt, user_prompt


# ---------------------------------------------------------------------------
# Review Report Writer
# ---------------------------------------------------------------------------

def write_review_report(
    story: dict[str, Any],
    lang: str,
    before_wire: dict[str, Any] | None,
    after_wire: dict[str, Any],
    issues: list[dict[str, Any]],
    translate_model: str | None,
    revise_model: str | None,
) -> Path:
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    short_id = story["id"].rsplit(".", 1)[-1]
    out_path = REVIEW_DIR / f"{short_id}_{lang}.md"

    lines: list[str] = [
        f"# Translation Revision Review: `{story['id']}` (`{lang}`)",
        "",
        f"- **English title**: {story['title']} (ages `{story['age_band']}`)",
        f"- **Translated title**: {after_wire['title']}"
        + (f" *(was: {before_wire['title']})*" if before_wire and before_wire["title"] != after_wire["title"] else ""),
        f"- **Translate model**: `{translate_model or 'existing draft'}`",
        f"- **Revise model**: `{revise_model or 'none'}`",
        f"- **Issues fixed**: {len(issues)}",
        "",
    ]

    # Expanded slot variants before vs after
    after_exp = expand_slot_paragraphs(story, after_wire)
    if after_exp:
        before_exp_map = {
            (e["unit"], e["paragraph_index"], e["slot"]): e
            for e in (expand_slot_paragraphs(story, before_wire) if before_wire else [])
        }
        lines.append("## Expanded `{slot}` Callback Sentences (Read Both Variants Aloud)")
        lines.append("")
        for e in after_exp:
            key = (e["unit"], e["paragraph_index"], e["slot"])
            be = before_exp_map.get(key)
            lines.append(f"### `{e['unit']}[{e['paragraph_index']}]` (`{{{e['slot']}}}`)")
            lines.append(f"- **Template**: {e['template_paragraph']}")
            if be and be["template_paragraph"] != e["template_paragraph"]:
                lines.append(f"- **Before template**: {be['template_paragraph']}")
            for val, sent in e["expanded_variants"].items():
                lines.append(f"- **`{val}`**: {sent}")
                if be and be["expanded_variants"].get(val) != sent:
                    lines.append(f"  - *was*: {be['expanded_variants'].get(val)}")
            lines.append("")

    if issues:
        lines.append("## Editorial Issues Fixed")
        lines.append("")
        for idx, item in enumerate(issues, 1):
            where = item.get("where", "?")
            cat = item.get("category", "?")
            why = item.get("why", "")
            before = item.get("before", "")
            after = item.get("after", "")
            lines.append(f"{idx}. **`{where}`** (`{cat}`): {why}")
            if before:
                lines.append(f"   - Before: {before}")
            if after:
                lines.append(f"   - After:  {after}")
        lines.append("")

    if before_wire:
        lines.append("## Paragraph Diffs (Changed Units Only)")
        lines.append("")
        changed = 0
        for seg in story["segments"]:
            sid = seg["id"]
            bp = before_wire["segments"].get(sid, [])
            ap = after_wire["segments"].get(sid, [])
            for idx, (b, a) in enumerate(zip(bp, ap)):
                if b != a:
                    changed += 1
                    lines.append(f"- **`{sid}[{idx}]`**")
                    lines.append(f"  - Before: {b}")
                    lines.append(f"  - After:  {a}")
        for cp in story["choice_points"]:
            cid = cp["id"]
            bp = before_wire["choice_points"].get(cid, [])
            ap = after_wire["choice_points"].get(cid, [])
            if bp != ap:
                changed += 1
                lines.append(f"- **`{cid}`**")
                lines.append(f"  - Before: {' / '.join(bp)}")
                lines.append(f"  - After:  {' / '.join(ap)}")
        for m in story.get("micro_interactions") or []:
            mid = m["id"]
            bm = before_wire["micro_interactions"].get(mid, {})
            am = after_wire["micro_interactions"].get(mid, {})
            if bm.get("prompt") != am.get("prompt"):
                changed += 1
                lines.append(f"- **`{mid}_prompt`**")
                lines.append(f"  - Before: {' / '.join(bm.get('prompt') or [])}")
                lines.append(f"  - After:  {' / '.join(am.get('prompt') or [])}")
            for oi, (bo, ao) in enumerate(zip(bm.get("options") or [], am.get("options") or [])):
                if bo != ao:
                    changed += 1
                    lines.append(f"- **`{mid}_opt{oi}`**")
                    lines.append(f"  - Before: `{bo.get('spoken_sentence')}` | {bo.get('reaction')}")
                    lines.append(f"  - After:  `{ao.get('spoken_sentence')}` | {ao.get('reaction')}")
        if changed == 0:
            lines.append("*(No text changes from previous draft.)*")
        lines.append("")

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


# ---------------------------------------------------------------------------
# Main Orchestration
# ---------------------------------------------------------------------------

def run_with_validation(
    story: dict[str, Any],
    candidates: list[dict[str, str]],
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    defaults: dict[str, Any],
    expect_revision_envelope: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    raw, used_model = call_with_fallbacks(
        candidates, system_prompt, user_prompt, temperature, defaults
    )
    if expect_revision_envelope:
        if "revised" not in raw or not isinstance(raw["revised"], dict):
            raise RuntimeError(f"{used_model} revision response missing 'revised' object")
        issues = raw.get("issues") if isinstance(raw.get("issues"), list) else []
        wire = normalize_wire(raw["revised"], story)
    else:
        issues = []
        wire = normalize_wire(raw, story)

    max_repairs = int(defaults.get("max_repair_attempts", 2))
    for attempt in range(1, max_repairs + 1):
        errors = validate_wire(story, wire)
        if not errors:
            return wire, issues, used_model
        print(f"    ! {len(errors)} structural error(s) from {used_model}; repair pass {attempt}/{max_repairs}:")
        for err in errors[:6]:
            print(f"      - {err}")
        r_sys, r_usr = build_repair_prompts(wire, errors, story)
        repaired_raw, used_model = call_with_fallbacks(
            candidates, r_sys, r_usr, 0.1, defaults
        )
        wire = normalize_wire(repaired_raw, story)

    final_errors = validate_wire(story, wire)
    if final_errors:
        raise RuntimeError(
            f"translation failed structural validation for {story['id']}:\n  - "
            + "\n  - ".join(final_errors)
        )
    return wire, issues, used_model


def find_story_files(substrings: list[str]) -> list[tuple[Path, dict[str, Any]]]:
    found: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(bse.STORIES_DIR.glob("*.json")):
        story = json.loads(path.read_text(encoding="utf-8"))
        if any(sub in story["id"] for sub in substrings):
            found.append((path, story))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lang", required=True, metavar="CODE",
                        help="target language code from translation_config.json (e.g. zh, hi, es)")
    parser.add_argument("--stories", nargs="+", required=True, metavar="ID_SUBSTRING",
                        help="story id substrings to translate/revise")
    parser.add_argument("--revise-only", action="store_true",
                        help="skip Stage 1; run Stage 2 native editorial revision on existing narration[lang]")
    parser.add_argument("--no-revise", action="store_true",
                        help="debug only: skip Stage 2 revision pass")
    parser.add_argument("--force", action="store_true",
                        help="re-translate even if story already has narration[lang]")
    parser.add_argument("--dry-run", action="store_true",
                        help="run translate/revise and write review diff report without modifying story JSONs")
    parser.add_argument("--translate-provider", choices=VALID_PROVIDERS)
    parser.add_argument("--translate-model")
    parser.add_argument("--revise-provider", choices=VALID_PROVIDERS)
    parser.add_argument("--revise-model")
    args = parser.parse_args()

    cfg = load_config()
    defaults = cfg.get("defaults") or {}
    languages = cfg.get("languages") or {}
    if args.lang not in languages:
        raise SystemExit(
            f"language {args.lang!r} not configured in {CONFIG_PATH.name} "
            f"(available: {', '.join(sorted(languages))})"
        )
    lang_cfg = languages[args.lang]

    translate_cands = build_candidates(
        lang_cfg["translate"], args.translate_provider, args.translate_model
    )
    revise_cands = build_candidates(
        lang_cfg["revise"], args.revise_provider, args.revise_model
    )

    matches = find_story_files(args.stories)
    if not matches:
        raise SystemExit(f"no story ids match {args.stories}")

    print(f"Language: {args.lang} ({lang_cfg['name']})")
    print(f"Stories:  {len(matches)}")
    if not args.revise_only:
        print(f"Stage 1 (translate): {translate_cands[0]['provider']}/{translate_cands[0]['model']}")
    if not args.no_revise:
        print(f"Stage 2 (revise):    {revise_cands[0]['provider']}/{revise_cands[0]['model']}")
    if args.dry_run:
        print("(dry-run: story JSON files will NOT be modified; review diffs will be written)")
    print()

    for path, story in matches:
        sid = story["id"]
        short_id = sid.rsplit(".", 1)[-1]
        existing = (story.get("narration") or {}).get(args.lang)

        if not args.revise_only and not args.force and existing and existing.get("revision_meta"):
            print(f"SKIP {short_id}: already translated & revised for '{args.lang}' (pass --force or --revise-only)")
            continue

        print(f"=== {sid} (ages {story['age_band']}) ===")
        started = time.monotonic()
        translate_used: str | None = None
        revise_used: str | None = None
        issues: list[dict[str, Any]] = []

        if args.revise_only:
            before_wire = existing_narration_to_wire(story, args.lang)
            draft_wire = before_wire
            print("  [1/2] Loaded existing draft for revision")
        else:
            before_wire = existing_narration_to_wire(story, args.lang) if existing else None
            print("  [1/2] Translating...")
            t_sys, t_usr = build_translate_prompts(story, args.lang, lang_cfg)
            draft_wire, _, translate_used = run_with_validation(
                story,
                translate_cands,
                t_sys,
                t_usr,
                float(defaults.get("translate_temperature", 0.4)),
                defaults,
                expect_revision_envelope=False,
            )
            print(f"        translated via {translate_used} ({time.monotonic() - started:.1f}s)")

        if args.no_revise:
            final_wire = draft_wire
        else:
            r_start = time.monotonic()
            print("  [2/2] Running native editorial revision pass...")
            r_sys, r_usr = build_revise_prompts(story, draft_wire, args.lang, lang_cfg)
            final_wire, issues, revise_used = run_with_validation(
                story,
                revise_cands,
                r_sys,
                r_usr,
                float(defaults.get("revise_temperature", 0.25)),
                defaults,
                expect_revision_envelope=True,
            )
            cats: dict[str, int] = {}
            for item in issues:
                c = str(item.get("category") or "other")
                cats[c] = cats.get(c, 0) + 1
            cat_str = ", ".join(f"{k}={v}" for k, v in sorted(cats.items())) or "none"
            print(
                f"        revised via {revise_used} in {time.monotonic() - r_start:.1f}s "
                f"({len(issues)} fix(es): {cat_str})"
            )

        report_path = write_review_report(
            story, args.lang, before_wire, final_wire, issues, translate_used, revise_used
        )
        print(f"  review diff -> {report_path.relative_to(REPO_ROOT)}")

        if not args.dry_run:
            today = date.today().isoformat()
            prev_translator = (existing or {}).get("translator") if args.revise_only else None
            translator_note = (
                f"translate={translate_used or 'existing'}, revise={revise_used or 'none'}, "
                f"date={today}, fixes={len(issues)}"
            )
            if prev_translator and args.revise_only:
                translator_note = f"{translator_note} (prior: {prev_translator[:120]})"
            revision_meta = {
                "date": today,
                "translate_model": translate_used or "existing",
                "revise_model": revise_used,
                "issues_fixed": len(issues),
            }
            narration = dict(story.get("narration") or {})
            narration[args.lang] = wire_to_narration(
                story, final_wire, translator_note, revision_meta
            )
            story["narration"] = narration
            path.write_text(
                json.dumps(story, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            print(f"  updated -> {path.relative_to(REPO_ROOT)}")
        print()

    if not args.dry_run:
        print("Next: inspect the review diffs, run `python scripts/build_story_explorer.py --check`, "
              f"and regenerate affected audio with `--lang {args.lang} --force`.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
