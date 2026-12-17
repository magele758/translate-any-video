"""FastAPI 服务：WebSocket 接收音频，ASR+翻译后返回中文"""
import os
import sys
from pathlib import Path

# 在导入 huggingface 相关库之前设置
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "0")
# 本地模型目录
_BASE = Path(__file__).resolve().parent
_MODELS = _BASE / "models"
_argos_packages = _MODELS / "argos-translate" / "packages"
if _argos_packages.exists():
    os.environ.setdefault("ARGOS_PACKAGES_DIR", str(_argos_packages))
# 使用 MiniSBD 做句子切分，避免 Stanza 在国内下载卡住
os.environ.setdefault("ARGOS_CHUNK_TYPE", "MINISBD")

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import numpy as np
from fastapi import FastAPI, File, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from scipy import signal

from asr import ASREngine
from translate import Translator

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# 全局模型（懒加载）
_asr: ASREngine | None = None
_translator: Translator | None = None
_warmup_task: asyncio.Task | None = None
_warmup_error: str | None = None
_warmup_phase: str = "idle"  # idle | asr | translator | done
_connected_ws: set = set()

# 音频参数
TARGET_SR = 16000
EMIT_STEP_SEC = 0.8
WINDOW_SEC = 3.2
MIN_WINDOW_SEC = 1.6
MAX_BUFFER_SEC = 12.0
SILENCE_FINALIZE_SEC = 1.0
SILENCE_RMS_THRESHOLD = 0.008

EMIT_STEP_SAMPLES = int(TARGET_SR * EMIT_STEP_SEC)
WINDOW_SAMPLES = int(TARGET_SR * WINDOW_SEC)
MIN_WINDOW_SAMPLES = int(TARGET_SR * MIN_WINDOW_SEC)
MAX_BUFFER_SAMPLES = int(TARGET_SR * MAX_BUFFER_SEC)

MAX_CUE_OVERLAP_MS = 200
STABLE_MARGIN_MS = 800
_MIN_CUE_MS = 40


def resample_to_16k(audio_int16: np.ndarray, orig_sr: int) -> np.ndarray:
    if orig_sr <= 0:
        raise ValueError(f"Invalid sample rate: {orig_sr}")
    if orig_sr == TARGET_SR:
        return audio_int16
    audio_float = audio_int16.astype(np.float32) / 32768.0
    num_samples = int(len(audio_float) * TARGET_SR / orig_sr)
    resampled = signal.resample(audio_float, num_samples)
    return (resampled * 32768).astype(np.int16)


def normalize_text(text: str) -> str:
    return " ".join(text.split())


def append_audio(buffer: np.ndarray, chunk: np.ndarray) -> np.ndarray:
    if buffer.size == 0:
        combined = chunk.copy()
    else:
        combined = np.concatenate((buffer, chunk))
    if combined.size > MAX_BUFFER_SAMPLES:
        combined = combined[-MAX_BUFFER_SAMPLES:]
    return combined


def latest_window(buffer: np.ndarray) -> np.ndarray:
    if buffer.size <= WINDOW_SAMPLES:
        return buffer.copy()
    return buffer[-WINDOW_SAMPLES:].copy()


def frame_rms(audio: np.ndarray) -> float:
    if audio.size == 0:
        return 0.0
    audio_float = audio.astype(np.float32) / 32768.0
    return float(np.sqrt(np.mean(np.square(audio_float))))


def _interval_overlap(a0: int, a1: int, b0: int, b1: int) -> int:
    return max(0, min(a1, b1) - max(a0, b0))


def _pack_cue_message(kind: str, cues: list[dict]) -> dict | None:
    if not cues:
        return None
    text = normalize_text(" ".join((c["zh"] or c["en"]) for c in cues))
    en = normalize_text(" ".join(c["en"] for c in cues))
    return {"type": kind, "cues": cues, "text": text, "en": en}


class CueWindowProcessor:
    def __init__(self):
        self.final_cues: list[dict] = []
        self.pending: list[dict] = []
        self.tts_starts: set[int] = set()
        self.tts_queue: list[int] = []
        self.finalized_until_ms: int = 0

    def crop_window(self, window: np.ndarray, total_samples: int) -> tuple[np.ndarray, int]:
        """裁掉已 final 的前缀，保留 200ms 上下文。裁完则返回空数组与原 origin。"""
        window = np.asarray(window)
        origin_samples = int(total_samples) - int(len(window))
        finalized_samples = int(round(self.finalized_until_ms * TARGET_SR / 1000))
        cut = finalized_samples - origin_samples - int(0.2 * TARGET_SR)
        if cut < 0:
            cut = 0
        elif cut > len(window):
            cut = len(window)
        if cut >= len(window):
            return np.empty(0, dtype=window.dtype), origin_samples
        return window[cut:].copy(), origin_samples + cut

    def _covered_ms(self, start_ms: int, end_ms: int) -> int:
        spans: list[tuple[int, int]] = []
        for prev in self.final_cues:
            lo = max(start_ms, int(prev["start_ms"]))
            hi = min(end_ms, int(prev["end_ms"]))
            if hi > lo:
                spans.append((lo, hi))
        if not spans:
            return 0
        spans.sort()
        total = 0
        cur_lo, cur_hi = spans[0]
        for lo, hi in spans[1:]:
            if lo <= cur_hi:
                cur_hi = max(cur_hi, hi)
            else:
                total += cur_hi - cur_lo
                cur_lo, cur_hi = lo, hi
        total += cur_hi - cur_lo
        return total

    def _clamp_new(self, cue: dict) -> dict | None:
        start_ms = int(cue["start_ms"])
        end_ms = int(cue["end_ms"])
        if end_ms <= start_ms:
            end_ms = start_ms + 1
        duration = end_ms - start_ms
        if duration > 0 and self._covered_ms(start_ms, end_ms) * 2 >= duration:
            return None
        limit = self.finalized_until_ms - MAX_CUE_OVERLAP_MS
        if start_ms < limit:
            start_ms = limit
        for prev in self.final_cues:
            prev_end = int(prev["end_ms"])
            overlap = _interval_overlap(start_ms, end_ms, int(prev["start_ms"]), prev_end)
            if overlap > MAX_CUE_OVERLAP_MS:
                start_ms = max(start_ms, prev_end - MAX_CUE_OVERLAP_MS)
        if end_ms - start_ms < _MIN_CUE_MS:
            return None
        if start_ms in self.tts_starts:
            return None
        return {
            "start_ms": int(start_ms),
            "end_ms": int(end_ms),
            "en": cue["en"],
            "zh": cue["zh"],
        }

    def _commit_final(self, cue: dict) -> dict | None:
        clamped = self._clamp_new(cue)
        if clamped is None:
            return None
        start_ms = int(clamped["start_ms"])
        if start_ms in self.tts_starts:
            return None
        self.final_cues.append(clamped)
        self.finalized_until_ms = max(self.finalized_until_ms, int(clamped["end_ms"]))
        self.tts_starts.add(start_ms)
        self.tts_queue.append(start_ms)
        return clamped

    def handle_transcription(
        self,
        segments,
        origin_samples: int,
        total_samples: int,
        translate_fn,
        force_final: bool,
        audio_for_rms=None,
    ) -> list[dict]:
        if audio_for_rms is not None and frame_rms(audio_for_rms) < SILENCE_RMS_THRESHOLD:
            if force_final:
                return self.finalize_pending()
            return []

        origin_ms = int(round(int(origin_samples) * 1000 / TARGET_SR))
        translations: dict[str, str] = {}
        raw: list[dict] = []
        for seg in segments or []:
            start_ms = origin_ms + int(round(float(seg["start"]) * 1000))
            end_ms = origin_ms + int(round(float(seg["end"]) * 1000))
            if end_ms <= start_ms:
                end_ms = start_ms + 1
            en = normalize_text(seg.get("text") or "")
            if not en:
                continue
            if en not in translations:
                zh = translate_fn(en)
                translations[en] = zh if zh is not None else ""
            raw.append({
                "start_ms": start_ms,
                "end_ms": end_ms,
                "en": en,
                "zh": translations[en],
            })
        raw.sort(key=lambda c: (c["start_ms"], c["end_ms"]))

        audio_end_ms = int(round(int(total_samples) * 1000 / TARGET_SR))
        stable_before = audio_end_ms - STABLE_MARGIN_MS
        finals: list[dict] = []
        partials: list[dict] = []
        for cue in raw:
            clamped = self._clamp_new(cue)
            if clamped is None:
                continue
            stable = force_final or clamped["end_ms"] <= stable_before
            if stable:
                committed = self._commit_final(clamped)
                if committed is not None:
                    finals.append(committed)
            else:
                partials.append(clamped)

        messages: list[dict] = []
        partial_msg = None if force_final else _pack_cue_message("partial", partials)
        final_msg = _pack_cue_message("final", finals)
        if partial_msg is not None:
            messages.append(partial_msg)
        if final_msg is not None:
            messages.append(final_msg)
        if force_final:
            messages.extend(self.finalize_pending())
        else:
            self.pending = partials
        return messages

    def finalize_pending(self) -> list[dict]:
        committed: list[dict] = []
        for cue in self.pending:
            result = self._commit_final(cue)
            if result is not None:
                committed.append(result)
        self.pending = []
        msg = _pack_cue_message("final", committed)
        return [msg] if msg is not None else []


@dataclass
class StreamingCueSession:
    client_sr: int = TARGET_SR
    audio_buffer: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int16))
    samples_since_emit: int = 0
    silence_duration_sec: float = 0.0
    total_samples: int = 0
    processor: CueWindowProcessor = field(default_factory=CueWindowProcessor)
    inference_queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=1))

    def feed(self, audio: np.ndarray) -> list[tuple]:
        """累计样本并按步长/静音产出 (window, total_samples, force_final)。不调用 ASR。"""
        audio = np.asarray(audio)
        n = int(len(audio))
        self.total_samples += n
        self.audio_buffer = append_audio(self.audio_buffer, audio)
        self.samples_since_emit += n

        duration_sec = n / TARGET_SR
        if frame_rms(audio) < SILENCE_RMS_THRESHOLD:
            self.silence_duration_sec += duration_sec
        else:
            self.silence_duration_sec = 0.0

        items: list[tuple] = []
        if (
            self.audio_buffer.size >= MIN_WINDOW_SAMPLES
            and self.samples_since_emit >= EMIT_STEP_SAMPLES
        ):
            items.append((latest_window(self.audio_buffer), self.total_samples, False))
            self.samples_since_emit = 0
        if self.silence_duration_sec >= SILENCE_FINALIZE_SEC:
            items.append((latest_window(self.audio_buffer), self.total_samples, True))
            self.silence_duration_sec = 0.0
        return items

    def end_of_stream_item(self):
        if self.audio_buffer.size == 0:
            return None
        return (latest_window(self.audio_buffer), self.total_samples, True)

    def process_item(self, window, total_samples, force_final, transcribe_fn, translate_fn) -> list[dict]:
        cropped, origin = self.processor.crop_window(window, total_samples)
        if cropped.size == 0 or frame_rms(cropped) < SILENCE_RMS_THRESHOLD:
            segments = []
        else:
            origin_sec = origin / TARGET_SR
            segments = transcribe_fn(cropped, TARGET_SR, origin_sec)
        return self.processor.handle_transcription(
            segments,
            origin,
            total_samples,
            translate_fn,
            force_final,
            cropped,
        )


def run_offline_stream(
    audio_int16: np.ndarray,
    transcribe_fn,
    translate_fn,
    chunk_samples: int | None = None,
):
    """按块回放整段音频，返回 (session, messages)。"""
    if chunk_samples is None:
        chunk_samples = int(TARGET_SR * 0.25)
    session = StreamingCueSession()
    audio_int16 = np.asarray(audio_int16)
    items: list[tuple] = []
    n = int(len(audio_int16))
    offset = 0
    while offset < n:
        items.extend(session.feed(audio_int16[offset:offset + chunk_samples]))
        offset += chunk_samples
    eos = session.end_of_stream_item()
    if eos is not None:
        items.append(eos)
    messages: list[dict] = []
    for window, total_samples, force_final in items:
        messages.extend(
            session.process_item(window, total_samples, force_final, transcribe_fn, translate_fn)
        )
    messages.extend(session.processor.finalize_pending())
    return session, messages


def _enqueue_work(session: StreamingCueSession, item):
    """队列 maxsize=1。丢掉旧项时，若旧项是收尾而新项不是，则把新项升级为 force_final。"""
    if session.inference_queue.full():
        try:
            old = session.inference_queue.get_nowait()
        except asyncio.QueueEmpty:
            old = None
        if (
            item is not None
            and old is not None
            and old[2]
            and not item[2]
        ):
            item = (item[0], item[1], True)
    session.inference_queue.put_nowait(item)


def get_asr() -> ASREngine:
    global _asr
    if _asr is None:
        local_path = _MODELS / "whisper-base"
        model_path = str(local_path) if local_path.exists() else "base"
        _asr = ASREngine(model_size=model_path)
    return _asr


def _warmup_translator() -> Translator:
    return get_translator()


def get_translator() -> Translator:
    global _translator
    if _translator is None:
        _translator = Translator()
    return _translator


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _warmup_task
    _warmup_task = asyncio.create_task(warmup_models())
    yield
    if _warmup_task and not _warmup_task.done():
        _warmup_task.cancel()
        try:
            await _warmup_task
        except asyncio.CancelledError:
            pass


app = FastAPI(lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


def _log_progress_loop(stop_event, phase_ref: list):
    """定期输出下载进度，让用户知道在运行（在线程中执行）"""
    import time
    start = time.time()
    phase_msgs = {"asr": "ASR 模型", "translator": "翻译模型"}
    while not stop_event.wait(timeout=5):
        elapsed = int(time.time() - start)
        phase = phase_ref[0] if phase_ref else "asr"
        msg = phase_msgs.get(phase, "模型")
        sys.stderr.write(f"\r正在下载/加载 {msg}... (已等待 {elapsed} 秒) ")
        sys.stderr.flush()
    sys.stderr.write("\r" + " " * 60 + "\r")
    sys.stderr.flush()


async def warmup_models():
    global _warmup_error, _warmup_phase, _connected_ws
    import threading
    loop = asyncio.get_running_loop()
    progress_stop = threading.Event()
    phase_ref = [_warmup_phase]
    progress_thread = None
    try:
        if sys.stderr.isatty():
            if os.environ.get("HF_TOKEN"):
                logger.info("已检测到 HF_TOKEN，将使用认证加速下载")
            progress_thread = threading.Thread(
                target=_log_progress_loop,
                args=(progress_stop, phase_ref),
                daemon=True,
            )
            progress_thread.start()
        _warmup_phase = "asr"
        phase_ref[0] = "asr"
        logger.info("Loading ASR model... (首次需下载约 150MB)")
        await loop.run_in_executor(None, get_asr)
        _warmup_phase = "translator"
        phase_ref[0] = "translator"
        logger.info("Preparing translator... (首次需加载 Stanza，约 1-2 分钟)")
        await loop.run_in_executor(None, _warmup_translator)
        _warmup_phase = "done"
        phase_ref[0] = "done"
        logger.info("Model warmup completed")
        for w in list(_connected_ws):
            try:
                await w.send_json({"type": "model_ready"})
            except Exception:
                pass
    except Exception as exc:
        _warmup_error = str(exc)
        logger.exception("Model warmup failed: %s", exc)
    finally:
        progress_stop.set()
        if progress_thread and progress_thread.is_alive():
            progress_thread.join(timeout=2)


@app.post("/transcribe")
async def transcribe_batch(audio: UploadFile = File(...)):
    """批量转写：接收完整音频(PCM int16 16kHz)，返回英文字幕+中文翻译"""
    raw = await audio.read()
    if len(raw) < 1000:
        return {"en": "", "zh": "", "error": "音频过短"}
    audio_arr = np.frombuffer(raw, dtype=np.int16)
    if len(audio_arr) < 1600:  # <0.1s
        return {"en": "", "zh": "", "error": "音频过短"}
    loop = asyncio.get_running_loop()
    en_text = await loop.run_in_executor(
        None, lambda: get_asr().transcribe_audio(audio_arr, TARGET_SR)
    )
    en_text = normalize_text(en_text) if en_text else ""
    zh_text = ""
    if en_text:
        zh_text = await loop.run_in_executor(
            None, lambda: get_translator().translate(en_text)
        )
    return {"en": en_text, "zh": zh_text}


TTS_VOICE = "zh-CN-YunxiNeural"  # 中文男声，可改为 zh-CN-XiaoxiaoNeural 等


async def _tts_to_bytes(text: str) -> bytes:
    import edge_tts
    from io import BytesIO
    buf = BytesIO()
    communicate = edge_tts.Communicate(text.strip(), TTS_VOICE, rate="+0%")
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio":
            buf.write(chunk["data"])
    buf.seek(0)
    return buf.read()


@app.get("/tts")
async def tts(text: str = ""):
    """Edge-TTS 中文语音，返回 MP3"""
    if not text or len(text) > 500:
        return Response(content=b"", status_code=400)
    try:
        audio_bytes = await _tts_to_bytes(text)
        return Response(content=audio_bytes, media_type="audio/mpeg")
    except Exception as e:
        logger.exception("TTS error: %s", e)
        return Response(content=b"", status_code=500)


@app.get("/health")
def health():
    if _warmup_error:
        return {"status": "error", "message": _warmup_error}
    if _warmup_task is not None and not _warmup_task.done():
        phase_msg = {"asr": "正在下载/加载 ASR 模型", "translator": "正在加载翻译模型"}.get(
            _warmup_phase, "加载中"
        )
        return {"status": "warming", "phase": _warmup_phase, "message": phase_msg}
    return {"status": "ok"}


async def _send_ws_json(ws: WebSocket, payload: dict):
    try:
        await ws.send_json(payload)
    except (RuntimeError, Exception) as e:
        if "websocket" in str(e).lower() or "close" in str(e).lower():
            logger.debug("WebSocket 已关闭，跳过发送: %s", e)
        else:
            raise


async def inference_worker(ws: WebSocket, session: StreamingCueSession):
    loop = asyncio.get_running_loop()

    while True:
        item = await session.inference_queue.get()
        if item is None:
            for msg in session.processor.finalize_pending():
                await _send_ws_json(ws, msg)
            break

        window, total_samples, force_final = item

        def _run(window=window, total_samples=total_samples, force_final=force_final):
            return session.process_item(
                window,
                total_samples,
                force_final,
                lambda audio, sr, origin_sec: get_asr().transcribe_segments(audio, sr),
                lambda en: get_translator().translate(en),
            )

        messages = await loop.run_in_executor(None, _run)
        for msg in messages:
            await _send_ws_json(ws, msg)
            logger.info("%s en: %s -> zh: %s", msg["type"], msg["en"][:50], msg["text"][:50])


async def handle_text_message(ws: WebSocket, session: StreamingCueSession, text: str):
    payload = json.loads(text)
    if payload.get("type") != "config":
        return

    sample_rate = int(payload.get("sampleRate", TARGET_SR))
    if sample_rate <= 0:
        raise ValueError(f"Invalid sample rate from client: {sample_rate}")

    session.client_sr = sample_rate
    await ws.send_json(
        {"type": "ready", "sampleRate": session.client_sr, "targetSampleRate": TARGET_SR}
    )


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    _connected_ws.add(ws)
    session = StreamingCueSession()
    worker = asyncio.create_task(inference_worker(ws, session))

    try:
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect()

            text = message.get("text")
            if text is not None:
                await handle_text_message(ws, session, text)
                continue

            chunk_bytes = message.get("bytes")
            if chunk_bytes is None:
                continue

            audio = np.frombuffer(chunk_bytes, dtype=np.int16)
            if audio.size == 0:
                continue
            if session.client_sr != TARGET_SR:
                audio = resample_to_16k(audio, session.client_sr)

            for item in session.feed(audio):
                _enqueue_work(session, item)

    except WebSocketDisconnect:
        logger.info("WebSocket disconnected")
    except Exception as e:
        logger.exception("WebSocket error: %s", e)
        try:
            await ws.send_json({"type": "error", "message": str(e)})
        except Exception:
            pass
    finally:
        _connected_ws.discard(ws)
        try:
            if session.inference_queue.full():
                try:
                    session.inference_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            session.inference_queue.put_nowait(None)
        except Exception:
            pass
        await worker
        try:
            await ws.close()
        except Exception:
            pass


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8765)
