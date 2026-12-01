import numpy as np
from claude_voice.spells import SpellListener, heard, strip_trailing, SAMPLE_RATE


def test_strip_trailing_send_phrase_and_mishearings():
    for said in ["Run the tests. Expecto patronum.", "Run the tests expect a patronum",
                 "Run the tests, expector patronus", "Run the tests. Expecto Petronum!"]:
        assert strip_trailing(said, "expecto patronum", 0.8).startswith("Run the tests"), said


def test_strip_trailing_ignores_lookalikes_and_mid_sentence():
    for said in ["I expect a pattern", "expect to return", "expecto patronum is a spell"]:
        assert strip_trailing(said, "expecto patronum", 0.8) is None, said


def test_heard_anywhere_but_not_partial_words():
    assert heard("Hey, abracadabra!", "abracadabra", 0.8)
    assert heard("abra cadabra", "abracadabra", 0.8)
    assert heard("Hocus focus", "hocus pocus", 0.8)
    assert heard("Hush, hush.", "hush hush", 0.8)
    assert heard("Has to la vista!", "hasta la vista", 0.8)
    assert heard("Bye-bye, baby.", "bye bye baby", 0.8)
    for said in ["hush", "a rush", "pasta", "the last vista"]:
        assert not heard(said, "hush hush", 0.8) and not heard(said, "hasta la vista", 0.8), said
    for said in ["avocado bra", "focus", "a crocus", "hocus"]:
        assert not heard(said, "abracadabra", 0.8) and not heard(said, "hocus pocus", 0.8), said


class FakeStream:
    def __init__(self, cb):
        self.cb = cb
        self.closed = False
    def feed(self, seconds):
        n = int(seconds * SAMPLE_RATE)
        self.cb(np.zeros((n, 1), dtype=np.int16), n, None, None)
    def stop(self): pass
    def close(self): self.closed = True


def _listener(speech, transcribe, paused=False):
    streams, spells = [], []
    lst = SpellListener(
        {"wake": ["abracadabra", "open sesame"], "stop": "hocus pocus"},
        transcribe=transcribe,
        is_paused=lambda: paused,
        on_spell=lambda name, start, end: spells.append((name, round(end - start, 1))),
        speech=speech,
        interval=60,  # tests call _check() directly
        open_stream=lambda cb: streams.append(FakeStream(cb)) or streams[-1],
    )
    lst.start()
    return lst, streams[0], spells


def test_listener_transcribes_new_speech_and_reports_spell():
    calls = []
    def transcribe(audio):
        calls.append(len(audio))
        return "Abracadabra."
    lst, stream, spells = _listener(lambda a: [(0.5, 1.5)], transcribe)
    stream.feed(2.0)
    lst._check()
    assert spells == [("wake", 1.0)]  # span of the speech it was heard in
    stream.feed(2.0)
    lst._check()  # buffer was cleared after the spell, then refilled
    assert len(calls) == 2
    lst.stop()
    assert stream.closed


def test_listener_skips_transcriber_in_silence_and_for_checked_speech():
    calls = []
    lst, stream, spells = _listener(lambda a: [], lambda a: calls.append(1) or "")
    stream.feed(2.0)
    lst._check()
    assert calls == []
    lst._speech = lambda a: [(0.2, 0.8)]
    lst._check()
    lst._check()  # same speech, already checked
    assert len(calls) == 1 and spells == []
    lst.stop()


def test_listener_accepts_any_phrase_in_a_list():
    lst, stream, spells = _listener(lambda a: [(0.5, 1.5)], lambda a: "Open sesame!")
    stream.feed(2.0)
    lst._check()
    assert [name for name, _ in spells] == ["wake"]
    lst.stop()


def test_listener_ignores_audio_while_paused():
    calls = []
    lst, stream, spells = _listener(lambda a: [(0.0, 1.0)], lambda a: calls.append(1) or "hocus pocus",
                                    paused=True)
    stream.feed(2.0)
    lst._check()
    assert calls == [] and spells == []
    lst.stop()


def test_listener_ignores_the_hint_echoed_back():
    # Whisper repeating its prompt on unclear audio names several spells.
    lst, stream, spells = _listener(lambda a: [(0.5, 1.5)], lambda a: "Open sesame. Hocus pocus.")
    stream.feed(2.0)
    lst._check()
    assert spells == []
    lst.stop()
