"""Синтез речи.

Бэкенды по приоритету:
1. xtts — клонирование голоса (XTTS-v2, GPU, ~2-4 с): кладёте референс
   voices/jarvis.wav (10-30 с чистой речи) — Феникс говорит этим голосом;
2. silero — Silero TTS v4 (torch, CPU, ~0.1-0.3 с): самые чистые русские
   голоса, женские baya/kseniya/xenia; грузится ~10 с при старте;
3. piper — локальный нейро-TTS (ONNX, CPU, ~0.2 с), голоса ru_RU irina/ruslan/dmitri;
4. winrt — системный OneCore-голос Microsoft Irina/Pavel (нет в классическом SAPI);
5. sapi — pyttsx3/Ирина, аварийный.

tts_backend: "auto" (xtts при наличии референса, иначе piper) / xtts / silero / piper / winrt.
Скорость дикции: voice_rate (1.0 = обычная).
"""

import asyncio
import io
import logging
import os
import re
import threading
import time
import wave
import winsound
from pathlib import Path

log = logging.getLogger("jarvis.tts")

PIPER_REPO = "rhasspy/piper-voices"
SILERO_REPO = "snakers4/silero-models"
BASE_DIR = Path(__file__).resolve().parent.parent


class Speaker:
    def __init__(self, config: dict | None = None):
        cfg = config or {}
        self.rate = float(cfg.get("voice_rate", 1.15))
        self._voice_hint = cfg.get("voice", "Pavel")
        self._mode = None
        self._engine = None

        backend = cfg.get("tts_backend", "auto")
        ref = BASE_DIR / cfg.get("xtts_ref", "voices/jarvis.wav")
        if backend in ("auto", "xtts"):
            if ref.exists():
                try:
                    self._init_xtts(ref)
                except Exception:
                    log.exception("XTTS не завёлся, переключаюсь на piper")
            elif backend == "xtts":
                log.warning("Референс голоса не найден: %s — переключаюсь на piper", ref)
        if self._mode is None and backend == "silero":
            try:
                self._init_silero(cfg.get("silero_speaker", "baya"))
            except Exception:
                log.exception("Silero не завёлся, переключаюсь на piper")
        if self._mode is None and backend in ("auto", "xtts", "piper", "silero"):
            try:
                self._init_piper(cfg.get("tts_voice", "ruslan"))
            except Exception:
                log.exception("Piper не завёлся, переключаюсь на WinRT")
        if self._mode is None:
            try:
                from winrt.windows.media.speechsynthesis import SpeechSynthesizer  # noqa: F401

                self._mode = "winrt"
                log.info("TTS: WinRT, голос с подсказкой %r, скорость %.2f",
                         self._voice_hint, self.rate)
            except Exception:
                log.exception("WinRT недоступен, переключаюсь на SAPI (pyttsx3)")
                self._init_sapi()

    # --- silero (чистые голоса, CPU) --------------------------------------

    def _init_silero(self, speaker: str) -> None:
        import torch

        t0 = time.time()
        self._silero, _ = torch.hub.load(
            SILERO_REPO, "silero_tts", language="ru", speaker="v4_ru",
            trust_repo=True, verbose=False,
        )
        self._silero_speaker = speaker
        # Первый apply_tts лениво догружает внутренние части модели, причём время
        # зависит от длины текста: длинная фраза ~4.5 с, а первая фраза другой
        # длины — ещё ~3 с. Прогреваем двумя разными текстами на старте, иначе
        # пользователь ждёт эти секунды на своём первом ответе.
        for warm in (
            "Проверка длинной фразы для прогрева синтезатора речи. Сегодня хорошая "
            "погода, и я готов помочь вам с делами: открыть программы, найти "
            "информацию, приготовить рецепт или просто ответить на вопрос.",
            "Короткая фраза.",
        ):
            self._silero.apply_tts(text=warm, speaker=speaker, sample_rate=48000)
        self._mode = "silero"
        log.info("TTS: silero, голос %s (модель загружена за %.1f с)",
                 speaker, time.time() - t0)

    def _render_silero(self, text: str) -> bytes:
        import numpy as np

        audio = self._silero.apply_tts(text=text, speaker=self._silero_speaker,
                                       sample_rate=48000).numpy()
        if abs(self.rate - 1.0) > 0.01 and len(audio) > 1:
            # voice_rate: растягиваем/сжимаем дорожку по времени
            n = max(1, int(len(audio) / self.rate))
            audio = np.interp(np.linspace(0, len(audio) - 1, n),
                              np.arange(len(audio)), audio).astype("float32")
        pcm = (np.clip(audio, -1, 1) * 32767).astype("int16")
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(pcm.tobytes())
        return buf.getvalue()

    # --- xtts (клонирование голоса) --------------------------------------

    def _init_xtts(self, ref: Path) -> None:
        os.environ.setdefault("COQUI_TOS_AGREED", "1")
        import torch
        from TTS.api import TTS as CoquiTTS

        device = "cuda" if torch.cuda.is_available() else "cpu"
        log.info("Загрузка XTTS-v2 на %s (это десятки секунд)...", device)
        self._xtts = CoquiTTS("tts_models/multilingual/multi-dataset/xtts_v2").to(device)
        self._xtts_ref = str(ref)
        self._mode = "xtts"
        log.info("TTS: XTTS-v2, клон голоса из %s", ref.name)

    def _render_xtts(self, text: str) -> bytes:
        import numpy as np

        samples = self._xtts.tts(text=text, speaker_wav=self._xtts_ref,
                                 language="ru", speed=self.rate)
        pcm = (np.clip(np.asarray(samples), -1, 1) * 32767).astype(np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(pcm.tobytes())
        return buf.getvalue()

    # --- piper ---------------------------------------------------------

    def _init_piper(self, voice: str) -> None:
        from huggingface_hub import hf_hub_download
        from piper import PiperVoice, SynthesisConfig

        rel = f"ru/ru_RU/{voice}/medium/ru_RU-{voice}-medium.onnx"
        onnx = hf_hub_download(PIPER_REPO, rel)
        hf_hub_download(PIPER_REPO, rel + ".json")
        self._piper = PiperVoice.load(onnx)
        self._piper_cfg = SynthesisConfig(length_scale=round(1.0 / self.rate, 2))
        self._mode = "piper"
        log.info("TTS: piper, голос %s, скорость %.2f", voice, self.rate)

    def _render_piper(self, text: str) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            self._piper.synthesize_wav(text, wf, self._piper_cfg)
        return buf.getvalue()

    # --- winrt / sapi ---------------------------------------------------

    def _init_sapi(self) -> None:
        import pyttsx3

        self._engine = pyttsx3.init()
        for v in self._engine.getProperty("voices"):
            ident = f"{v.id} {v.name}".lower()
            if self._voice_hint.lower() in ident or "ru" in ident or "irina" in ident:
                self._engine.setProperty("voice", v.id)
                log.info("TTS: SAPI, голос %s", v.name)
                break
        self._mode = "sapi"

    async def _synthesize(self, text: str) -> bytes:
        from winrt.windows.media.speechsynthesis import SpeechSynthesizer
        from winrt.windows.storage.streams import DataReader

        synth = SpeechSynthesizer()
        voices = list(SpeechSynthesizer.all_voices)
        voice = next(
            (v for v in voices if self._voice_hint.lower() in v.display_name.lower()),
            None,
        ) or next((v for v in voices if v.language.lower().startswith("ru")), None)
        if voice is not None:
            synth.voice = voice
        try:
            synth.options.speaking_rate = self.rate
        except Exception:
            pass  # старые сборки Windows без опции — говорим с обычной скоростью
        stream = await synth.synthesize_text_to_stream_async(text)
        reader = DataReader(stream.get_input_stream_at(0))
        await reader.load_async(stream.size)
        return bytes(reader.read_buffer(stream.size))

    # --- общий вход ------------------------------------------------------

    def speak(self, text: str, should_stop=None) -> bool:
        """Проговаривание фразы; возвращает True, если озвучку прервали.

        should_stop — функция-предикат без аргументов: пока она возвращает False,
        речь продолжается. Проверяется каждые ~50 мс во время проигрывания.
        """
        if not text:
            return False
        log.info("Говорю: %s", text)
        try:
            for i, chunk in enumerate(_split_for_speech(text)):
                if i:
                    time.sleep(0.12)  # пауза между фразами длинного ответа
                if should_stop is not None and should_stop():
                    return True
                wav = self._render(chunk)
                if wav is None:  # SAPI: прерывать нечем, говорим как есть
                    self._engine.say(chunk)
                    self._engine.runAndWait()
                    continue
                if self._play(wav, should_stop):
                    log.info("Озвучка прервана стоп-словом")
                    return True
        except Exception:
            log.exception("Ошибка синтеза речи")
        return False

    def _render(self, text: str) -> bytes | None:
        if self._mode == "xtts":
            return self._render_xtts(text)
        if self._mode == "silero":
            return self._render_silero(text)
        if self._mode == "piper":
            return self._render_piper(text)
        if self._mode == "winrt":
            return asyncio.run(self._synthesize(text))
        return None

    def _play(self, wav: bytes, should_stop=None) -> bool:
        """Проиграть WAV, опрашивая should_stop. True — если прервали.

        PlaySound не умеет SND_MEMORY вместе с SND_ASYNC, поэтому играем в
        отдельном потоке, а останавливаем вызовом PlaySound(None, 0).
        """
        stop_flag = threading.Event()
        done = threading.Event()

        def play() -> None:
            try:
                winsound.PlaySound(wav, winsound.SND_MEMORY)
            finally:
                done.set()

        threading.Thread(target=play, daemon=True, name="tts-play").start()
        try:
            while not done.is_set():
                if should_stop is not None and should_stop():
                    winsound.PlaySound(None, 0)
                    stop_flag.set()
                    break
                time.sleep(0.05)
        finally:
            deadline = time.time() + 2.0
            while not done.is_set() and time.time() < deadline:
                time.sleep(0.02)
        return stop_flag.is_set()


def _wav_duration(wav: bytes) -> float:
    """Длительность WAV в секундах (0.0, если заголовок не разобрался)."""
    try:
        with wave.open(io.BytesIO(wav)) as wf:
            return wf.getnframes() / float(wf.getframerate())
    except Exception:
        return 0.0


def _split_for_speech(text: str, limit: int = 400) -> list[str]:
    """Длинный ответ (рецепт, объяснение) — по предложениям, чтобы звучало ровно."""
    if len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for part in re.split(r"(?<=[.!?…])\s+", text.strip()):
        if cur and len(cur) + len(part) + 1 > limit:
            chunks.append(cur.strip())
            cur = part
        else:
            cur = f"{cur} {part}".strip()
    if cur:
        chunks.append(cur.strip())
    return chunks or [text]
