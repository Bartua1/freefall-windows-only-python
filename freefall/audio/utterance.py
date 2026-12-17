"""Silence detection, transcript cleaning, and multilingual stop-word matching."""

from __future__ import annotations

import re
import unicodedata

from .vad import rms_dbfs

SILENCE_DBFS = -55.0
_WINDOW_S = 0.03


def heard_speech(pcm: bytes, rate: int) -> bool:
    step = max(2, int(rate * _WINDOW_S) * 2)
    return any(rms_dbfs(pcm[i : i + step]) > SILENCE_DBFS for i in range(0, len(pcm), step))


_TAGS = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*|[♪♫]+")


def clean_transcript(text: str) -> str:
    words = _TAGS.sub(" ", text or "")
    if not any(unicodedata.category(ch)[0] in "LN" for ch in words):
        return ""
    return " ".join(words.split())


def _norm(text: str) -> str:
    s = unicodedata.normalize("NFD", text.replace("’", "'").lower())
    s = "".join(
        " " if unicodedata.category(ch)[0] == "P" and ch not in "'-" else ch
        for ch in s
        if unicodedata.category(ch) != "Mn"
    )
    return " ".join(s.split()).strip(" '-")


_STOP_WORDS = {
    "stop", "stop it", "stop now", "stop that", "stop stop",
    "cancel", "cancel that", "cancel it", "abort", "halt", "never mind", "nevermind", "freeze",
    "arrête", "arrete", "arrêtez", "arretez", "arrête-toi", "arrête toi", "arrête ça", "stoppe", "annule", "annuler",
    "para", "pare", "detente", "alto", "cancela", "basta", "parar",
    "stopp", "abbrechen", "aufhören", "hör auf",
    "توقف", "وقف", "قف", "أوقف", "اوقف", "كفى", "إلغاء", "الغاء", "ألغ", "الغ",
    "रुको", "बंद करो", "रुक जाओ",
    "停", "停止", "停下", "别动", "取消",
    "止めて", "やめて", "ストップ", "止まれ",
    "멈춰", "그만", "정지",
    "стоп", "остановись", "хватит", "отмена",
}
_STOP_WORDS = {_norm(w) for w in _STOP_WORDS}
_POLITE = r"hey|ok|okay|please|freefall|s'il te plait|por favor|bitte|من فضلك"
_LEAD = re.compile(rf"^(?:(?:{_POLITE})\s+)+")
_TRAIL = re.compile(rf"(?:\s+(?:{_POLITE}))+$")


def is_stop(text: str) -> bool:
    s = _norm(clean_transcript(text))
    s = _TRAIL.sub("", _LEAD.sub("", s)).strip()
    if s in _STOP_WORDS:
        return True
    parts = s.split()
    return len(parts) in (2, 3) and len(set(parts)) == 1 and parts[0] in _STOP_WORDS
