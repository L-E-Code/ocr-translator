"""
Speech to text with Whisper: on this computer (OpenVINO, on an Intel GPU when there is one) or on Groq. Both have
`prepare()` and `transcribe(samples, spans, language)`, which returns [(start, end, text)] in seconds of the file.
The two are never swapped for one another: with the local one, the audio does not leave the computer.
"""
import multiprocessing
import os
import re
import time

from core import audio
from core.logger_config import get_logger

logger = get_logger("Speech")

LOCAL, GROQ = "local", "groq"

# (repository, revision), converted by Intel to OpenVINO with 8-bit weights. On real speech both make as few mistakes as
# the originals; the large one is slower and needs about 3 GB of the card
MODEL_LARGE = ("OpenVINO/whisper-large-v3-int8-ov", "5603442ef51120fc1d5bb6c8749d01592b14acb5")
MODEL_TURBO = ("OpenVINO/whisper-large-v3-turbo-int8-ov", "b568445dd5dc8c695bde596f8acbb4694fd6ba64")
LARGE_MIN_MEMORY = 5 * 2 ** 30  # bytes of the graphics card (one of 6 GB reports a little less)
MODEL_FILES = [
    "added_tokens.json", "config.json", "generation_config.json", "merges.txt", "normalizer.json",
    "openvino_config.json", "openvino_decoder_model.bin", "openvino_decoder_model.xml", "openvino_detokenizer.bin",
    "openvino_detokenizer.xml", "openvino_encoder_model.bin", "openvino_encoder_model.xml", "openvino_tokenizer.bin",
    "openvino_tokenizer.xml", "preprocessor_config.json", "special_tokens_map.json", "tokenizer.json",
    "tokenizer_config.json", "vocab.json",
]
GROQ_MODEL = "whisper-large-v3"
GROQ_TIMEOUT = 120.0
GROQ_LONGEST_WAIT = 180.0  # seconds; a limit that takes longer to reset is reported instead of waited for

_MAX_GAP = 2.0  # a longer pause starts a new window: Whisper invents text in silences
_HAS_TEXT = re.compile(r"\w")
_REPEATED = re.compile(r"(.{1,20}?)\1{7,}")  # the same words over and over: Whisper got stuck


class SpeechError(Exception):
    """The transcription cannot go on; the message is for the user."""


def whisper_language(code):
    return "zh" if code.startswith("zh") else code[:2]


def windows(spans, longest=audio.MAX_SPEECH):
    """Groups spans that follow each other closely into stretches Whisper can read at once."""
    groups = []
    for span in spans:
        if groups and span[1] - groups[-1][0][0] <= longest and span[0] - groups[-1][-1][1] <= _MAX_GAP:
            groups[-1].append(span)
        else:
            groups.append([span])
    return groups


def fit_to_speech(start, end, spans):
    """
    The times of a line trimmed to the speech they cover (Whisper often starts a line in the pause before it), or None
    when nobody speaks then: an invented line.
    """
    inside = [(max(start, s), min(end, e)) for s, e in spans if min(end, e) - max(start, s) > 0.05]
    return (inside[0][0], inside[-1][1]) if inside else None


def clean_lines(lines, spans):
    """Drops what Whisper invented and fits the rest to the speech."""
    out = []
    for start, end, text in lines:
        text = _REPEATED.sub(lambda m: m.group(1) * 3, " ".join(text.split()))
        times = fit_to_speech(start, end, spans)
        if times and _HAS_TEXT.search(text):
            out.append((*times, text))
    return out


def _download(repo, revision, files):
    """
    The folder of a model: the copy of this computer without touching the network, or downloaded once. The files are
    asked for by name: Hugging Face often refuses to list a repository (error 429) while it still serves the files.
    """
    from huggingface_hub import hf_hub_download

    def fetch(**options):
        paths = [hf_hub_download(repo, name, revision=revision, **options) for name in files]
        return paths[0][:-len(files[0]) - 1]
    try:
        return fetch(local_files_only=True)
    except Exception:  # not here yet, or not all of it
        logger.info(f"Downloading {repo}...")
    try:
        return fetch()
    except Exception as e:
        logger.error(f"Download of {repo} failed: {e}", exc_info=True)
        raise SpeechError("The speech model could not be downloaded. Check the internet connection and try again.") from e


def voice_detector():
    return os.path.join(_download(audio.VAD_REPO, audio.VAD_REVISION, [audio.VAD_FILE]), *audio.VAD_FILE.split("/"))


class LocalWhisper:
    """Whisper on this computer: on an Intel graphics card if there is one, otherwise on the processor."""

    def __init__(self):
        self.process = self.connection = None
        self.ready = False

    def prepare(self):
        if self.ready and self.process.is_alive():
            return
        self.release()
        try:
            cards = self._ask("devices")
        except Exception as e:
            raise SpeechError(f"OpenVINO could not be loaded, so the audio cannot be transcribed on this computer ({e}).") from e
        choices = [(MODEL_TURBO, "CPU", "CPU")]
        if cards:
            card, name, own_memory, memory = cards[0]
            choices.insert(0, (MODEL_TURBO, card, name))
            if own_memory and memory >= LARGE_MIN_MEMORY:
                choices.insert(0, (MODEL_LARGE, card, name))
        for number, (model, device, name) in enumerate(choices, start=1):
            folder = _download(*model, MODEL_FILES)
            try:
                self._ask("load", folder, device)
                break
            except Exception as e:
                self.release()
                if number == len(choices):
                    raise SpeechError(f"The speech model could not be loaded ({e}).") from e
                logger.warning(f"{model[0]} did not work on '{name}' ({e}). Trying the next option.")
        self.ready = True
        logger.info(f"Whisper ready ({model[0]}, {name})")

    def _start(self):
        from core.whisper_process import serve
        context = multiprocessing.get_context("spawn")
        self.connection, other = context.Pipe()
        self.process = context.Process(target=serve, args=(other,), name="Whisper", daemon=True)
        self.process.start()
        other.close()  # so the end of the process is noticed here

    def _ask(self, name, *args, check=lambda: None):
        """The answer of the process, started if needed. Cancelling or losing it ends the process."""
        if self.process is None:
            self._start()
        try:
            self.connection.send((name, args))
            while not self.connection.poll(0.1):
                check()
            done, answer = self.connection.recv()
        except (EOFError, OSError) as e:
            self.release()
            raise SpeechError("The transcription stopped unexpectedly. Try again, or transcribe on Groq.") from e
        except BaseException:  # cancelled: the answer would arrive in place of the next one
            self.release()
            raise
        if not done:
            raise RuntimeError(answer)
        return answer

    def transcribe(self, samples, spans, language, check=lambda: None):
        lines = []
        for group in windows(spans):
            check()
            self.prepare()  # does nothing, unless the process was lost in an earlier part
            offset = group[0][0]
            piece = samples[int(offset * audio.RATE):int(group[-1][1] * audio.RATE)]
            seconds = len(piece) / audio.RATE
            found = self._ask("read", piece, whisper_language(language), check=check)
            lines += clean_lines([(offset + s, offset + (min(e, seconds) if e >= 0 else seconds), text) for s, e, text in found],
                                 group)
        return lines

    def release(self):
        """Ends the process, which gives the memory (also of the graphics card) back."""
        process, connection = self.process, self.connection
        self.process = self.connection = None
        self.ready = False
        if process is not None:
            connection.close()
            process.terminate()
            process.join(10)


class GroqWhisper:
    def __init__(self, sleep=time.sleep, clients=None):
        self.sleep = sleep
        self.clients = clients
        self.current = 0

    def prepare(self):
        if self.clients:
            return
        from core import secrets_store
        keys = secrets_store.groq_keys()
        if not keys:
            raise SpeechError("Transcribing on Groq needs a Groq key. Add one in the settings, or transcribe on this computer.")
        from groq import Groq
        self.clients = [Groq(api_key=key, timeout=GROQ_TIMEOUT, max_retries=0) for key in keys]

    def _request(self, data, language, check):
        waited = 0.0
        while True:
            waits = []
            for _ in range(len(self.clients)):
                try:
                    return self.clients[self.current].audio.transcriptions.create(
                        model=GROQ_MODEL, file=("audio.flac", data), language=language, response_format="verbose_json",
                        timestamp_granularities=["segment"], temperature=0.0)
                except Exception as e:
                    status = getattr(e, "status_code", None)
                    if status != 429:
                        logger.error(f"Groq transcription failed: {type(e).__name__} {status or ''}")
                        reason = {401: "the key was refused", 403: "the key was refused", 413: "the audio is too large"}
                        raise SpeechError(f"Groq could not transcribe the audio: {reason.get(status, type(e).__name__)}.") from e
                    headers = getattr(getattr(e, "response", None), "headers", None) or {}
                    try:
                        waits.append(max(1.0, float(headers.get("retry-after"))))
                    except (TypeError, ValueError):
                        waits.append(20.0)
                    self.current = (self.current + 1) % len(self.clients)
            pause = min(waits)
            if waited + pause > GROQ_LONGEST_WAIT:
                raise SpeechError("The transcription limit of Groq was reached. Try again later, or transcribe on this computer.")
            logger.info(f"Groq transcription limit: waiting {pause:.0f} s")
            self.sleep(pause)
            check()
            waited += pause

    def transcribe(self, samples, spans, language, check=lambda: None):
        if not spans:
            return []
        check()
        offset, end = spans[0][0], spans[-1][1]
        data = audio.to_flac(samples[int(offset * audio.RATE):int(end * audio.RATE)])
        answer = self._request(data, whisper_language(language), check)
        lines = []
        for segment in getattr(answer, "segments", None) or []:
            get = segment.get if isinstance(segment, dict) else lambda name, s=segment: getattr(s, name, None)
            lines.append((offset + get("start"), offset + get("end"), get("text") or ""))
        return clean_lines(lines, spans)

    def release(self):
        pass
