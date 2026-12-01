"""Сравнение Vosk и sherpa-onnx на одном и том же аудио.

Фразы синтезируются Silero TTS (тот же голос, что у ассистента), затем одна и та же
дорожка 16 кГц прогоняется через оба движка. Меряем время распознавания и текст.

Запуск:  .venv\\Scripts\\python.exe scripts\\compare_asr.py
"""

import sys
import time
import wave
from io import BytesIO
from pathlib import Path

import numpy as np

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

VOSK_DIR = BASE / "models" / "vosk-model-small-ru-0.22"
SHERPA_DIR = BASE / "models" / "sherpa-onnx-streaming-zipformer-small-ru-vosk-int8-2025-08-16"

PHRASES = [
    "Галя, открой стим",
    "какая сегодня погода",
    "запусти доту",
    "сделай скриншот",
    "включи музыку",
    "закрой дискорд",
]

SR = 16000


# --- синтез тестового аудио (48 кГц Silero -> 16 кГц PCM) --------------------

def synth(phrases: list[str]) -> list[np.ndarray]:
    from jarvis.config import load_config
    from jarvis.tts import Speaker

    sp = Speaker(load_config(BASE))
    if sp._mode != "silero":
        raise SystemExit(f"нужен tts_backend: silero, а включился {sp._mode}")
    out = []
    for text in phrases:
        audio = sp._silero.apply_tts(text=text, speaker=sp._silero_speaker,
                                     sample_rate=48000).numpy()
        n = int(len(audio) * SR / 48000)
        res = np.interp(np.linspace(0, len(audio) - 1, n),
                        np.arange(len(audio)), audio).astype("float32")
        out.append(np.clip(res, -1, 1))
    return out


# --- движки ------------------------------------------------------------------

def make_vosk():
    from vosk import KaldiRecognizer, Model, SetLogLevel

    SetLogLevel(-1)
    model = Model(str(VOSK_DIR))
    return lambda audio: _vosk_once(model, audio, KaldiRecognizer)


def _vosk_once(model, audio: np.ndarray, KaldiRecognizer) -> str:
    rec = KaldiRecognizer(model, SR)
    pcm = (audio * 32767).astype("int16").tobytes()
    step = 4000 * 2  # по 4000 сэмплов, как в stt.py
    for i in range(0, len(pcm), step):
        rec.AcceptWaveform(pcm[i:i + step])
    import json
    return json.loads(rec.FinalResult()).get("text", "")


def make_sherpa():
    import sherpa_onnx

    assert SHERPA_DIR.is_dir(), f"нет модели {SHERPA_DIR}"
    rec = sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(SHERPA_DIR / "tokens.txt"),
        encoder=str(SHERPA_DIR / "encoder.int8.onnx"),
        decoder=str(SHERPA_DIR / "decoder.onnx"),
        joiner=str(SHERPA_DIR / "joiner.int8.onnx"),
        num_threads=2,
        sample_rate=SR,
        feature_dim=80,
        decoding_method="greedy_search",
        provider="cpu",
    )

    def run(audio: np.ndarray) -> str:
        stream = rec.create_stream()
        # подаём кусками по 0.1 с, как это делает микрофон в stt.py
        step = int(0.1 * SR)
        for i in range(0, len(audio), step):
            stream.accept_waveform(SR, audio[i:i + step])
            while rec.is_ready(stream):
                rec.decode_stream(stream)
        # 1 с хвоста: без него последнее слово фразы теряется
        stream.accept_waveform(SR, np.zeros(SR, dtype="float32"))
        stream.input_finished()
        while rec.is_ready(stream):
            rec.decode_stream(stream)
        return rec.get_result(stream)

    return run


# --- прогон ------------------------------------------------------------------

def main() -> int:
    print("Синтез тестовых фраз голосом ассистента...")
    audios = synth(PHRASES)

    engines = {}
    t0 = time.time()
    engines["vosk"] = make_vosk()
    print(f"  vosk загружен за {time.time() - t0:.2f} с")
    t0 = time.time()
    engines["sherpa"] = make_sherpa()
    print(f"  sherpa загружен за {time.time() - t0:.2f} с\n")

    rows = []
    for text, audio in zip(PHRASES, audios):
        dur = len(audio) / SR
        row = {"фраза": text, "длит.": f"{dur:.1f} с"}
        for name, run in engines.items():
            t = time.time()
            got = run(audio)
            dt = time.time() - t
            row[name] = got or "—"
            row[name + " с"] = f"{dt:.2f}"
            row[name + " RTF"] = f"{dt / dur:.3f}"
        rows.append(row)

    keys = ["фраза", "длит.", "vosk", "vosk с", "vosk RTF", "sherpa", "sherpa с", "sherpa RTF"]
    widths = {k: max(len(k), *(len(str(r.get(k, ""))) for r in rows)) for k in keys}
    for k in keys:
        print(k.ljust(widths[k]), end=" | ")
    print()
    for r in rows:
        for k in keys:
            print(str(r.get(k, "")).ljust(widths[k]), end=" | ")
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
