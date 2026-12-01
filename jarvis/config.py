"""Загрузка конфигурации из config.json рядом с проектом."""

import json
import logging
from pathlib import Path

log = logging.getLogger("jarvis.config")

DEFAULT_CONFIG = {
    # Имя + варианты, в которые его превращает распознавание.
    # Подбор нового имени: python scripts/wakebench.py
    "wake_words": ["феникс", "финикс", "феникса", "fenix", "phoenix",
                   "джарвис", "jarvis"],
    # Синтез речи: auto (клон голоса из voices/jarvis.wav, если файл есть,
    # иначе piper) / silero (чистые голоса, torch) / xtts / piper / winrt / sapi
    "tts_backend": "auto",
    # Референс для клонирования (XTTS-v2): 10-30 с чистой речи без музыки
    "xtts_ref": "voices/jarvis.wav",
    # Голос Silero (tts_backend: silero): женские baya / kseniya / xenia,
    # мужские aidar / eugene
    "silero_speaker": "baya",
    # Голоса piper: irina (женский) / ruslan (чёткий) / dmitri (глубже);
    # сэмплы — scripts/voicedemo.py
    "tts_voice": "irina",
    # Скорость дикции: 1.0 — обычная, 1.15 — слегка быстрее
    "voice_rate": 1.15,
    "voice": "Irina",
    "sample_rate": 16000,
    # Распознавание речи: vosk (Kaldi) или sherpa-onnx (ONNX Runtime, ~10x быстрее,
    # модель лежит в models/sherpa-onnx-...; сравнение — scripts/compare_asr.py)
    "asr_backend": "vosk",
    # Микрофон: null — устройство по умолчанию; число — индекс; строка — поиск
    # по имени (напр. "camo"). Подобрать: python scripts/mics.py
    "input_device": None,
    # Через сколько секунд предупредить голосом, если микрофон молчит
    "mic_check_sec": 20,
    # Сколько секунд ждать команду после отклика «Слушаю»
    "command_window_sec": 8,
    # Whisper уточняет команду после wake-слова.
    # device: auto (GPU при наличии CUDA, иначе CPU) / cuda / cpu
    # model: auto (GPU -> large-v3-turbo, CPU -> small) или имя модели
    "use_whisper": True,
    "whisper_model": "auto",
    "whisper_device": "auto",
    # LLM-фолбэк через Ollama: разбирает команды, которые не поняли правила.
    # Требует установленной Ollama (winget install Ollama.Ollama) и модели
    # (ollama pull qwen2.5:1.5b-instruct). Если Ollama нет — просто выключится.
    "use_llm": True,
    "llm_model": "qwen2.5:1.5b-instruct",
    "ollama_url": "http://127.0.0.1:11434",
    # Справочные вопросы («рецепт перловой каши», «что такое фотосинтез») разбирает
    # и отвечает локальная LLM — без открытия браузера. Погода/курсы/новости
    # по-прежнему уходят в поиск.
    "local_answers": True,
    # Стоп-слова: их можно сказать во время озвучки, чтобы ассистент замолчал
    "stop_words": ["стоп", "хватит", "замолчи", "тихо", "тише", "отмена",
                   "довольно", "хорош"],
    # «Включи музыку»: запущенному плееру жмётся play (медиа-сессия),
    # иначе плеер из меню «Пуск» запускается и сворачивается после старта
    "music_app": "яндекс музыка",
    "music_wait_sec": 6,
    # Сколько секунд после разговорного ответа слушать без wake-слова
    "dialog_window_sec": 8,
    # Переопределение путей встроенных приложений: {"discord": "C:\\...\\Discord.exe"}
    "app_paths": {},
    # Свои команды: фразы -> действие (путь к exe, ссылка или steam-URI)
    "custom_commands": [],
}


def load_config(base_dir: Path) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    path = base_dir / "config.json"
    if path.exists():
        try:
            user = json.loads(path.read_text(encoding="utf-8"))
            cfg.update(user)
        except Exception:
            log.exception("Не удалось прочитать %s, использую настройки по умолчанию", path)
    else:
        path.write_text(
            json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        log.info("Создан конфиг по умолчанию: %s", path)
    return cfg
