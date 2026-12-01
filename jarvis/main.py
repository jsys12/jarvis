"""Точка входа: связывает распознавание, интенты, синтез речи и трей."""

import logging
import threading
import time
from pathlib import Path

from jarvis.matching import wake_score

from jarvis import APP_NAME, __version__
from jarvis.apps import build_apps
from jarvis.config import load_config
from jarvis.intents import IntentHandler, normalize
from jarvis.stt import Listener, StopWordWatcher, create_listener
from jarvis.tray import build_tray
from jarvis.tts import Speaker

log = logging.getLogger("jarvis")

BASE_DIR = Path(__file__).resolve().parent.parent
_REJECT = object()  # сигнал «ложное срабатывание, команду не выполнять»


class Jarvis:
    def __init__(self, config: dict, listener: Listener, speaker: Speaker,
                 handler: IntentHandler, base_dir: Path, whisper=None):
        self.config = config
        self.listener = listener
        self.speaker = speaker
        self.handler = handler
        self.base_dir = base_dir
        self.whisper = whisper
        self.listening_enabled = True
        self.stop_event = threading.Event()
        self._awaiting_until = 0.0
        self._wake_words = [normalize(w) for w in config["wake_words"]]

        # Стоп-слова: отдельный распознаватель слушает копию потока, пока идёт
        # озвучка, — можно перебить длинный ответ словом «стоп»
        self.stop_watcher = None
        words = config.get("stop_words") or []
        if words:
            try:
                sentinel = create_listener(config.get("asr_backend", "vosk"),
                                           base_dir / "models",
                                           config.get("sample_rate", 16000),
                                           config.get("input_device"))
                self.stop_watcher = StopWordWatcher(sentinel, words, listener.tap)
                log.info("Стоп-слова: %s", ", ".join(words))
            except Exception:
                log.exception("Стоп-слова не включились")

    def say(self, text: str) -> None:
        if not text:
            return
        self.listener.muted = True
        try:
            if self.stop_watcher is not None:
                self.stop_watcher.start(text)
                try:
                    self.speaker.speak(text, should_stop=self.stop_watcher.triggered)
                finally:
                    self.stop_watcher.stop()
            else:
                self.speaker.speak(text)
        finally:
            self.listener.flush()
            self.listener.muted = False

    def shutdown(self) -> None:
        self.stop_event.set()

    def mic_watchdog(self) -> None:
        """Если за первые секунды с микрофона тишина и ни одной фразы —
        устройство, скорее всего, выключено (частый случай с беспроводным)."""
        delay = float(self.config.get("mic_check_sec", 20))
        if self.stop_event.wait(delay):
            return
        if self.listener.utterances == 0 and self.listener.peak < 200:
            log.warning("Микрофон молчит (пик %d за %.0f с): %s — проверьте устройство",
                        self.listener.peak, delay, self.listener.device_name)
            self.say("Я не слышу микрофон. Проверьте, включён ли он, "
                     "или укажите нужный в настройках.")

    def run_loop(self) -> None:
        try:
            for phrase, audio in self.listener.phrases(self.stop_event):
                if not self.listening_enabled:
                    continue
                try:
                    self._process(phrase, audio)
                except Exception:
                    log.exception("Ошибка обработки фразы %r", phrase)
        except Exception:
            log.exception("Аудиопоток упал")
            self.say("Проблема с микрофоном. Проверьте журнал.")

    def _process(self, phrase: str, audio: bytes) -> None:
        awaiting = time.time() < self._awaiting_until
        cmd = self._extract_command(normalize(phrase))
        if cmd is None:
            return  # обращались не к нам
        if cmd == "":
            # Просто «Джарвис» — ждём команду следующей фразой
            self.say("Слушаю.")
            self._awaiting_until = time.time() + self.config["command_window_sec"]
            return
        # Vosk разбудил — точную расшифровку команды даёт Whisper
        if self.whisper is not None and audio:
            refined = self._refine(audio, awaiting)
            if refined is _REJECT:
                log.info("Whisper не подтвердил wake-слово — игнорирую (ложное срабатывание)")
                return
            if refined:
                cmd = refined
        self._awaiting_until = 0.0
        self.say(self.handler.handle(cmd))
        # после разговорного ответа ждём реплику без wake-слова — живой диалог
        if getattr(self.handler, "last_was_chat", False):
            self._awaiting_until = time.time() + float(
                self.config.get("dialog_window_sec", 8))

    def _refine(self, audio: bytes, awaiting: bool):
        """Пере-распознаёт фразу Whisper'ом и убирает из неё wake-слово.

        Возвращает команду, None (использовать текст Vosk) или _REJECT —
        Whisper не услышал ничего похожего на имя, значит Vosk разбудился зря.
        """
        try:
            text = normalize(self.whisper.transcribe(audio))
        except Exception:
            log.exception("Whisper не справился, использую текст Vosk")
            return None
        if not text:
            return _REJECT  # Vosk что-то слышал, Whisper (с VAD) — тишину
        tokens = text.split()
        for i, tok in enumerate(tokens):
            if self._is_wake(tok):
                return " ".join(tokens[i + 1:])
        if awaiting:
            return text  # окно после «Слушаю» — wake-слова и не должно быть
        # Vosk слышал wake-слово, а Whisper расслышал его иначе —
        # принимаем, только если первый токен хотя бы отдалённо похож на имя
        if tokens and wake_score(tokens[0], self._wake_words[0]) >= 0.5:
            return " ".join(tokens[1:])
        return _REJECT

    def _extract_command(self, text: str) -> str | None:
        """Команда после wake-слова, '' если только wake-слово, None если его нет."""
        tokens = text.split()
        for i, tok in enumerate(tokens):
            if self._is_wake(tok):
                return " ".join(tokens[i + 1:])
        if time.time() < self._awaiting_until:
            return text  # окно после «Слушаю» — wake-слово не нужно
        return None

    def _is_wake(self, token: str) -> bool:
        # wake_score транслитерирует (ловит «финикс», латинское «fenix»),
        # но без бонуса за подстроку — «фен» будить не должен
        return token in self._wake_words or any(
            wake_score(token, w) >= 0.8 for w in self._wake_words
        )


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(BASE_DIR / "jarvis.log", encoding="utf-8"),
        ],
    )


def main() -> None:
    setup_logging()
    log.info("%s v%s запускается", APP_NAME, __version__)

    config = load_config(BASE_DIR)

    # Whisper грузим строго до первого использования WinRT (см. WhisperTranscriber)
    whisper = None
    if config.get("use_whisper", True):
        try:
            from jarvis.stt import WhisperTranscriber

            whisper = WhisperTranscriber(
                config.get("whisper_model", "auto"), config.get("whisper_device", "auto")
            )
        except Exception:
            log.exception("Whisper не завёлся, работаю только на Vosk")

    brain = None
    if config.get("use_llm", True):
        from jarvis.brain import Brain

        brain = Brain(config.get("llm_model", "qwen2.5:1.5b-instruct"),
                      config.get("ollama_url", "http://127.0.0.1:11434"))
        if not brain.available:
            brain = None

    speaker = Speaker(config)
    # ASR: vosk (по умолчанию) или sherpa-onnx — см. asr_backend в конфиге
    listener = create_listener(config.get("asr_backend", "vosk"),
                               BASE_DIR / "models", config["sample_rate"],
                               config.get("input_device"))
    handler = IntentHandler(config, build_apps(config), brain)
    jarvis = Jarvis(config, listener, speaker, handler, BASE_DIR, whisper)

    worker = threading.Thread(target=jarvis.run_loop, daemon=True, name="jarvis-listener")
    worker.start()
    jarvis.say(f"{APP_NAME} запущен и готов к работе.")
    threading.Thread(target=jarvis.mic_watchdog, daemon=True, name="mic-watchdog").start()

    tray = build_tray(jarvis)
    tray.run()  # блокирует до «Выход»
    jarvis.shutdown()
    log.info("Завершение работы")


if __name__ == "__main__":
    main()
