"""Optional voice: push-to-talk speech-to-text and spoken replies.

STT runs locally with faster-whisper (`pip install "freefall[voice]"`) or
through any OpenAI-compatible /audio/transcriptions endpoint (a local
whisper server, Groq, OpenAI, ...). Spoken replies use the OS voice, so
they need no extra packages.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import threading
import wave

SAMPLE_RATE = 16000


class VoiceUnavailable(RuntimeError):
    pass


class Recorder:
    def __init__(self) -> None:
        try:
            import numpy  # noqa: F401
            import sounddevice  # noqa: F401
        except ImportError as e:  # pragma: no cover - depends on extras
            raise VoiceUnavailable('Microphone support needs: pip install "freefall[voice]"') from e
        self._chunks: list = []
        self._stream = None

    @property
    def recording(self) -> bool:
        return self._stream is not None

    def start(self) -> None:
        import sounddevice as sd

        self._chunks = []

        def callback(indata, frames, time_info, status):  # noqa: ARG001
            self._chunks.append(indata.copy())

        self._stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", callback=callback)
        self._stream.start()

    def stop(self):
        import numpy as np

        if self._stream is None:
            return np.zeros(0, dtype="float32")
        self._stream.stop()
        self._stream.close()
        self._stream = None
        if not self._chunks:
            return np.zeros(0, dtype="float32")
        return np.concatenate(self._chunks)[:, 0]


def _to_wav(audio) -> bytes:
    import numpy as np

    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return buf.getvalue()


class Transcriber:
    def __init__(self, voice_cfg: dict):
        self.cfg = voice_cfg
        self.backend = str(voice_cfg.get("stt", "local")).lower()
        self._model = None
        self._lock = threading.Lock()

    def check(self) -> str | None:
        """None if usable, otherwise a human-readable reason."""
        if self.backend == "off":
            return "Voice input is turned off (voice.stt = 'off')."
        try:
            import numpy  # noqa: F401
            import sounddevice  # noqa: F401
        except ImportError:
            return 'Voice input needs: pip install "freefall[voice]"'
        if self.backend == "local":
            try:
                import faster_whisper  # noqa: F401
            except ImportError:
                return 'Local speech recognition needs: pip install "freefall[voice]"'
        elif self.backend == "api" and not self.cfg.get("stt_base_url"):
            return "Set voice.stt_base_url for stt = 'api'."
        return None

    def preload(self) -> None:
        if self.backend == "local" and self.check() is None:
            threading.Thread(target=self._load, daemon=True).start()

    def _load(self):
        with self._lock:
            if self._model is None:
                from faster_whisper import WhisperModel

                self._model = WhisperModel(self.cfg.get("whisper_model", "base.en"),
                                           device="auto", compute_type="default")
            return self._model

    def transcribe(self, audio) -> str:
        if len(audio) < SAMPLE_RATE * 0.3:
            return ""
        lang = self.cfg.get("language") or None
        if self.backend == "api":
            from openai import OpenAI

            client = OpenAI(base_url=self.cfg["stt_base_url"],
                            api_key=self.cfg.get("stt_api_key") or os.environ.get("FREEFALL_STT_API_KEY")
                            or "not-needed")
            kwargs = {"model": self.cfg.get("stt_model", "whisper-1"),
                      "file": ("speech.wav", _to_wav(audio), "audio/wav")}
            if lang:
                kwargs["language"] = lang
            return client.audio.transcriptions.create(**kwargs).text.strip()
        model = self._load()
        segments, _ = model.transcribe(audio, language=lang, beam_size=1, vad_filter=True)
        return " ".join(s.text.strip() for s in segments).strip()


# -- spoken replies ------------------------------------------------------------------------
_speaker: subprocess.Popen | None = None


def stop_speaking() -> None:
    global _speaker
    if _speaker and _speaker.poll() is None:
        _speaker.terminate()
    _speaker = None


def speak(text: str) -> None:
    """Say text with the OS voice without blocking. Silently does nothing if unavailable."""
    global _speaker
    stop_speaking()
    text = text.strip()
    if not text:
        return
    env = dict(os.environ, FREEFALL_SAY=text)
    if sys.platform == "darwin":
        cmd = ["say", text]
    elif sys.platform == "win32":
        cmd = ["powershell", "-NoProfile", "-Command",
               "Add-Type -AssemblyName System.Speech; "
               "(New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak($env:FREEFALL_SAY)"]
    else:
        tool = next((t for t in ("spd-say", "espeak-ng", "espeak") if shutil.which(t)), None)
        if not tool:
            return
        cmd = [tool, "--wait", text] if tool == "spd-say" else [tool, text]
    try:
        _speaker = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        _speaker = None
