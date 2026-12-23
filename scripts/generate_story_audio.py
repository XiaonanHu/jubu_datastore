"""Batch-generate per-segment narration mp3s for pilot stories via Cartesia.

Run from the repo root (same rules as the other scripts — plain
`python scripts/generate_story_audio.py`, never `python -m`, never
PYTHONPATH=.). Needs CARTESIA_API_KEY: from the environment if exported,
otherwise read from the sibling jubu_backend repo's .env.local / .env
(same variable jubu_backend uses; the minimal /tts/bytes client below
follows jubu_backend/speech_services/text_to_speech/providers/
cartesia_tts.py). NEVER hardcode the key in this file — it is tracked
by git.

Unit of audio = one paragraph chunk of one segment (see
story_audio_chunks.py). Every chunk is generated with slot DEFAULTS
substituted; chunks that contain a slot are re-voiced live at read time
with the child's chosen name (buju_website/api/pilot-name-audio.js), and
the default-value mp3 generated here is their fallback.

Voice per story = the story's `teller` mapped through
story_definitions/audio_voices.json. Audition voices before any batch run:

    python scripts/generate_story_audio.py --audition <voice_id> [<voice_id>…]
        one short sample per (teller, candidate voice) into
        story_definitions/preview/audio_auditions/ — listen, then put the
        winners into audio_voices.json.

    python scripts/generate_story_audio.py --stories mars.age5to6 bees
        voice only stories whose id contains one of the given substrings.

    python scripts/generate_story_audio.py --all
        voice the whole library. Deliberately a separate flag: do NOT run
        this before voice samples are approved (cost + story churn).

Idempotent: existing mp3s are skipped (--force regenerates). Every run
logs characters sent to Cartesia, the cost driver.

Outputs:
    <site_audio_dir>/<story_id>/<segment_or_choice_id>_<chunk_index>.mp3
        default: story_definitions/preview/pilot_audio (local review copies;
        --upload rsyncs them to the private gs://buju-pilot-audio bucket the
        site serves from — listen BEFORE uploading, that's the QA gate)
    story_definitions/audio_manifest.json
        {story_id: {voice_id, model_id, segments: {seg_id: [
            {"i": 0, "file": "s1_00.mp3", "has_slot": false, "chars": 123}]}}}
        merged across runs; build_pilot_site.py stamps it into stories.json.
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import requests

import build_story_explorer as bse  # same directory; reuse loader + validator
import story_audio_chunks

REPO_ROOT = Path(__file__).resolve().parent.parent
VOICE_CONFIG_PATH = REPO_ROOT / "story_definitions" / "audio_voices.json"
MANIFEST_PATH = REPO_ROOT / "story_definitions" / "audio_manifest.json"
AUDITION_DIR = REPO_ROOT / "story_definitions" / "preview" / "audio_auditions"
DIAGNOSE_DIR = REPO_ROOT / "story_definitions" / "preview" / "audio_diagnose"
# Local clips land here for review-by-ear, then --upload rsyncs them to the
# private GCS bucket the site serves from (api/pilot-audio.js signs URLs).
# Deliberately NOT inside buju_website anymore, so mp3s can't sneak into
# that repo's git history.
DEFAULT_SITE_AUDIO_DIR = REPO_ROOT / "story_definitions" / "preview" / "pilot_audio"
DEFAULT_AUDIO_BUCKET = "buju-pilot-audio"  # override with BUJU_PILOT_AUDIO_BUCKET

CARTESIA_TTS_BYTES_URL = "https://api.cartesia.ai/tts/bytes"
# Must match the Cartesia-Version jubu_backend pins (see cartesia_tts.py).
CARTESIA_API_VERSION = "2026-03-01"
OPENROUTER_SPEECH_URL = "https://openrouter.ai/api/v1/audio/speech"
TTS_PROVIDER_CARTESIA = "cartesia"
TTS_PROVIDER_OPENROUTER = "openrouter"
TTS_PROVIDER_VERTEX_GEMINI = "vertex_gemini_tts"
VALID_TTS_PROVIDERS = (
    TTS_PROVIDER_CARTESIA,
    TTS_PROVIDER_OPENROUTER,
    TTS_PROVIDER_VERTEX_GEMINI,
)
VERTEX_TTS_LOCATION = "global"
VERTEX_TTS_TIMEOUT_SECONDS = 120
VERTEX_TTS_RETRY_ATTEMPTS = 6
# OpenRouter Seed TTS 3.0 HTTP call timeout & retry policy (structural defaults
# matching CartesiaBatchClient; transient 429/5xx should not abort a batch).
OPENROUTER_REQUEST_TIMEOUT_SECONDS = 120
OPENROUTER_RETRY_ATTEMPTS = 4
OPENROUTER_INITIAL_RETRY_DELAY_SECONDS = 2.0
# Speech-only clips for phone playback: mp3 keeps files ~10x smaller than
# wav; 44.1 kHz / 96 kbps is transparent for a single voice.
DEFAULT_MP3_BIT_RATE = 128000  # override with "mp3_bit_rate" in audio_voices.json
WAV_OUTPUT_FORMAT = {"container": "wav", "encoding": "pcm_s16le", "sample_rate": 44100}


def mp3_format(bit_rate: int) -> dict[str, Any]:
    return {"container": "mp3", "sample_rate": 44100, "bit_rate": int(bit_rate)}
# How many paragraphs of a story's opening segment an audition sample uses —
# enough to judge a voice, short enough to stay cheap across candidates.
# A 128kbps mp3 of ordinary narration runs about this many bytes per
# character of transcript. Measured over 929 clips of 300+ characters, the
# spread is tight — everything healthy sits inside 1.5x. Well past that means
# the model welded silence onto the end: the listener hears the sentence stop
# and then nothing until the clip finally runs out. Twice in 6841 clips, and
# both times the story simply went quiet on whoever was listening.
# Measured per band over 2376 clips of 200+ characters: medians land between
# 806 and 970 bytes/char and every band's p95 is within 1.15x of its own
# median. The 3-4 band sits highest only because it reads at speed 0.92, which
# is why the expectation below divides by speed rather than hard-coding a band
# table. The worst HEALTHY clip in the library is 1.7x; the two broken ones are
# 2.5x and 2.8x. 1.8 sits in that gap.
# Per LANGUAGE, because the ratio is really "how much speech does one
# character of this script carry". Devanagari packs a syllable into fewer
# characters than English does, so Hindi legitimately runs ~1.5x more bytes
# per character (measured: en median 822 over 2376 clips, hi 1218 over 155).
# Using the English figure for Hindi flags healthy clips as broken.
# A language with no entry here is NOT checked — a false alarm on every clip
# of a new language would train you to ignore this warning, which is worse
# than not having it. Add a language once you have a few hundred clips to
# take a median from.
EXPECTED_BYTES_PER_CHAR = {
    "en": 1050,
    "es": 1150,
    "bg": 1250,
    "hi": 1350,
    "ja": 3100,
    "zh": 3500,
}
SILENT_TAIL_RATIO = 1.8
# Short clips carry proportionally more mp3 header, so the ratio is only
# meaningful once there is real speech in the file.
SILENT_TAIL_MIN_CHARS = 200

AUDITION_PARAGRAPH_COUNT = 2
# Cap the sample so every candidate is judged on a comparable amount of
# speech (some story openings are one line, others are six).
AUDITION_MAX_CHARS = 700


def load_voice_config() -> dict[str, Any]:
    if not VOICE_CONFIG_PATH.is_file():
        raise SystemExit(f"missing voice config: {VOICE_CONFIG_PATH}")
    with open(VOICE_CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def voice_for_story(
    story: dict[str, Any], voice_config: dict[str, Any], lang: str = "en"
) -> dict[str, Any]:
    """Resolve the full delivery settings for one story.

    Voice + speed come from the story's `teller`; the emotion that makes
    delivery animated comes from its `tone.dominant` (a per-teller
    "emotion" key wins if set). Sentence pacing is global unless the teller
    overrides it.
    """
    teller = story.get("teller")
    teller_voices = voice_config["tellers"]
    if teller not in teller_voices:
        raise SystemExit(
            f"story {story['id']} has teller '{teller}' with no entry in "
            f"{VOICE_CONFIG_PATH.name} — add one before generating"
        )
    teller_voice = teller_voices[teller]
    band_settings = (voice_config.get("age_bands") or {}).get(story.get("age_band"), {})
    lang_settings = (voice_config.get("languages") or {}).get(lang, {})
    if lang != "en" and not lang_settings:
        raise SystemExit(
            f"no voice configured for language '{lang}' — add it under "
            f"`languages` in {VOICE_CONFIG_PATH.name}"
        )

    band_lang_settings = (band_settings.get("languages") or {}).get(lang, {})

    def resolve(key: str, fallback: Any) -> Any:
        # Most specific first: "for THIS band, in THIS language, use this
        # voice." That is the only place a 12-year-old's English narrator can
        # differ from a 4-year-old's, because the plain `languages` layer
        # below would otherwise shadow every band override for English.
        if key in band_lang_settings:
            return band_lang_settings[key]
        # Language next, for voice: teller is about WHO is telling the story,
        # not what language they speak, so a Hindi narration uses the Hindi
        # voice whatever the teller says. Pace still resolves by band.
        if key in lang_settings:
            return lang_settings[key]
        # Age band next: "for the little ones, read it like THIS" is the more
        # specific intent than "this kind of teller sounds like this".
        if key in band_settings:
            return band_settings[key]
        if key in teller_voice:
            return teller_voice[key]
        return voice_config.get(key, fallback)

    tone = (story.get("tone") or {}).get("dominant")
    emotion = None
    if voice_config.get("emotions_enabled", True):
        emotion = resolve("emotion", None) or (
            voice_config.get("tone_emotions") or {}
        ).get(tone)
    provider = str(resolve("provider", TTS_PROVIDER_CARTESIA))
    if provider not in VALID_TTS_PROVIDERS:
        raise SystemExit(
            f"unsupported TTS provider {provider!r} in {VOICE_CONFIG_PATH.name} "
            f"(expected one of {', '.join(VALID_TTS_PROVIDERS)})"
        )
    return {
        "provider": provider,
        "model_id": resolve("model_id", voice_config["model_id"]),
        "voice_id": resolve("voice_id", None),
        "speed": float(resolve("speed", 1.0)),
        "emotion": emotion,
        "style_prompt": resolve("style_prompt", None),
        "sentence_pause_ms": int(resolve("sentence_pause_ms", 0)),
        # Short-sentence rule (see story_audio_chunks.to_transcript): a
        # sentence under short_sentence_chars gets short_sentence_pause_ms
        # instead of the full pause. 0 / None = off, the pre-2026-09 behaviour.
        "short_sentence_chars": int(resolve("short_sentence_chars", 0)),
        "short_sentence_pause_ms": (
            None if resolve("short_sentence_pause_ms", None) is None
            else int(resolve("short_sentence_pause_ms", None))
        ),
    }


# Delivery settings baked into every clip. When these change, existing mp3s
# are stale and must be regenerated with --force — the script says so
# rather than silently leaving a half-updated library.
BAKED_IN_SETTINGS = (
    "provider", "voice_id", "model_id", "speed", "emotion", "style_prompt",
    "sentence_pause_ms", "mp3_bit_rate", "short_sentence_chars",
    "short_sentence_pause_ms",
)


def settings_drift(manifest_entry: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """Names of baked-in settings that differ from the clips on disk."""
    def norm(key: str, value: Any) -> Any:
        # Manifest entries created before multi-provider support implicitly
        # used Cartesia.
        if key == "provider" and not value:
            return TTS_PROVIDER_CARTESIA
        # The short-sentence keys did not exist before 2026-09: a manifest
        # entry without them means "off", the same as 0 / None now.
        if key.startswith("short_sentence") and not value:
            return None
        return value

    return [
        key
        for key in BAKED_IN_SETTINGS
        if norm(key, manifest_entry.get(key)) != norm(key, current.get(key))
    ]


# Where to look for TTS API keys when not exported: the sibling backend repo's
# env files (keys already live there; keeping them in ONE place means they can
# never leak into this repo's git history).
BACKEND_ENV_FILES = [
    REPO_ROOT.parent / "jubu_backend" / ".env.local",
    REPO_ROOT.parent / "jubu_backend" / ".env",
]


def resolve_backend_api_key(env_var_name: str) -> str:
    api_key = os.getenv(env_var_name)
    if api_key:
        return api_key
    for env_file in BACKEND_ENV_FILES:
        if not env_file.is_file():
            continue
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith(f"{env_var_name}="):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
                if value:
                    print(f"using {env_var_name} from {env_file}")
                    return value
    raise SystemExit(
        f"{env_var_name} not found: export it, or keep it in "
        f"{BACKEND_ENV_FILES[0]} / {BACKEND_ENV_FILES[1]} (do NOT hardcode "
        "it in this script — this file is tracked by git)."
    )


def resolve_cartesia_api_key() -> str:
    return resolve_backend_api_key("CARTESIA_API_KEY")


def _looks_like_mp3(audio: bytes) -> bool:
    """True when bytes begin with an ID3 tag or an MPEG frame sync header."""
    if len(audio) < 4:
        return False
    if audio[:3] == b"ID3":
        return True
    return audio[0] == 0xFF and (audio[1] & 0xE0) == 0xE0


def _encode_audio_to_mp3(
    raw_audio: bytes,
    bit_rate: int = DEFAULT_MP3_BIT_RATE,
    atempo: float = 1.0,
    input_ext: str = ".wav",
    pcm_rate: int | None = None,
) -> bytes:
    """Encode WAV/PCM audio to 44.1 kHz MP3 via ffmpeg (optionally adjusting tempo)."""
    kbps = max(64, int(bit_rate) // 1000)
    with tempfile.NamedTemporaryFile(suffix=input_ext) as fin, tempfile.NamedTemporaryFile(suffix=".mp3") as fout:
        fin.write(raw_audio)
        fin.flush()
        cmd = ["ffmpeg", "-y", "-loglevel", "error"]
        if pcm_rate:
            cmd += ["-f", "s16le", "-ar", str(pcm_rate), "-ac", "1"]
        cmd += ["-i", fin.name]
        if abs(atempo - 1.0) > 1e-4:
            # Clamp to ffmpeg atempo valid range [0.5, 2.0]
            clamped = max(0.5, min(2.0, float(atempo)))
            cmd += ["-filter:a", f"atempo={clamped:.4f}"]
        cmd += ["-ar", "44100", "-b:a", f"{kbps}k", fout.name]
        subprocess.run(cmd, check=True)
        return Path(fout.name).read_bytes()


def _concat_mp3_chunks(chunks: list[bytes], bit_rate: int = DEFAULT_MP3_BIT_RATE) -> bytes:
    """Concatenate MP3 clips seamlessly via ffmpeg."""
    kbps = max(64, int(bit_rate) // 1000)
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        list_lines = []
        for idx, data in enumerate(chunks):
            p = tmp / f"part_{idx:02d}.mp3"
            p.write_bytes(data)
            list_lines.append(f"file '{p.name}'")
        list_file = tmp / "concat.txt"
        list_file.write_text("\n".join(list_lines) + "\n", encoding="utf-8")
        out_path = tmp / "out.mp3"
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(list_file),
                "-ar", "44100", "-b:a", f"{kbps}k", str(out_path),
            ],
            check=True,
        )
        return out_path.read_bytes()


def _split_text_midpoint(text: str) -> tuple[str, str] | None:
    """Split a paragraph near its midpoint on a sentence or clause boundary."""
    stripped = text.strip()
    if len(stripped) < 40:
        return None
    mid = len(stripped) // 2
    candidates: list[int] = []
    for sep in (". ", "! ", "? ", '." ', '!" ', '?" ', ": ", "; ", ", "):
        pos = 0
        while True:
            idx = stripped.find(sep, pos)
            if idx == -1:
                break
            cut = idx + len(sep)
            if 15 <= cut <= len(stripped) - 15:
                candidates.append(cut)
            pos = idx + 1
        if candidates:
            break
    if not candidates:
        return None
    best = min(candidates, key=lambda c: abs(c - mid))
    return stripped[:best].strip(), stripped[best:].strip()


class VertexGeminiTtsClient:
    """Direct Vertex AI Gemini TTS client (e.g. global/gemini-3.8-flash-tts).

    Uses Google ADC / GOOGLE_APPLICATION_CREDENTIALS so synthesis bills against
    GCP credits directly, passes per-band/language style via speechMetadata.style
    (keeping transcript verbatim), and encodes WAV/PCM output to 128 kbps MP3.
    """

    _auth_lock = threading.Lock()
    _shared_creds: Any = None
    _shared_project: str | None = None

    def __init__(self) -> None:
        self._session = requests.Session()
        self._ensure_token()

    @classmethod
    def _ensure_token(cls) -> tuple[str, str]:
        with cls._auth_lock:
            import google.auth
            from google.auth.transport.requests import Request

            if cls._shared_creds is None:
                creds, project = google.auth.default(
                    scopes=["https://www.googleapis.com/auth/cloud-platform"]
                )
                if not project:
                    raise SystemExit(
                        "Vertex AI project could not be determined from ADC / "
                        "GOOGLE_APPLICATION_CREDENTIALS"
                    )
                cls._shared_creds = creds
                cls._shared_project = project
            if not cls._shared_creds.valid or cls._shared_creds.expired:
                cls._shared_creds.refresh(Request())
            return cls._shared_creds.token, cls._shared_project

    def synthesize(
        self,
        text: str,
        voice_id: str,
        model_id: str,
        speed: float,
        emotion: str | None = None,
        output_format: dict[str, Any] | None = None,
        language: str = "en",
        style_prompt: str | None = None,
        _max_attempts: int = VERTEX_TTS_RETRY_ATTEMPTS,
        _allow_safety_fallback: bool = True,
    ) -> bytes:
        del emotion, language
        if "<break " in text:
            raise ValueError(
                "Vertex Gemini TTS does not accept Cartesia SSML <break/> tags — "
                f"set sentence_pause_ms: 0 for this voice in {VOICE_CONFIG_PATH.name}"
            )
        bit_rate = int((output_format or {}).get("bit_rate", DEFAULT_MP3_BIT_RATE))
        delay = 2.0
        last_err = ""
        for attempt in range(1, _max_attempts + 1):
            token, project = self._ensure_token()
            url = (
                f"https://aiplatform.googleapis.com/v1/projects/{project}/"
                f"locations/{VERTEX_TTS_LOCATION}/publishers/google/models/"
                f"{model_id}:generateContent"
            )
            part: dict[str, Any] = {"text": text}
            # On final retries after empty-audio glitches, omit speechMetadata
            # so ultra-short 1-word exclamations still synthesize reliably.
            if style_prompt and attempt <= max(1, _max_attempts - 2):
                part["speechMetadata"] = {"style": style_prompt}
            payload = {
                "contents": [{"role": "user", "parts": [part]}],
                "safetySettings": [
                    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "OFF"},
                    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "OFF"},
                    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "OFF"},
                    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "OFF"},
                ],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {
                            "prebuiltVoiceConfig": {"voiceName": voice_id}
                        }
                    },
                },
            }
            try:
                response = self._session.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                    timeout=VERTEX_TTS_TIMEOUT_SECONDS,
                )
            except requests.RequestException as exc:
                last_err = f"network error ({type(exc).__name__}: {exc})"
            else:
                if response.status_code == 401 and attempt < VERTEX_TTS_RETRY_ATTEMPTS:
                    with self._auth_lock:
                        self._shared_creds.expiry = None
                    last_err = "Vertex 401 token refresh"
                elif response.status_code in (429, 500, 502, 503, 504):
                    last_err = f"Vertex HTTP {response.status_code}: {response.text[:200]}"
                elif not response.ok:
                    raise RuntimeError(
                        f"Vertex Gemini TTS {response.status_code} for {model_id}/{voice_id}: "
                        f"{response.text[:300]}"
                    )
                else:
                    body = response.json()
                    cands = body.get("candidates") or []
                    parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
                    inline = None
                    for p in parts:
                        if isinstance(p, dict) and p.get("inlineData", {}).get("data"):
                            inline = p["inlineData"]
                            break
                    if inline:
                        raw = base64.b64decode(inline["data"])
                        mime = str(inline.get("mimeType") or "audio/wav").lower()
                        if "l16" in mime or "pcm" in mime:
                            mp3 = _encode_audio_to_mp3(
                                raw, bit_rate=bit_rate, atempo=speed,
                                input_ext=".pcm", pcm_rate=24000,
                            )
                        else:
                            mp3 = _encode_audio_to_mp3(
                                raw, bit_rate=bit_rate, atempo=speed, input_ext=".wav",
                            )
                        if _looks_like_mp3(mp3) and len(mp3) > 256:
                            return mp3
                        last_err = f"encoded MP3 invalid ({len(mp3)} bytes)"
                    else:
                        reason = cands[0].get("finishReason") if cands else "no_candidates"
                        last_err = f"empty audio response (finishReason={reason})"
                        if reason == "SAFETY" and attempt >= 2 and _allow_safety_fallback:
                            # False-positive safety block on benign children's prose
                            # (e.g. Victorian "kid leather" or name "Suki"):
                            # 1) Try splitting the paragraph on a sentence boundary
                            #    with the exact same voice & model.
                            halves = _split_text_midpoint(text)
                            if halves:
                                print(
                                    f"    Vertex SAFETY false-positive on {model_id}/{voice_id}; "
                                    f"synthesizing paragraph in two halves and stitching",
                                    flush=True,
                                )
                                try:
                                    a = self.synthesize(
                                        halves[0], voice_id, model_id, speed,
                                        output_format=output_format,
                                        style_prompt=style_prompt,
                                        _max_attempts=2,
                                        _allow_safety_fallback=False,
                                    )
                                    b = self.synthesize(
                                        halves[1], voice_id, model_id, speed,
                                        output_format=output_format,
                                        style_prompt=style_prompt,
                                        _max_attempts=2,
                                        _allow_safety_fallback=False,
                                    )
                                    return _concat_mp3_chunks([a, b], bit_rate=bit_rate)
                                except Exception as split_exc:
                                    last_err = f"split fallback: {split_exc}"
                            # 2) Try sibling Vertex Gemini TTS model with benign
                            #    children's-story context and the SAME voice.
                            for alt_model, alt_style in (
                                ("gemini-3.1-flash-tts-preview", "G-rated children's educational historical storybook narrator reading benign family fiction."),
                                ("gemini-3.1-flash-tts-preview", None),
                            ):
                                print(
                                    f"    Retrying clip on Vertex {alt_model}/{voice_id}",
                                    flush=True,
                                )
                                try:
                                    return self.synthesize(
                                        text, voice_id, alt_model, speed,
                                        output_format=output_format,
                                        style_prompt=alt_style,
                                        _max_attempts=2,
                                        _allow_safety_fallback=False,
                                    )
                                except Exception as alt_exc:
                                    last_err = f"{alt_model}: {alt_exc}"

            if attempt == _max_attempts:
                raise RuntimeError(
                    f"Vertex Gemini TTS failed after {_max_attempts} attempts "
                    f"for {model_id}/{voice_id}: {last_err}"
                )
            print(
                f"    Vertex TTS transient ({last_err[:120]}); "
                f"retry {attempt}/{_max_attempts - 1} in {delay:.0f}s",
                flush=True,
            )
            time.sleep(delay)
            delay = min(delay * 2, 30.0)
        raise RuntimeError("unreachable")


class OpenRouterSpeechBatchClient:
    """Minimal OpenRouter /api/v1/audio/speech client (e.g. ByteDance Seed TTS 3.0)."""

    def __init__(self) -> None:
        api_key = resolve_backend_api_key("OPENROUTER_API_KEY")
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
        )
        self._last_free_request_at = 0.0

    @staticmethod
    def _rate_limit_wait_seconds(response: requests.Response, fallback: float) -> float:
        """Honour OpenRouter X-RateLimit-Reset (epoch ms) on 429 responses."""
        reset_raw = response.headers.get("X-RateLimit-Reset")
        if not reset_raw:
            try:
                meta = (response.json().get("error") or {}).get("metadata") or {}
                reset_raw = (meta.get("headers") or {}).get("X-RateLimit-Reset")
            except Exception:
                reset_raw = None
        if reset_raw:
            try:
                reset_ms = int(reset_raw)
                wait = (reset_ms / 1000.0) - time.time() + 1.5
                if 1.0 <= wait <= 75.0:
                    return wait
            except (TypeError, ValueError):
                pass
        return fallback

    def _post_with_retry(
        self,
        payload: dict[str, Any],
        attempts: int = OPENROUTER_RETRY_ATTEMPTS,
    ):
        is_free = str(payload.get("model") or "").endswith(":free")
        max_attempts = max(attempts, 6) if is_free else attempts
        delay = OPENROUTER_INITIAL_RETRY_DELAY_SECONDS
        for attempt in range(1, max_attempts + 1):
            if is_free:
                # OpenRouter free-tier cap is 20 req/min; pace at ~3.2s/req.
                elapsed = time.monotonic() - self._last_free_request_at
                if elapsed < 3.2:
                    time.sleep(3.2 - elapsed)
                self._last_free_request_at = time.monotonic()
            try:
                response = self._session.post(
                    OPENROUTER_SPEECH_URL,
                    json=payload,
                    timeout=OPENROUTER_REQUEST_TIMEOUT_SECONDS,
                )
            except requests.RequestException as exc:
                if attempt == max_attempts:
                    raise
                print(
                    f"    network error ({type(exc).__name__}); "
                    f"retry {attempt}/{max_attempts - 1} in {delay:.0f}s"
                )
            else:
                retryable = response.status_code == 429 or response.status_code >= 500
                if not retryable or attempt == max_attempts:
                    return response
                wait = (
                    self._rate_limit_wait_seconds(response, max(delay, 15.0))
                    if response.status_code == 429
                    else delay
                )
                print(
                    f"    OpenRouter {response.status_code}; "
                    f"retry {attempt}/{max_attempts - 1} in {wait:.0f}s"
                )
                time.sleep(wait)
                delay *= 2
                continue
            time.sleep(delay)
            delay *= 2
        raise RuntimeError("unreachable")

    def synthesize(
        self,
        text: str,
        voice_id: str | None,
        model_id: str,
        speed: float,
        emotion: str | None = None,
        output_format: dict[str, Any] | None = None,
        language: str = "en",
        style_prompt: str | None = None,
    ) -> bytes:
        del emotion, language
        if "<break " in text:
            raise ValueError(
                "OpenRouter TTS does not accept Cartesia SSML <break/> tags — "
                f"set sentence_pause_ms: 0 for this voice in {VOICE_CONFIG_PATH.name}"
            )
        bit_rate = int((output_format or {}).get("bit_rate", DEFAULT_MP3_BIT_RATE))
        want_wav = "gemini" in str(model_id).lower()
        payload: dict[str, Any] = {
            "model": model_id,
            "input": text,
            "response_format": "wav" if want_wav else "mp3",
        }
        if voice_id is not None:
            payload["voice"] = voice_id
        if not want_wav and abs(speed - 1.0) > 1e-9:
            payload["speed"] = speed
        if style_prompt:
            payload["instructions"] = style_prompt
        response = self._post_with_retry(payload)
        if not response.ok:
            detail = response.text[:300]
            raise RuntimeError(
                f"OpenRouter TTS {response.status_code} for {model_id}/{voice_id}: {detail}"
            )
        audio = response.content
        if want_wav or audio[:4] == b"RIFF":
            audio = _encode_audio_to_mp3(
                audio, bit_rate=bit_rate, atempo=(speed if want_wav else 1.0),
                input_ext=".wav",
            )
        if not _looks_like_mp3(audio):
            raise RuntimeError(
                f"OpenRouter TTS returned non-MP3 payload ({len(audio)} bytes) "
                f"for {model_id}/{voice_id}"
            )
        return audio


def create_tts_client(provider: str):
    if provider == TTS_PROVIDER_CARTESIA:
        return CartesiaBatchClient()
    if provider == TTS_PROVIDER_OPENROUTER:
        return OpenRouterSpeechBatchClient()
    if provider == TTS_PROVIDER_VERTEX_GEMINI:
        return VertexGeminiTtsClient()
    raise SystemExit(f"unsupported TTS provider: {provider!r}")


class CartesiaBatchClient:
    """Minimal /tts/bytes client (mirrors jubu_backend's CartesiaSpeaker
    auth: Bearer key + Cartesia-Version header)."""

    def __init__(self) -> None:
        api_key = resolve_cartesia_api_key()
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {api_key}",
                "Cartesia-Version": CARTESIA_API_VERSION,
            }
        )

    def _post_with_retry(self, payload: dict[str, Any], attempts: int = 6):
        """POST to Cartesia, retrying transient failures and HTTP 429 rate limits.

        A batch run is hours long and unattended; a single network blip, 429,
        or 5xx should not end it. Other 4xx errors are returned as-is —
        those are our fault and retrying won't help.
        """
        delay = 2.0
        for attempt in range(1, attempts + 1):
            try:
                response = self._session.post(
                    CARTESIA_TTS_BYTES_URL, json=payload, timeout=120
                )
            except requests.RequestException as exc:
                if attempt == attempts:
                    raise
                print(f"    network error ({type(exc).__name__}); "
                      f"retry {attempt}/{attempts - 1} in {delay:.0f}s")
            else:
                if response.status_code == 429 and attempt < attempts:
                    retry_after = response.headers.get("Retry-After")
                    wait = delay
                    if retry_after:
                        try:
                            wait = max(1.0, float(retry_after))
                        except ValueError:
                            pass
                    print(f"    Cartesia 429 rate limit; "
                          f"retry {attempt}/{attempts - 1} in {wait:.1f}s")
                    time.sleep(wait)
                    delay = min(delay * 2, 30.0)
                    continue
                if response.status_code < 500 or attempt == attempts:
                    return response
                print(f"    Cartesia {response.status_code}; "
                      f"retry {attempt}/{attempts - 1} in {delay:.0f}s")
            time.sleep(delay)
            delay = min(delay * 2, 30.0)
        raise RuntimeError("unreachable")

    def synthesize(
        self,
        text: str,
        voice_id: str,
        model_id: str,
        speed: float,
        emotion: str | None = None,
        output_format: dict[str, Any] | None = None,
        language: str = "en",
        style_prompt: str | None = None,
    ) -> bytes:
        del style_prompt
        generation_config: dict[str, Any] = {}
        # Omit speed entirely at 1.0: a speed of exactly 1.0 should mean
        # "whatever the model does natively", not "apply a 1.0 adjustment".
        if abs(speed - 1.0) > 1e-9:
            generation_config["speed"] = speed
        if emotion:
            generation_config["emotion"] = emotion
        payload = {
            "model_id": model_id,
            "transcript": text,
            "voice": {"mode": "id", "id": voice_id},
            "language": language,
            "output_format": output_format or mp3_format(DEFAULT_MP3_BIT_RATE),
            "generation_config": generation_config,
        }
        response = self._post_with_retry(payload)
        if response.status_code == 400 and emotion:
            # An emotion label Cartesia doesn't accept shouldn't sink a whole
            # batch — drop it and keep the run going, loudly.
            print(
                f"  WARNING: Cartesia rejected emotion '{emotion}' "
                f"(400); regenerating this clip without it. Fix "
                f"tone_emotions in {VOICE_CONFIG_PATH.name}."
            )
            generation_config.pop("emotion", None)
            payload["generation_config"] = generation_config
            response = self._post_with_retry(payload)
        response.raise_for_status()
        return response.content


def narration_units(story: dict[str, Any]) -> list[tuple[str, str]]:
    """(unit_id, prose) pairs to voice: every segment, every tap-choice
    question, and every micro-interaction prompt + option reaction — each
    becomes one or more paragraph chunks."""
    return story_audio_chunks.narration_units(story)


def narration_units_for_lang(
    story: dict[str, Any], lang: str
) -> list[tuple[str, str]]:
    """The units to voice, in `lang`.

    English is the story's own prose. Any other language reads from
    `story["narration"][lang]` — a narration SCRIPT, not display text: the
    page still shows English, so the script must stay paragraph-for-paragraph
    aligned with it or clip N stops matching paragraph N on screen.

    Coverage must be complete. A half-translated story would switch language
    mid-read, which is worse than not offering the language at all.
    """
    english = narration_units(story)
    if lang == "en":
        return english
    script = (story.get("narration") or {}).get(lang)
    if not script:
        raise SystemExit(
            f"{story['id']} has no narration script for '{lang}' — add "
            f"story['narration']['{lang}'] before voicing it"
        )
    by_unit: dict[str, str] = dict(script.get("segments") or {})
    by_unit.update(script.get("choice_points") or {})
    for mid, m_script in (script.get("micro_interactions") or {}).items():
        if isinstance(m_script, dict):
            if m_script.get("prompt"):
                by_unit[f"{mid}_prompt"] = m_script["prompt"]
            for opt_idx, opt in enumerate(m_script.get("options") or []):
                if isinstance(opt, dict) and opt.get("reaction"):
                    by_unit[f"{mid}_r{opt_idx}"] = opt["reaction"]
    out: list[tuple[str, str]] = []
    for unit_id, english_prose in english:
        translated = by_unit.get(unit_id)
        if not translated:
            raise SystemExit(
                f"{story['id']} narration['{lang}'] is missing unit "
                f"'{unit_id}' — a partial script would switch language "
                f"mid-story"
            )
        want = len(story_audio_chunks.paragraph_chunks(english_prose))
        got = len(story_audio_chunks.paragraph_chunks(translated))
        if want != got:
            raise SystemExit(
                f"{story['id']} narration['{lang}'] unit '{unit_id}' has "
                f"{got} paragraph(s) but the English has {want}. The player "
                f"plays clip N against paragraph N, so they must match — keep "
                f"the blank lines exactly as they are in the English."
            )
        out.append((unit_id, translated))
    return out


def run_check_clips(voice_config: dict[str, Any], site_audio_dir: Path) -> int:
    """Scan every clip already on disk for the silence fault, without spending
    anything. The generation path retries automatically, but clips made before
    that guard existed were never checked — and a bad clip is invisible until
    somebody is listening to it. Run this before a publish."""
    manifest = load_manifest()
    checked = flagged = 0
    skipped_langs: set[str] = set()
    for story_id, entry in sorted(manifest.items()):
        tracks = [("en", entry)] + sorted(
            (code, track) for code, track in (entry.get("languages") or {}).items()
        )
        for lang, track in tracks:
            speed = float(track.get("speed", 1.0))
            bit_rate = int(track.get("mp3_bit_rate", 128000))
            for unit_id, chunks in sorted((track.get("segments") or {}).items()):
                for chunk in chunks:
                    base_dir = site_audio_dir / story_id
                    if lang != "en":
                        base_dir = base_dir / lang
                    files_to_check: list[tuple[str, int]] = [
                        (chunk["file"], chunk.get("chars") or 0)
                    ]
                    variant_chars = chunk.get("variant_chars") or {}
                    for val, vfile in sorted((chunk.get("variants") or {}).items()):
                        if vfile != chunk["file"]:
                            files_to_check.append(
                                (vfile, variant_chars.get(val, chunk.get("chars") or 0))
                            )
                    for fname, chars in files_to_check:
                        path = base_dir / fname
                        if not path.is_file():
                            continue
                        checked += 1
                        size = path.stat().st_size
                        if chars < SILENT_TAIL_MIN_CHARS:
                            continue
                        expected = _expected_bytes_per_char(lang, bit_rate, speed)
                        if expected is None:
                            skipped_langs.add(lang)
                            continue
                        if size / chars > expected * SILENT_TAIL_RATIO:
                            flagged += 1
                            print(
                                f"  SILENCE  {story_id.rsplit('.', 1)[-1]} "
                                f"{lang} {unit_id}/{fname}: "
                                f"{size * 8 / bit_rate:.0f}s for {chars} chars "
                                f"({size / chars / expected:.1f}x expected)"
                            )
    print(f"\nchecked {checked} clip(s), {flagged} suspect")
    if skipped_langs:
        print(
            f"note: {', '.join(sorted(skipped_langs))} not checked — no length "
            f"baseline for that language yet (see EXPECTED_BYTES_PER_CHAR)"
        )
    if flagged:
        print(
            "Regenerate them with --force (the generator retries a bad take "
            "automatically), then listen before publishing."
        )
        return 1
    return 0


def _expected_bytes_per_char(lang: str, bit_rate: int, speed: float) -> float | None:
    """Bytes of mp3 one character of this language should produce, or None
    when we have no baseline for it and must not guess."""
    base = EXPECTED_BYTES_PER_CHAR.get(lang)
    if base is None:
        return None
    return base * (bit_rate / 128000) / max(speed, 0.1)


def _looks_like_silent_tail(
    audio: bytes, transcript: str, bit_rate: int, speed: float = 1.0,
    lang: str = "en",
) -> bool:
    """True when this mp3 is far longer than its text can account for.

    Scaled by language, bit rate (bigger file for the same speech) and speed
    (slower reading is legitimately longer), so one threshold covers every
    band and every voice.
    """
    if len(transcript) < SILENT_TAIL_MIN_CHARS:
        return False
    expected = _expected_bytes_per_char(lang, bit_rate, speed)
    if expected is None:
        return False
    return len(audio) / len(transcript) > expected * SILENT_TAIL_RATIO


def _without_silent_tail(
    audio: bytes, transcript: str, client: Any, voice_id: str,
    model_id: str, speed: float, emotion: str | None, bit_rate: int, label: str,
    lang: str = "en", style_prompt: str | None = None,
) -> tuple[bytes, bool]:
    """One retry when a clip comes back with silence welded on.

    Synthesis is not deterministic, so asking again almost always produces a
    clean take. We keep the shorter of the two rather than trusting the retry
    blindly — if both are long the text really is that long, and the warning
    tells you to listen to it yourself.
    """
    if not _looks_like_silent_tail(audio, transcript, bit_rate, speed, lang):
        return audio, False
    seconds = len(audio) * 8 / bit_rate
    print(f"    ! {label}: {seconds:.0f}s for {len(transcript)} chars — "
          f"that is mostly silence. Retrying once.")
    second = client.synthesize(
        transcript, voice_id, model_id, speed, emotion, mp3_format(bit_rate),
        language=lang, style_prompt=style_prompt,
    )
    if len(second) < len(audio):
        audio = second
    if _looks_like_silent_tail(audio, transcript, bit_rate, speed, lang):
        print(f"    ! {label}: still long after the retry — LISTEN TO THIS ONE "
              f"before publishing.")
    else:
        print(f"    ok {label}: retry came back clean "
              f"({len(audio) * 8 / bit_rate:.0f}s)")
    return audio, True


def _chunk_text_hash(
    transcript: str,
    provider: str,
    model_id: str,
    voice_id: str,
    speed: float,
    emotion: str | None,
    style_prompt: str | None,
    bit_rate: int,
) -> str:
    """Stable short content hash for incremental per-paragraph regeneration."""
    payload = {
        "t": transcript,
        "p": provider,
        "m": model_id,
        "v": voice_id,
        "s": round(float(speed), 4),
        "e": emotion or "",
        "st": style_prompt or "",
        "br": int(bit_rate),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def generate_story(
    story: dict[str, Any],
    client: Any,
    voice_config: dict[str, Any],
    site_audio_dir: Path,
    force: bool,
    previous_manifest: dict[str, Any],
    lang: str = "en",
    sync: bool = False,
) -> tuple[dict[str, Any], int, int]:
    """Generate all chunks for one story. Returns (manifest_entry,
    chars_sent, files_written)."""
    voice = voice_for_story(story, voice_config, lang)
    provider = voice["provider"]
    voice_id = voice["voice_id"]
    speed = voice["speed"]
    emotion = voice["emotion"]
    style_prompt = voice["style_prompt"]
    sentence_pause_ms = voice["sentence_pause_ms"]
    short_sentence_chars = voice["short_sentence_chars"]
    short_sentence_pause_ms = voice["short_sentence_pause_ms"]
    model_id = voice["model_id"]
    mp3_bit_rate = int(voice_config.get("mp3_bit_rate", DEFAULT_MP3_BIT_RATE))
    current_settings = {
        "provider": provider,
        "voice_id": voice_id,
        "model_id": model_id,
        "speed": speed,
        "emotion": emotion,
        "style_prompt": style_prompt,
        "sentence_pause_ms": sentence_pause_ms,
        "mp3_bit_rate": mp3_bit_rate,
        "short_sentence_chars": short_sentence_chars,
        "short_sentence_pause_ms": short_sentence_pause_ms,
    }
    # Only meaningful for a story that HAS clips already: with no previous
    # entry every setting trivially "differs", which would tell you to
    # --force a story that is simply being voiced for the first time.
    previous_entry = previous_manifest.get(story["id"])
    if previous_entry and lang != "en":
        previous_entry = (previous_entry.get("languages") or {}).get(lang)
    prev_segments = (previous_entry or {}).get("segments") or {}
    drift = settings_drift(previous_entry, current_settings) if previous_entry else []
    if drift and not force and not sync:
        print(
            f"  NOTE: {', '.join(drift)} changed since these clips were made, "
            f"but existing mp3s are kept. Re-run with --sync or --force to "
            f"regenerate with the new settings."
        )
    raw_slots = story.get("slots") or {}
    slots = raw_slots
    # Resolve the script FIRST: a story with no script for this language must
    # fail with one clear line, not a slot warning about prose that does not
    # exist yet.
    units = narration_units_for_lang(story, lang)
    localised_variants: dict[str, dict[str, str]] = {}
    if lang != "en":
        # Slot DEFAULTS are English ("the green cat's-eye marble"). Spoken
        # inside a translated sentence that lands as an English clause in the
        # middle of the story, so a script may localise them.
        lang_script = (story.get("narration") or {}).get(lang) or {}
        localised = lang_script.get("slots") or {}
        localised_variants = lang_script.get("slot_variants") or {}
        slots = {
            name: ({**slot, "default": localised[name]} if name in localised else slot)
            for name, slot in raw_slots.items()
        }
        missing = [n for n in raw_slots if n not in localised]
        if missing:
            print(
                f"  NOTE: slot(s) {missing} have no {lang} default — their "
                f"English wording will be spoken inside the translated prose"
            )

    story_dir = site_audio_dir / story["id"]
    if lang != "en":
        story_dir = story_dir / lang
    story_dir.mkdir(parents=True, exist_ok=True)

    # Index pre-rendered callback_sentences (which preserve sentence-initial
    # capitalization like "Three soft taps." instead of "three soft taps.").
    cb_by_unit: dict[str, list[dict[str, Any]]] = {}
    if lang == "en":
        for cb in story.get("callback_sentences") or []:
            seg_id = cb.get("segment_id")
            if seg_id and isinstance(cb.get("variants"), dict) and cb.get("template"):
                cb_by_unit.setdefault(seg_id, []).append(cb)

    def _spoken_with_callbacks(
        unit_id: str, chunk_text: str, slot_overrides: dict[str, str]
    ) -> str:
        text = chunk_text
        if lang == "en" and unit_id in cb_by_unit:
            for cb in cb_by_unit[unit_id]:
                cb_slot = cb.get("slot")
                if not cb_slot or cb_slot not in raw_slots:
                    continue
                val = slot_overrides.get(cb_slot, raw_slots[cb_slot]["default"])
                rendered = (cb.get("variants") or {}).get(val)
                template = cb.get("template") or ""
                if rendered and template and template in text:
                    text = text.replace(template, rendered)
        return story_audio_chunks.substitute_slot_values(text, slots, slot_overrides)

    manifest_segments: dict[str, list[dict[str, Any]]] = {}
    chars_sent = 0
    files_written = 0
    lang_prefix = f"{lang}/" if lang != "en" else ""
    for unit_id, prose in units:
        prev_unit_chunks = {
            c.get("i"): c for c in (prev_segments.get(unit_id) or []) if isinstance(c, dict)
        }
        chunk_entries: list[dict[str, Any]] = []
        for index, chunk_text in enumerate(story_audio_chunks.paragraph_chunks(prose)):
            slot_tokens = story_audio_chunks.declared_slot_tokens(chunk_text, slots)
            spoken_text = _spoken_with_callbacks(unit_id, chunk_text, {})
            transcript = story_audio_chunks.to_transcript(
                spoken_text, sentence_pause_ms,
                short_sentence_chars, short_sentence_pause_ms,
            )
            text_hash = _chunk_text_hash(
                transcript, provider, model_id, voice_id, speed,
                emotion, style_prompt, mp3_bit_rate,
            )
            prev_chunk = prev_unit_chunks.get(index) or {}
            hash_matches = (
                bool(prev_chunk.get("text_hash"))
                and prev_chunk.get("text_hash") == text_hash
            )
            file_name = f"{unit_id}_{index:02d}.mp3"
            file_path = story_dir / file_name
            need_gen = force or (not file_path.is_file()) or (sync and not hash_matches)
            if need_gen:
                started = time.monotonic()
                audio = client.synthesize(
                    transcript, voice_id, model_id, speed, emotion,
                    mp3_format(mp3_bit_rate), language=lang,
                    style_prompt=style_prompt,
                )
                chars_sent += len(transcript)
                audio, retried = _without_silent_tail(
                    audio, transcript, client, voice_id, model_id, speed,
                    emotion, mp3_bit_rate, f"{story['id']}/{lang_prefix}{file_name}",
                    lang, style_prompt=style_prompt,
                )
                if retried:
                    chars_sent += len(transcript)
                file_path.write_bytes(audio)
                files_written += 1
                print(
                    f"  {story['id']}/{lang_prefix}{file_name}: "
                    f"{len(transcript)} chars in {time.monotonic() - started:.1f}s",
                    flush=True,
                )
            chunk_entry: dict[str, Any] = {
                "i": index,
                "file": file_name,
                "has_slot": bool(slot_tokens),
                "chars": len(transcript),
                "text_hash": text_hash,
            }
            # Pre-generate all finite variant clips for playthrough slots with
            # allowed_values (e.g. Step 3 V1 Hybrid playful_callback slots) so
            # playback is 100% pre-generated with zero runtime TTS.
            finite = story_audio_chunks.finite_chunk_slot(chunk_text, raw_slots)
            if finite is not None:
                slot_name, allowed_values = finite
                canonical_default = raw_slots[slot_name]["default"]
                variants_map: dict[str, str] = {}
                variant_chars_map: dict[str, int] = {}
                variant_hashes_map: dict[str, str] = {}
                prev_var_hashes = prev_chunk.get("variant_hashes") or {}
                for var_idx, canonical_val in enumerate(allowed_values):
                    is_default = canonical_val == canonical_default
                    var_fname = story_audio_chunks.variant_file_name(
                        unit_id, index, var_idx, is_default
                    )
                    if is_default:
                        variants_map[canonical_val] = var_fname
                        variant_chars_map[canonical_val] = len(transcript)
                        variant_hashes_map[canonical_val] = text_hash
                        continue
                    if lang == "en":
                        spoken_val = canonical_val
                    else:
                        spoken_val = (localised_variants.get(slot_name) or {}).get(canonical_val)
                        if not spoken_val:
                            raise SystemExit(
                                f"{story['id']} narration['{lang}'].slot_variants[{slot_name!r}] "
                                f"is missing value {canonical_val!r}"
                            )
                    var_spoken = _spoken_with_callbacks(
                        unit_id, chunk_text, {slot_name: spoken_val}
                    )
                    var_transcript = story_audio_chunks.to_transcript(
                        var_spoken, sentence_pause_ms,
                        short_sentence_chars, short_sentence_pause_ms,
                    )
                    var_hash = _chunk_text_hash(
                        var_transcript, provider, model_id, voice_id, speed,
                        emotion, style_prompt, mp3_bit_rate,
                    )
                    var_hash_matches = (
                        bool(prev_var_hashes.get(canonical_val))
                        and prev_var_hashes.get(canonical_val) == var_hash
                    )
                    var_path = story_dir / var_fname
                    need_var = force or (not var_path.is_file()) or (sync and not var_hash_matches)
                    if need_var:
                        started = time.monotonic()
                        var_audio = client.synthesize(
                            var_transcript, voice_id, model_id, speed, emotion,
                            mp3_format(mp3_bit_rate), language=lang,
                            style_prompt=style_prompt,
                        )
                        chars_sent += len(var_transcript)
                        var_audio, retried = _without_silent_tail(
                            var_audio, var_transcript, client, voice_id, model_id,
                            speed, emotion, mp3_bit_rate,
                            f"{story['id']}/{lang_prefix}{var_fname}", lang,
                            style_prompt=style_prompt,
                        )
                        if retried:
                            chars_sent += len(var_transcript)
                        var_path.write_bytes(var_audio)
                        files_written += 1
                        print(
                            f"  {story['id']}/{lang_prefix}{var_fname}: "
                            f"{len(var_transcript)} chars in {time.monotonic() - started:.1f}s "
                            f"[{slot_name}={canonical_val!r}]",
                            flush=True,
                        )
                    variants_map[canonical_val] = var_fname
                    variant_chars_map[canonical_val] = len(var_transcript)
                    variant_hashes_map[canonical_val] = var_hash
                chunk_entry["slot"] = slot_name
                chunk_entry["variants"] = variants_map
                chunk_entry["variant_chars"] = variant_chars_map
                chunk_entry["variant_hashes"] = variant_hashes_map
            chunk_entries.append(chunk_entry)
        manifest_segments[unit_id] = chunk_entries
    manifest_entry = dict(current_settings)
    manifest_entry["segments"] = manifest_segments
    return manifest_entry, chars_sent, files_written


PAUSE_TEST_MS = (0, 150, 250, 350, 500)


def run_pause_test(story_substring: str, voice_config: dict[str, Any]) -> int:
    """Same passage, same voice settings, one pause length per file.

    Sentence pauses are the one setting you can't judge from a single clip:
    too short and the read runs together, too long and it drags. This holds
    everything else at the shipped config and varies only the pause, so the
    choice is a straight listen-and-pick.
    """
    client = CartesiaBatchClient()
    stories = [s for s in bse.load_stories() if story_substring in s["id"]]
    if not stories:
        raise SystemExit(f"no story id contains {story_substring!r}")
    story = stories[0]
    settings = voice_for_story(story, voice_config)
    bit_rate = int(voice_config.get("mp3_bit_rate", DEFAULT_MP3_BIT_RATE))

    opening = next(
        seg for seg in story["segments"] if seg["id"] == story["start_segment"]
    )
    # Several paragraphs, so there are plenty of sentence boundaries to judge.
    paragraphs = story_audio_chunks.paragraph_chunks(opening["text"])[:3]
    plain = story_audio_chunks.substitute_slot_values(
        " ".join(paragraphs), story.get("slots") or {}, {}
    )

    DIAGNOSE_DIR.mkdir(parents=True, exist_ok=True)
    print(
        f"pause test on {story['id']}\n"
        f"  holding voice={settings['voice_id']}, speed={settings['speed']}, "
        f"emotion={settings['emotion'] or 'none'}, mp3={bit_rate // 1000}k\n"
    )
    for pause_ms in PAUSE_TEST_MS:
        transcript = story_audio_chunks.to_transcript(plain, pause_ms)
        out_path = DIAGNOSE_DIR / f"pause_{pause_ms:03d}ms.mp3"
        out_path.write_bytes(
            client.synthesize(
                transcript,
                settings["voice_id"],
                voice_config["model_id"],
                settings["speed"],
                settings["emotion"],
                mp3_format(bit_rate),
            )
        )
        print(f"  wrote {out_path.name} ({transcript.count('<break')} breaks)")
    print(
        f"\nListen in {DIAGNOSE_DIR} and put the winner in "
        f"{VOICE_CONFIG_PATH.name} as sentence_pause_ms, then regenerate "
        f"with --force. (pause_000ms is the no-breaks reference.)"
    )
    return 0


def run_diagnose(story_substring: str, voice_config: dict[str, Any]) -> int:
    """Render one passage under a matrix of settings, one variable at a time.

    When a voice sounds wrong (nasal, watery, clicky) after several knobs
    were turned at once, guessing is expensive. This renders the SAME text
    with each knob isolated, into numbered files whose names say what they
    are — play them in order and the culprit announces itself.

    01 is the reference: no speed adjustment, no emotion, no break tags,
    lossless WAV. If 01 already sounds wrong, it's the voice or the model,
    not us. Whichever numbered file first sounds wrong names the cause.
    """
    client = CartesiaBatchClient()
    stories = [s for s in bse.load_stories() if story_substring in s["id"]]
    if not stories:
        raise SystemExit(f"no story id contains {story_substring!r}")
    story = stories[0]
    settings = voice_for_story(story, voice_config)
    model_id = voice_config["model_id"]
    voice_id = settings["voice_id"]
    bit_rate = int(voice_config.get("mp3_bit_rate", DEFAULT_MP3_BIT_RATE))
    # Probe values, NOT the live config: once a knob has been turned off in
    # audio_voices.json its trial would otherwise collapse into the
    # reference and the matrix would silently stop testing anything.
    speed = settings["speed"] if abs(settings["speed"] - 1.0) > 1e-9 else 0.94
    tone = (story.get("tone") or {}).get("dominant")
    emotion = (
        settings["emotion"]
        or (voice_config.get("tone_emotions") or {}).get(tone)
        or "content"
    )
    pause_ms = settings["sentence_pause_ms"] or 250

    opening = next(
        seg for seg in story["segments"] if seg["id"] == story["start_segment"]
    )
    paragraphs = story_audio_chunks.paragraph_chunks(opening["text"])[:2]
    plain = story_audio_chunks.substitute_slot_values(
        " ".join(paragraphs), story.get("slots") or {}, {}
    )
    broken = story_audio_chunks.to_transcript(plain, pause_ms)

    # (label, transcript, speed, emotion, output_format, extension)
    trials: list[tuple[str, str, float, str | None, dict[str, Any], str]] = [
        ("01_reference_wav_nospeed_noemotion_nobreaks",
         plain, 1.0, None, WAV_OUTPUT_FORMAT, "wav"),
        (f"02_mp3_{bit_rate // 1000}k_nospeed_noemotion_nobreaks",
         plain, 1.0, None, mp3_format(bit_rate), "mp3"),
        ("03_mp3_96k_nospeed_noemotion_nobreaks",
         plain, 1.0, None, mp3_format(96000), "mp3"),
        ("03b_mp3_192k_nospeed_noemotion_nobreaks",
         plain, 1.0, None, mp3_format(192000), "mp3"),
        (f"04_mp3_{bit_rate // 1000}k_speed{speed}_noemotion_nobreaks",
         plain, speed, None, mp3_format(bit_rate), "mp3"),
        (f"05_mp3_{bit_rate // 1000}k_nospeed_emotion-{emotion or 'none'}_nobreaks",
         plain, 1.0, emotion, mp3_format(bit_rate), "mp3"),
        (f"06_mp3_{bit_rate // 1000}k_nospeed_noemotion_breaks{pause_ms}ms",
         broken, 1.0, None, mp3_format(bit_rate), "mp3"),
        ("07_everything_on_current_settings",
         broken, speed, emotion, mp3_format(bit_rate), "mp3"),
    ]

    DIAGNOSE_DIR.mkdir(parents=True, exist_ok=True)
    print(
        f"diagnosing {story['id']}\n"
        f"  current settings: speed={speed}, emotion={emotion or 'none'}, "
        f"pause={pause_ms}ms, mp3={bit_rate // 1000}k\n"
    )
    for label, transcript, trial_speed, trial_emotion, fmt, ext in trials:
        out_path = DIAGNOSE_DIR / f"{label}.{ext}"
        out_path.write_bytes(
            client.synthesize(
                transcript, voice_id, model_id, trial_speed, trial_emotion, fmt
            )
        )
        print(f"  wrote {out_path.name}")
    print(
        f"\nPlay them in order from {DIAGNOSE_DIR}.\n"
        "  01 bad            -> the voice/model itself, not our settings\n"
        "  02 bad, 01 fine   -> mp3 encoding; raise mp3_bit_rate\n"
        "  04 bad            -> the speed adjustment; set speed to 1.0\n"
        "  05 bad            -> the emotion; drop it from tone_emotions\n"
        "  06 bad            -> break tags; lower/zero sentence_pause_ms\n"
        "then set the winning values in audio_voices.json and regenerate "
        "with --force."
    )
    return 0


def run_audition(
    candidate_voice_ids: list[str],
    voice_config: dict[str, Any],
    band: str | None = None,
) -> int:
    """One short sample per (teller, candidate voice) so Xia can pick the
    voice by ear before any batch run.

    Layout is ONE DIRECTORY PER VOICE:

        audio_auditions/<voice_id>/<teller>.mp3
        audio_auditions/<voice_id>/about.txt

    not a flat pile of `<teller>__<voice_id>.mp3`. Auditioning is a
    voice-by-voice comparison — you listen to everything one candidate does,
    then everything the next one does — and a flat directory sorts by teller,
    which interleaves the candidates and makes exactly the wrong grouping.

    With --audition-band, samples are drawn from that band's stories AND
    delivered with that band's pacing, so what you hear is what you would
    ship. Without it you get whatever story sorts first, at global pacing —
    fine for a rough screen, misleading for a final pick.
    """
    client = CartesiaBatchClient()
    stories = bse.load_stories()
    if band:
        in_band = [story for story in stories if story.get("age_band") == band]
        if not in_band:
            raise SystemExit(
                f"no stories in band {band!r} — nothing to audition against"
            )
        stories = in_band
    # Prefer an opening that contains dialogue: character voice is where
    # candidates differ most, and a narration-only sample can make two very
    # different voices sound interchangeable. Ties break on id, so the pick
    # stays deterministic between runs.
    def audition_rank(story: dict[str, Any]) -> tuple[int, str]:
        opening = next(
            segment["text"]
            for segment in story["segments"]
            if segment["id"] == story["start_segment"]
        )
        return (0 if '"' in opening else 1, story["id"])

    story_by_teller: dict[str, dict[str, Any]] = {}
    for story in sorted(stories, key=audition_rank):
        story_by_teller.setdefault(story["teller"], story)
    chars_sent = 0
    for voice_id in candidate_voice_ids:
        voice_dir = AUDITION_DIR / voice_id
        voice_dir.mkdir(parents=True, exist_ok=True)
        notes = [
            f"voice_id: {voice_id}",
            f"model_id: {voice_config['model_id']}",
            f"band:     {band or '(none — global pacing, first story per teller)'}",
            "",
        ]
        for teller, story in sorted(story_by_teller.items()):
            settings = voice_for_story(story, voice_config, "en")
            opening_segment = next(
                segment
                for segment in story["segments"]
                if segment["id"] == story["start_segment"]
            )
            sample_paragraphs = story_audio_chunks.paragraph_chunks(
                opening_segment["text"]
            )[:AUDITION_PARAGRAPH_COUNT]
            sample_text = story_audio_chunks.substitute_slot_values(
                " ".join(sample_paragraphs), story.get("slots") or {}, {}
            )
            # Openings vary from two lines to two hundred words, which made
            # one teller's sample five times the length of another's — hard
            # to compare and needlessly expensive. Trim at a sentence end.
            if len(sample_text) > AUDITION_MAX_CHARS:
                cut = sample_text.rfind(". ", 0, AUDITION_MAX_CHARS)
                sample_text = sample_text[: (cut + 1) if cut > 0 else AUDITION_MAX_CHARS]
            transcript = story_audio_chunks.to_transcript(
                sample_text, settings["sentence_pause_ms"],
                settings["short_sentence_chars"], settings["short_sentence_pause_ms"],
            )
            out_path = voice_dir / f"{teller}.mp3"
            out_path.write_bytes(
                client.synthesize(
                    transcript, voice_id, voice_config["model_id"],
                    settings["speed"], settings["emotion"],
                    mp3_format(voice_config.get("mp3_bit_rate", 128000)),
                )
            )
            chars_sent += len(transcript)
            notes.append(
                f"{teller}.mp3 — {story['id']} (ages {story['age_band']}), "
                f"speed={settings['speed']}, "
                f"pause={settings['sentence_pause_ms']}ms, "
                f"emotion={settings['emotion'] or 'none'}"
            )
            print(f"wrote {out_path.relative_to(REPO_ROOT)}")
        (voice_dir / "about.txt").write_text("\n".join(notes) + "\n", encoding="utf-8")
    print(
        f"\nauditions done ({chars_sent} chars sent), one folder per voice under "
        f"{AUDITION_DIR.relative_to(REPO_ROOT)}. Listen through a whole folder "
        f"before moving to the next, then set the winner in "
        f"{VOICE_CONFIG_PATH.relative_to(REPO_ROOT)}"
    )
    return 0


def upload_stories_to_bucket(site_audio_dir: Path, story_ids: list[str]) -> None:
    """rsync each voiced story's clips to the private serving bucket via the
    gcloud CLI (uses your logged-in gcloud auth; no extra Python deps)."""
    import subprocess

    bucket = os.getenv("BUJU_PILOT_AUDIO_BUCKET", DEFAULT_AUDIO_BUCKET)
    for story_id in story_ids:
        story_dir = site_audio_dir / story_id
        destination = f"gs://{bucket}/{story_id}"
        print(f"uploading {story_id} -> {destination}")
        try:
            subprocess.run(
                ["gcloud", "storage", "rsync", str(story_dir), destination],
                check=True,
            )
        except FileNotFoundError:
            raise SystemExit(
                "gcloud CLI not found — install the Google Cloud SDK or run "
                f"manually: gcloud storage rsync {story_dir} {destination}"
            )
        except subprocess.CalledProcessError as error:
            raise SystemExit(
                f"upload failed for {story_id} (exit {error.returncode}); "
                "clips are still on disk — fix gcloud auth/bucket and re-run "
                "with --upload"
            )


def load_manifest() -> dict[str, Any]:
    if not MANIFEST_PATH.is_file():
        return {}
    with open(MANIFEST_PATH, encoding="utf-8") as f:
        return json.load(f)


def merge_manifest(new_entries: dict[str, Any]) -> None:
    manifest = load_manifest()
    manifest.update(new_entries)
    tmp_path = MANIFEST_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(manifest, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    tmp_path.replace(MANIFEST_PATH)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stories", nargs="+", metavar="ID_SUBSTRING",
                        help="voice stories whose id contains any given substring")
    parser.add_argument("--stories-file", type=Path, metavar="FILE",
                        help="newline-separated list of story id substrings to voice")
    parser.add_argument("--all", action="store_true",
                        help="voice the whole library (only after samples are approved)")
    parser.add_argument("--band", metavar="BAND",
                        help="restrict to one age band, e.g. 11-12. Use with "
                             "--all --force to re-cut exactly one band after a "
                             "voice change, leaving approved bands alone")
    parser.add_argument("--except-stories", nargs="+", metavar="ID_SUBSTRING",
                        default=[],
                        help="hold these back from the selection (stories whose "
                             "text still needs work)")
    parser.add_argument("--audition", nargs="+", metavar="VOICE_ID",
                        help="generate teller samples for candidate voice ids, "
                             "one folder per voice")
    parser.add_argument("--check-clips", action="store_true",
                        help="scan every clip already on disk for the silence "
                             "fault and exit; spends nothing")
    parser.add_argument("--audition-band", metavar="BAND",
                        help="draw audition samples from this age band and "
                             "use its pacing (e.g. 11-12), so the sample "
                             "matches what you would ship")
    parser.add_argument("--diagnose", metavar="ID_SUBSTRING",
                        help="render one passage under a matrix of settings to "
                             "find what is making a voice sound wrong")
    parser.add_argument("--pause-test", metavar="ID_SUBSTRING",
                        help="render one passage at several sentence-pause "
                             "lengths so you can pick one by ear")
    parser.add_argument("--lang", default="en", metavar="CODE",
                        help="narration language (default en). Anything else "
                             "reads story['narration'][CODE] and writes clips "
                             "to <story_id>/<CODE>/, leaving English untouched")
    parser.add_argument("--force", action="store_true",
                        help="regenerate mp3s that already exist")
    parser.add_argument("--sync", action="store_true",
                        help="regenerate ONLY mp3s whose paragraph text, voice, "
                             "style, or speed hash changed (crash-safe resume "
                             "and incremental story-edit regeneration)")
    parser.add_argument("--use-backup-voice", action="store_true",
                        help="use the selected language's backup for the whole "
                             "batch (requires --force)")
    parser.add_argument("--upload", action="store_true",
                        help="after generating, rsync each story's clips to "
                             "the serving bucket (gcloud auth required)")
    parser.add_argument("--site-audio-dir", type=Path, default=DEFAULT_SITE_AUDIO_DIR,
                        help=f"where mp3s land locally (default: {DEFAULT_SITE_AUDIO_DIR})")
    parser.add_argument("--workers", type=int, default=1,
                        help="number of parallel story workers (default 1; safe with Cartesia at 3-4)")
    args = parser.parse_args()

    voice_config = load_voice_config()
    if args.pause_test:
        return run_pause_test(args.pause_test, voice_config)
    if args.diagnose:
        return run_diagnose(args.diagnose, voice_config)
    if args.audition:
        return run_audition(args.audition, voice_config, args.audition_band)
    if args.check_clips:
        return run_check_clips(voice_config, args.site_audio_dir)
    if args.stories_file:
        file_subs = [
            line.strip()
            for line in args.stories_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        args.stories = list(args.stories or []) + file_subs
    if not args.stories and not args.all and not args.band and not args.check_clips:
        parser.error(
            "pick stories with --stories or --band, or use --all / --audition "
            "/ --diagnose"
        )

    if args.use_backup_voice:
        language_settings = voice_config["languages"].get(args.lang, {})
        backup = language_settings.get("backup")
        if not backup:
            parser.error(f"no backup voice configured for {args.lang!r}")
        if not args.force:
            parser.error("--use-backup-voice requires --force to avoid mixing voices in a story")
        language_settings.update(backup)

    stories = bse.load_stories()
    if args.stories:
        stories = [
            story
            for story in stories
            if any(substring in story["id"] for substring in args.stories)
        ]
        if not stories:
            raise SystemExit(f"no story ids match {args.stories}")
    if args.band:
        stories = [story for story in stories if story.get("age_band") == args.band]
        if not stories:
            raise SystemExit(f"no stories in band {args.band!r}")
    if args.except_stories:
        held_ids = {
            story["id"] for story in stories
            if any(sub in story["id"] for sub in args.except_stories)
        }
        stories = [story for story in stories if story["id"] not in held_ids]
        for story_id in sorted(held_ids):
            print(f"holding back {story_id}")

    # Partition BEFORE spending anything: a story with no script for this
    # language must not take the rest of the batch down with it. One missing
    # script used to abort the whole run — including stories that were ready —
    # because stories are processed in id order and the first failure raised.
    skipped: list[str] = []
    if args.lang != "en":
        ready = []
        for story in stories:
            if (story.get("narration") or {}).get(args.lang):
                ready.append(story)
            else:
                skipped.append(story["id"])
        stories = ready
        if skipped:
            print(f"skipping {len(skipped)} story(ies) with no '{args.lang}' "
                  f"narration script:")
            for story_id in skipped:
                print(f"  - {story_id}")
            print()
        if not stories:
            raise SystemExit(
                f"none of the requested stories have a '{args.lang}' narration "
                f"script yet — add story['narration']['{args.lang}'] first"
            )

    previous_manifest = load_manifest()
    new_manifest_entries: dict[str, Any] = {}
    total_chars = 0
    total_files = 0
    manifest_lock = threading.Lock()
    thread_local = threading.local()

    def get_client(provider: str) -> Any:
        clients = getattr(thread_local, "clients", None)
        if clients is None:
            clients = {}
            thread_local.clients = clients
        if provider not in clients:
            clients[provider] = create_tts_client(provider)
        return clients[provider]

    def process_one(story: dict[str, Any]) -> tuple[str, dict[str, Any], int, int]:
        settings = voice_for_story(story, voice_config, args.lang)
        provider = settings["provider"]
        client = get_client(provider)
        print(
            f"{story['id']} [{args.lang}] ({story['teller']} / "
            f"{(story.get('tone') or {}).get('dominant')} → "
            f"provider={provider}, model={settings['model_id']}, "
            f"voice={settings['voice_id']}, "
            f"emotion={settings['emotion'] or 'none'}, "
            f"speed={settings['speed']}, "
            f"pause={settings['sentence_pause_ms']}ms"
            + (f", short<{settings['short_sentence_chars']}→"
               f"{settings['short_sentence_pause_ms']}ms"
               if settings['short_sentence_chars'] else "")
            + "):",
            flush=True,
        )
        manifest_entry, chars_sent, files_written = generate_story(
            story, client, voice_config, args.site_audio_dir, args.force,
            previous_manifest, args.lang, sync=args.sync,
        )
        with manifest_lock:
            if args.lang != "en":
                existing = dict(previous_manifest.get(story["id"]) or {})
                languages = dict(existing.get("languages") or {})
                languages[args.lang] = manifest_entry
                existing["languages"] = languages
                manifest_entry = existing
            else:
                existing_languages = (previous_manifest.get(story["id"]) or {}).get(
                    "languages"
                )
                if existing_languages:
                    manifest_entry["languages"] = existing_languages
            new_manifest_entries[story["id"]] = manifest_entry
            merge_manifest({story["id"]: manifest_entry})
        return story["id"], manifest_entry, chars_sent, files_written

    ordered_stories = sorted(stories, key=lambda s: s["id"])
    workers = max(1, int(args.workers))
    if workers == 1:
        for story in ordered_stories:
            _, _, chars_sent, files_written = process_one(story)
            total_chars += chars_sent
            total_files += files_written
    else:
        failed: list[tuple[str, Exception]] = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(process_one, s): s["id"] for s in ordered_stories}
            for fut in as_completed(futs):
                sid = futs[fut]
                try:
                    _, _, chars_sent, files_written = fut.result()
                    total_chars += chars_sent
                    total_files += files_written
                except Exception as exc:
                    print(f"ERROR in {sid}: {exc}", flush=True)
                    failed.append((sid, exc))
        if failed:
            print(f"\n{len(failed)} story(ies) failed:")
            for sid, exc in failed:
                print(f"  - {sid}: {exc}")
            raise SystemExit(1)

    merge_manifest(new_manifest_entries)
    print(
        f"\ndone: {len(new_manifest_entries)} stories, {total_files} new mp3s, "
        f"{total_chars} chars sent to TTS (cost driver; 0 chars = all "
        f"clips already existed). Manifest: {MANIFEST_PATH.relative_to(REPO_ROOT)}"
    )
    if args.upload:
        upload_stories_to_bucket(args.site_audio_dir, sorted(new_manifest_entries))
    else:
        print(
            "NOT uploaded — listen to the clips locally, then re-run the same "
            "command with --upload to push them to the serving bucket."
        )
    print(
        "Next: python scripts/build_pilot_site.py  (stamps audio info into "
        "stories.json), then copy stories.json to buju_website per PILOT_DEPLOY.md"
    )
    if skipped:
        print(
            f"\nNOTE: {len(skipped)} story(ies) were skipped for lack of a "
            f"'{args.lang}' script (listed above). Everything else was voiced."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
