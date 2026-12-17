"""离线自检。无参数跑全部用例；失败抛 AssertionError（非 0 退出），成功打印 OK。"""
import io
import wave

import numpy as np

from asr import ASREngine
from main import MAX_CUE_OVERLAP_MS, run_offline_stream

SR = 16000

# 绝对时间（秒）。相邻句重叠约 400ms，用来压测裁切。
_SCRIPT = (
    (0.30, 2.00, "one"),
    (1.60, 3.40, "two"),
    (3.00, 5.00, "three"),
    (4.60, 6.80, "four"),
    (6.40, 8.40, "five"),
    (8.00, 9.70, "six"),
)


class _Seg:
    def __init__(self, text, start, end):
        self.text = text
        self.start = start
        self.end = end


class _RaisingModel:
    """数字静音路径一旦调用 transcribe 即失败。"""

    def transcribe(self, *args, **kwargs):
        raise AssertionError("digital silence must not call model.transcribe")


class _FixedModel:
    def __init__(self, text, start, end):
        self._text = text
        self._start = start
        self._end = end

    def transcribe(self, audio, language="en", vad_filter=True):
        return ([_Seg(self._text, self._start, self._end)], None)


def _sine_int16(n, amp, freq):
    t = np.arange(n, dtype=np.float64) / SR
    return (amp * np.sin(2 * np.pi * freq * t) * 32767.0).astype(np.int16)


def _wav_roundtrip_int16(pcm):
    """单声道 16kHz int16 WAV 只在内存里写再读回。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm.tobytes())
    buf.seek(0)
    with wave.open(buf, "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getframerate() == SR
        assert wf.getsampwidth() == 2
        raw = wf.readframes(wf.getnframes())
    return np.frombuffer(raw, dtype=np.int16).copy()


def _collect_cues(messages):
    return [c for m in messages for c in m["cues"]]


def _final_cues(messages):
    return [c for m in messages if m["type"] == "final" for c in m["cues"]]


def test_silence_empty_cues():
    engine = ASREngine(model=_RaisingModel())
    silence_f32 = np.zeros(SR, np.float32)
    assert engine.transcribe_segments(silence_f32) == []
    assert engine.transcribe_audio(silence_f32) == ""

    def transcribe_fn(audio, sample_rate, origin_sec):
        return [{"text": "not silence", "start": 0.0, "end": 1.0}]

    audio = np.zeros(2 * SR, np.int16)
    session, messages = run_offline_stream(
        audio,
        transcribe_fn,
        lambda s: "译" + s,
    )
    assert _collect_cues(messages) == []
    assert session.processor.tts_queue == []


def test_synthetic_wav_one_cue():
    pcm = _sine_int16(int(1.5 * SR), amp=0.3, freq=440.0)
    audio = _wav_roundtrip_int16(pcm)
    assert audio.dtype == np.int16
    assert len(audio) == int(1.5 * SR)
    assert int(np.max(np.abs(audio))) > 5000

    n = SR
    t = np.arange(n, dtype=np.float32) / SR
    voiced = (0.2 * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)
    engine = ASREngine(model=_FixedModel(" hello ", 0.25, 1.1))
    assert engine.transcribe_segments(voiced) == [
        {"text": "hello", "start": 0.25, "end": 1.1}
    ]
    assert engine.transcribe_audio(voiced) == "hello"

    def transcribe_fn(audio_chunk, sample_rate, origin_sec):
        dur = len(audio_chunk) / float(sample_rate)
        if dur < 0.2:
            return []
        return [{
            "text": "synthetic speech",
            "start": 0.1,
            "end": min(0.8, dur - 0.05),
        }]

    _session, messages = run_offline_stream(
        audio,
        transcribe_fn,
        lambda s: "译" + s,
    )
    cues = _collect_cues(messages)
    assert len(cues) >= 1
    for cue in cues:
        assert type(cue["start_ms"]) is int
        assert type(cue["end_ms"]) is int
        assert cue["start_ms"] < cue["end_ms"]
        assert isinstance(cue["en"], str) and cue["en"].strip()


def test_ten_second_finals_no_overlap_no_duplicate_tts():
    audio = _sine_int16(10 * SR, amp=0.25, freq=220.0)
    assert len(audio) == 10 * SR
    assert int(np.max(np.abs(audio))) > 1000

    def transcribe_fn(audio_chunk, sample_rate, origin_sec):
        dur = len(audio_chunk) / float(sample_rate)
        win_end = origin_sec + dur
        out = []
        for abs_start, abs_end, text in _SCRIPT:
            lo = max(abs_start, origin_sec)
            hi = min(abs_end, win_end)
            if hi - lo < 0.05:
                continue
            out.append({
                "text": text,
                "start": lo - origin_sec,
                "end": hi - origin_sec,
            })
        return out

    session, messages = run_offline_stream(
        audio,
        transcribe_fn,
        lambda s: "中" + s,
    )
    finals = _final_cues(messages)
    assert len(finals) >= 1
    for cue in finals:
        assert cue["start_ms"] < cue["end_ms"]
    for i in range(len(finals)):
        for j in range(i + 1, len(finals)):
            a = finals[i]
            b = finals[j]
            overlap = max(
                0,
                min(a["end_ms"], b["end_ms"]) - max(a["start_ms"], b["start_ms"]),
            )
            assert overlap <= MAX_CUE_OVERLAP_MS
    tts = session.processor.tts_queue
    assert len(tts) == len(set(tts))
    assert set(tts) == {c["start_ms"] for c in finals}


if __name__ == "__main__":
    test_silence_empty_cues()
    test_synthetic_wav_one_cue()
    test_ten_second_finals_no_overlap_no_duplicate_tts()
    print("OK")
