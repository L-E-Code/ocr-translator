"""
Translating an audio file: what is said becomes subtitles in the target language (.srt), and a video that shows them
while the audio plays. A job like the ones of core/documents.py.
"""
import time
from dataclasses import dataclass

from core import audio, speech, subtitles
from core.documents import Stopped, Unit, _good, _Job, _result
from core.logger_config import get_logger

logger = get_logger("Audio")


LONGEST_WAIT = 180.0  # seconds a part waits for the limit of the AI; after that, the backup translators do the rest


@dataclass
class AudioOptions:
    transcriber: object  # speech.LocalWhisper or speech.GroqWhisper, shared by the files of a batch
    video: bool = True
    srt: bool = True


def unit_count(path, video=True):
    """One to prepare, one per part of the audio and one for the video."""
    return 1 + audio.part_count(audio.duration(path)) + (1 if video else 0)


class AudioJob(_Job):
    def __init__(self, path, options):
        super().__init__(path, options)
        self.settings = options.audio
        self.seconds = audio.duration(path)
        self.parts = audio.part_count(self.seconds)
        self.video = bool(self.settings.video and options.out_dir)
        self.count = 1 + self.parts + (1 if self.video else 0)
        self.samples = None
        self.spans = []
        self.lines = []  # (start, end, text shown)
        self.done = 0
        self.waited = 0.0
        self.waiting = True

    def _check(self):
        if self.options.is_cancelled():
            raise Stopped()

    def _wait(self, seconds):
        """Waits for the limit of the AI to reset: a better translation is worth some seconds, but not a whole day."""
        self.waiting = self.waiting and self.waited + seconds <= LONGEST_WAIT
        if not self.waiting:
            return False
        self.waited += seconds
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self._check()
            time.sleep(0.1)
        return True

    def units(self):
        yield Unit(0, f"{self.name} (preparing; the first time, a speech model is downloaded)", self._prepare, counts=False)
        if self.samples is None:
            raise speech.SpeechError(self.error)
        for index in range(self.parts):
            yield Unit(index, self.name, lambda index=index: self._part(index))
        if self.video:
            yield Unit(self.parts, f"{self.name} (video)", self._video, counts=False)

    def _prepare(self):
        try:
            detector = speech.voice_detector()
            self._check()
            self.settings.transcriber.prepare()
            self._check()
            samples = audio.decode(self.path)
            self.seconds = len(samples) / audio.RATE
            self.spans = audio.divide(audio.speech_spans(audio.speech_probabilities(samples, detector, self._check)), self.parts)
            self.samples = samples
        except Stopped:
            raise
        except Exception as e:
            self.error = str(e)
            raise
        return [], "audio"

    def _part(self, index):
        source = self.options.engine.source_lang
        lines = self.settings.transcriber.transcribe(self.samples, self.spans[index], source, self._check)
        results = []
        self.waited = 0.0
        texts = [text for _, _, text in lines]
        translations = self.options.engine.translate_paragraphs(
            texts, region_key=self.options.region_key, spoken=True, wait=self._wait) if texts else []
        for (start, end, text), translation in zip(lines, translations):
            # What has no translation (it failed, or is not in the source language) is shown as it was said
            self.lines.append((start, end, translation if _good(translation) else text))
            if translation is not None:
                results.append(_result(text, translation))
        self.done += 1
        return results, "audio"

    def _cues(self):
        return subtitles.make_cues(self.lines, self.options.target_lang)

    def _video(self):
        if self.lines and self.done == self.parts:  # with a part missing, only the .partial.srt is written
            path = self._output("mp4", True)
            subtitles.write_video(self.path, self._cues(), self.options.target_lang, self.seconds, path, self._check)
            self.written.append(path)
        return [], "audio"

    def close(self, complete=True):
        self.samples = None
        whole = self.done == self.parts
        if self.lines and self.options.out_dir and (self.settings.srt or not whole):
            path = self._output("srt", whole)
            subtitles.write_srt(self._cues(), path)
            self.written.append(path)
