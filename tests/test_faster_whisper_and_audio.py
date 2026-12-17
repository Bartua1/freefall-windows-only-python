"""Tests for offline Faster-Whisper /models discovery, VAD, audio resampling, and VoicePipeline."""

from __future__ import annotations

import array
import asyncio
import math
import pathlib
import sys
import tempfile
import types
import unittest

from freefall.audio.early import EarlyTranscriber
from freefall.audio.faster_whisper_stt import (
    FasterWhisperSTT,
    LocalSpeechError,
    discover_local_models,
    resolve_model_path,
)
from freefall.audio.sources import read_wav, resample, write_wav
from freefall.audio.stt import FakeSTT
from freefall.audio.utterance import clean_transcript, heard_speech, is_stop
from freefall.audio.vad import EnergyVAD
from freefall.audio.voice import VoicePipeline
from freefall.decide.local import LocalDecider


def _tone_pcm(hz: float = 440.0, rate: int = 16000, ms: int = 300, amp: int = 8000) -> bytes:
    n = rate * ms // 1000
    samples = array.array("h", (int(amp * math.sin(2 * math.pi * hz * i / rate)) for i in range(n)))
    return samples.tobytes()


class TestFasterWhisperLocalModels(unittest.TestCase):
    def test_discover_and_resolve_models_strictly_local(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            models_dir = pathlib.Path(tmp) / "models"
            models_dir.mkdir()
            self.assertEqual(discover_local_models(models_dir), [])
            with self.assertRaises(LocalSpeechError):
                resolve_model_path(models_dir, "auto")

            m1 = models_dir / "faster-whisper-base"
            m1.mkdir()
            (m1 / "model.bin").write_bytes(b"ct2")
            m2 = models_dir / "faster-whisper-small"
            m2.mkdir()
            (m2 / "model.bin").write_bytes(b"ct2")

            found = discover_local_models(models_dir)
            self.assertEqual([m["name"] for m in found], ["faster-whisper-base", "faster-whisper-small"])
            self.assertEqual(resolve_model_path(models_dir, "auto"), m1.resolve())
            self.assertEqual(resolve_model_path(models_dir, "faster-whisper-small"), m2.resolve())
            with self.assertRaises(LocalSpeechError):
                resolve_model_path(models_dir, "Systran/faster-whisper-large-v3")

    def test_faster_whisper_stt_calls_local_files_only(self) -> None:
        calls: list[dict] = []

        class _Seg:
            def __init__(self, text: str) -> None:
                self.text = text

        class _FakeWhisperModel:
            def __init__(self, model_size_or_path, **kwargs) -> None:
                calls.append({"path": model_size_or_path, "init_kwargs": kwargs})

            def transcribe(self, audio, **kwargs):
                calls.append({"transcribe_kwargs": kwargs})
                return [_Seg("open"), _Seg("notepad")], None

        fake_mod = types.ModuleType("faster_whisper")
        fake_mod.WhisperModel = _FakeWhisperModel

        with tempfile.TemporaryDirectory() as tmp:
            models_dir = pathlib.Path(tmp) / "models"
            mdir = models_dir / "faster-whisper-small"
            mdir.mkdir(parents=True)
            (mdir / "model.bin").write_bytes(b"weights")

            old_mod = sys.modules.get("faster_whisper")
            sys.modules["faster_whisper"] = fake_mod
            try:
                stt = FasterWhisperSTT(models_dir=models_dir, model_name="faster-whisper-small", language="en")
                text = asyncio.run(stt.transcribe(_tone_pcm(rate=24000, ms=120), 24000))
            finally:
                if old_mod is None:
                    sys.modules.pop("faster_whisper", None)
                else:
                    sys.modules["faster_whisper"] = old_mod

            self.assertEqual(text, "open notepad")
            self.assertEqual(calls[0]["path"], str(mdir.resolve()))
            self.assertTrue(calls[0]["init_kwargs"]["local_files_only"])
            self.assertEqual(calls[1]["transcribe_kwargs"]["language"], "en")


class TestAudioAndVoicePipeline(unittest.TestCase):
    def test_wav_roundtrip_and_resample(self) -> None:
        pcm = _tone_pcm(rate=24000, ms=100)
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "test.wav"
            write_wav(p, pcm, 24000)
            got, rate = read_wav(p)
            self.assertEqual(rate, 24000)
            self.assertEqual(got, pcm)
        down = resample(pcm, 24000, 16000)
        self.assertEqual(len(down) // 2, len(pcm) // 2 * 16000 // 24000)

    def test_vad_utterance_and_pipeline(self) -> None:
        self.assertEqual(clean_transcript("[BLANK_AUDIO] (cough)"), "")
        self.assertEqual(clean_transcript("open notepad [click]"), "open notepad")
        self.assertTrue(is_stop("stop"))
        self.assertTrue(is_stop("por favor para"))
        self.assertFalse(is_stop("stop the timer"))

        tone = _tone_pcm(rate=16000, ms=240, amp=12000)
        silence = b"\x00\x00" * (16000 * 600 // 1000)
        self.assertTrue(heard_speech(tone, 16000))
        self.assertFalse(heard_speech(silence, 16000))

        vad = EnergyVAD(rate=16000)
        evs = []
        step = 16000 * 30 // 1000 * 2
        for buf in (tone, silence):
            for i in range(0, len(buf), step):
                evs.extend(vad.feed(buf[i : i + step]))
        kinds = [e.kind for e in evs]
        self.assertIn("start", kinds)
        self.assertIn("end", kinds)

        finals: list[str] = []

        async def chunks():
            for buf in (tone, silence):
                for i in range(0, len(buf), step):
                    yield buf[i : i + step], 16000

        async def on_final(t: str) -> None:
            finals.append(t)

        pipe = VoicePipeline(stt=FakeSTT("open notepad"), decider=LocalDecider(), on_final=on_final)
        asyncio.run(pipe.run(chunks()))
        self.assertEqual(finals, ["open notepad"])

    def test_early_transcriber_triggers_on_pause(self) -> None:
        async def run():
            et = EarlyTranscriber(FakeSTT("scroll down"), rate=16000, pause_ms=120)
            tone = _tone_pcm(rate=16000, ms=120, amp=10000)
            quiet = b"\x00\x00" * (16000 * 180 // 1000)
            et.feed(tone, tone)
            et.feed(quiet, tone + quiet)
            return await et.take()

        self.assertEqual(asyncio.run(run()), "scroll down")


if __name__ == "__main__":
    unittest.main()
