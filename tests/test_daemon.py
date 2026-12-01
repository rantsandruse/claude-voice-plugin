from pathlib import Path
from unittest.mock import MagicMock
import numpy as np
from claude_voice.config import Config
from claude_voice.hotkey import HotkeyEvent
from claude_voice.daemon import DaemonCore


def _fake_audio(seconds: float = 1.0) -> tuple[np.ndarray, int]:
    return (np.zeros(int(seconds * 16000), dtype=np.float32), 16000)


def _mk_core():
    recorder = MagicMock()
    hotkey = MagicMock()
    stt = MagicMock()
    playback = MagicMock()
    ipc = MagicMock()
    injector = MagicMock()
    core = DaemonCore(
        config=Config(),
        recorder=recorder,
        hotkey_listener=hotkey,
        stt=stt,
        playback=playback,
        ipc=ipc,
        inject_fn=injector,
        on_state_change=lambda s: None,
        dispatch=lambda fn, args: fn(*args),  # synchronous for tests
    )
    return core, recorder, hotkey, stt, playback, ipc, injector


def test_ptt_down_starts_recording_and_interrupts_tts():
    core, recorder, _, _, playback, _, _ = _mk_core()
    playback.is_playing.return_value = True
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    playback.interrupt.assert_called_once()
    recorder.start.assert_called_once()


def test_ptt_up_transcribes_and_injects():
    core, recorder, _, stt, _, _, injector = _mk_core()
    audio = _fake_audio()
    recorder.stop.return_value = audio
    stt.transcribe_audio.return_value = "hello world"
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    stt.transcribe_audio.assert_called_once()
    injector.assert_called_once_with("hello world")


def test_ptt_up_short_recording_no_inject():
    core, recorder, _, stt, _, _, injector = _mk_core()
    recorder.stop.return_value = None  # too short
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    stt.transcribe_audio.assert_not_called()
    injector.assert_not_called()


def test_ptt_up_empty_transcript_no_inject():
    core, recorder, _, stt, _, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = ""
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    injector.assert_not_called()


def test_ptt_up_while_busy_is_ignored():
    """Overlapping PTT press during transcription plays busy-tick, no new STT."""
    core, recorder, _, stt, _, _, _ = _mk_core()
    # Make STT block so the first PTT_UP stays "busy"
    from threading import Event
    proceed = Event()
    stt.transcribe_audio.side_effect = lambda a, sr: (proceed.wait(0.5), "hi")[1]
    recorder.stop.return_value = _fake_audio()

    # Use an async dispatch so the first job is still in-flight
    import threading
    core._dispatch = lambda fn, args: threading.Thread(
        target=fn, args=args, daemon=True
    ).start()

    core.handle_hotkey(HotkeyEvent.PTT_UP)
    # second press while first is running
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    proceed.set()
    # Only one transcribe call should have started
    import time; time.sleep(0.6)
    assert stt.transcribe_audio.call_count == 1


def test_speak_handler_calls_playback():
    core, _, _, _, playback, _, _ = _mk_core()
    reply = core.handle_speak({"op": "speak", "text": "hi", "response_id": "r1"})
    playback.speak.assert_called_once_with("hi", "r1")
    assert reply["ok"] is True


def test_speak_handler_deduplicates():
    core, _, _, _, playback, _, _ = _mk_core()
    core.handle_speak({"op": "speak", "text": "hi", "response_id": "r1"})
    core.handle_speak({"op": "speak", "text": "hi", "response_id": "r1"})
    assert playback.speak.call_count == 1


def test_speak_handler_same_id_different_text_speaks():
    """Same response_id with different text (e.g., Stop reads a longer version
    of the message that PreToolUse spoke earlier as a preamble) must not be
    deduped away — otherwise the final answer is silently swallowed."""
    core, _, _, _, playback, _, _ = _mk_core()
    core.handle_speak({"op": "speak", "text": "let me look", "response_id": "r1"})
    core.handle_speak({"op": "speak", "text": "here is the answer", "response_id": "r1"})
    assert playback.speak.call_count == 2
    assert playback.speak.call_args_list[1].args == ("here is the answer", "r1")


def test_speak_handler_dedupes_same_id_same_text():
    """Byte-identical repeats (Stop firing after PreToolUse for the same
    unchanged text) still get deduped."""
    core, _, _, _, playback, _, _ = _mk_core()
    core.handle_speak({"op": "speak", "text": "same text", "response_id": "r1"})
    core.handle_speak({"op": "speak", "text": "same text", "response_id": "r1"})
    assert playback.speak.call_count == 1


def test_generation_starts_at_zero():
    core, _, _, _, _, _, _ = _mk_core()
    assert core.handle_generation({})["generation"] == 0


def test_generation_increments_on_committed_turn():
    """A committed turn = audio captured + transcription non-empty + not the
    hands-free 'verbatim' command. Only then does the user actually own a new
    turn, so only then should gen advance."""
    core, recorder, _, stt, _, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "hello"
    assert core.handle_generation({})["generation"] == 0
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    assert core.handle_generation({})["generation"] == 1
    injector.assert_called_once_with("hello")
    # Second successful PTT: gen == 2.
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    assert core.handle_generation({})["generation"] == 2


def test_generation_does_not_increment_when_recording_too_short():
    """Zero-audio PTT is not a real turn — no generation bump."""
    core, recorder, _, _, _, _, _ = _mk_core()
    recorder.stop.return_value = None
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    assert core.handle_generation({})["generation"] == 0


def test_generation_does_not_increment_on_empty_transcription():
    """PTT captured audio but Whisper returned empty — the user didn't commit
    a turn. Bumping here would drop legitimate speaks from the prior turn."""
    core, recorder, _, stt, _, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = ""
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    assert core.handle_generation({})["generation"] == 0
    injector.assert_not_called()


def test_generation_does_not_increment_on_verbatim_command(tts_mode_path):
    """The 'verbatim' hands-free command changes how later replies are spoken;
    it is not itself a new turn, so gen must not advance."""
    core, recorder, _, stt, _, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "verbatim"
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    assert core.handle_generation({})["generation"] == 0
    injector.assert_not_called()
    assert tts_mode_path.read_text().strip() == "verbatim"


def test_speak_dropped_when_generation_is_stale():
    """The core scenario the fix addresses: hook snapshotted generation N,
    user PTT'd during hook's summarize, daemon advanced to N+1. When the
    late speak arrives, it must not play."""
    core, recorder, _, stt, playback, _, _ = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "next turn"
    # Simulate a hook that snapshotted generation=0 at the start.
    snapshot = core.handle_generation({})["generation"]
    # User PTT for a new turn while the hook is still summarizing — daemon
    # generation advances to 1.
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    # The stale hook finally sends its speak.
    reply = core.handle_speak({
        "op": "speak",
        "text": "prior turn's answer",
        "response_id": "old",
        "generation": snapshot,
    })
    assert reply["skipped"] == "stale generation"
    playback.speak.assert_not_called()


def test_speak_plays_when_generation_matches_current():
    core, _, _, _, playback, _, _ = _mk_core()
    reply = core.handle_speak({
        "op": "speak",
        "text": "hi",
        "response_id": "r1",
        "generation": 0,
    })
    assert reply["ok"] is True
    playback.speak.assert_called_once_with("hi", "r1")


def test_speak_plays_when_generation_omitted_backcompat():
    """A hook that predates the generation protocol still works — no drop."""
    core, _, _, _, playback, _, _ = _mk_core()
    reply = core.handle_speak({"op": "speak", "text": "hi", "response_id": "r1"})
    assert reply["ok"] is True
    playback.speak.assert_called_once_with("hi", "r1")


def test_replay_handler_calls_playback():
    core, _, _, _, playback, _, _ = _mk_core()
    playback.replay_last.return_value = True
    reply = core.handle_replay({"op": "replay"})
    assert reply["ok"] is True
    playback.replay_last.assert_called_once()


def test_verbatim_command_saves_mode_and_skips_inject(tts_mode_path):
    """Speaking only 'verbatim' switches to verbatim mode for every reply
    after it, says so, and does NOT paste the word into the terminal."""
    core, recorder, _, stt, playback, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "verbatim"

    core.handle_hotkey(HotkeyEvent.PTT_UP)

    injector.assert_not_called()
    assert tts_mode_path.read_text().strip() == "verbatim"
    playback.speak.assert_called_once_with("Verbatim mode.", "mode")


def test_summary_command_switches_back(tts_mode_path):
    tts_mode_path.write_text("verbatim\n")
    core, recorder, _, stt, _, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "Summary mode."

    core.handle_hotkey(HotkeyEvent.PTT_UP)

    injector.assert_not_called()
    assert tts_mode_path.read_text().strip() == "summary"


def test_verbatim_case_insensitive_and_punctuation_tolerant(tts_mode_path):
    """Whisper often returns 'Verbatim.' with a trailing period; still counts."""
    core, recorder, _, stt, _, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "Verbatim."

    core.handle_hotkey(HotkeyEvent.PTT_UP)

    injector.assert_not_called()
    assert tts_mode_path.read_text().strip() == "verbatim"


def test_verbatim_only_matches_standalone_word(tts_mode_path):
    """'please summarize verbatim' should paste, not switch mode."""
    core, recorder, _, stt, _, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "please summarize verbatim"

    core.handle_hotkey(HotkeyEvent.PTT_UP)

    injector.assert_called_once_with("please summarize verbatim")
    assert not tts_mode_path.exists()


def test_make_stt_selects_optional_local_backends():
    from claude_voice.config import Config, STTConfig
    from claude_voice.daemon import _make_stt
    from claude_voice.stt.parakeet import ParakeetProvider
    from claude_voice.stt.whisper_cpp import WhisperCppProvider

    # Constructing providers is lazy (no model load), so this stays fast.
    assert isinstance(_make_stt(Config(stt=STTConfig(provider="whisper_cpp")), {}), WhisperCppProvider)
    assert isinstance(_make_stt(Config(stt=STTConfig(provider="parakeet")), {}), ParakeetProvider)


def test_make_stt_falls_back_when_whisper_cpp_missing(mocker):
    from claude_voice.config import Config
    from claude_voice.daemon import _make_stt
    from claude_voice.stt.whisper_local import WhisperLocalProvider

    mocker.patch("claude_voice.daemon.importlib.util.find_spec", return_value=None)
    assert isinstance(_make_stt(Config(), {}), WhisperLocalProvider)


def _run_redirect_in_subprocess(log_path, stderr):
    # dup2 rewires the process's real stdout/stderr, so exercise it in a
    # child rather than hijacking pytest's own output.
    import subprocess, sys
    code = (
        "import sys; from pathlib import Path;"
        "from claude_voice.daemon import _redirect_output_to_log;"
        f"_redirect_output_to_log(Path({str(log_path)!r}));"
        "print('[daemon] hello', file=sys.stderr); print('out line')"
    )
    return subprocess.run([sys.executable, "-c", code], stderr=stderr, stdout=stderr,
                          stdin=subprocess.DEVNULL, timeout=60)


def test_output_goes_to_log_when_started_without_terminal(tmp_path):
    import subprocess
    log = tmp_path / "logs" / "daemon.log"
    _run_redirect_in_subprocess(log, subprocess.DEVNULL)
    text = log.read_text()
    assert "--- started" in text
    assert "[daemon] hello" in text
    assert "out line" in text


def test_oversized_log_is_rotated(tmp_path):
    import subprocess
    from claude_voice.daemon import _LOG_MAX_BYTES
    log = tmp_path / "daemon.log"
    log.write_bytes(b"x" * (_LOG_MAX_BYTES + 1))
    _run_redirect_in_subprocess(log, subprocess.DEVNULL)
    assert (tmp_path / "daemon.log.1").stat().st_size == _LOG_MAX_BYTES + 1
    assert "[daemon] hello" in log.read_text()


def _mk_core_with_preview():
    from unittest.mock import MagicMock
    core, recorder, hotkey, stt, playback, ipc, injector = _mk_core()
    preview = MagicMock()
    core._preview = preview
    return core, recorder, stt, preview


def test_preview_starts_on_press_and_stops_before_final_transcription():
    core, recorder, stt, preview = _mk_core_with_preview()
    order = []
    preview.stop.side_effect = lambda: order.append("preview.stop")

    def stop_recorder():
        order.append("recorder.stop")
        return _fake_audio()

    recorder.stop.side_effect = stop_recorder
    stt.transcribe_audio.return_value = "hello"
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    preview.start.assert_called_once()
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    assert order == ["preview.stop", "recorder.stop"]


def test_preview_not_started_when_recorder_fails():
    core, recorder, _, preview = _mk_core_with_preview()
    recorder.start.side_effect = RuntimeError("mic gone")
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    preview.start.assert_not_called()


def test_rewordings_of_same_source_text_are_spoken_once():
    """The reported bug: one response, summarized differently per PreToolUse,
    was spoken five times, each cutting off the last."""
    core, _, _, _, playback, _, _ = _mk_core()
    for wording in ["first wording", "second wording", "third wording"]:
        core.handle_speak({"op": "speak", "text": wording, "response_id": "m1", "source_key": "abc"})
    assert playback.speak.call_count == 1


def test_out_of_order_repeat_of_earlier_text_is_dropped():
    core, _, _, _, playback, _, _ = _mk_core()
    for key in ["a", "b", "a"]:
        core.handle_speak({"op": "speak", "text": f"text {key}", "response_id": key, "source_key": key})
    assert [c.args[0] for c in playback.speak.call_args_list] == ["text a", "text b"]


def test_generation_reports_whether_source_text_was_spoken():
    core, *_ = _mk_core()
    assert core.handle_generation({"source_key": "abc"})["spoken"] is False
    core.handle_speak({"op": "speak", "text": "hi", "response_id": "m1", "source_key": "abc"})
    assert core.handle_generation({"source_key": "abc"})["spoken"] is True
    assert core.handle_generation({})["spoken"] is False


def test_new_turn_allows_same_text_again():
    core, _, _, _, playback, _, _ = _mk_core()
    msg = {"op": "speak", "text": "Done.", "response_id": "m1", "source_key": "abc"}
    core.handle_speak(msg)
    core.handle_new_turn({})
    core.handle_speak(dict(msg, response_id="m2"))
    assert playback.speak.call_count == 2


def test_new_turn_clears_queued_speech():
    core, _, _, _, playback, _, _ = _mk_core()
    core.handle_new_turn({})
    playback.clear_queue.assert_called_once()
    playback.interrupt.assert_not_called()


class FakeEndpoint:
    def __init__(self, on_end):
        self.on_end = on_end
        self.no_speech_timeout_s = None
        self.silence_s = None
        self.heard_speech = True  # as if the user spoke
        self.started = self.stopped = False
    def start(self): self.started = True
    def stop(self): self.stopped = True


def _mk_tap_core():
    core, recorder, _, stt, playback, _, injector = _mk_core()
    endpoints = []
    def make(on_end, no_speech_timeout_s=None, silence_s=None):
        endpoints.append(FakeEndpoint(on_end))
        endpoints[-1].no_speech_timeout_s = no_speech_timeout_s
        endpoints[-1].silence_s = silence_s
        return endpoints[-1]
    core._make_endpoint = make
    recorder.stop.return_value = _fake_audio(2.0)
    stt.transcribe_audio.return_value = "run the tests"
    return core, recorder, injector, endpoints


def test_tap_keeps_recording_until_silence():
    core, recorder, injector, endpoints = _mk_tap_core()
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    core.handle_hotkey(HotkeyEvent.TAP_UP)
    recorder.stop.assert_not_called()  # still listening after the tap
    assert endpoints[0].started
    endpoints[0].on_end("silence")
    recorder.stop.assert_called_once()
    injector.assert_called_once_with("run the tests")


def test_second_tap_stops_early_and_its_release_is_ignored(mocker):
    clock = mocker.patch("claude_voice.daemon.time.monotonic", return_value=100.0)
    core, recorder, injector, endpoints = _mk_tap_core()
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    core.handle_hotkey(HotkeyEvent.TAP_UP)
    clock.return_value = 102.0
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)  # second tap
    assert endpoints[0].stopped
    recorder.stop.assert_called_once()
    injector.assert_called_once()
    core.handle_hotkey(HotkeyEvent.TAP_UP)  # its release: must not start anything
    assert len(endpoints) == 1
    assert recorder.start.call_count == 1


def test_detector_firing_after_second_tap_is_ignored(mocker):
    clock = mocker.patch("claude_voice.daemon.time.monotonic", return_value=100.0)
    core, recorder, injector, endpoints = _mk_tap_core()
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    core.handle_hotkey(HotkeyEvent.TAP_UP)
    clock.return_value = 102.0
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    endpoints[0].on_end("silence")  # lost the race; must be a no-op
    recorder.stop.assert_called_once()
    injector.assert_called_once()


def test_holding_the_key_is_still_push_to_talk():
    core, recorder, injector, endpoints = _mk_tap_core()
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    assert endpoints == []
    injector.assert_called_once_with("run the tests")


def test_tap_with_tap_to_talk_disabled_finishes_immediately():
    core, recorder, _, stt, _, _, injector = _mk_core()  # no make_endpoint
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "hi"
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    core.handle_hotkey(HotkeyEvent.TAP_UP)
    recorder.stop.assert_called_once()


def test_tap_after_failed_recorder_start_does_not_listen():
    core, recorder, injector, endpoints = _mk_tap_core()
    recorder.start.side_effect = RuntimeError("mic gone")
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    core.handle_hotkey(HotkeyEvent.TAP_UP)
    assert endpoints == []


def test_more_command_speaks_last_full_text_and_skips_inject():
    core, recorder, _, stt, playback, _, injector = _mk_core()
    core.handle_speak({"op": "speak", "text": "summary", "response_id": "r1",
                       "full_text": "the whole reply"})
    playback.reset_mock()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "Tell me more."

    core.handle_hotkey(HotkeyEvent.PTT_UP)

    injector.assert_not_called()
    playback.speak.assert_called_once_with("the whole reply", "more")


def test_more_command_with_nothing_spoken_yet_does_not_inject():
    core, recorder, _, stt, playback, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "more"

    core.handle_hotkey(HotkeyEvent.PTT_UP)

    injector.assert_not_called()
    playback.speak.assert_not_called()


def test_repeat_command_speaks_last_spoken_text_and_skips_inject():
    core, recorder, _, stt, playback, _, injector = _mk_core()
    core.handle_speak({"op": "speak", "text": "summary", "response_id": "r1",
                       "full_text": "the whole reply"})
    playback.reset_mock()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "Say that again."

    core.handle_hotkey(HotkeyEvent.PTT_UP)

    injector.assert_not_called()
    playback.speak.assert_called_once_with("summary", "repeat")


def test_repeat_command_with_nothing_spoken_yet_does_not_inject():
    core, recorder, _, stt, playback, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "previously"

    core.handle_hotkey(HotkeyEvent.PTT_UP)

    injector.assert_not_called()
    playback.speak.assert_not_called()


def test_repeat_command_accepts_common_phrasings():
    from claude_voice.daemon import _is_repeat_command
    for said in ["Can you repeat that, please?", "Say it again.", "Please repeat",
                 "What was that?", "Come again?", "repeat"]:
        assert _is_repeat_command(said), said
    for said in ["repeat the last test", "please run it again", "what was that error about"]:
        assert not _is_repeat_command(said), said


def test_sentence_containing_again_still_pastes():
    core, recorder, _, stt, _, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "run the tests again"

    core.handle_hotkey(HotkeyEvent.PTT_UP)

    injector.assert_called_once_with("run the tests again")


def test_sentence_containing_more_still_pastes():
    core, recorder, _, stt, _, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "add more tests"

    core.handle_hotkey(HotkeyEvent.PTT_UP)

    injector.assert_called_once_with("add more tests")


# --- Conversation mode -------------------------------------------------

def _mk_conversation_core(mocker, front="com.apple.Terminal"):
    """A tap-to-talk core with no reopen delay, a fixed clock and a fixed
    frontmost app. Returns the core plus the knobs tests poke."""
    from dataclasses import replace
    clock = mocker.patch("claude_voice.daemon.time.monotonic", return_value=100.0)
    mocker.patch("claude_voice.daemon.time.sleep")
    core, recorder, injector, endpoints = _mk_tap_core()
    core._config = replace(core._config, conversation=replace(core._config.conversation, reopen_delay_ms=0))
    apps = {"front": front}
    core._frontmost = lambda: apps["front"]
    core._playback.is_playing.return_value = False
    return core, recorder, injector, endpoints, clock, apps


def _tap(core, clock=None):
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    core.handle_hotkey(HotkeyEvent.TAP_UP)


def _final(text="Done. Anything else?"):
    return {"op": "speak", "text": text, "response_id": "r", "final": True}


def _send_message(core, endpoints):
    """Finish the current hands-free recording: transcribe and paste."""
    endpoints[-1].on_end("silence")


def test_tap_starts_conversation(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    assert core._conversation
    recorder.stop.assert_not_called()
    assert endpoints[-1].started
    assert endpoints[-1].silence_s == core._config.conversation.end_silence_ms / 1000


def test_second_tap_after_speaking_sends_and_conversation_continues(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)  # heard_speech: send now
    injector.assert_called_once()
    assert core._conversation


def test_tap_before_speaking_ends_conversation(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    _send_message(core, endpoints)
    core.handle_speak(_final())
    core.handle_playback_idle()  # mic reopens
    endpoints[-1].heard_speech = False
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    core.handle_hotkey(HotkeyEvent.TAP_UP)  # its release: must not restart
    assert not core._conversation
    assert injector.call_count == 1  # nothing new sent
    assert core._stt.transcribe_audio.call_count == 1
    assert recorder.start.call_count == 2


def test_conversation_disabled_tap_sends_one_message(mocker):
    from dataclasses import replace
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    core._config = replace(core._config, conversation=replace(core._config.conversation, enabled=False))
    _tap(core)
    _send_message(core, endpoints)
    core.handle_speak(_final())
    core.handle_playback_idle()
    assert recorder.start.call_count == 1
    assert not core._conversation


def test_mic_reopens_after_final_reply_is_spoken(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    _send_message(core, endpoints)
    injector.assert_called_once()
    core.handle_speak(_final())
    assert recorder.start.call_count == 1  # still speaking
    core.handle_playback_idle()  # speech finished
    assert recorder.start.call_count == 2
    assert endpoints[-1].started
    assert endpoints[-1].no_speech_timeout_s == core._config.conversation.no_speech_timeout_s
    assert endpoints[-1].silence_s == core._config.conversation.end_silence_ms / 1000


def test_conversation_keeps_going_across_turns(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    for turn in range(3):
        _send_message(core, endpoints)
        core.handle_speak(_final(f"reply {turn}"))
        core.handle_playback_idle()
    assert recorder.start.call_count == 4
    assert injector.call_count == 3


def test_mid_turn_speech_does_not_reopen(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    _send_message(core, endpoints)
    core.handle_speak({"op": "speak", "text": "Reading the file.", "response_id": "r1"})
    core.handle_playback_idle()
    assert recorder.start.call_count == 1


def test_reply_to_prompt_not_spoken_on_mac_does_not_reopen(mocker):
    """E.g. a prompt typed, or sent from the phone, while the conversation
    is waiting with the mic closed."""
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    _send_message(core, endpoints)
    core.handle_speak(_final("first"))
    core.handle_playback_idle()
    assert recorder.start.call_count == 2
    # The reopened recording is cut off by a key press (push-to-talk) that
    # sends nothing, so no conversation message is outstanding...
    recorder.stop.return_value = None
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    # ...and a reply arrives anyway.
    core._recording = False
    core.handle_speak(_final("from the phone"))
    core.handle_playback_idle()
    assert recorder.start.call_count == 2


def test_staying_quiet_ends_conversation(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    _send_message(core, endpoints)
    core.handle_speak(_final())
    core.handle_playback_idle()
    recorder.stop.return_value = None  # nothing was said
    endpoints[-1].on_end("no_speech")
    assert not core._conversation
    core.handle_speak(_final())
    core.handle_playback_idle()
    assert recorder.start.call_count == 2


def test_other_app_in_front_ends_conversation_instead_of_listening(mocker):
    core, recorder, injector, endpoints, clock, apps = _mk_conversation_core(mocker)
    _tap(core)
    _send_message(core, endpoints)
    apps["front"] = "com.tinyspeck.slackmacgap"
    core.handle_speak(_final())
    core.handle_playback_idle()
    assert recorder.start.call_count == 1
    assert not core._conversation


def test_duplicate_final_still_reopens(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    core._spoken_source_keys.append("k")
    _tap(core)
    _send_message(core, endpoints)
    reply = core.handle_speak({**_final(), "source_key": "k"})
    assert reply.get("skipped") == "duplicate"
    assert recorder.start.call_count == 2


def test_manual_press_cancels_pending_reopen(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    _send_message(core, endpoints)
    core.handle_speak(_final())
    clock.return_value += 5
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)  # barge in during the reply
    assert recorder.start.call_count == 2
    core.handle_playback_idle()  # interrupted speech: no extra reopen
    assert recorder.start.call_count == 2


# --- Spells --------------------------------------------------------------

def test_send_phrase_is_stripped_before_pasting():
    core, recorder, _, stt, _, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "Run the tests. Expecto patronum."
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    injector.assert_called_once_with("Run the tests.")


def test_discard_phrase_throws_message_away():
    core, recorder, _, stt, _, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "Delete everything. Mumbo jumbo."
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    injector.assert_not_called()


def test_discard_in_conversation_listens_again(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    core._stt.transcribe_audio.return_value = "never mind, mumbo jumbo"
    _send_message(core, endpoints)
    injector.assert_not_called()
    assert core._conversation
    assert recorder.start.call_count == 2  # listening again


def test_send_phrase_in_caption_ends_tapped_message_now(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    core._stt.transcribe_audio.return_value = "run the tests expecto patronum"
    core.handle_preview_text("run the tests expecto")  # not yet
    injector.assert_not_called()
    core.handle_preview_text("run the tests expecto patronum")
    assert endpoints[-1].stopped
    injector.assert_called_once_with("run the tests")


def test_end_phrase_sends_then_ends_conversation(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    core._stt.transcribe_audio.return_value = "Commit it. Bye bye, Claude."
    _send_message(core, endpoints)
    injector.assert_called_once_with("Commit it.")
    assert not core._conversation
    core.handle_speak(_final())
    core.handle_playback_idle()
    assert recorder.start.call_count == 1  # the mic stays closed


def test_end_phrase_alone_just_ends_conversation(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    core._stt.transcribe_audio.return_value = "bye bye claude"
    _send_message(core, endpoints)
    injector.assert_not_called()
    assert not core._conversation
    assert recorder.start.call_count == 1


def test_end_phrase_misheard_still_counts(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    core._stt.transcribe_audio.return_value = "Thanks, bye-bye cloud."
    _send_message(core, endpoints)
    injector.assert_called_once_with("Thanks")
    assert not core._conversation


def test_stop_spell_stops_claude():
    core, _, _, _, playback, _, _ = _mk_core()
    playback.spoken_between.return_value = []
    core.handle_spell("stop")
    playback.interrupt.assert_called_once()


def test_end_phrase_in_caption_ends_tapped_message_now(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    core.handle_preview_text("that's all bye bye claude")
    assert endpoints[-1].stopped


def test_end_spell_while_claude_works_keeps_mic_closed(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    _send_message(core, endpoints)
    core.handle_spell("end")
    assert not core._conversation
    core.handle_speak(_final())
    core.handle_playback_idle()
    assert recorder.start.call_count == 1
    core._playback.interrupt.assert_not_called()  # the reply still plays


def test_caption_phrase_ignored_when_not_tapped():
    core, recorder, _, stt, _, _, injector = _mk_core()
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)  # holding the key
    core.handle_preview_text("run the tests expecto patronum")
    recorder.stop.assert_not_called()


def test_wake_spell_acts_like_a_tap(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    core.handle_spell("wake")
    assert recorder.start.call_count == 1
    assert core._conversation and endpoints[-1].started


def test_stop_spell_cuts_speech_and_escapes_while_claude_works(mocker):
    core, recorder, injector, endpoints, clock, apps = _mk_conversation_core(mocker)
    escape = MagicMock()
    core._escape = escape
    _tap(core)
    _send_message(core, endpoints)  # pasted into Terminal
    core.handle_new_turn({})
    core.handle_spell("stop")
    core._playback.interrupt.assert_called()
    escape.assert_called_once()
    core.handle_spell("stop")  # once per turn: no double Escape
    escape.assert_called_once()


def test_stop_spell_after_reply_does_not_escape():
    core, _, _, _, playback, _, _ = _mk_core()
    escape = MagicMock()
    core._escape = escape
    core._frontmost = lambda: "com.apple.Terminal"
    core.handle_new_turn({})
    core.handle_speak({"op": "speak", "text": "Done.", "response_id": "r", "final": True})
    core.handle_spell("stop")
    playback.interrupt.assert_called()
    escape.assert_not_called()


def test_stop_spell_never_escapes_into_other_apps():
    core, _, _, _, _, _, _ = _mk_core()
    escape = MagicMock()
    core._escape = escape
    core._frontmost = lambda: "com.tinyspeck.slackmacgap"
    core.handle_new_turn({})
    core.handle_spell("stop")
    escape.assert_not_called()


def test_spell_spoken_by_claude_is_ignored():
    core, _, _, _, playback, _, _ = _mk_core()
    playback.spoken_between.return_value = ["Say shut up Claude to stop me."]
    core.handle_spell("stop", 10.0, 11.0)
    playback.spoken_between.assert_called_once_with(10.0, 11.0)
    playback.interrupt.assert_not_called()


def test_spell_during_an_unrelated_reply_counts():
    core, _, _, _, playback, _, _ = _mk_core()
    playback.spoken_between.return_value = ["The tests pass."]
    core.handle_spell("stop", 10.0, 11.0)
    playback.interrupt.assert_called_once()



def test_log_lines_start_with_the_time():
    import io
    from claude_voice.daemon import _TimestampedLines
    buf = io.StringIO()
    out = _TimestampedLines(buf)
    print("[daemon] one", file=out)
    out.write("two\nthr")
    out.write("ee\n")
    lines = buf.getvalue().splitlines()
    assert [l[9:] for l in lines] == ["[daemon] one", "two", "three"]
    assert all(l[2] == ":" and l[5] == ":" for l in lines)


# --- The mic never records Claude ------------------------------------------

def test_speech_is_held_while_the_mic_records():
    core, recorder, _, stt, playback, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "hi"
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    playback.hold.assert_called_once()
    playback.release.assert_not_called()
    core.handle_hotkey(HotkeyEvent.PTT_UP)
    playback.release.assert_called_once()


def test_speech_waits_for_you_to_finish_talking(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    endpoints[-1].heard_speech = True  # you're mid-message
    core.handle_speak({"op": "speak", "text": "Other session done.", "response_id": "o"})
    recorder.stop.assert_not_called()  # still recording you
    core._playback.speak.assert_called_once()  # queued by the held player


def test_speech_takes_over_a_mic_that_is_only_waiting(mocker):
    core, recorder, injector, endpoints, clock, _ = _mk_conversation_core(mocker)
    _tap(core)
    endpoints[-1].heard_speech = False  # you haven't said anything
    core.handle_speak({"op": "speak", "text": "Other session done.", "response_id": "o"})
    assert endpoints[-1].stopped
    recorder.stop.assert_called_once()
    injector.assert_not_called()
    core._playback.speak.assert_called_once()
    assert core._conversation  # not ended
    core.handle_playback_idle()
    assert recorder.start.call_count == 2  # listening again after it


def test_a_very_long_hold_is_sent():
    core, recorder, _, stt, playback, _, injector = _mk_core()
    recorder.stop.return_value = _fake_audio()
    stt.transcribe_audio.return_value = "stuck key"
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    core._end_long_hold(core._recording_started_at)
    injector.assert_called_once_with("stuck key")
    playback.release.assert_called()
    core.handle_hotkey(HotkeyEvent.PTT_UP)  # the late real release
    assert recorder.stop.call_count == 1


def test_long_hold_limit_ignores_an_older_recording():
    core, recorder, _, stt, playback, _, injector = _mk_core()
    core.handle_hotkey(HotkeyEvent.PTT_DOWN)
    core._end_long_hold(core._recording_started_at - 1)
    recorder.stop.assert_not_called()
