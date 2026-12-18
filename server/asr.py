"""Whisper ASR 封装 - 英文语音转文字"""
import numpy as np
from faster_whisper import WhisperModel


class ASREngine:
    def __init__(
        self,
        model_size: str = "base",
        device: str = "auto",
        compute_type: str = "default",
        model=None,
    ):
        if model is not None:
            self.model = model
        else:
            self.model = WhisperModel(model_size, device=device, compute_type=compute_type)

    def transcribe_segments(self, audio: np.ndarray, sample_rate: int = 16000) -> list[dict]:
        if audio.dtype != np.float32:
            audio = audio.astype(np.float32) / 32768.0
        if audio.size == 0:
            return []
        rms = float(np.sqrt(np.mean(np.square(audio.astype(np.float64)))))
        if rms < 1e-4:
            return []
        segments, _ = self.model.transcribe(audio, language="en", vad_filter=True)
        out = []
        for seg in segments:
            text = (seg.text or "").strip()
            if not text:
                continue
            out.append({
                "text": text,
                "start": float(seg.start),
                "end": float(seg.end),
            })
        return out

    def transcribe_audio(self, audio: np.ndarray, sample_rate: int = 16000) -> str:
        """将音频 numpy 数组转为英文文本"""
        segs = self.transcribe_segments(audio, sample_rate)
        return " ".join(s["text"] for s in segs)

    def transcribe_bytes(self, audio_bytes: bytes, sample_rate: int = 16000) -> str:
        """将原始 PCM 字节转为英文文本"""
        audio = np.frombuffer(audio_bytes, dtype=np.int16)
        audio_float = audio.astype(np.float32) / 32768.0
        return self.transcribe_audio(audio_float, sample_rate)
