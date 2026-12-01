from __future__ import annotations
from dataclasses import dataclass, field, replace
from pathlib import Path
import os
import yaml

CONFIG_DIR = Path.home() / ".config" / "claude-voice"
DEFAULT_CONFIG_PATH = CONFIG_DIR / "config.yaml"
# Spoken mode chosen by voice: the daemon writes "verbatim" or "summary"
# here when you say that word, and it overrides tts.mode until you say the
# other one. Survives daemon restarts.
TTS_MODE_PATH = CONFIG_DIR / "tts-mode"
TTS_MODES = ("summary", "verbatim")


def load_dotenv_if_present(path: Path | None = None) -> None:
    """Load ``~/.config/claude-voice/.env`` into *os.environ* without overriding.

    Silently does nothing when the file is absent or ``python-dotenv`` is not
    installed.  Pass an explicit *path* to override the default location (useful
    in tests).
    """
    dotenv_path = path if path is not None else CONFIG_DIR / ".env"
    try:
        from dotenv import load_dotenv  # type: ignore[import-untyped]
    except ImportError:  # pragma: no cover
        return
    if dotenv_path.exists():
        load_dotenv(dotenv_path=dotenv_path, override=False)


@dataclass(frozen=True)
class HotkeyConfig:
    ptt: str = "alt_r"
    replay: str = "cmd+shift+r"
    # Holding the key longer than this sends what you said, as if you'd let
    # go: a missed key release can't record (or hold back Claude's speech)
    # forever.
    max_hold_s: float = 300.0


@dataclass(frozen=True)
class TapToTalkConfig:
    # Tap the PTT key (release within max_tap_ms) to record hands-free:
    # recording continues after release and stops on its own once you've
    # been quiet for end_silence_ms. Tap again to stop early. Holding the
    # key longer than max_tap_ms is ordinary push-to-talk.
    enabled: bool = True
    max_tap_ms: int = 300
    end_silence_ms: int = 3500
    # Give up if no speech starts within this long (e.g. an accidental tap).
    no_speech_timeout_s: float = 5.0
    # Hard cap, for noise that never lets the silence detector fire.
    max_duration_s: float = 60.0


@dataclass(frozen=True)
class ConversationConfig:
    # A tap starts a conversation: each message is sent on silence, and
    # after Claude's final spoken reply the mic reopens by itself. Staying
    # quiet, or tapping before you speak, ends it. Off: a tap sends one
    # message and the mic stays closed. Needs tap_to_talk.enabled.
    enabled: bool = True
    # Silence that ends a message in a conversation. Longer than tap-to-talk's,
    # since you pause to think more when you're away from the keyboard.
    end_silence_ms: int = 3500
    # How long a reopened mic waits for you to start talking. Long, so you
    # can stop to think (or step away) without losing the conversation.
    no_speech_timeout_s: float = 600.0
    # Wait after speech ends before reopening, so the mic doesn't catch the
    # tail of the voice.
    reopen_delay_ms: int = 500


@dataclass(frozen=True)
class SpellsConfig:
    # Spoken phrases that control the plugin. Matched loosely, so the
    # transcriber's near-misses ("expect a patronum") still count. Set a
    # phrase to "" to turn it off.
    # Said at the end of a message (needs feedback.live_preview to act
    # before the pause ends; otherwise it's applied when the message ends):
    send: str = "expecto patronum"     # send it now, without the phrase
    discard: str = "mumbo jumbo"       # throw the message away
    # Send it, then end the conversation (also heard any time). One phrase or a list.
    end: str | list[str] = "bye bye claude"
    # Heard any time, with always_listen on:
    always_listen: bool = False
    # Each can be one phrase or a list of them.
    wake: str | list[str] = "open sesame"     # start talking, like a tap; cuts Claude off
    stop: str | list[str] = "shut up claude"  # stop Claude talking or working
    # 0-1: how close a heard phrase must be. Lower catches more mishearings
    # but also more false alarms.
    match: float = 0.8


@dataclass(frozen=True)
class WhisperLocalConfig:
    model: str = "small"
    device: str = "auto"
    language: str = "en"


@dataclass(frozen=True)
class WhisperCppConfig:
    # Any name pywhispercpp knows (downloaded on first use), e.g. small,
    # large-v3-turbo-q5_0. small matched large-v3-turbo's accuracy on PTT
    # commands in scripts/bench_stt.py at a quarter of the latency.
    model: str = "small"
    language: str = "en"


@dataclass(frozen=True)
class ParakeetConfig:
    model: str = "mlx-community/parakeet-tdt-0.6b-v3"


@dataclass(frozen=True)
class DeepgramConfig:
    model: str = "nova-2"


@dataclass(frozen=True)
class STTConfig:
    provider: str = "whisper_cpp"
    whisper_local: WhisperLocalConfig = field(default_factory=WhisperLocalConfig)
    whisper_cpp: WhisperCppConfig = field(default_factory=WhisperCppConfig)
    parakeet: ParakeetConfig = field(default_factory=ParakeetConfig)
    deepgram: DeepgramConfig = field(default_factory=DeepgramConfig)


@dataclass(frozen=True)
class ElevenLabsConfig:
    voice_id: str = "21m00Tcm4TlvDq8ikWAM"  # Rachel — ElevenLabs uses opaque IDs
    model: str = "eleven_turbo_v2_5"


@dataclass(frozen=True)
class SayConfig:
    voice: str = "Samantha"


@dataclass(frozen=True)
class TTSConfig:
    enabled: bool = True
    provider: str = "elevenlabs"
    # "summary" (default): Haiku condenses every response before speaking.
    # "verbatim": speak every word as written, with no Haiku call, so text
    # written before a tool call is spoken right away.
    # "prose": speak as written, but still summarize above summary_threshold.
    # Saying "verbatim" or "summary" switches mode until you say the other
    # — see TTS_MODE_PATH.
    mode: str = "summary"
    summary_threshold: int = 500
    # Floor: short responses skip the Haiku round-trip entirely and are
    # spoken verbatim, even in summary mode. Prevents paraphrase mismatch
    # ("you asked for a one-sentence answer but heard rewritten words") and
    # cuts ~500 ms of latency on short responses.
    min_summarize_chars: int = 200
    # Hard cap: kill any TTS subprocess (say/afplay) still running after
    # this many seconds. Prevents wedged audio from blocking future PTT
    # presses. Legitimate summaries are 5-10s; raise if you want long
    # verbatim responses to play in full.
    max_duration: int = 60
    # Ask Claude to end each reply with a "Spoken:" line, read as written
    # instead of a Haiku summary. Added to the prompt only while the daemon
    # is running, so replies stay clean when voice is off.
    spoken_section: bool = False
    elevenlabs: ElevenLabsConfig = field(default_factory=ElevenLabsConfig)
    say: SayConfig = field(default_factory=SayConfig)


@dataclass(frozen=True)
class InjectConfig:
    auto_submit: bool = True   # press Enter after pasting the transcript


@dataclass(frozen=True)
class FeedbackConfig:
    sounds: bool = True
    menu_bar: bool = True
    # Caption bar at the bottom of the screen showing the transcript while
    # PTT is held. Display only; needs an STT provider with
    # transcribe_preview (currently whisper_cpp).
    live_preview: bool = True


@dataclass(frozen=True)
class LoggingConfig:
    level: str = "info"
    path: str = "~/.config/claude-voice/daemon.log"


@dataclass(frozen=True)
class Config:
    hotkey: HotkeyConfig = field(default_factory=HotkeyConfig)
    tap_to_talk: TapToTalkConfig = field(default_factory=TapToTalkConfig)
    conversation: ConversationConfig = field(default_factory=ConversationConfig)
    spells: SpellsConfig = field(default_factory=SpellsConfig)
    stt: STTConfig = field(default_factory=STTConfig)
    tts: TTSConfig = field(default_factory=TTSConfig)
    inject: InjectConfig = field(default_factory=InjectConfig)
    feedback: FeedbackConfig = field(default_factory=FeedbackConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)


def _merge_dataclass(instance, overrides: dict):
    """Recursively override a frozen dataclass from a dict."""
    if not overrides:
        return instance
    new_values = {}
    for f in instance.__dataclass_fields__.values():
        if f.name in overrides:
            current = getattr(instance, f.name)
            override = overrides[f.name]
            if hasattr(current, "__dataclass_fields__") and isinstance(override, dict):
                new_values[f.name] = _merge_dataclass(current, override)
            else:
                new_values[f.name] = override
    return replace(instance, **new_values) if new_values else instance


def load_config(path: Path | None = None) -> Config:
    path = path or DEFAULT_CONFIG_PATH
    defaults = Config()
    if not path.exists():
        return defaults
    with open(path) as fp:
        raw = yaml.safe_load(fp) or {}
    return _merge_dataclass(defaults, raw)


def current_tts_mode(config: Config) -> str:
    """The mode last chosen by voice, else tts.mode from the config."""
    try:
        mode = TTS_MODE_PATH.read_text().strip()
    except OSError:
        mode = ""
    return mode if mode in TTS_MODES else config.tts.mode


def save_tts_mode(mode: str) -> None:
    try:
        TTS_MODE_PATH.parent.mkdir(parents=True, exist_ok=True)
        TTS_MODE_PATH.write_text(mode + "\n")
    except OSError:
        pass


def secrets() -> dict[str, str | None]:
    return {
        "DEEPGRAM_API_KEY": os.environ.get("DEEPGRAM_API_KEY"),
        "ELEVENLABS_API_KEY": os.environ.get("ELEVENLABS_API_KEY"),
        "ANTHROPIC_API_KEY": os.environ.get("ANTHROPIC_API_KEY"),
    }
