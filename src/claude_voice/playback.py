from __future__ import annotations
from collections import deque
import math
import subprocess
import threading
import time
from typing import Callable
import sys
from .tts.base import TTSProvider


class PlaybackController:
    """Plays TTS one utterance at a time, in arrival order.

    New speech queues behind whatever is playing instead of cutting it off,
    so mid-task updates are heard in full. interrupt() (PTT press, the
    interrupt command) stops the current utterance and drops the queue.
    """

    def __init__(
        self,
        provider: TTSProvider,
        fallback: TTSProvider | None = None,
        max_duration_seconds: float = 60.0,
        on_idle: Callable[[], None] | None = None,
    ):
        self._provider = provider
        self._fallback = fallback
        self._max_duration_seconds = max_duration_seconds
        # Called when the last queued utterance finishes on its own; not
        # after interrupt(), which means the user cut it off.
        self._on_idle = on_idle
        self._current: subprocess.Popen | None = None
        # Timer that fires _watchdog_terminate() if the current subprocess
        # is still alive after max_duration_seconds. Cancelled on interrupt.
        self._watchdog: threading.Timer | None = None
        self._queue: deque[tuple[str, str]] = deque()  # (response_id, text)
        self._last: tuple[str, str] | None = None  # (response_id, text)
        # [start, end, text, rate] of recent utterances (time.monotonic();
        # end is None while playing; rate in words/s, None unless it played
        # to the end), so the spell listener can tell Claude's voice from
        # yours.
        self._history: deque[list] = deque(maxlen=32)
        # Speaking pace, learned from utterances that played to the end.
        self._words_per_s = 3.0
        # While held (the mic is recording), new speech waits in the queue.
        self._held = False
        self._lock = threading.Lock()

    def speak(self, text: str, response_id: str) -> bool:
        """Play now if idle, otherwise queue. False only if playback could
        not be started at all (both providers failed)."""
        with self._lock:
            if self._held or self._busy_locked():
                self._queue.append((response_id, text))
                return True
            return self._start_locked(text, response_id)

    def hold(self) -> None:
        """Queue new speech instead of playing it, so the mic that's
        recording doesn't hear it. Doesn't stop speech already playing."""
        with self._lock:
            self._held = True

    def release(self) -> None:
        """Stop holding, and play whatever queued up meanwhile."""
        with self._lock:
            self._held = False
            if self._busy_locked():
                return
            self._start_next_locked()

    def _start_next_locked(self) -> bool:
        while self._queue:
            response_id, text = self._queue.popleft()
            if self._start_locked(text, response_id):
                return True
        return False

    def _busy_locked(self) -> bool:
        return self._current is not None and self._current.poll() is None

    def _start_locked(self, text: str, response_id: str) -> bool:
        handle: subprocess.Popen | None = None
        try:
            handle = self._provider.speak(text)
        except Exception as e:
            print(f"[playback] primary TTS failed: {e}", file=sys.stderr)
            if self._fallback is not None:
                try:
                    handle = self._fallback.speak(text)
                except Exception as e2:
                    print(f"[playback] fallback also failed: {e2}", file=sys.stderr)
                    handle = None
        if handle is None:
            return False
        self._current = handle
        self._last = (response_id, text)
        self._history.append([time.monotonic(), None, text, None])
        # Auto-kill guard: if the subprocess is still alive after
        # max_duration_seconds, terminate it. Prevents zombie say/afplay
        # from blocking future PTT presses. Daemon-thread so it doesn't
        # keep the process alive on shutdown.
        timer = threading.Timer(
            self._max_duration_seconds,
            self._watchdog_terminate,
            args=(handle,),
        )
        timer.daemon = True
        self._watchdog = timer
        timer.start()
        threading.Thread(target=self._advance_when_done, args=(handle,), daemon=True).start()
        return True

    def _advance_when_done(self, handle: subprocess.Popen) -> None:
        """Wait for *handle* to finish, then start the next queued utterance.
        If it was interrupted, interrupt() already cleared _current and the
        queue, so there's nothing to advance to."""
        try:
            handle.wait()
        except Exception:
            pass
        with self._lock:
            if self._current is not handle:
                return
            self._current = None
            self._mark_ended_locked(finished=True)
            if self._watchdog is not None:
                self._watchdog.cancel()
                self._watchdog = None
            if self._held:
                if self._queue:
                    return  # not idle: it plays when the hold is released
            elif self._start_next_locked():
                return
        if self._on_idle is not None:
            self._on_idle()

    def _watchdog_terminate(self, handle: subprocess.Popen) -> None:
        try:
            if handle.poll() is None:
                handle.terminate()
        except Exception:
            pass

    def interrupt(self) -> None:
        # Snapshot state under the lock, then do the potentially-slow
        # terminate/wait outside so we don't hold up other callers.
        with self._lock:
            proc = self._current
            watchdog = self._watchdog
            self._current = None
            self._watchdog = None
            self._queue.clear()
            self._mark_ended_locked()
        if watchdog is not None:
            watchdog.cancel()
        if proc is None or proc.poll() is not None:
            return
        # Robust kill: SIGTERM → short wait → SIGKILL if still alive.
        # Ensures the audio device is released before the next PTT press
        # opens an InputStream.
        try:
            proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass  # zombie — leave it to the OS reaper
        except Exception:
            pass

    def _mark_ended_locked(self, finished: bool = False) -> None:
        if not self._history or self._history[-1][1] is not None:
            return
        entry = self._history[-1]
        entry[1] = time.monotonic()
        words, secs = len(entry[2].split()), entry[1] - entry[0]
        if finished and words >= 3 and secs >= 1.0:
            # Cut-off utterances would make the pace look faster than it is.
            entry[3] = words / secs
            self._words_per_s = 0.7 * self._words_per_s + 0.3 * entry[3]

    def spoken_between(
        self, start: float, end: float, lag: float = 1.0, slack: float = 2.0,
    ) -> list[str]:
        """The words that were likely coming out of the speaker from *start*
        to *end* (time.monotonic()), one string per utterance. Positions are
        estimated from the speaking pace, so *slack* seconds of words are
        added either side. *lag* allows for speakers (Bluetooth, mostly)
        that play behind the process."""
        now = time.monotonic()
        spoken = []
        with self._lock:
            for s, e, text, rate in self._history:
                if s > end or (e if e is not None else now) + lag < start:
                    continue
                rate = rate or self._words_per_s
                words = text.split()
                first = max(0, math.floor((start - lag - slack - s) * rate))
                last = max(0, math.ceil((end + slack - s) * rate))
                if first < last:
                    spoken.append(" ".join(words[first:last]))
        return [t for t in spoken if t]

    def clear_queue(self) -> None:
        """Drop waiting utterances but let the current one finish."""
        with self._lock:
            self._queue.clear()

    def is_playing(self) -> bool:
        with self._lock:
            return self._busy_locked() or bool(self._queue)

    def replay_last(self) -> bool:
        # Replay is an explicit request: play it now rather than queueing.
        with self._lock:
            last = self._last
        if last is None:
            return False
        self.interrupt()
        return self.speak(last[1], last[0])
