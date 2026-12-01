# Claude Voice

A macOS voice plugin for Claude Code — talk to Claude, hear it back.

- **Push-to-talk STT** — hold a hotkey, speak, release. The transcript pastes into your focused terminal.
- **Tap-to-talk conversations** — tap the hotkey once and just talk back and forth: each message is sent when you pause, and after each spoken reply the mic reopens by itself, waiting up to 10 minutes (configurable) for you to answer.
- **Spoken responses** — Claude's answer is read aloud when the turn ends, as a summary or word for word. Say `verbatim` or `summary` to switch; the choice sticks.
- **Spells** — say `open sesame` to start talking, `shut up Claude` to stop Claude (talking or working) and `bye bye Claude` to end a conversation; end a message with `expecto patronum` to send it or `mumbo jumbo` to throw it away. No keyboard needed.
- **Voice commands** — say `repeat` to hear the last reply again (no Claude tokens), `more` for the full text, or `verbatim` / `summary` to switch how replies are read.
- **Ambient audio feedback** — ticks and interim narration through Claude Code's `UserPromptSubmit` / `PreToolUse` / `Stop` hooks so you can follow along without looking at the screen.

Runs as a lightweight menu-bar app. Works with an unmodified `claude` CLI (no wrapper, no fork).

## Quick Start

```bash
git clone <this repo>
cd claude-voice-plugin
./install.sh

# Summary mode is the default — add your Anthropic API key so the Stop hook can call Haiku.
# (If you'd rather not, set tts.mode: "verbatim" in ~/.config/claude-voice/config.yaml and skip this.)
echo "ANTHROPIC_API_KEY=sk-ant-..." >> ~/.config/claude-voice/.env

# Start the daemon — blocks the terminal and leaves 🎙️ in your menu bar
claude-voice start
```

The installer creates `~/.config/claude-voice/` and registers three hooks in `~/.claude/settings.json` (`Stop`, `PreToolUse`, `UserPromptSubmit`). Then, in any focused text field:

1. Talk to Claude with **Right Option**. There are only two gestures:
   - **Hold** it, speak, release: one message. The transcript pastes and auto-submits.
   - **Tap** it once and talk: a conversation. Each message is sent after ~3.5 s of silence, and the mic reopens after Claude's reply so you can keep going. Tap before you start speaking to end it (see [Conversations](#conversations)).
2. Wait for Claude's answer — you'll hear a Ping when it starts thinking, a soft Purr (easy to miss) each time it runs a tool, and a spoken summary when it's done.

**One-time permissions.** macOS will prompt for **Microphone** access on your first PTT press. Grant **Accessibility** to Terminal (or iTerm) *and* your Python interpreter before the first PTT — full details in [Grant macOS Permissions](#grant-macos-permissions-required) below.

Everything after this point is reference material — skim as needed.

## Requirements

- macOS 14+ (Sonoma or later)
- Python 3.11+
- ~500 MB free disk space (for the Whisper `small` model, downloaded on first use)
- Apple Silicon recommended: the default STT engine (whisper.cpp) runs on the GPU via Metal
- **`ANTHROPIC_API_KEY`** — required if you use summary mode (the default). Every response goes through Claude Haiku before being spoken. Skip only if you switch to `tts.mode: "verbatim"`.
- Optional: API keys for [Deepgram](https://deepgram.com) (STT) and/or [ElevenLabs](https://elevenlabs.io) (TTS) if you want cloud quality

## Grant macOS Permissions (required)

Before your first PTT press, grant two permissions in **System Settings → Privacy & Security**:

- **Accessibility** — add your terminal (`Terminal.app` or `iTerm.app`) *and* the Python interpreter you installed the package into (find with `which python3`). Required so the daemon can paste with ⌘V.
- **Microphone** — macOS prompts automatically on first PTT. Grant to the same terminal and Python.

If PTT does nothing or you see "osascript is not allowed to send keystrokes," Accessibility isn't granted — see [Troubleshooting](#troubleshooting).

## Configure

Config lives at `~/.config/claude-voice/config.yaml` — see [`config.yaml.example`](./config.yaml.example) for the full schema with inline comments.

Keys you'll actually touch:

- `hotkey.ptt` — default `alt_r` (Right Option). Also: `alt_l`, `cmd_r`, `f1..f12`.
- `tap_to_talk` — on by default. A press shorter than `max_tap_ms` (300) counts as a tap and starts a conversation. Set `enabled: false` for push-to-talk only.
- `stt.provider` — `whisper_cpp` (default, offline, GPU), `whisper_local` (offline, CPU; also the automatic fallback), `parakeet` (offline, `pip install -e '.[parakeet]'`), or `deepgram` (cloud). Compare them on your own voice with `scripts/bench_stt.py`.
- `conversation.end_silence_ms` — how long you can pause mid-message before it's sent. Default `3500`; raise it if it sends before you've finished.
- `conversation.enabled` — `false` makes a tap send a single message with no reopening mic.
- `conversation.no_speech_timeout_s` — how long the reopened mic waits for you to start talking before the conversation ends. Default `600` (10 minutes); lower it if background noise gets sent, raise it for longer pauses.
- `tts.provider` — `say` (default, offline, macOS built-in) or `elevenlabs` (cloud).
- `tts.mode` — `summary` (default, Haiku condenses), `verbatim` (every word, no Haiku, fastest) or `prose` (as written, but long replies still summarized). Saying `verbatim` or `summary` overrides this until you say the other.

Put API keys in `~/.config/claude-voice/.env`:
```
DEEPGRAM_API_KEY=...     # optional: only needed if you set stt.provider: "deepgram"
ELEVENLABS_API_KEY=...   # optional: only needed if you set tts.provider: "elevenlabs"
ANTHROPIC_API_KEY=...    # needed for summary mode (default). Skip only if you set tts.mode: "verbatim".
```

## Usage

Push-to-talk basics are in the [Quick Start](#quick-start). What follows are the voice-controlled and ambient behaviors that build on it.

### At a glance

| Do | What happens |
|---|---|
| Hold Right Option, speak, release | Sends one message. |
| Tap Right Option once | Starts a conversation: talk, pause 3.5 s to send, and the mic reopens after each reply. |
| Tap again while talking | Sends now. |
| Tap before you've said anything | Ends the conversation. |
| Press while Claude is speaking | Cuts it off and starts recording. |

Every word you can say, and the details below:

| Say | When | Does | Needs |
|---|---|---|---|
| `open sesame` | Any time | Starts talking, like a tap | `spells.always_listen` |
| `expecto patronum` | End of a message | Sends it now | — |
| `mumbo jumbo` | End of a message | Throws it away | — |
| `shut up Claude` | Any time | Stops Claude talking, or working | `spells.always_listen` |
| `bye bye Claude` | End of a message, or any time | Ends the conversation | `spells.always_listen` for "any time" |
| `repeat`, `say that again`, … | As the whole message | Replays the last reply | — |
| `more` | As the whole message | Reads the last reply in full | — |
| `verbatim` / `summary` | As the whole message | Switches how replies are read, until you switch back | — |

**Interrupt playing TTS:** press the PTT hotkey while Claude is speaking. Playback stops and recording starts immediately. (For a force-kill from the terminal when PTT itself isn't reaching the daemon, see `claude-voice interrupt` in the [CLI](#cli) section.)

### Conversations

Tap the hotkey once and start talking. Each message is sent after 3.5 seconds of quiet (tap again to send sooner), and after Claude's reply has been read aloud, the mic opens again by itself (Bottle) so you can answer without touching anything.

**To stop:** say `bye bye Claude` (at the end of a message, or any time with `spells.always_listen`), tap while the mic is waiting, before you've said anything, or just stay quiet for 10 minutes. You'll hear Blow. Tap again any time to start a new conversation.

- The mic only reopens after Claude's **final** reply, not after text it speaks while working.
- While the mic is open it sends whatever it hears, including a TV or someone else talking. Shorten the wait with `conversation.no_speech_timeout_s` if that's a problem.
- It only reopens for messages you spoke in the conversation. Replies to prompts you typed, or sent from your phone with Remote Control, don't open the Mac's mic.
- It only reopens if the app you were talking to is still in front, so your words can't paste into another window.
- Pressing the hotkey while Claude is talking interrupts, as usual. The conversation carries on after your message.
- The mic never records Claude. Speech that arrives while you're talking (from another session, say) waits until you finish. If the mic is only waiting and you haven't said anything, the speech plays first and the mic listens again after it.
- Holding the key (push-to-talk) sends one message as usual; if a conversation is going, it carries on.

Settings live under `conversation:` in `config.yaml` (how long a pause ends a message, how long to wait for you, `enabled: false` for one message per tap).

### Voice commands

Some utterances are intercepted as commands instead of pasted as prompt text. A command only counts when it's the whole utterance (case-insensitive, trailing punctuation ignored) — `"please summarize verbatim"` pastes normally as a prompt.

| Say | Effect |
|---|---|
| `verbatim` (or `verbatim mode`) | Switches to verbatim mode: from now on every reply is read word for word, with no Haiku summary. Text Claude writes before a tool call is spoken as soon as the tool starts, so you hear progress sooner. Stays on, even across daemon restarts, until you say `summary`. You'll hear "Verbatim mode." |
| `summary` (or `summary mode`) | Switches back to summary mode: Haiku condenses long replies (or the reply's `Spoken:` line is used). Stays on until you say `verbatim`. |
| `more` or `tell me more` | Speaks the last response in full, right away. Use it after a summary when you want the details. |
| `repeat`, `say that again`, `can you repeat that`, `what was that`, `come again`, `again`, `previously`, `before` and similar (a leading or trailing "please" is fine) | Speaks the last response again, the way it was spoken (summary or `Spoken:` line). Nothing is sent to Claude, so it costs no tokens. Use it if you missed the reply. |

### Spells

Spoken phrases that work without touching the keyboard. They're matched loosely, so the transcriber's near-misses ("expect a patronum", "bye bye cloud") still count.

| Say | When | Effect |
|---|---|---|
| `open sesame` | Any time | Starts talking, like a tap. Cuts Claude off if it's speaking. |
| `expecto patronum` | At the end of a message | Sends it right away, without the phrase, instead of waiting for the pause. |
| `mumbo jumbo` | At the end of a message | Throws the message away (Frog). In a conversation the mic listens again. |
| `bye bye Claude` | At the end of a message, or any time | Ends the conversation: the mic won't reopen after Claude's reply. Anything you said before it is sent first. |
| `shut up Claude` | Any time | Stops Claude talking (Hero). If Claude is working on your message, also presses Escape to stop it — only in your terminal, and once per turn. In a conversation the mic then listens for your next message. |

`expecto patronum`, `mumbo jumbo` and the goodbye spells at the end of a message work out of the box. They act the moment the live caption hears them (needs `feedback.live_preview` and the `whisper_cpp` provider); otherwise they're applied when the message ends.

The anytime spells need `spells.always_listen: true`. That keeps a mic open while you're not recording: a cheap speech detector runs constantly, and only stretches of speech are transcribed, locally, to look for those phrases. Nothing is saved or sent anywhere, and it only works with a local STT provider. A quiet room costs almost nothing; talking nearby, a TV, or Claude's own voice means Whisper runs about once a second. It takes a second or two to react. The listener knows when Claude was speaking and roughly which words were coming out of the speaker at each moment, so a spell Claude itself says is ignored, while yours counts even mid-reply, including a reply that mentions the spell somewhere else.

Change any phrase under `spells:` in `config.yaml` (`wake`, `stop` and `end` also take a list), or set it to `""` to turn it off. `spells.match` (0.8) sets how close a heard phrase must be.

### Summaries

In summary mode, Haiku rewrites each long response for listening. Options, fixes, steps, questions and decisions are kept and read one by one ("First, … Second, …"); explanations are condensed. Say `more` to hear the full response.

**Let Claude write the spoken version (optional).** Set `tts.spoken_section: true` and, while the daemon is running, each prompt asks Claude to end its reply with a `Spoken:` line. That line is read as written, with no Haiku call, so speech starts sooner. Claude is also asked to open with one short sentence when it will use tools first; that's read aloud at the first tool call, so you hear something within seconds instead of waiting for the final reply. When the daemon is stopped, the request isn't added and replies stay as usual. The line shows on screen too, which is why it's off by default. Replies without it fall back to Haiku.

### Feedback signals

**Menu-bar icon** — 🎙️ idle · 🔴 recording · ⏳ transcribing · 🔊 playing TTS · ⚠️ error.

**Audio ticks** — short macOS system sounds signal state changes, scannable by ear without looking.

<details>
<summary>Full sound reference</summary>

| Sound | Fires on |
|---|---|
| **Tink** | Recording started (hold, tap, or a wake spell) |
| **Pop** | Transcript pasted successfully — you can release your attention |
| **Funk** | Busy or error — the daemon couldn't complete what you asked (mic denied, PortAudio wedged, etc.) |
| **Ping** | Claude Code received your prompt (`UserPromptSubmit` hook) |
| **Purr** | Claude is invoking a tool (`PreToolUse` hook) — heartbeat during work |
| **Glass** | Voice command acknowledged (`"verbatim"`, `"summary"`, `"more"`, `"repeat"`) |
| **Bottle** | Conversation: mic reopened after Claude's reply |
| **Blow** | Conversation ended (a goodbye spell, you tapped before speaking, stayed quiet, or switched apps) |
| **Frog** | Message thrown away (`mumbo jumbo`) |
| **Hero** | Claude stopped (`shut up Claude`) |

</details>

Ticks respect the `feedback.sounds: true` config; set to `false` to mute all at once. Spoken TTS content is controlled separately via `tts.enabled`.

## CLI

```bash
claude-voice start          # run the daemon (blocking)
claude-voice stop           # stop the daemon
claude-voice restart        # stop and start again in the background
claude-voice interrupt      # force-stop any in-flight TTS
claude-voice status         # print daemon state
claude-voice replay         # re-speak the last response
claude-voice test-mic       # record 3s, print the transcript
claude-voice test-tts "hi"  # speak a phrase via the configured provider
```

## Voices (`say` provider)

<details>
<summary>Install Premium voices, list available voices</summary>

macOS ships tiered TTS voices — all free, all offline. **Ava (Premium)** is Siri-quality; install via **System Settings → Accessibility → Spoken Content → System Voice → Manage Voices…** and download any voice marked *(Premium)* under your locale — ~400 MB each, one-time.

Preview from terminal (once installed):
```bash
say -v "Ava (Premium)" "This is a sample of the Ava premium voice."
```

List every voice on your system:
```bash
say -v '?' | grep en_US
```

</details>

## Troubleshooting

<details>
<summary>Diagnostic recipe if Quick Start didn't work + common issues</summary>

**Diagnostic recipe.** If Quick Start didn't work end-to-end, isolate which piece is broken:

```bash
claude-voice test-tts "hello from claude voice"   # verify TTS
claude-voice test-mic                              # verify STT
                                                   # first ever run downloads Whisper ~500 MB
                                                   # subsequent runs and daemon start read cached weights in ~2s
claude-voice start                                 # daemon should stay up and show 🎙️
```

**No menu bar icon appears after `claude-voice start`**
- Check the daemon is actually running: `claude-voice status` in another terminal. If it returns JSON, the daemon is alive but the icon didn't register — try `claude-voice stop && claude-voice start`.
- Multiple monitors: the icon shows on the active display's menu bar only.
- Menu bar full / notch: mouse to top-right, or hide other icons.

**PTT does nothing / "osascript is not allowed to send keystrokes"**
- Accessibility permission not granted. Follow the Permissions section above.
- After granting, fully quit Terminal (⌘Q) and restart the daemon.

**Segmentation fault on first PTT press (macOS 14+)**
- Known `sounddevice` / `portaudio` interaction. Should be fixed by the built-in Recorder patch. If it persists, run the daemon in-line to get a Python traceback: `python -c "from claude_voice.daemon import run_daemon; run_daemon()"`
- Crash logs at `~/Library/Logs/DiagnosticReports/python3.*-*.ips`

**TTS never fires when Claude finishes a response**
- Check `~/.config/claude-voice/hook.log`. If it says `daemon offline`, start the daemon.
- If the log is empty, either the `Stop` hook isn't registered (re-run `./install.sh`), or the hook binary isn't on Claude Code's exec PATH. Claude Code invokes hooks in a non-interactive subshell that does **not** source `~/.zshrc`, so `claude-voice-hook` sitting in `~/.local/bin`, `/opt/anaconda3/bin`, or a venv is not found. The installer resolves this via `shutil.which()` and writes the **absolute** path — verify with `grep claude-voice-hook ~/.claude/settings.json`. You should see a full path like `/opt/anaconda3/bin/claude-voice-hook`, not a bare command. If it's bare, re-run `./install.sh` from a shell where `which claude-voice-hook` resolves.

**Whisper transcription mangles technical terms** — expected on the local model. Bump `stt.whisper_cpp.model` from `small` to `large-v3-turbo-q5_0` (better accuracy, more RAM), or switch to Deepgram (`stt.provider: "deepgram"` + set `DEEPGRAM_API_KEY`).

**TTS is stuck / playing forever / `claude-voice status` shows `"playing": true` for a long time**
- **Fastest fix:** `claude-voice interrupt` — force-terminates the current TTS subprocess.
- **Automatic:** any TTS running longer than `tts.max_duration` (default 60 s) gets auto-killed by a watchdog timer, so wedges resolve themselves within a minute even if you do nothing.
- **Also automatic:** the next PTT press force-kills any in-flight TTS before starting to record.
- If a wedged `say` still shows up in `ps aux | grep say` after all three, `claude-voice restart` bounces the whole daemon.

**PTT records but the ⚠️ error icon fires (`sounddevice.PortAudioError: [PaErrorCode -9986]`)**
- macOS `paInternalError` — CoreAudio's device topology drifted (headphones plugged in, video-call app grabbed exclusive input, Continuity Camera came in and out of range). The recorder auto-heals: it resets PortAudio's process-scoped state and retries once. You usually don't see this at all.
- If the retry also fails, the icon goes ⚠️ and the Funk tick plays. `claude-voice restart` reinitializes cleanly.
- If it keeps happening after restarts, verify Microphone permission is still granted to the same Python interpreter you gave Accessibility to.

</details>

## Uninstall

<details>
<summary>Remove the Python package, config dir, and hook entries</summary>

```bash
# 1. Uninstall the Python package
pip uninstall claude-voice

# 2. Remove the config directory (⚠️ wipes your config.yaml, API keys, and hook.log)
rm -rf ~/.config/claude-voice

# 3. Remove the three Stop/PreToolUse/UserPromptSubmit hooks from ~/.claude/settings.json
#    (edit by hand — the installer doesn't ship a merge-remove helper)
```

Uninstall does not remove cached model weights: whisper.cpp models live in `~/Library/Application Support/pywhispercpp/models/`, faster-whisper and Parakeet models in `~/.cache/huggingface/`. Delete them manually if you want the space back.

</details>

## Architecture

Two processes talking over a Unix domain socket at `~/.config/claude-voice/daemon.sock`. Full design details:

- Original spec: [`docs/design.md`](./docs/design.md)
- Hardening retrospective: [`docs/hardening.md`](./docs/hardening.md)
</content>
</invoke>