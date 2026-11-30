import io
import json
from pathlib import Path
from unittest.mock import patch, MagicMock
from claude_voice.hook import main
from claude_voice.config import Config, FeedbackConfig


def _run_with_stdin(payload: dict, mocker) -> int:
    mocker.patch("sys.stdin", io.StringIO(json.dumps(payload)))
    return main()


def _stop_payload(jsonl: Path) -> dict:
    """A Stop payload as Claude Code sends it: the final assistant text rides
    in `last_assistant_message`, mirroring the transcript's last entry."""
    entry = json.loads(jsonl.read_text().splitlines()[-1])
    text = "".join(b["text"] for b in entry["message"]["content"] if b["type"] == "text")
    return {
        "hook_event_name": "Stop",
        "transcript_path": str(jsonl),
        "last_assistant_message": text,
    }


def test_no_transcript_path_returns_0(mocker):
    assert _run_with_stdin({"hook_event_name": "Stop"}, mocker) == 0


def test_missing_file_returns_0(mocker):
    assert _run_with_stdin(
        {"hook_event_name": "Stop", "transcript_path": "/nonexistent.jsonl"},
        mocker,
    ) == 0


def test_sends_speak_message(tmp_path, mocker):
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(
        '{"type":"assistant","message":{"id":"m1","role":"assistant","content":[{"type":"text","text":"Hello there."}]}}\n'
    )
    send = mocker.patch(
        "claude_voice.hook.send_message", return_value={"ok": True}
    )
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch(
        "claude_voice.hook.read_secrets",
        return_value={"ANTHROPIC_API_KEY": None},
    )
    rc = _run_with_stdin(
        _stop_payload(jsonl), mocker
    )
    assert rc == 0
    assert send.called
    msg = send.call_args.args[0]
    assert msg["op"] == "speak"
    # Stop payloads carry no API message id; the hook derives one from a
    # text hash so the daemon's dedup still works.
    assert msg["response_id"].startswith("stop_")
    assert "Hello there" in msg["text"]


def test_stop_speaks_payload_text_not_stale_transcript(tmp_path, mocker):
    """Regression for the lagged-by-one bug: when the transcript hasn't
    flushed the final text yet, Stop must speak the payload's text."""
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(
        '{"type":"assistant","message":{"id":"m0","role":"assistant","content":[{"type":"text","text":"Previous turn."}]}}\n'
    )
    send = mocker.patch("claude_voice.hook.send_message", return_value={"ok": True})
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch("claude_voice.hook.read_secrets", return_value={"ANTHROPIC_API_KEY": None})
    _run_with_stdin({
        "hook_event_name": "Stop",
        "transcript_path": str(jsonl),
        "last_assistant_message": "Current turn.",
    }, mocker)
    assert "Current turn" in send.call_args.args[0]["text"]


def test_stop_without_last_assistant_message_skips_send(tmp_path, mocker):
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(
        '{"type":"assistant","message":{"id":"m0","role":"assistant","content":[{"type":"text","text":"Previous turn."}]}}\n'
    )
    send = mocker.patch("claude_voice.hook.send_message")
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    _run_with_stdin({"hook_event_name": "Stop", "transcript_path": str(jsonl)}, mocker)
    send.assert_not_called()


def test_empty_cleaned_text_skips_send(tmp_path, mocker):
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(
        '{"type":"assistant","message":{"id":"m1","role":"assistant","content":[{"type":"text","text":"```py\\nx=1\\n```"}]}}\n'
    )
    send = mocker.patch("claude_voice.hook.send_message")
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch(
        "claude_voice.hook.read_secrets",
        return_value={"ANTHROPIC_API_KEY": None},
    )
    _run_with_stdin(
        _stop_payload(jsonl), mocker
    )
    send.assert_not_called()


def test_summarize_used_for_long_response(tmp_path, mocker):
    long_text = "Long prose. " * 500  # >> 500 chars
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(
        json.dumps({
            "type": "assistant",
            "message": {"id": "m2", "role": "assistant",
                        "content": [{"type": "text", "text": long_text}]},
        }) + "\n"
    )
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch(
        "claude_voice.hook.read_secrets",
        return_value={"ANTHROPIC_API_KEY": "k"},
    )
    summarize = mocker.patch(
        "claude_voice.hook.summarize", return_value="short summary"
    )
    send = mocker.patch(
        "claude_voice.hook.send_message", return_value={"ok": True}
    )
    _run_with_stdin(
        _stop_payload(jsonl), mocker
    )
    summarize.assert_called_once()
    assert send.call_args.args[0]["text"] == "short summary"


def test_userpromptsubmit_plays_tick_and_skips_speak(mocker):
    """A′: On UserPromptSubmit, tick and exit without touching TTS."""
    tick = mocker.patch("claude_voice.hook._play_tick")
    send = mocker.patch("claude_voice.hook.send_message")
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    _run_with_stdin({"hook_event_name": "UserPromptSubmit"}, mocker)
    tick.assert_called_once_with("Ping")
    # Only the turn reset goes out; nothing is spoken.
    assert [c.args[0]["op"] for c in send.call_args_list] == ["new_turn"]


def test_userpromptsubmit_respects_sounds_off(mocker):
    tick = mocker.patch("claude_voice.hook._play_tick")
    cfg = Config(feedback=FeedbackConfig(sounds=False))
    mocker.patch("claude_voice.hook.load_config", return_value=cfg)
    _run_with_stdin({"hook_event_name": "UserPromptSubmit"}, mocker)
    tick.assert_not_called()


def test_pretooluse_plays_tick_and_still_sends_speak(tmp_path, mocker):
    """B: On PreToolUse, tick AND fall through to TTS (dedup handles repeats)."""
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(
        '{"type":"assistant","message":{"id":"m1","role":"assistant","content":[{"type":"text","text":"Checking the docs."}]}}\n'
    )
    tick = mocker.patch("claude_voice.hook._play_tick")
    send = mocker.patch(
        "claude_voice.hook.send_message", return_value={"ok": True}
    )
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch(
        "claude_voice.hook.read_secrets",
        return_value={"ANTHROPIC_API_KEY": None},
    )
    _run_with_stdin(
        {"hook_event_name": "PreToolUse", "transcript_path": str(jsonl)}, mocker
    )
    tick.assert_called_once_with("Purr")
    assert send.called
    assert send.call_args.args[0]["op"] == "speak"


def test_verbatim_mode_skips_summarization(tmp_path, mocker, tts_mode_path):
    """In verbatim mode the hook sends raw text and never summarizes — even
    for a response that would normally cross the threshold — and the mode
    stays on for the next reply."""
    tts_mode_path.write_text("verbatim\n")

    long_text = "Long response. " * 100  # >500 chars
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(json.dumps({
        "type": "assistant",
        "message": {"id": "m1", "role": "assistant",
                    "content": [{"type": "text", "text": long_text}]},
    }) + "\n")

    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch(
        "claude_voice.hook.read_secrets",
        return_value={"ANTHROPIC_API_KEY": "k"},
    )
    summarize_mock = mocker.patch("claude_voice.hook.summarize")
    send = mocker.patch(
        "claude_voice.hook.send_message", return_value={"ok": True}
    )

    _run_with_stdin(
        _stop_payload(jsonl), mocker
    )

    summarize_mock.assert_not_called()
    assert send.called
    assert send.call_args.args[0]["text"].startswith("Long response.")
    assert tts_mode_path.read_text().strip() == "verbatim"  # sticky


def test_verbatim_mode_reads_body_not_spoken_line(tmp_path, mocker, tts_mode_path):
    tts_mode_path.write_text("verbatim\n")
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch("claude_voice.hook.read_secrets", return_value={"ANTHROPIC_API_KEY": "k"})
    summarize_mock = mocker.patch("claude_voice.hook.summarize")
    send = mocker.patch("claude_voice.hook.send_message", return_value={"ok": True})
    payload = {"hook_event_name": "Stop", "transcript_path": str(tmp_path / "t.jsonl"),
               "last_assistant_message": "The full answer.\n\nSpoken: Short version."}

    _run_with_stdin(payload, mocker)

    summarize_mock.assert_not_called()
    assert send.call_args.args[0]["text"] == "The full answer."


def test_summary_mode_file_overrides_config(tmp_path, mocker, tts_mode_path):
    """Saying "summary" wins over tts.mode: prose in the config."""
    from claude_voice.config import TTSConfig
    tts_mode_path.write_text("summary\n")
    mocker.patch("claude_voice.hook.load_config",
                 return_value=Config(tts=TTSConfig(mode="prose")))
    mocker.patch("claude_voice.hook.read_secrets", return_value={"ANTHROPIC_API_KEY": "k"})
    summarize_mock = mocker.patch("claude_voice.hook.summarize", return_value="short")
    send = mocker.patch("claude_voice.hook.send_message", return_value={"ok": True})
    payload = {"hook_event_name": "Stop", "transcript_path": str(tmp_path / "t.jsonl"),
               "last_assistant_message": "A reply long enough to summarize. " * 10}

    _run_with_stdin(payload, mocker)

    summarize_mock.assert_called_once()
    assert send.call_args.args[0]["text"] == "short"


def test_no_mode_chosen_still_summarizes_by_default(tmp_path, mocker):
    """With no mode chosen by voice, mode=summary default still routes through
    summarize() — for a response long enough to clear the min_summarize_chars
    floor."""

    # Long enough to be over min_summarize_chars (default 200)
    long_response = ("This is a long enough response to clear the "
                     "min_summarize_chars floor so summary mode kicks in "
                     "and Haiku actually runs. " * 3)
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(json.dumps({
        "type": "assistant",
        "message": {"id": "m2", "role": "assistant",
                    "content": [{"type": "text", "text": long_response}]},
    }) + "\n")

    mocker.patch("claude_voice.hook.load_config", return_value=Config())  # mode="summary" is new default
    mocker.patch(
        "claude_voice.hook.read_secrets",
        return_value={"ANTHROPIC_API_KEY": "k"},
    )
    summarize_mock = mocker.patch(
        "claude_voice.hook.summarize", return_value="summarized"
    )
    send = mocker.patch(
        "claude_voice.hook.send_message", return_value={"ok": True}
    )

    _run_with_stdin(
        _stop_payload(jsonl), mocker
    )

    summarize_mock.assert_called_once()
    assert send.call_args.args[0]["text"] == "summarized"


def test_short_response_skips_summarize_even_in_summary_mode(tmp_path, mocker):
    """Below min_summarize_chars, hook must speak verbatim — no Haiku round-trip,
    no paraphrase mismatch, no latency hit."""
    jsonl = tmp_path / "t.jsonl"
    short = "Hold a key, speak, and hear the answer."  # ~40 chars, well below floor
    jsonl.write_text(json.dumps({
        "type": "assistant",
        "message": {"id": "m1", "role": "assistant",
                    "content": [{"type": "text", "text": short}]},
    }) + "\n")

    mocker.patch("claude_voice.hook.load_config", return_value=Config())  # default: summary mode, floor 200
    mocker.patch(
        "claude_voice.hook.read_secrets",
        return_value={"ANTHROPIC_API_KEY": "k"},
    )
    summarize_mock = mocker.patch(
        "claude_voice.hook.summarize", return_value="paraphrased version"
    )
    send = mocker.patch(
        "claude_voice.hook.send_message", return_value={"ok": True}
    )

    _run_with_stdin(
        _stop_payload(jsonl), mocker
    )

    summarize_mock.assert_not_called()
    assert send.call_args.args[0]["text"] == short


def test_over_5000_chars_forces_summarize_even_below_floor_conflict(tmp_path, mocker):
    """5000-char hard cap wins over anything else — nothing this long should
    ever be read verbatim regardless of mode or floor."""
    jsonl = tmp_path / "t.jsonl"
    huge = "x " * 3000  # 6000 chars
    jsonl.write_text(json.dumps({
        "type": "assistant",
        "message": {"id": "m1", "role": "assistant",
                    "content": [{"type": "text", "text": huge}]},
    }) + "\n")

    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch(
        "claude_voice.hook.read_secrets",
        return_value={"ANTHROPIC_API_KEY": "k"},
    )
    summarize_mock = mocker.patch(
        "claude_voice.hook.summarize", return_value="short summary"
    )
    mocker.patch(
        "claude_voice.hook.send_message", return_value={"ok": True}
    )

    _run_with_stdin(
        _stop_payload(jsonl), mocker
    )

    summarize_mock.assert_called_once()


def test_hook_stamps_speak_with_daemon_generation(tmp_path, mocker):
    """Hook queries the daemon for its current turn generation BEFORE
    summarize/blocking work, then stamps that generation on the speak. Lets
    the daemon drop this speak if the user has since started a new turn."""
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(
        '{"type":"assistant","message":{"id":"m1","role":"assistant",'
        '"content":[{"type":"text","text":"hi"}]}}\n'
    )
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch(
        "claude_voice.hook.read_secrets", return_value={"ANTHROPIC_API_KEY": None}
    )
    # First IPC is the generation query; second is the speak.
    send = mocker.patch(
        "claude_voice.hook.send_message",
        side_effect=[{"ok": True, "generation": 7}, {"ok": True}],
    )
    _run_with_stdin(
        _stop_payload(jsonl), mocker
    )
    assert send.call_count == 2
    assert send.call_args_list[0].args[0]["op"] == "generation"
    speak_msg = send.call_args_list[1].args[0]
    assert speak_msg["op"] == "speak"
    assert speak_msg["generation"] == 7


def test_hook_omits_generation_when_daemon_query_fails(tmp_path, mocker):
    """Daemon offline / old-version daemon: hook falls back to unstamped speak
    rather than blocking or crashing."""
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(
        '{"type":"assistant","message":{"id":"m1","role":"assistant",'
        '"content":[{"type":"text","text":"hi"}]}}\n'
    )
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch(
        "claude_voice.hook.read_secrets", return_value={"ANTHROPIC_API_KEY": None}
    )
    send = mocker.patch(
        "claude_voice.hook.send_message",
        side_effect=[None, {"ok": True}],
    )
    _run_with_stdin(
        _stop_payload(jsonl), mocker
    )
    speak_msg = send.call_args_list[1].args[0]
    assert speak_msg["op"] == "speak"
    assert "generation" not in speak_msg


def test_daemon_offline_writes_log(tmp_path, mocker):
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(
        '{"type":"assistant","message":{"id":"m1","role":"assistant","content":[{"type":"text","text":"hi"}]}}\n'
    )
    mocker.patch("claude_voice.hook.send_message", return_value=None)
    log_path = tmp_path / "hook.log"
    mocker.patch("claude_voice.hook.HOOK_LOG_PATH", log_path)
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch(
        "claude_voice.hook.read_secrets",
        return_value={"ANTHROPIC_API_KEY": None},
    )
    _run_with_stdin(
        _stop_payload(jsonl), mocker
    )
    assert log_path.exists()
    assert "daemon offline" in log_path.read_text()


def test_already_spoken_text_skips_summarize_and_speak(tmp_path, mocker):
    """PreToolUse re-fires per tool call with the same assistant text. Once
    the daemon reports it spoken, the hook must not re-summarize or resend."""
    long_text = "A long explanation that will be summarized. " * 10
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(json.dumps({
        "type": "assistant",
        "message": {"id": "m1", "role": "assistant",
                    "content": [{"type": "text", "text": long_text}]},
    }) + "\n")
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch("claude_voice.hook.read_secrets", return_value={"ANTHROPIC_API_KEY": "k"})
    summarize = mocker.patch("claude_voice.hook.summarize", return_value="summary")
    send = mocker.patch(
        "claude_voice.hook.send_message",
        return_value={"ok": True, "generation": 0, "spoken": True},
    )
    _run_with_stdin(_stop_payload(jsonl), mocker)
    summarize.assert_not_called()
    assert [c.args[0]["op"] for c in send.call_args_list] == ["generation"]


def test_source_key_is_from_original_text_not_summary(tmp_path, mocker):
    """Two runs over the same text that summarize differently must carry the
    same source_key, so the daemon can recognise the repeat."""
    long_text = "A long explanation that will be summarized. " * 10
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(json.dumps({
        "type": "assistant",
        "message": {"id": "m1", "role": "assistant",
                    "content": [{"type": "text", "text": long_text}]},
    }) + "\n")
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch("claude_voice.hook.read_secrets", return_value={"ANTHROPIC_API_KEY": "k"})
    mocker.patch("claude_voice.hook.summarize", side_effect=["first wording", "second wording"])
    send = mocker.patch("claude_voice.hook.send_message", return_value={"ok": True, "generation": 0})
    _run_with_stdin(_stop_payload(jsonl), mocker)
    _run_with_stdin(_stop_payload(jsonl), mocker)
    speaks = [c.args[0] for c in send.call_args_list if c.args[0]["op"] == "speak"]
    assert [m["text"] for m in speaks] == ["first wording", "second wording"]
    assert speaks[0]["source_key"] == speaks[1]["source_key"]


def test_spoken_section_is_read_as_written_without_summarize(tmp_path, mocker):
    """A reply ending in a "Spoken:" section is read word for word; Haiku is
    skipped even for a long reply, and "more" gets the body."""
    body = "A long on-screen explanation with details. " * 20
    send = mocker.patch("claude_voice.hook.send_message", return_value={"ok": True})
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch("claude_voice.hook.read_secrets", return_value={"ANTHROPIC_API_KEY": "k"})
    summarize = mocker.patch("claude_voice.hook.summarize", return_value="summary")
    _run_with_stdin({
        "hook_event_name": "Stop",
        "transcript_path": str(tmp_path / "t.jsonl"),
        "last_assistant_message": body + "\n\nSpoken: I fixed the bug. Want me to commit?",
    }, mocker)
    summarize.assert_not_called()
    msg = send.call_args.args[0]
    assert msg["text"] == "I fixed the bug. Want me to commit?"
    assert "Spoken" not in msg["full_text"]
    assert msg["full_text"].startswith("A long on-screen explanation")


def test_summarized_speak_carries_full_text(tmp_path, mocker):
    long_text = "A long explanation that will be summarized. " * 10
    send = mocker.patch("claude_voice.hook.send_message", return_value={"ok": True})
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch("claude_voice.hook.read_secrets", return_value={"ANTHROPIC_API_KEY": "k"})
    mocker.patch("claude_voice.hook.summarize", return_value="summary")
    _run_with_stdin({
        "hook_event_name": "Stop",
        "transcript_path": str(tmp_path / "t.jsonl"),
        "last_assistant_message": long_text,
    }, mocker)
    msg = send.call_args.args[0]
    assert msg["text"] == "summary"
    assert msg["full_text"] == long_text.strip()


def test_split_spoken_section_ignores_inline_mention():
    from claude_voice.hook import split_spoken_section
    assert split_spoken_section("It was spoken: loudly") == ("It was spoken: loudly", None)
    assert split_spoken_section("Body\n\n**Spoken:**\nShort.") == ("Body", "Short.")
    assert split_spoken_section("Body\n\nSpoken:") == ("Body\n\nSpoken:", None)


def _ups_stdout(mocker, cfg, daemon_reply, capsys) -> str:
    mocker.patch("claude_voice.hook._play_tick")
    mocker.patch("claude_voice.hook.send_message", return_value=daemon_reply)
    mocker.patch("claude_voice.hook.load_config", return_value=cfg)
    _run_with_stdin({"hook_event_name": "UserPromptSubmit"}, mocker)
    return capsys.readouterr().out


def test_userpromptsubmit_adds_spoken_rule_while_daemon_runs(mocker, capsys):
    from claude_voice.config import TTSConfig
    from claude_voice.hook import SPOKEN_SECTION_RULE
    cfg = Config(tts=TTSConfig(spoken_section=True))
    out = json.loads(_ups_stdout(mocker, cfg, {"ok": True}, capsys))
    assert out["hookSpecificOutput"]["additionalContext"] == SPOKEN_SECTION_RULE


def test_userpromptsubmit_verbatim_mode_asks_only_for_heads_up(mocker, capsys, tts_mode_path):
    from claude_voice.config import TTSConfig
    from claude_voice.hook import HEADS_UP_RULE
    tts_mode_path.write_text("verbatim\n")
    cfg = Config(tts=TTSConfig(spoken_section=True))
    out = json.loads(_ups_stdout(mocker, cfg, {"ok": True}, capsys))
    assert out["hookSpecificOutput"]["additionalContext"] == HEADS_UP_RULE


def test_userpromptsubmit_no_spoken_rule_when_daemon_down(mocker, capsys):
    from claude_voice.config import TTSConfig
    cfg = Config(tts=TTSConfig(spoken_section=True))
    assert _ups_stdout(mocker, cfg, None, capsys) == ""


def test_userpromptsubmit_no_spoken_rule_by_default(mocker, capsys):
    assert _ups_stdout(mocker, Config(), {"ok": True}, capsys) == ""


def test_stop_speak_is_final_pretooluse_is_not(tmp_path, mocker):
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(
        '{"type":"user","message":{"role":"user","content":"hi"}}\n'
        '{"type":"assistant","message":{"id":"m1","role":"assistant","content":[{"type":"text","text":"Checking."}]}}\n'
    )
    send = mocker.patch("claude_voice.hook.send_message", return_value={"ok": True})
    mocker.patch("claude_voice.hook._play_tick")
    mocker.patch("claude_voice.hook.load_config", return_value=Config())
    mocker.patch("claude_voice.hook.read_secrets", return_value={"ANTHROPIC_API_KEY": None})
    _run_with_stdin({"hook_event_name": "PreToolUse", "transcript_path": str(jsonl)}, mocker)
    _run_with_stdin(_stop_payload(jsonl), mocker)
    speaks = [c.args[0] for c in send.call_args_list if c.args[0]["op"] == "speak"]
    assert [m["final"] for m in speaks] == [False, True]


def test_summarize_logs_truncated_summary(tmp_path, mocker):
    from claude_voice.hook import SUMMARY_MAX_TOKENS, summarize

    log_path = tmp_path / "hook.log"
    mocker.patch("claude_voice.hook.HOOK_LOG_PATH", log_path)
    client = MagicMock()
    client.messages.create.return_value = MagicMock(
        stop_reason="max_tokens", content=[MagicMock(text="cut off mid")]
    )
    mocker.patch("anthropic.Anthropic", return_value=client)

    assert summarize("long reply", "sk-test") == "cut off mid"
    assert client.messages.create.call_args.kwargs["max_tokens"] == SUMMARY_MAX_TOKENS
    assert "summary truncated" in log_path.read_text()
