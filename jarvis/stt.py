"""Распознавание речи.

Два взаимозаменяемых потоковых движка: sherpa-onnx (ONNX Runtime, по умолчанию)
и Vosk (Kaldi). Оба непрерывно слушают микрофон и ловят wake-слово, а точную
расшифровку команды делает Whisper (faster-whisper) по аудиобуферу той же фразы.
Плюс StopWordWatcher — он слушает копию потока во время озвучки и ловит «стоп».
"""

import json
import logging
import os
import queue
import threading
from pathlib import Path

import numpy as np
import sounddevice as sd
from vosk import KaldiRecognizer, Model, SetLogLevel

log = logging.getLogger("jarvis.stt")

# CT2-конверсия large-v3-turbo: на GPU быстрее и точнее, чем small на CPU
TURBO_MODEL = "deepdml/faster-whisper-large-v3-turbo-ct2"

# Модель sherpa-onnx (ONNX-порт того же small-ru от Vosk), кладётся в models/
SHERPA_MODEL_NAME = "sherpa-onnx-streaming-zipformer-small-ru-vosk-int8-2025-08-16"


def _enable_cuda_dlls() -> None:
    """Добавляет cuBLAS/cuDNN из pip-пакетов nvidia-* в PATH.

    ctranslate2 ищет cublas64_12.dll через обычный порядок поиска DLL (PATH),
    os.add_dll_directory ему недостаточно.
    """
    try:
        import nvidia
    except ImportError:
        return
    base = Path(nvidia.__path__[0])
    dirs = [str(p) for p in (base / "cublas" / "bin", base / "cudnn" / "bin") if p.exists()]
    if dirs:
        os.environ["PATH"] = os.pathsep.join(dirs) + os.pathsep + os.environ["PATH"]


def _tap_put(tap: "queue.Queue[bytes]", data: bytes) -> None:
    """Неблокирующая отправка в очередь стоп-слов: переполнение — не беда."""
    try:
        tap.put_nowait(data)
    except queue.Full:
        pass


class Listener:
    def __init__(self, model_dir: Path, sample_rate: int = 16000, device=None):
        SetLogLevel(-1)
        log.info("Загрузка модели Vosk из %s", model_dir)
        self._model = Model(str(model_dir))
        self._rec = KaldiRecognizer(self._model, sample_rate)
        self._sample_rate = sample_rate
        self._device = self.resolve_device(device)
        self.device_name = self._current_device_name()
        log.info("Микрофон: %s", self.device_name)
        self._audio: queue.Queue[bytes] = queue.Queue()
        # копия потока для стоп-слов: наполняется всегда, даже когда микрофон
        # «заглушён» на время озвучки
        self.tap: queue.Queue[bytes] = queue.Queue(maxsize=120)
        self._utt_buf: list[bytes] = []  # сырое аудио текущей фразы (для Whisper)
        self._utt_len = 0
        # Диагностика «глухого» микрофона: пик амплитуды и счётчик фраз
        self.peak = 0
        self.utterances = 0
        # Пока ассистент говорит — микрофон игнорируется, чтобы он не слышал сам себя
        self.muted = False

    @staticmethod
    def resolve_device(device):
        """null -> устройство по умолчанию; int -> индекс; строка -> поиск по имени."""
        if device is None or device == "":
            return None
        if isinstance(device, int):
            return device
        name = str(device).lower()
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0 and name in d["name"].lower():
                log.info("Микрофон по имени %r -> [%d] %s", device, i, d["name"])
                return i
        log.warning("Микрофон по имени %r не найден, беру устройство по умолчанию", device)
        return None

    def _current_device_name(self) -> str:
        try:
            idx = self._device if self._device is not None else sd.default.device[0]
            return sd.query_devices(idx)["name"]
        except Exception:
            return "устройство по умолчанию"

    def _callback(self, indata, frames, time_info, status) -> None:
        if status:
            log.warning("Аудиопоток: %s", status)
        data = bytes(indata)
        _tap_put(self.tap, data)
        if not self.muted:
            self._audio.put(data)
            arr = np.frombuffer(indata, dtype=np.int16)
            if arr.size:
                self.peak = max(self.peak, int(np.abs(arr).max()))

    def feed(self, pcm: bytes) -> str:
        """Скормить кусок PCM; вернуть текст, если фраза закончилась, иначе ''."""
        if self._rec.AcceptWaveform(pcm):
            return json.loads(self._rec.Result()).get("text", "").strip()
        return ""

    def partial(self) -> str:
        """Текущий недописанный текст фразы (без ожидания конца фразы)."""
        return json.loads(self._rec.PartialResult()).get("partial", "").strip()

    def flush(self) -> None:
        """Сброс буфера и распознавателя (после собственной речи)."""
        while not self._audio.empty():
            try:
                self._audio.get_nowait()
            except queue.Empty:
                break
        self._utt_buf.clear()
        self._utt_len = 0
        self._rec.Reset()

    def phrases(self, stop_event):
        """Генератор (текст Vosk, сырое аудио фразы int16 PCM)."""
        max_buf = self._sample_rate * 2 * 30  # не больше 30 секунд аудио
        with sd.RawInputStream(
            samplerate=self._sample_rate,
            blocksize=8000,
            dtype="int16",
            channels=1,
            device=self._device,
            callback=self._callback,
        ):
            log.info("Микрофон открыт, слушаю...")
            while not stop_event.is_set():
                try:
                    data = self._audio.get(timeout=0.2)
                except queue.Empty:
                    continue
                self._utt_buf.append(data)
                self._utt_len += len(data)
                while self._utt_len > max_buf and len(self._utt_buf) > 1:
                    self._utt_len -= len(self._utt_buf.pop(0))
                if self._rec.AcceptWaveform(data):
                    text = json.loads(self._rec.Result()).get("text", "").strip()
                    audio = b"".join(self._utt_buf)
                    self._utt_buf.clear()
                    self._utt_len = 0
                    if text:
                        self.utterances += 1
                        log.info("Распознано (vosk): %s", text)
                        yield text, audio


class SherpaListener:
    """Потоковое распознавание на sherpa-onnx (ONNX Runtime вместо Kaldi).

    Интерфейс совпадает с Listener: phrases() отдаёт (текст, аудио фразы),
    а конец фразы определяет встроенный endpoint-детектор sherpa. По замерам
    на синтезированной речи он в ~10 раз быстрее Vosk при том же тексте
    (scripts/compare_asr.py).
    """

    def __init__(self, model_dir: Path, sample_rate: int = 16000, device=None):
        import sherpa_onnx

        self._sample_rate = sample_rate
        if sample_rate != 16000:
            log.warning("Модель sherpa обучена на 16 кГц, а в конфиге %d Гц", sample_rate)
        self._rec = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=str(model_dir / "tokens.txt"),
            encoder=str(model_dir / "encoder.int8.onnx"),
            decoder=str(model_dir / "decoder.onnx"),
            joiner=str(model_dir / "joiner.int8.onnx"),
            num_threads=2,
            sample_rate=sample_rate,
            feature_dim=80,
            decoding_method="greedy_search",
            enable_endpoint_detection=True,
            # короче, чем умолчания (2.4/1.2 с): иначе ассистент думает лишнюю секунду
            rule1_min_trailing_silence=1.2,
            rule2_min_trailing_silence=0.6,
            rule3_min_utterance_length=20.0,
            provider="cpu",
        )
        self._stream = self._rec.create_stream()
        self._device = Listener.resolve_device(device)
        self.device_name = _device_name(self._device)
        log.info("Микрофон: %s", self.device_name)
        self._audio: queue.Queue[bytes] = queue.Queue()
        self.tap: queue.Queue[bytes] = queue.Queue(maxsize=120)
        self._utt_buf: list[bytes] = []
        self._utt_len = 0
        self.peak = 0
        self.utterances = 0
        self.muted = False

    @staticmethod
    def resolve_device(device):
        return Listener.resolve_device(device)

    def _callback(self, indata, frames, time_info, status) -> None:
        if status:
            log.warning("Аудиопоток: %s", status)
        data = bytes(indata)
        _tap_put(self.tap, data)
        if not self.muted:
            self._audio.put(data)
            arr = np.frombuffer(indata, dtype=np.int16)
            if arr.size:
                self.peak = max(self.peak, int(np.abs(arr).max()))

    def partial(self) -> str:
        """Текущий недописанный текст фразы (стрим обновляется на лету)."""
        return self._rec.get_result(self._stream).strip()

    def flush(self) -> None:
        """Сброс буфера и декодера (после собственной речи)."""
        while not self._audio.empty():
            try:
                self._audio.get_nowait()
            except queue.Empty:
                break
        self._utt_buf.clear()
        self._utt_len = 0
        self._stream = self._rec.create_stream()

    def feed(self, pcm: bytes) -> str:
        """Скормить кусок PCM; вернуть текст, если фраза закончилась, иначе ''."""
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if samples.size:
            self._stream.accept_waveform(self._sample_rate, samples)
            while self._rec.is_ready(self._stream):
                self._rec.decode_stream(self._stream)
        if self._rec.is_endpoint(self._stream):
            text = self._rec.get_result(self._stream).strip()
            self._stream = self._rec.create_stream()
            return text
        return ""

    def phrases(self, stop_event):
        """Генератор (текст sherpa, сырое аудио фразы int16 PCM)."""
        max_buf = self._sample_rate * 2 * 30  # не больше 30 секунд аудио
        with sd.RawInputStream(
            samplerate=self._sample_rate,
            blocksize=8000,
            dtype="int16",
            channels=1,
            device=self._device,
            callback=self._callback,
        ):
            log.info("Микрофон открыт, слушаю...")
            while not stop_event.is_set():
                try:
                    data = self._audio.get(timeout=0.2)
                except queue.Empty:
                    continue
                self._utt_buf.append(data)
                self._utt_len += len(data)
                while self._utt_len > max_buf and len(self._utt_buf) > 1:
                    self._utt_len -= len(self._utt_buf.pop(0))
                text = self.feed(data)
                if text:
                    audio = b"".join(self._utt_buf)
                    self._utt_buf.clear()
                    self._utt_len = 0
                    self.utterances += 1
                    log.info("Распознано (sherpa): %s", text)
                    yield text, audio


def _device_name(device) -> str:
    try:
        idx = device if device is not None else sd.default.device[0]
        return sd.query_devices(idx)["name"]
    except Exception:
        return "устройство по умолчанию"


def create_listener(backend: str, models_dir: Path,
                    sample_rate: int = 16000, device=None):
    """Собрать слушателя по конфигу: asr_backend = vosk | sherpa."""
    name = (backend or "vosk").strip().lower()
    if name == "sherpa":
        model_dir = models_dir / SHERPA_MODEL_NAME
        if not (model_dir / "encoder.int8.onnx").exists():
            raise RuntimeError(
                f"Нет модели sherpa-onnx: {model_dir}\n"
                f"Скачать: https://github.com/k2-fsa/sherpa-onnx/releases/download/"
                f"asr-models/{SHERPA_MODEL_NAME}.tar.bz2 -> распаковать в {models_dir}"
            )
        log.info("ASR: sherpa-onnx (%s)", SHERPA_MODEL_NAME)
        return SherpaListener(model_dir, sample_rate, device)
    if name != "vosk":
        log.warning("Неизвестный asr_backend %r — использую vosk", backend)
    from jarvis.model import ensure_model

    log.info("ASR: vosk")
    return Listener(ensure_model(models_dir), sample_rate, device)


class StopWordWatcher:
    """Ловит стоп-слова, пока ассистент говорит.

    Ест копию микрофонного потока (`listener.tap`), поэтому основной цикл может
    быть заблокирован на проигрывании ответа. Сам себя ассистент не перебивает:
    слово, которое встречается в произносимом тексте, стоп-словом не считается
    (эхо от колонок попадает в микрофон).
    """

    def __init__(self, recognizer, words: list[str], tap: "queue.Queue[bytes]"):
        self._rec = recognizer
        self._words = [w.strip().lower().replace("ё", "е") for w in words if w.strip()]
        self._tap = tap
        self._event = threading.Event()
        self._run = False
        self._spoken = ""
        self._noise: float | None = None
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._words)

    def start(self, spoken: str) -> None:
        self._event.clear()
        self._spoken = spoken.lower().replace("ё", "е")
        while not self._tap.empty():  # выкидываем накопленное до озвучки
            try:
                self._tap.get_nowait()
            except queue.Empty:
                break
        self._rec.flush()
        self._run = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="stop-words")
        self._thread.start()

    def triggered(self) -> bool:
        return self._event.is_set()

    def stop(self) -> None:
        self._run = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _loop(self) -> None:
        while self._run and not self._event.is_set():
            try:
                data = self._tap.get(timeout=0.1)
            except queue.Empty:
                continue
            if not self._is_loud(data):
                continue  # это эхо наших же колонок (или тишина) — не слушаем
            text = self._rec.feed(data)
            if text and self._is_stop(text):
                log.info("Стоп-слово: %r", text)
                self._event.set()
                return
            # Пока ассистент говорит, тишины в микрофоне нет, поэтому конца фразы
            # может не быть секундами — проверяем и недописанный текст.
            partial = self._rec.partial()
            if partial and self._is_stop(partial):
                log.info("Стоп-слово (частично): %r", partial)
                self._event.set()
                return

    def _is_loud(self, data: bytes) -> bool:
        """Громче ли этот кусок, чем эхо собственной озвучки.

        Без эхоподавления единственный признак «говорит человек» — уровень:
        голос рядом с микрофоном заметно громче того, что долетает от колонок.
        Порог адаптивный: медленно следит за фоном и не даёт себя обмануть
        отдельным щелчком.
        """
        import numpy as np

        samples = np.frombuffer(data, dtype=np.int16).astype("float32")
        if not samples.size:
            return False
        rms = float(np.sqrt(np.mean(samples ** 2)))
        if self._noise is None:
            self._noise = max(rms, 250.0)
        self._noise = max(0.9 * self._noise + 0.1 * rms, 250.0)
        return rms > max(self._noise * 1.6, 600.0)

    def _is_stop(self, text: str) -> bool:
        """Есть ли стоп-слово в распознанном тексте.

        Сравниваем не только целиком: стриминговый декодер часто обрывает
        короткое слово на конце («сто» вместо «стоп»), поэтому засчитываем и
        начало слова длиной от 3 букв. Слова из произносимого текста (эхо от
        колонок) не считаются.
        """
        low = text.lower().replace("ё", "е")
        for word in self._words:
            if word in low:
                if word not in self._spoken:
                    return True
                continue
            for token in low.split():
                if len(token) >= 3 and word.startswith(token) and token not in self._spoken:
                    return True
        return False


class WhisperTranscriber:
    """Точная расшифровка короткого фрагмента аудио (faster-whisper, CPU, int8).

    ВАЖНО: создавать ДО первого вызова WinRT-синтеза речи — загрузка CTranslate2
    после использования WinRT роняет процесс (access violation 0xC0000005).
    """

    def __init__(self, model_name: str = "auto", device: str = "auto"):
        _enable_cuda_dlls()
        import ctranslate2
        from faster_whisper import WhisperModel

        if device == "auto":
            device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
        if device == "cuda":
            name = TURBO_MODEL if model_name == "auto" else model_name
            try:
                log.info("Загрузка Whisper (%s) на GPU... при первом запуске модель скачается", name)
                self._model = WhisperModel(name, device="cuda", compute_type="int8_float16")
                log.info("Whisper готов (GPU)")
                return
            except Exception:
                log.exception("GPU не завёлся, откатываюсь на CPU")
        name = "small" if model_name == "auto" else model_name
        log.info("Загрузка Whisper (%s) на CPU...", name)
        self._model = WhisperModel(name, device="cpu", compute_type="int8")
        log.info("Whisper готов (CPU)")

    def transcribe(self, pcm: bytes, sample_rate: int = 16000) -> str:
        import numpy as np

        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if sample_rate != 16000 and len(audio) > 1:
            n = int(len(audio) * 16000 / sample_rate)
            audio = np.interp(
                np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio
            ).astype(np.float32)
        segments, _ = self._model.transcribe(
            audio,
            language="ru",
            beam_size=2,
            vad_filter=True,
            condition_on_previous_text=False,
        )
        text = " ".join(s.text.strip() for s in segments).strip()
        log.info("Распознано (whisper): %s", text)
        return text
