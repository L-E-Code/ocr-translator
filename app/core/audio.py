"""
Audio files: decoding with ffmpeg and finding where somebody speaks (Silero VAD, a small ONNX model). The speech is
divided into parts of about PART_SECONDS, always between two sentences, which are the units of work of a translation.
"""
import math
import os
import re
import shutil
import subprocess
from functools import lru_cache

import numpy as np

from core.logger_config import get_logger

logger = get_logger("Audio")

RATE = 16000  # what Whisper and the voice detector work with
PART_SECONDS = 120  # audio transcribed and translated in one go (progress and cancel between parts)
MAX_SPEECH = 28.0  # Whisper reads at most 30 s at a time

VAD_REPO, VAD_FILE = "onnx-community/silero-vad", "onnx/model.onnx"
VAD_REVISION = "e71cae966052b992a7eca6b17738916ce0eca4ec"
_FRAME = 512  # samples per decision of the detector (32 ms)
_CONTEXT = 64  # samples of the previous frame it also wants
# Probability that starts speech, and the one below which it may be over. Lower than usual (0.5, 0.35), which lost
# whispered lines in quiet recordings; Whisper still ignores most of the noise that gets through
_SPEECH, _SILENCE = 0.3, 0.15
_MIN_SILENCE, _MIN_SPEECH, _PAD = 0.5, 0.25, 0.2  # seconds

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_INPUT = ["-protocol_whitelist", "file,pipe", "-i"]  # a file never makes ffmpeg open an address of the internet


@lru_cache(maxsize=1)
def ffmpeg_path():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        found = shutil.which("ffmpeg")
    if not found:
        raise RuntimeError("ffmpeg was not found. Run install.bat again to install it.")
    return found


def _last_line(stderr):
    lines = [line for line in stderr.decode("utf-8", "replace").splitlines() if line.strip()]
    return lines[-1].strip() if lines else "unknown error"


def duration(path):
    """Seconds of audio, read from the header. Raises ValueError if the file has no readable audio."""
    done = subprocess.run([ffmpeg_path(), "-hide_banner", "-nostdin", *_INPUT, os.path.abspath(path)],
                          capture_output=True, creationflags=NO_WINDOW, timeout=60)
    text = done.stderr.decode("utf-8", "replace")
    if not re.search(r"Stream #.*Audio:", text):
        raise ValueError(f"Could not read the audio of {os.path.basename(path)}")
    match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if not match:
        return 0.0
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def part_count(seconds):
    return max(1, math.ceil(seconds / PART_SECONDS))


def decode(path):
    """The whole audio as 16 kHz mono int16 samples (about 115 MB per hour)."""
    done = subprocess.run([ffmpeg_path(), "-v", "error", "-nostdin", *_INPUT, os.path.abspath(path), "-map", "0:a:0",
                           "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"], capture_output=True, creationflags=NO_WINDOW)
    if not done.stdout:
        raise ValueError(f"Could not read the audio of {os.path.basename(path)}: {_last_line(done.stderr)}")
    if done.returncode:
        logger.warning(f"{os.path.basename(path)}: only part of the audio could be read ({_last_line(done.stderr)})")
    return np.frombuffer(done.stdout, dtype=np.int16)


def to_flac(samples):
    """The samples as a FLAC file in memory: lossless and smaller than WAV, for sending them to a service."""
    done = subprocess.run([ffmpeg_path(), "-v", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "-",
                           "-f", "flac", "-"], input=samples.tobytes(), capture_output=True, creationflags=NO_WINDOW)
    if done.returncode or not done.stdout:
        raise RuntimeError(f"Could not prepare the audio: {_last_line(done.stderr)}")
    return done.stdout


# ----------------------------------------------------------------------
# Where there is speech
# ----------------------------------------------------------------------
def speech_probabilities(samples, model_path, check=lambda: None):
    """Probability of speech in each frame of 32 ms. `check` is called now and then and may raise to stop."""
    import onnxruntime
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1  # faster than several for so small a model
    session = onnxruntime.InferenceSession(model_path, options, providers=["CPUExecutionProvider"])
    state = np.zeros((2, 1, 128), dtype=np.float32)
    rate = np.array(RATE, dtype=np.int64)
    frame = np.zeros((1, _CONTEXT + _FRAME), dtype=np.float32)
    out = np.zeros(math.ceil(len(samples) / _FRAME), dtype=np.float32)
    for i in range(len(out)):
        if i % 2000 == 0:
            check()
        piece = samples[i * _FRAME:(i + 1) * _FRAME]
        frame[0, :_CONTEXT] = frame[0, -_CONTEXT:].copy()
        frame[0, _CONTEXT:] = 0
        frame[0, _CONTEXT:_CONTEXT + len(piece)] = piece / 32768.0
        probability, state = session.run(None, {"input": frame, "state": state, "sr": rate})
        out[i] = probability[0, 0]
    return out


def speech_spans(probabilities, frame=_FRAME / RATE):
    """[(start, end)] in seconds of each stretch of speech, none longer than MAX_SPEECH."""
    runs, start, quiet = [], None, None
    for i, p in enumerate(probabilities):
        if p >= _SPEECH:
            start, quiet = (i if start is None else start), None
        elif p < _SILENCE and start is not None:
            quiet = i if quiet is None else quiet
            if (i + 1 - quiet) * frame >= _MIN_SILENCE:
                runs.append((start, quiet))
                start = quiet = None
    if start is not None:
        runs.append((start, len(probabilities) if quiet is None else quiet))

    longest = int((MAX_SPEECH - 2 * _PAD) / frame)
    pieces = []
    for start, end in runs:
        while end - start > longest:  # somebody who never pauses: cut at the quietest moment of the second half
            half = start + longest // 2
            cut = half + int(np.argmin(probabilities[half:start + longest]))
            pieces.append((start, cut))
            start = cut
        pieces.append((start, end))

    total = len(probabilities) * frame
    spans = [[max(0.0, s * frame - _PAD), min(total, e * frame + _PAD)] for s, e in pieces if (e - s) * frame >= _MIN_SPEECH]
    for before, after in zip(spans, spans[1:]):
        if after[0] < before[1]:
            before[1] = after[0] = (before[1] + after[0]) / 2
    return [tuple(s) for s in spans]


def divide(spans, count):
    """The spans of each of `count` parts: a span belongs to the part it starts in, so no sentence is cut."""
    parts = [[] for _ in range(count)]
    for span in spans:
        parts[min(count - 1, int(span[0] // PART_SECONDS))].append(span)
    return parts
