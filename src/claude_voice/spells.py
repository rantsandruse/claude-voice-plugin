"""Spoken phrases ("spells") that control the plugin.

Two kinds:

- Said at the end of a message ("expecto patronum" to send, "mumbo jumbo"
  to throw it away). These are found in text the transcriber already
  produces, so they need nothing extra.
- Said any time ("open sesame" to start talking, "shut up Claude" to
  stop Claude, "bye bye Claude" to end a conversation). SpellListener keeps a
  mic open while you're not recording, and transcribes stretches of
  speech locally to look for them.

Matching is loose: the transcriber spells made-up words however it likes
("expect a patronum", "bye bye cloud"), so phrases are compared with spaces
removed and a similarity threshold rather than exactly.
"""
from __future__ import annotations
from collections import deque
from difflib import SequenceMatcher
from typing import Callable
import re
import sys
import threading
import time
import numpy as np

from .endpoint import SAMPLE_RATE, SpeechFn, silero_speech

_WORD = re.compile(r"[A-Za-z']+")


def _squash(words: list[str]) -> str:
    return "".join(words).lower().replace("'", "")


def _best_match(words: list[str], phrase: str, threshold: float, trailing: bool) -> int | None:
    """Index of the first word of the best run of *words* that sounds like
    *phrase*, or None. With *trailing*, only runs ending at the last word."""
    target = _squash(phrase.split())
    if not target or not words:
        return None
    n_phrase = len(phrase.split())
    best, best_ratio = None, threshold
    for n in range(1, n_phrase + 3):
        starts = [len(words) - n] if trailing else range(len(words) - n + 1)
        for i in starts:
            if i < 0:
                continue
            ratio = SequenceMatcher(None, _squash(words[i:i + n]), target).ratio()
            if ratio >= best_ratio:
                best, best_ratio = i, ratio
    return best


def phrase_list(value: str | list[str]) -> list[str]:
    """A spell setting as a list: one phrase, several, or none ("")."""
    if isinstance(value, str):
        value = [value]
    return [p for p in value if p]


def heard(text: str, phrase: str, threshold: float) -> bool:
    """True if *phrase* (or something close) is anywhere in *text*."""
    words = [m.group() for m in _WORD.finditer(text)]
    return _best_match(words, phrase, threshold, trailing=False) is not None


def strip_trailing(text: str, phrase: str, threshold: float) -> str | None:
    """*text* without *phrase* at its end, or None if it doesn't end with
    it. "Run the tests. Expecto patronum." -> "Run the tests." """
    matches = list(_WORD.finditer(text))
    i = _best_match([m.group() for m in matches], phrase, threshold, trailing=True)
    if i is None:
        return None
    return text[:matches[i].start()].rstrip(" ,;:-")


class SpellListener:
    """Keeps a mic open and calls on_spell(name, start, end) when one of
    *phrases* ({name: phrase or [phrases]}) is heard. start and end are the
    time.monotonic() span of the speech it was heard in, so the daemon can
    tell whether that was Claude's own voice.

    A cheap speech detector runs on the last few seconds once a second; the
    transcriber only runs when there's speech it hasn't checked yet, so a
    quiet room costs almost nothing. While *is_paused()* is true (you're
    recording, or your message is being transcribed) audio is ignored.
    """

    def __init__(
        self,
        phrases: dict[str, str | list[str]],
        transcribe: Callable[[np.ndarray], str],
        is_paused: Callable[[], bool],
        on_spell: Callable[[str, float, float], None],
        threshold: float = 0.8,
        speech: SpeechFn = silero_speech,
        window_s: float = 3.0,
        interval: float = 1.0,
        open_stream: Callable[[Callable], object] | None = None,
    ):
        self._phrases = {name: phrase_list(p) for name, p in phrases.items() if phrase_list(p)}
        self._transcribe = transcribe
        self._is_paused = is_paused
        self._on_spell = on_spell
        self._threshold = threshold
        self._speech = speech
        self._window = int(window_s * SAMPLE_RATE)
        self._interval = interval
        self._open_stream = open_stream or _open_input_stream
        self._chunks: deque[np.ndarray] = deque()
        # Samples received since start, and how far speech has been checked.
        self._seen = [0]
        self._checked_until = 0
        self._stream = None
        self._callback = None  # strong ref for the audio thread
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        chunks, seen, window = self._chunks, self._seen, self._window

        def _cb(indata, frames, time_info, status):
            chunks.append(indata[:, 0].copy())
            seen[0] += len(indata)
            # Keep a little more than one window.
            while chunks and sum(len(c) for c in chunks) - len(chunks[0]) > window:
                chunks.popleft()

        self._callback = _cb
        try:
            self._stream = self._open_stream(_cb)
        except Exception as e:
            print(f"[spells] mic unavailable, spells off: {e}", file=sys.stderr)
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(self._stop,), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def _recent(self) -> np.ndarray | None:
        chunks = list(self._chunks)
        if not chunks:
            return None
        audio = np.concatenate(chunks)[-self._window:]
        return audio.astype(np.float32) / 32768.0

    def _run(self, stop: threading.Event) -> None:
        while not stop.wait(self._interval):
            try:
                self._check()
            except Exception as e:
                print(f"[spells] check failed: {e}", file=sys.stderr)

    def _check(self) -> None:
        if self._is_paused():
            # Don't hear the tail of your own message once recording ends.
            self._chunks.clear()
            self._checked_until = self._seen[0]
            return
        now = time.monotonic()
        audio = self._recent()
        if audio is None or len(audio) < SAMPLE_RATE // 2:
            return
        regions = self._speech(audio)
        if not regions:
            return
        window_s = len(audio) / SAMPLE_RATE
        span = (now - window_s + regions[0][0], now - window_s + regions[-1][1])
        # Absolute sample where the latest speech ends.
        speech_end = self._seen[0] - len(audio) + int(regions[-1][1] * SAMPLE_RATE)
        if speech_end <= self._checked_until:
            return
        self._checked_until = self._seen[0]
        text = self._transcribe(audio)
        if not text:
            return
        names = [name for name, phrases in self._phrases.items()
                 if any(heard(text, p, self._threshold) for p in phrases)]
        if len(names) > 1:
            # Nobody says "open sesame, shut up Claude" in one breath. On
            # unclear audio Whisper sometimes just repeats its hint (the
            # list of spells) back, so this is almost always that.
            print(f"[spells] ignoring {'+'.join(names)}: looks like the hint echoed: {text!r}",
                  file=sys.stderr)
            return
        if names:
            print(f"[spells] heard {names[0]}: {text!r}", file=sys.stderr)
            self._chunks.clear()
            self._on_spell(names[0], *span)


def _open_input_stream(callback):
    import sounddevice as sd
    stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16", callback=callback)
    stream.start()
    return stream
