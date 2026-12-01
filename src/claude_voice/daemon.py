from __future__ import annotations
from pathlib import Path
from typing import Callable
import hashlib
import importlib.util
import os
import re
import threading
import subprocess
import sys
import time

import rumps
from PyObjCTools.AppHelper import callAfter

from .config import Config, CONFIG_DIR, TTS_MODES, load_config, save_tts_mode, load_dotenv_if_present, secrets as read_secrets
from .hotkey import HotkeyListener, HotkeyEvent
from .endpoint import EndpointDetector
from .preview import LivePreview
from .spells import SpellListener, heard, phrase_list, strip_trailing
from .recorder import Recorder
from .playback import PlaybackController
from .ipc import IPCServer, SOCKET_PATH
from .inject import frontmost_app, inject, press_escape
from .stt.whisper_local import WhisperLocalProvider
from .stt.deepgram import DeepgramProvider
from .tts.say import SayProvider
from .tts.elevenlabs import ElevenLabsProvider


def _make_stt(config: Config, secrets: dict[str, str | None]):
    if config.stt.provider == "deepgram" and secrets.get("DEEPGRAM_API_KEY"):
        return DeepgramProvider(config.stt.deepgram, secrets["DEEPGRAM_API_KEY"])
    # Imported lazily so a broken or missing native wheel can't stop the
    # daemon from starting; faster-whisper is always installed as a fallback.
    if config.stt.provider == "whisper_cpp":
        if importlib.util.find_spec("pywhispercpp") is not None:
            from .stt.whisper_cpp import WhisperCppProvider
            return WhisperCppProvider(config.stt.whisper_cpp)
        print("[daemon] pywhispercpp not installed; falling back to whisper_local", file=sys.stderr)
    if config.stt.provider == "parakeet":
        from .stt.parakeet import ParakeetProvider
        return ParakeetProvider(config.stt.parakeet)
    return WhisperLocalProvider(config.stt.whisper_local)


def _make_tts_primary(config: Config, secrets: dict[str, str | None]):
    if config.tts.provider == "elevenlabs" and secrets.get("ELEVENLABS_API_KEY"):
        return ElevenLabsProvider(config.tts.elevenlabs, secrets["ELEVENLABS_API_KEY"])
    return SayProvider(config.tts.say)


def _default_dispatch(fn: Callable, args: tuple) -> None:
    threading.Thread(target=fn, args=args, daemon=True).start()


def _mode_command(text: str) -> str | None:
    """'verbatim' or 'summary' (optionally followed by 'mode') as the whole
    utterance, case-insensitive, allowing Whisper punctuation drift
    ('Verbatim.'). Returns the mode, or None — 'please summarize verbatim'
    pastes normally."""
    token = " ".join(text.strip().lower().rstrip(".,!?").split())
    token = token.removesuffix(" mode")
    return token if token in TTS_MODES else None


def _is_more_command(text: str) -> bool:
    """'more' or 'tell me more' as the whole utterance: speak the last reply
    in full instead of its summary."""
    token = " ".join(text.strip().lower().rstrip(".,!?").split())
    return token in ("more", "tell me more")


_REPEAT_PHRASES = {
    "repeat", "repeat that", "repeat it", "can you repeat", "can you repeat that",
    "could you repeat that", "again", "say that again", "say it again",
    "can you say that again", "come again", "what did you say", "what was that",
    "previously", "before",
}


def _is_repeat_command(text: str) -> bool:
    """A short phrase as the whole utterance: say the last reply again, as
    it was spoken, without asking Claude. Punctuation and a leading or
    trailing "please" are ignored ("Can you repeat that, please?")."""
    words = re.sub(r"[^\w\s']", " ", text.lower()).split()
    if words[:1] == ["please"]:
        words = words[1:]
    if words[-1:] == ["please"]:
        words = words[:-1]
    return " ".join(words) in _REPEAT_PHRASES


# Apps where Escape stops Claude Code. Escape for "shut up Claude" only goes to
# these, or to the app the last message was pasted into.
_TERMINAL_APPS = {
    "com.apple.Terminal", "com.googlecode.iterm2", "com.mitchellh.ghostty",
    "dev.warp.Warp-Stable", "net.kovidgoyal.kitty", "io.alacritty",
    "com.github.wez.wezterm", "com.microsoft.VSCode",
}

# STT providers that run on this Mac. The always-on listener only uses
# these, so room audio is never sent anywhere.
_LOCAL_STT = {"whisper_cpp", "whisper_local", "parakeet"}


def _text_key(text: str) -> str:
    """Short deterministic fingerprint for TTS dedup. Truncated SHA-1 to keep
    memory bounded across long sessions — collision-safe within a single turn's
    handful of speak calls."""
    return hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()[:16]


# Per-turn memory of spoken source texts; a turn rarely has more than a
# handful of distinct assistant text blocks.
_MAX_SPOKEN_KEYS = 64


class DaemonCore:
    """Non-UI wiring; VoiceDaemon adds the menu-bar shell."""
    def __init__(
        self,
        config: Config,
        recorder: Recorder,
        hotkey_listener: HotkeyListener,
        stt,
        playback: PlaybackController,
        ipc: IPCServer,
        inject_fn: Callable[[str], None],
        on_state_change: Callable[[str], None],
        dispatch: Callable[[Callable, tuple], None] | None = None,
        preview: LivePreview | None = None,
        make_endpoint: Callable[..., EndpointDetector] | None = None,
        frontmost_fn: Callable[[], str | None] | None = None,
        escape_fn: Callable[[], None] | None = None,
    ):
        self._config = config
        self._recorder = recorder
        self._hotkey = hotkey_listener
        self._stt = stt
        self._playback = playback
        self._ipc = ipc
        self._inject = inject_fn
        self._on_state_change = on_state_change
        self._dispatch = dispatch or _default_dispatch
        self._preview = preview
        # Tap-to-talk: builds an end-of-speech detector for a hands-free
        # recording. None disables tap-to-talk.
        self._make_endpoint = make_endpoint
        self._endpoint: EndpointDetector | None = None
        self._recording = False
        # True while a tapped recording is waiting for silence. Whoever flips
        # it back (second tap or the detector) owns ending the recording.
        self._handsfree = False
        # The second tap that stops a hands-free recording also produces a
        # release event; this swallows it.
        self._swallow_release = False
        self._last_spoken_response_id: str | None = None
        # Text fingerprint of the last spoken text. Used together with
        # response_id so a same-id message whose text has grown (streaming
        # append, resummary drift) still gets spoken instead of deduped away.
        self._last_spoken_text_key: str | None = None
        # Monotonic turn counter, incremented on each successful PTT_UP.
        # The hook snapshots this before its blocking work (Haiku summarize).
        # A speak that arrives stamped with an older generation means the
        # user has already moved to a new turn while the hook was in flight;
        # we drop it rather than speak the prior turn's response late.
        self._current_generation: int = 0
        # Fingerprints of the *original* (pre-summary) text already spoken
        # this turn. PreToolUse fires once per tool call and re-sends the same
        # assistant text each time; when that text is summarized, Haiku words
        # it differently on every call, so deduping on the spoken text let
        # each rewording through and interrupt the last. Cleared on new_turn.
        self._spoken_source_keys: list[str] = []
        # Unsummarized text of the last reply spoken, for the "more" command.
        self._last_full_text: str | None = None
        # The last reply as it was spoken, for the "repeat" command.
        self._last_text: str | None = None
        # Conversation mode (started by a tap): after Claude's final spoken reply,
        # the mic reopens by itself until a reopened mic hears nothing.
        self._conversation = False
        # Set when a conversation message is pasted; the final reply to it
        # is what reopens the mic. Prompts typed or sent from the phone
        # never set it, so their replies don't open the Mac's mic.
        self._awaiting_reply = False
        # The final reply arrived; reopen once its speech finishes.
        self._reopen_pending = False
        # App the last conversation message was pasted into. The mic only
        # reopens if it's still in front, so speech can't land elsewhere.
        self._conversation_app: str | None = None
        self._frontmost = frontmost_fn
        self._escape = escape_fn
        # Between a prompt being submitted and its final reply: what "shut
        # up Claude" stops with Escape. Cleared after one Escape, so a turn that
        # ends without a spoken reply can't lead to a double Escape (which
        # opens Claude Code's rewind menu).
        self._claude_working = False
        # App the last message was pasted into.
        self._paste_app: str | None = None
        # A thrown-away conversation message: listen again once the
        # transcribe job is done.
        self._reopen_after_job = False
        self._recording_started_at = 0.0
        self._busy = False
        self._lock = threading.Lock()

    def start(self) -> None:
        self._hotkey.start()
        self._ipc.start()
        self._on_state_change("idle")

    def stop(self) -> None:
        self._hotkey.stop()
        self._ipc.stop()

    def handle_hotkey(self, event: HotkeyEvent) -> None:
        if event == HotkeyEvent.PTT_DOWN:
            with self._lock:
                # A manual press takes over from any pending reopen.
                self._reopen_pending = False
                stop_handsfree = self._handsfree
                if stop_handsfree:
                    self._handsfree = False
                    self._swallow_release = True
                endpoint = self._endpoint
            if stop_handsfree:
                self._stop_endpoint()
                if self._conversation and endpoint is not None and not endpoint.heard_speech:
                    # Tapped before saying anything: that's "stop", not "send".
                    self._end_conversation("tapped to stop")
                    self._discard_recording()
                    return
                # Second tap: send now instead of waiting for silence.
                self._finish_recording()
                return
            if self._playback.is_playing():
                self._playback.interrupt()
            self._begin_recording("start")
        elif event in (HotkeyEvent.PTT_UP, HotkeyEvent.TAP_UP):
            with self._lock:
                if self._swallow_release:
                    self._swallow_release = False
                    return
            if event == HotkeyEvent.TAP_UP and self._make_endpoint is not None:
                if self._recording:
                    conv = self._config.conversation
                    if conv.enabled:
                        with self._lock:
                            started = not self._conversation
                            self._conversation = True
                        if started:
                            print("[daemon] conversation started", file=sys.stderr)
                        self._start_handsfree(silence_s=conv.end_silence_ms / 1000)
                    else:
                        self._start_handsfree()
                return
            self._finish_recording()

    def _begin_recording(self, tick: str) -> bool:
        # If Recorder.start() throws (PortAudio internal state gone stale,
        # mic permission revoked, device disappeared), surface it to the
        # user immediately instead of letting pynput swallow the traceback.
        try:
            self._recorder.start()
        except Exception as e:
            print(f"[daemon] recorder start failed: {e}", file=sys.stderr)
            self._on_state_change("error")
            self._play_tick("busy")
            return False
        self._recording = True
        started = self._recording_started_at = time.monotonic()
        # Claude's speech waits while the mic records, so it isn't recorded.
        self._playback.hold()
        timer = threading.Timer(self._config.hotkey.max_hold_s, self._end_long_hold, args=(started,))
        timer.daemon = True
        timer.start()
        self._on_state_change("recording")
        self._play_tick(tick)
        if self._preview is not None:
            self._preview.start()
        return True

    def _end_long_hold(self, started: float) -> None:
        """The key has been held for hotkey.max_hold_s: send it now."""
        with self._lock:
            if not self._recording or self._handsfree or self._recording_started_at != started:
                return
            self._swallow_release = True  # the real release, if it comes
        print(f"[daemon] key held {self._config.hotkey.max_hold_s:.0f} s; sending", file=sys.stderr)
        self._finish_recording()

    def _yield_waiting_mic(self) -> None:
        """Speech is about to play while the mic is open. If you haven't
        started talking, close the mic, let it play, and listen again after
        it (in a conversation). If you're mid-message, it waits until you
        finish."""
        with self._lock:
            endpoint = self._endpoint
            waiting = (self._recording and self._handsfree and endpoint is not None
                       and not endpoint.heard_speech)
            if waiting:
                self._handsfree = False
                self._reopen_pending = self._conversation
        if waiting:
            print("[daemon] speech arrived while the mic was waiting; listening again after it",
                  file=sys.stderr)
            self._stop_endpoint()
            self._discard_recording()

    def _start_handsfree(self, **overrides) -> None:
        """Keep recording after a tap; the detector ends it on silence.
        *overrides* (no_speech_timeout_s, silence_s) replace tap-to-talk's."""
        with self._lock:
            self._handsfree = True
        self._endpoint = self._make_endpoint(self._on_endpoint, **overrides)
        self._endpoint.start()

    def _on_endpoint(self, reason: str) -> None:
        with self._lock:
            if not self._handsfree:
                return  # a second tap already ended it
            self._handsfree = False
        print(f"[daemon] hands-free recording ended: {reason}", file=sys.stderr)
        if reason == "no_speech" and self._conversation:
            self._end_conversation("you stayed quiet")
        self._finish_recording()

    def _end_conversation(self, why: str) -> None:
        with self._lock:
            was_on = self._conversation
            self._conversation = False
            self._awaiting_reply = False
            self._reopen_pending = False
        if was_on:
            print(f"[daemon] conversation ended: {why}", file=sys.stderr)
            self._play_tick("conversation_end")

    def handle_playback_idle(self) -> None:
        """Speech finished on its own. If it was the reply in a conversation,
        listen for the next message."""
        with self._lock:
            if not (self._reopen_pending and self._conversation):
                return
            self._reopen_pending = False
        self._dispatch(self._reopen_mic, ())

    def _reopen_mic(self) -> None:
        # Let the speaker go quiet so the mic doesn't hear the voice's tail.
        time.sleep(self._config.conversation.reopen_delay_ms / 1000)
        with self._lock:
            if not self._conversation or self._recording or self._busy:
                return
        if self._playback.is_playing():
            return  # more speech arrived; a manual press can still take over
        if self._frontmost is not None and self._conversation_app is not None:
            front = self._frontmost()
            if front != self._conversation_app:
                self._end_conversation(f"{front} is in front, not {self._conversation_app}")
                return
        if self._begin_recording("listen"):
            conv = self._config.conversation
            self._start_handsfree(
                no_speech_timeout_s=conv.no_speech_timeout_s,
                silence_s=conv.end_silence_ms / 1000,
            )

    def _stop_endpoint(self) -> None:
        if self._endpoint is not None:
            self._endpoint.stop()
            self._endpoint = None

    def _discard_recording(self) -> None:
        self._recording = False
        if self._preview is not None:
            self._preview.stop()
        try:
            self._recorder.stop()
        except Exception as e:
            print(f"[daemon] recorder stop failed: {e}", file=sys.stderr)
        self._playback.release()
        self._on_state_change("idle")

    def _finish_recording(self) -> None:
        """Stop recording, then transcribe and paste. Shared by key release,
        a second tap, and the end-of-speech detector."""
        self._recording = False
        # Stop the preview first: it cancels any in-flight preview run so
        # the final transcription doesn't wait behind it.
        if self._preview is not None:
            self._preview.stop()
        with self._lock:
            busy = self._busy
        if busy:
            print("[daemon] still transcribing the last message; this one is dropped", file=sys.stderr)
            self._play_tick("busy")
            self._discard_recording()
            return
        try:
            audio_data = self._recorder.stop()
        except Exception as e:
            print(f"[daemon] recorder stop failed: {e}", file=sys.stderr)
            self._on_state_change("error")
            self._play_tick("busy")
            return
        finally:
            self._playback.release()
        if audio_data is None:
            print("[daemon] recording too short or empty; nothing to send", file=sys.stderr)
            self._on_state_change("idle")
            return
        with self._lock:
            self._busy = True
        self._on_state_change("transcribing")
        self._dispatch(self.run_transcribe_job, (audio_data,))

    def run_transcribe_job(self, audio_data: tuple) -> None:
        audio, sample_rate = audio_data
        audio_secs = len(audio) / float(sample_rate) if sample_rate else 0.0
        try:
            try:
                text = self._stt.transcribe_audio(audio, sample_rate)
            except Exception as e:
                print(f"[daemon] STT error: {e}", file=sys.stderr)
                self._on_state_change("error")
                return
            if not text:
                # Distinguishes "STT ran but returned nothing" (this branch)
                # from "STT crashed" (above) and from "daemon died" (no log
                # at all). Common when the user PTTs briefly or into silence.
                print(
                    f"[daemon] STT returned empty text ({audio_secs:.2f}s audio)",
                    file=sys.stderr,
                )
                self._on_state_change("idle")
                return
            spells = self._config.spells
            if spells.discard and strip_trailing(text, spells.discard, spells.match) is not None:
                print("[daemon] message thrown away (discard phrase)", file=sys.stderr)
                self._play_tick("discard")
                self._on_state_change("idle")
                with self._lock:
                    self._reopen_after_job = self._conversation
                return
            for phrase in phrase_list(spells.end):
                stripped = strip_trailing(text, phrase, spells.match)
                if stripped is not None:
                    # Send whatever came before it; the mic stays closed after.
                    self._end_conversation(f'you said "{phrase}"')
                    text = stripped
                    if not text:
                        self._on_state_change("idle")
                        return
                    break
            if spells.send:
                stripped = strip_trailing(text, spells.send, spells.match)
                if stripped is not None:
                    text = stripped
                    if not text:
                        self._on_state_change("idle")
                        return
            # Hands-free command intercept: "verbatim" or "summary" alone
            # switches how replies are spoken from now on; don't paste it.
            mode = _mode_command(text)
            if mode is not None:
                save_tts_mode(mode)
                self._speak_again(f"{mode.capitalize()} mode.", "mode")
                return
            if _is_more_command(text):
                with self._lock:
                    full_text = self._last_full_text
                self._speak_again(full_text, "more")
                return
            if _is_repeat_command(text):
                with self._lock:
                    last_text = self._last_text
                self._speak_again(last_text, "repeat")
                return
            # This is the "committed new turn" moment: transcription succeeded,
            # text is non-empty, and it's not a hands-free command. Bump gen
            # here rather than at PTT_UP so brief mic taps and empty audio
            # don't invalidate a previous turn's still-in-flight speak.
            with self._lock:
                self._current_generation += 1
            try:
                self._inject(text)
            except Exception as e:
                print(f"[daemon] inject failed: {e}", file=sys.stderr)
                self._on_state_change("error")
                return
            app = self._frontmost() if self._frontmost is not None else None
            print(f"[daemon] pasted {len(text)} chars into {app}", file=sys.stderr)
            with self._lock:
                self._paste_app = app
                if self._conversation:
                    self._awaiting_reply = True
                    self._conversation_app = app
            self._play_tick("stop")
            self._on_state_change("idle")
        finally:
            with self._lock:
                self._busy = False
                reopen = self._reopen_after_job
                self._reopen_after_job = False
            if reopen:
                self._dispatch(self._reopen_mic, ())

    def handle_preview_text(self, text: str) -> None:
        """The live caption heard the send, discard or end phrase at the end
        of a tapped message: end it now rather than waiting for the pause.
        The final transcript then acts on it."""
        spells = self._config.spells
        if not any(
            phrase and strip_trailing(text, phrase, spells.match) is not None
            for phrase in [spells.send, spells.discard, *phrase_list(spells.end)]
        ):
            return
        with self._lock:
            if not self._handsfree:
                return
            self._handsfree = False
        # We're on the preview's thread, which _finish_recording joins.
        self._dispatch(self._end_by_phrase, ())

    def _end_by_phrase(self) -> None:
        self._stop_endpoint()
        self._finish_recording()

    def listening_paused(self) -> bool:
        """True while your own message is being recorded or transcribed;
        the always-on listener ignores audio then."""
        with self._lock:
            return self._recording or self._busy

    def handle_spell(self, name: str, start: float | None = None, end: float | None = None) -> None:
        """A phrase heard by the always-on listener ("wake", "stop" or "end")
        in speech from *start* to *end* (time.monotonic(); default now)."""
        spells = self._config.spells
        phrases = phrase_list({"wake": spells.wake, "stop": spells.stop, "end": spells.end}[name])
        if start is None or end is None:
            start = end = time.monotonic()
        # Claude's own voice through the speakers: something it was saying
        # at that moment contains the phrase. Your spell after (or during
        # some other reply) still counts.
        if any(heard(text, p, spells.match)
               for text in self._playback.spoken_between(start, end) for p in phrases):
            print(f"[daemon] ignoring {name}: Claude said it", file=sys.stderr)
            return
        if name == "wake":
            if self._make_endpoint is None or self.listening_paused():
                return
            # Same as a tap: cuts off speech and starts talking.
            self.handle_hotkey(HotkeyEvent.PTT_DOWN)
            self.handle_hotkey(HotkeyEvent.TAP_UP)
            return
        if name == "end":
            # While Claude works or talks: no mic after the reply.
            self._end_conversation("you said goodbye")
            return
        self._play_tick("spell_stop")
        self._playback.clear_queue()
        self._playback.interrupt()
        with self._lock:
            working = self._claude_working
            self._claude_working = False
            self._reopen_pending = False
        if working and self._escape is not None and self._frontmost is not None:
            front = self._frontmost()
            if front is not None and (front == self._paste_app or front in _TERMINAL_APPS):
                print("[daemon] stopping Claude (Escape)", file=sys.stderr)
                self._escape()
        self._on_state_change("idle")
        if self._conversation:
            self._dispatch(self._reopen_mic, ())

    def _speak_again(self, text: str | None, response_id: str) -> None:
        """Speak a stored reply for a voice command; nothing goes to Claude."""
        if not text:
            self._play_tick("busy")
            self._on_state_change("idle")
            return
        self._play_tick("verbatim")
        with self._lock:
            self._reopen_pending = self._conversation
        # Explicit request, like replay: play now rather than queue.
        self._playback.interrupt()
        self._playback.speak(text, response_id)
        self._on_state_change("playing")

    def _play_tick(self, kind: str) -> None:
        if not self._config.feedback.sounds:
            return
        # macOS built-in system sounds. "verbatim" gets Glass — a bright
        # distinctive confirmation so the one-shot voice command is
        # audibly different from the routine start/stop ticks.
        sound = {
            "start": "Tink",
            "stop": "Pop",
            "busy": "Funk",
            "verbatim": "Glass",
            # Conversation mode: mic reopened after a reply, and ended by
            # staying quiet or tapping before speaking.
            "listen": "Bottle",
            # Spells: a message thrown away, and Claude stopped.
            "discard": "Frog",
            "spell_stop": "Hero",
            "conversation_end": "Blow",
        }.get(kind, "Tink")
        try:
            subprocess.Popen(
                ["afplay", f"/System/Library/Sounds/{sound}.aiff"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    # IPC handlers
    def handle_generation(self, _msg: dict) -> dict:
        """Return the current turn generation. Hooks call this at start so
        their subsequent speak can be tagged with the generation they belong
        to — letting the daemon drop late-arriving speaks from prior turns."""
        source_key = _msg.get("source_key")
        with self._lock:
            return {
                "ok": True,
                "generation": self._current_generation,
                # Lets the hook skip a Haiku call for text already spoken.
                "spoken": bool(source_key) and source_key in self._spoken_source_keys,
            }

    def handle_new_turn(self, _msg: dict) -> dict:
        """A prompt was submitted (typed or voice). Drop the previous turn's
        queued speech (the current sentence finishes), and let text spoken
        during that turn be spoken again."""
        with self._lock:
            self._spoken_source_keys.clear()
            self._claude_working = True
        self._playback.clear_queue()
        return {"ok": True}

    def handle_speak(self, msg: dict) -> dict:
        if msg.get("final"):
            # End-of-turn reply: if it answers a conversation message, the
            # mic reopens once speech finishes (handle_playback_idle).
            with self._lock:
                self._claude_working = False
                if self._awaiting_reply and self._conversation:
                    self._awaiting_reply = False
                    self._reopen_pending = True
        reply = self._speak(msg)
        # A final reply that won't be spoken (duplicate, stale, TTS off)
        # still hands the turn back, or the conversation would stall.
        if msg.get("final") and reply.get("skipped") and not self._playback.is_playing():
            self.handle_playback_idle()
        return reply

    def _speak(self, msg: dict) -> dict:
        if not self._config.tts.enabled:
            return {"ok": True, "skipped": "tts disabled"}
        text = msg.get("text", "")
        response_id = msg.get("response_id", "")
        speak_generation = msg.get("generation")
        if not text:
            return {"ok": True, "skipped": "empty"}
        text_key = _text_key(text)
        source_key = msg.get("source_key")
        with self._lock:
            # Stale-turn drop: hook snapshotted the generation before doing
            # blocking work (summarize / IPC). If the user has since pressed
            # PTT to start a new turn, self._current_generation has advanced.
            # Speaking now would land turn N-1's audio after the user has
            # moved to turn N — the "backlogged by one" symptom.
            if (
                isinstance(speak_generation, int)
                and speak_generation < self._current_generation
            ):
                print(
                    f"[daemon] drop stale speak: gen={speak_generation} "
                    f"< current={self._current_generation} "
                    f"response_id={response_id}",
                    file=sys.stderr,
                )
                return {"ok": True, "skipped": "stale generation"}
            if source_key:
                if source_key in self._spoken_source_keys:
                    print(
                        f"[daemon] drop repeat: response_id={response_id} source_key={source_key}",
                        file=sys.stderr,
                    )
                    return {"ok": True, "skipped": "duplicate"}
                self._spoken_source_keys.append(source_key)
                del self._spoken_source_keys[:-_MAX_SPOKEN_KEYS]
            # Fallback for hooks that predate source_key: dedup on the
            # (id, text) pair: same id + same text = already spoken.
            elif (
                response_id
                and response_id == self._last_spoken_response_id
                and text_key == self._last_spoken_text_key
            ):
                print(
                    f"[daemon] drop duplicate: response_id={response_id}",
                    file=sys.stderr,
                )
                return {"ok": True, "skipped": "duplicate"}
            self._last_spoken_response_id = response_id
            self._last_spoken_text_key = text_key
            self._last_full_text = msg.get("full_text") or text
            self._last_text = text
        self._yield_waiting_mic()
        self._playback.speak(text, response_id)
        if not self._recording:  # otherwise it waits for you to finish
            self._on_state_change("playing")
        return {"ok": True}

    def handle_replay(self, _msg: dict) -> dict:
        ok = self._playback.replay_last()
        if ok:
            self._on_state_change("playing")
        return {"ok": ok}

    def handle_status(self, _msg: dict) -> dict:
        return {
            "ok": True,
            "playing": self._playback.is_playing(),
            "stt_provider": type(self._stt).__name__,
        }

    def handle_interrupt(self, _msg: dict) -> dict:
        self._playback.interrupt()
        self._on_state_change("idle")
        return {"ok": True}


_STATE_ICONS = {
    "idle": "🎙️",
    "recording": "🔴",
    "transcribing": "⏳",
    "playing": "🔊",
    "error": "⚠️",
}


class VoiceDaemon(rumps.App):
    def __init__(self, config: Config, secrets: dict[str, str | None]):
        # Force menu-bar accessory mode BEFORE rumps registers its status item,
        # so the icon persists reliably when run from a plain venv Python
        # (no .app bundle, no Dock entry).
        try:
            from AppKit import NSApplication
            NSApplication.sharedApplication().setActivationPolicy_(1)
        except Exception:
            pass
        super().__init__("Claude Voice", title="🎙️")
        self._config = config

        stt = _make_stt(config, secrets)
        # Preload weights so the first PTT press doesn't eat the cold-load
        # penalty. No-op for Deepgram. Failure isn't fatal — fall back to
        # lazy-load on first press.
        warmup = getattr(stt, "warmup", None)
        if callable(warmup):
            print("[daemon] preloading STT model…", file=sys.stderr)
            try:
                warmup()
            except Exception as e:
                print(f"[daemon] STT warmup failed: {e}", file=sys.stderr)
        primary_tts = _make_tts_primary(config, secrets)
        fallback_tts = SayProvider(config.tts.say)
        playback = PlaybackController(
            primary_tts,
            fallback=fallback_tts,
            max_duration_seconds=float(config.tts.max_duration),
            on_idle=lambda: self._core.handle_playback_idle(),
        )
        recorder = Recorder()
        tap = config.tap_to_talk
        hotkey_listener = HotkeyListener(
            config.hotkey,
            on_event=self._on_hotkey,
            max_tap_s=tap.max_tap_ms / 1000 if tap.enabled else None,
        )
        make_endpoint = None
        if tap.enabled:
            def make_endpoint(
                on_end,
                no_speech_timeout_s=tap.no_speech_timeout_s,
                silence_s=tap.end_silence_ms / 1000,
            ):
                return EndpointDetector(
                    recorder.tail,
                    on_end,
                    silence_s=silence_s,
                    no_speech_timeout_s=no_speech_timeout_s,
                    max_s=tap.max_duration_s,
                )

        preview = None
        if config.feedback.live_preview and hasattr(stt, "transcribe_preview"):
            from .overlay import PreviewOverlay
            overlay = PreviewOverlay()
            preview = LivePreview(
                tail=recorder.tail,
                transcribe=stt.transcribe_preview,
                show=overlay.show,
                hide=overlay.hide,
                on_text=lambda text: self._core.handle_preview_text(text),
            )

        # Handlers dict is mutated after DaemonCore exists (they close over self._core)
        handlers: dict = {}
        ipc = IPCServer(SOCKET_PATH, handlers)

        self._core = DaemonCore(
            config=config,
            recorder=recorder,
            hotkey_listener=hotkey_listener,
            stt=stt,
            playback=playback,
            ipc=ipc,
            inject_fn=lambda text: inject(text, auto_submit=config.inject.auto_submit),
            on_state_change=self._on_state_change,
            preview=preview,
            make_endpoint=make_endpoint,
            frontmost_fn=frontmost_app,
            escape_fn=press_escape,
        )
        self._spells = None
        sp = config.spells
        if sp.always_listen and (sp.wake or sp.stop or sp.end):
            if config.stt.provider in _LOCAL_STT:
                if hasattr(stt, "transcribe_hinted"):
                    heard_any_time = phrase_list(sp.wake) + phrase_list(sp.stop) + phrase_list(sp.end)
                    hint = ". ".join(p.capitalize() for p in heard_any_time) + "."
                    transcribe = lambda audio: stt.transcribe_hinted(audio, hint)
                else:
                    transcribe = lambda audio: stt.transcribe_audio(audio, 16000)
                self._spells = SpellListener(
                    {"wake": sp.wake, "stop": sp.stop, "end": sp.end},
                    transcribe=transcribe,
                    is_paused=self._core.listening_paused,
                    on_spell=self._core.handle_spell,
                    threshold=sp.match,
                )
            else:
                print(f"[daemon] spells.always_listen needs a local STT provider, "
                      f"not {config.stt.provider}; off", file=sys.stderr)
        handlers["speak"] = self._core.handle_speak
        handlers["replay"] = self._core.handle_replay
        handlers["status"] = self._core.handle_status
        handlers["interrupt"] = self._core.handle_interrupt
        handlers["generation"] = self._core.handle_generation
        handlers["new_turn"] = self._core.handle_new_turn

        def _quit_handler(_m: dict) -> dict:
            rumps.quit_application()
            return {"ok": True}
        handlers["quit"] = _quit_handler

        # menu
        self.menu = [
            rumps.MenuItem("Replay last", callback=self._menu_replay),
            rumps.MenuItem("Edit config…", callback=self._menu_edit_config),
        ]

    def _on_hotkey(self, event: HotkeyEvent) -> None:
        self._core.handle_hotkey(event)

    def _on_state_change(self, state: str) -> None:
        # Assigning self.title reaches into NSStatusItem/Core Animation, which
        # is main-thread-only. This method is invoked from the IPC thread and
        # from the transcribe worker; setting the title directly from those
        # threads segfaults on pthread teardown (QuartzCore CA::Transaction).
        icon = _STATE_ICONS.get(state, "🎙️")
        callAfter(lambda: setattr(self, "title", icon))

    def _menu_replay(self, _sender) -> None:
        self._core.handle_replay({})

    def _menu_edit_config(self, _sender) -> None:
        subprocess.Popen(["open", str(CONFIG_DIR / "config.yaml")])

    def run(self) -> None:
        self._core.start()
        if self._spells is not None:
            self._spells.start()
        super().run()


def _purge_old_wavs(directory: Path = Path("/tmp/claude-voice"), older_than_hours: float = 24) -> None:
    """Sweep stale PTT recordings left by prior daemon crashes. macOS reaps
    /tmp on a 3-day schedule; we tighten that to a day for a smaller privacy
    window on unencrypted speech audio."""
    if not directory.exists():
        return
    cutoff = time.time() - older_than_hours * 3600
    for wav in directory.glob("*.wav"):
        try:
            if wav.stat().st_mtime < cutoff:
                wav.unlink()
        except OSError:
            pass


_LOG_MAX_BYTES = 5 * 2**20


class _TimestampedLines:
    """Starts each line Python writes with the time of day. Output native
    libraries write straight to the file descriptor stays as it is."""

    def __init__(self, stream):
        self._stream = stream
        self._line_start = True

    def write(self, s: str) -> int:
        out = []
        for part in s.splitlines(keepends=True):
            if self._line_start:
                out.append(time.strftime("%H:%M:%S "))
            out.append(part)
            self._line_start = part.endswith("\n")
        self._stream.write("".join(out))
        return len(s)

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _redirect_output_to_log(path: Path) -> None:
    """Send stdout/stderr to *path* when there's no terminal to show them.

    `claude-voice restart` and login items start the daemon with output
    discarded, which silently lost every [daemon] diagnostic. dup2 at the fd
    level also catches native-library output and fatal tracebacks.
    """
    if sys.stderr.isatty():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.stat().st_size > _LOG_MAX_BYTES:
            path.replace(path.with_name(path.name + ".1"))
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
    sys.stderr = _TimestampedLines(sys.stderr)
    print(f"[daemon] --- started {time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} ---",
          file=sys.stderr)


def run_daemon() -> None:
    load_dotenv_if_present()
    config = load_config()
    _redirect_output_to_log(Path(config.logging.path).expanduser())
    secrets = read_secrets()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    _purge_old_wavs()

    # Clean stale socket from a previously-crashed daemon so this start
    # succeeds cleanly. IPCServer.start() also does this, but doing it
    # early gives a clearer failure signal if permissions are wrong.
    try:
        if SOCKET_PATH.exists():
            SOCKET_PATH.unlink()
    except OSError:
        pass

    daemon = VoiceDaemon(config, secrets)

    # Best-effort cleanup at interpreter shutdown. Runs AFTER rumps'
    # event loop returns, so it doesn't race with AppKit like a
    # signal-handler-driven quit would.
    import atexit

    def _cleanup():
        try:
            daemon._core.stop()
        except Exception:
            pass

    atexit.register(_cleanup)
    daemon.run()
