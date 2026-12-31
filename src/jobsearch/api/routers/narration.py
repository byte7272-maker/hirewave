"""Narration — read any text (a résumé/cover-letter summary, a review, a change
note) aloud in an AI voice.

Two endpoints power a "read to me" voice switch anywhere in the app:

* ``GET  /api/v1/narration/voices`` -- the voices the switch can offer, plus
  whether server-side neural voices are available. When they are not (the
  offline default), the client falls back to the browser's own Web Speech
  voices, so the switch still works with no key configured.
* ``POST /api/v1/narration/speak`` -- synthesize the given text to audio bytes
  in the chosen voice. Returns 501 when no server TTS source is configured, the
  client's cue to speak locally with the browser voice instead.

This reuses the same neural-voice source (`state.speech`) as the mock interview,
so setting ``JOBSEARCH_TTS_PROVIDER`` + key lights up AI voices everywhere.
"""

from __future__ import annotations

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile, status
from pydantic import BaseModel

from jobsearch.api.deps import CurrentUser, StateDep
from jobsearch.api.schemas import NarrationPrefsUpdate, TtsRequest
from jobsearch.engines.interview import voice_catalog
from jobsearch.engines.interview.media import _iso_639_1
from jobsearch.models import NarrationPrefs, UserProfile

router = APIRouter(prefix="/api/v1/narration", tags=["narration"])

#: Cap the text a single narration request will synthesize. Summaries are short;
#: this stops an oversized body from running up a provider bill by accident.
_MAX_NARRATION_CHARS = 8000

#: Default tone the assistant speaks in — warm and friendly, so the voice feels
#: like a helpful friend rather than a robot. Passed to the TTS as a steering
#: instruction (honoured by gpt-4o-mini-tts; ignored by voices that can't steer).
#: A request may override it with its own ``instructions``.
_FRIENDLY_TTS = (
    "Speak in a warm, friendly, encouraging and upbeat tone — like a supportive "
    "friend talking the person through things. Natural, relaxed and conversational, "
    "never robotic, stiff, or harsh."
)


def _profile(state: StateDep, user_id: str) -> UserProfile:
    prof = state.profiles.get(user_id)
    if prof is None:
        prof = state.profiles.add(UserProfile(user_id=user_id))
    return prof


def _resolve_voice(state: StateDep, requested: str) -> str:
    """Pick a voice the ACTIVE TTS model actually supports.

    The client may ask for a voice that isn't available on the configured model — e.g. an
    expressive ``gpt-4o-mini-tts`` voice (coral/sage/…) while the server runs ``tts-1``, or a
    blank/stale id. Passing an unsupported id makes the provider reject the call, which drops
    the client to the robotic browser voice. So map an unsupported request onto a supported
    voice (the configured default, else the first catalog voice) and keep the AI voice."""
    catalog = voice_catalog(state.settings)
    ids = [v["id"] for v in catalog]
    if not ids:
        return requested  # no server catalog (e.g. elevenlabs single-voice/http) — pass through
    want = (requested or "").strip()
    if want in ids:
        return want
    default = (state.settings.tts_voice or "").strip()
    return default if default in ids else ids[0]


@router.get("/prefs", response_model=NarrationPrefs)
def get_prefs(user: CurrentUser, state: StateDep) -> NarrationPrefs:
    """The user's read-aloud preferences. Auto-play is OFF by default -- summaries
    are read only on demand until the user turns the auto-play toggle on."""
    return _profile(state, user.id).narration


@router.put("/prefs", response_model=NarrationPrefs)
def update_prefs(
    body: NarrationPrefsUpdate, user: CurrentUser, state: StateDep
) -> NarrationPrefs:
    """Flip the auto-play toggle and/or remember the chosen voice (persists across
    devices, so the switch stays where the user set it)."""
    prof = _profile(state, user.id)
    data = body.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(prof.narration, field, value)
    state.profiles.add(prof)  # persist the mutation
    return prof.narration


@router.get("/voices")
def list_voices(user: CurrentUser, state: StateDep) -> dict:
    """The voice catalog for the read-aloud switch.

    ``server_tts`` says whether neural voices are available; when false, the
    client uses ``browser_fallback`` (the browser's built-in Web Speech voices)
    so the feature works with no provider configured. ``voices`` lists the
    server voices (id + display name + gender) for the active provider."""
    voices = voice_catalog(state.settings)
    return {
        "server_tts": state.speech.enabled,
        "provider": state.settings.tts_provider,
        "media_type": state.settings.tts_media_type,
        "default_voice": state.settings.tts_voice or (voices[0]["id"] if voices else ""),
        "voices": voices,
        # Always true: the browser can always read text with its own voices, so
        # the switch is never dead even without a server neural-voice source.
        "browser_fallback": True,
    }


@router.post("/speak")
def speak(body: TtsRequest, user: CurrentUser, state: StateDep) -> Response:
    """Read ``text`` aloud in an AI voice, returning audio bytes.

    501 when no server neural-voice source is configured -- the client then
    speaks with the browser voice. Audio is transient and marked no-store."""
    from jobsearch.engines.assistant.document_map import speak_geo

    # Expand geographic codes to full names for the voice ("New York, NY" -> "New York"),
    # so every spoken line — not just the document read-along — says the full state/country
    # name. Idempotent on text that was already expanded upstream (e.g. a map `speak_text`).
    text = speak_geo(body.text.strip())
    if not text:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "text is empty")
    if len(text) > _MAX_NARRATION_CHARS:
        raise HTTPException(
            413,  # content too large (constant name varies across Starlette versions)
            f"text too long to narrate (max {_MAX_NARRATION_CHARS} characters)",
        )
    if not state.speech.enabled:
        raise HTTPException(
            status.HTTP_501_NOT_IMPLEMENTED, "no neural-voice source configured"
        )
    instructions = (body.instructions or "").strip() or _FRIENDLY_TTS
    # Resolve to a voice the active model supports so an unsupported/stale id can't drop the
    # client to the robotic browser voice (it would otherwise 502 here).
    voice = _resolve_voice(state, body.voice)
    audio = state.speech.synthesize(text, voice=voice, instructions=instructions)
    if audio is None:
        detail = "voice source did not return audio"
        err = getattr(state.speech, "last_error", "")
        if err:
            detail = f"{detail} ({err})"
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail)
    return Response(
        content=audio,
        media_type=state.settings.tts_media_type,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/speakify")
def speakify_text(body: TtsRequest, user: CurrentUser) -> dict:
    """Return the SPEAKABLE form of ``text`` (geo codes expanded, acronyms spelled) without
    synthesizing audio — so a client using the BROWSER voice (or any TTS) still says
    "New York", not "N-Y". Pure + instant; use it on every line before speaking it."""
    from jobsearch.engines.assistant.document_map import speakify

    src = (body.text or "").strip()
    return {"text": speakify(src) if src else "", "original": src}


#: Cap the audio a single transcription accepts (~25 MB, matching common STT limits).
_MAX_AUDIO_BYTES = 25 * 1024 * 1024


class TranscribeOut(BaseModel):
    text: str
    provider: str = ""


@router.post("/transcribe", response_model=TranscribeOut)
async def transcribe(
    user: CurrentUser,
    state: StateDep,
    file: UploadFile = File(..., description="recorded audio (webm/ogg/mp3/wav/m4a)"),
    language: str = Form("", description="optional ISO language hint, e.g. 'en'"),
) -> TranscribeOut:
    """Transcribe recorded audio to text so **voice input works on any browser/device**
    — including those without the browser ``SpeechRecognition`` API (Firefox, many
    mobile browsers). The client records with ``MediaRecorder`` and POSTs the blob here;
    the returned text then goes to ``/assistant/interpret`` exactly like a typed command.

    Returns **501** when no server STT source is configured — the client then falls back
    to the browser's own ``SpeechRecognition`` where available. Audio is transient
    (never stored) and used only to produce the transcript."""
    if not state.transcribe.enabled:
        raise HTTPException(
            status.HTTP_501_NOT_IMPLEMENTED, "no speech-to-text source configured"
        )
    data = await file.read()
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "empty audio")
    if len(data) > _MAX_AUDIO_BYTES:
        raise HTTPException(413, f"audio too large (max {_MAX_AUDIO_BYTES // (1024 * 1024)} MB)")
    text = state.transcribe.transcribe(
        data,
        filename=file.filename or "audio.webm",
        content_type=file.content_type or "",
        # Browsers send a BCP-47 tag ("en-US"); Whisper wants ISO-639-1 ("en").
        language=_iso_639_1(language),
    )
    if text is None:
        detail = "transcription failed"
        err = getattr(state.transcribe, "last_error", "")
        if err:
            detail = f"{detail} ({err})"
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail)
    return TranscribeOut(text=text.strip(), provider=state.settings.stt_provider)
