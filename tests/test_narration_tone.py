"""Friendly voice + friendly language.

- ``POST /narration/speak`` steers the TTS with a warm, friendly tone instruction
  by default, and honours a per-request override.
- ``soften_tone`` rewrites harsh criticism ("fails"/"lacks"/"weak"/"poor") into
  warm, constructive wording for anything the user reads, without mangling neutral
  descriptors like "weak verbs".
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.engines.resume_assistant import soften_tone


# --- soften_tone ------------------------------------------------------------

def test_soften_tone_removes_harsh_words():
    assert "fail" not in soften_tone("This fails to quantify impact.").lower()
    assert "lacks" not in soften_tone("Your summary lacks metrics.").lower()
    s = soften_tone("The summary is weak and the bullets are poor.")
    assert "weak" not in s.lower() and "poor" not in s.lower()


def test_soften_tone_keeps_meaning_and_metrics_word():
    assert "metrics" in soften_tone("Your summary lacks metrics.")
    assert "quantify" in soften_tone("It fails to quantify impact.")


def test_soften_tone_handles_failing_and_violates():
    s = soften_tone("It violates the XYZ formula by failing to provide unique accomplishments.")
    assert "violat" not in s.lower() and "failing" not in s.lower()
    assert "provide unique accomplishments" in s  # meaning preserved


def test_soften_tone_scrubs_bare_weak_and_poor():
    # bare "weak"/"poor" descriptors ("weak verbs", "poor wording") become "generic".
    assert soften_tone("Replace weak verbs with strong ones.") == "Replace generic verbs with strong ones."
    assert "weak" not in soften_tone("Use of weak phrases like 'assisted with'.").lower()
    assert "poor" not in soften_tone("The wording is poor and generic.").lower()


def test_soften_tone_empty():
    assert soften_tone("") == ""


# --- /narration/speak tone instruction --------------------------------------

class _RecordingSpeech:
    """Fake TTS that records the kwargs it was called with."""

    enabled = True
    last: dict = {}

    def synthesize(self, text: str, *, voice: str = "", instructions: str = ""):
        _RecordingSpeech.last = {"text": text, "voice": voice, "instructions": instructions}
        return b"AUDIOBYTES"


def _client_with_recording_speech():
    state = AppState()
    state.speech = _RecordingSpeech()
    return TestClient(create_app(state=state))


def _auth(client, email="tone@demo.com"):
    client.post("/api/v1/auth/register",
                json={"email": email, "password": "supersecret12", "full_name": "T"})
    tok = client.post("/api/v1/auth/login",
                      json={"email": email, "password": "supersecret12"}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def test_speak_passes_default_friendly_instruction():
    _RecordingSpeech.last = {}
    client = _client_with_recording_speech()
    h = _auth(client)
    r = client.post("/api/v1/narration/speak", headers=h, json={"text": "Hello", "voice": "coral"})
    assert r.status_code == 200, r.text
    assert r.content == b"AUDIOBYTES"
    instr = _RecordingSpeech.last["instructions"].lower()
    assert "friendly" in instr and "warm" in instr  # the default warm tone
    assert _RecordingSpeech.last["voice"] == "coral"


def test_speak_respects_instruction_override():
    _RecordingSpeech.last = {}
    client = _client_with_recording_speech()
    h = _auth(client, email="tone2@demo.com")
    r = client.post("/api/v1/narration/speak", headers=h,
                    json={"text": "Hi there", "instructions": "Speak slowly and calmly."})
    assert r.status_code == 200
    assert _RecordingSpeech.last["instructions"] == "Speak slowly and calmly."


# --- voice resolution: never drop to the robotic browser voice over a bad id ----
def _client_with_openai_catalog():
    from jobsearch.config import Settings
    from jobsearch.engines.integration import MockTokenExchanger

    # tts-1 catalog = stock voices (alloy…shimmer); default voice = shimmer.
    state = AppState(settings=Settings(tts_provider="openai", tts_api_key="k", tts_voice="shimmer"),
                     exchanger=MockTokenExchanger())
    state.speech = _RecordingSpeech()
    return TestClient(create_app(state=state))


def test_unsupported_voice_falls_back_to_a_supported_one_not_the_browser():
    _RecordingSpeech.last = {}
    client = _client_with_openai_catalog()
    h = _auth(client, email="voice1@demo.com")
    # "coral" is a gpt-4o-mini-tts-only voice — unsupported on tts-1. Must NOT be passed
    # through (that would 502 -> robotic browser voice); resolves to the default "shimmer".
    r = client.post("/api/v1/narration/speak", headers=h, json={"text": "Hi", "voice": "coral"})
    assert r.status_code == 200 and r.content == b"AUDIOBYTES"
    assert _RecordingSpeech.last["voice"] == "shimmer"


def test_supported_voice_is_kept_as_is():
    _RecordingSpeech.last = {}
    client = _client_with_openai_catalog()
    h = _auth(client, email="voice2@demo.com")
    r = client.post("/api/v1/narration/speak", headers=h, json={"text": "Hi", "voice": "nova"})
    assert r.status_code == 200 and _RecordingSpeech.last["voice"] == "nova"


def test_blank_voice_resolves_to_the_default_voice():
    _RecordingSpeech.last = {}
    client = _client_with_openai_catalog()
    h = _auth(client, email="voice3@demo.com")
    r = client.post("/api/v1/narration/speak", headers=h, json={"text": "Hi"})
    assert r.status_code == 200 and _RecordingSpeech.last["voice"] == "shimmer"
