"""
Subtitles: cutting the translated lines into pieces that fit the screen and stay long enough to be read, writing them
as .srt, and drawing them on a video that plays the audio over a plain background.
"""
import os
import subprocess
import tempfile
import textwrap
import time
from collections import namedtuple

from core import audio
from core.languages import joins_with_space

Cue = namedtuple("Cue", "start end lines")

MAX_LINES = 2
MIN_SECONDS = 1.0
GAP = 0.05  # between two subtitles, so the change is noticed
WIDTH_SPACED, WIDTH_CJK = 42, 20  # characters per line
READING_SPACED, READING_CJK = 17.0, 8.0  # characters per second
VIDEO_SIZE, VIDEO_FPS = (1280, 720), 10
BACKGROUND = "0x14171c"
_FONTS = {"ja": "Yu Gothic", "zh-cn": "Microsoft YaHei", "zh-tw": "Microsoft JhengHei", "ko": "Malgun Gothic"}


def _wrap_cjk(text, width):
    lines = []
    while len(text) > width:
        cut = max((text.rfind(mark, width // 2, width) + 1 for mark in "。、！？，,!? "), default=0) or width
        while cut < len(text) and cut < width + 2 and text[cut] in "。、！？，」』）…":
            cut += 1  # a line never starts with a closing mark
        lines.append(text[:cut].strip())
        text = text[cut:].strip()
    return lines + [text] if text else lines


def wrap(text, language):
    """The text in lines of similar length."""
    if not joins_with_space(language):
        return _wrap_cjk(text, WIDTH_CJK)
    lines = textwrap.wrap(text, WIDTH_SPACED)
    for width in range(WIDTH_SPACED - 1, WIDTH_SPACED // 2, -1):
        narrower = textwrap.wrap(text, width)
        if len(narrower) != len(lines):
            break
        lines = narrower
    return lines


def make_cues(lines, language):
    """Subtitles out of [(start, end, text)]: long lines share their time among pieces, short ones stay longer."""
    pieces = []
    for start, end, text in sorted(lines, key=lambda line: line[0]):
        wrapped = wrap(" ".join(text.split()), language)
        groups = [wrapped[i:i + MAX_LINES] for i in range(0, len(wrapped), MAX_LINES)]
        total = sum(len(line) for line in wrapped) or 1
        at = start
        for group in groups:
            until = at + (end - start) * sum(map(len, group)) / total
            pieces.append((at, until, group))
            at = until
    speed = READING_SPACED if joins_with_space(language) else READING_CJK
    cues = []
    for i, (start, end, group) in enumerate(pieces):
        wanted = start + max(MIN_SECONDS, sum(map(len, group)) / speed)
        end = max(end, wanted)
        if i + 1 < len(pieces):
            end = min(end, max(start + 0.2, pieces[i + 1][0] - GAP))
        cues.append(Cue(start, end, group))
    return cues


def _clock(seconds, separator, digits):
    units = round(max(0.0, seconds) * 10 ** digits)
    whole, rest = divmod(units, 10 ** digits)
    return whole // 3600, f"{whole // 60 % 60:02d}:{whole % 60:02d}{separator}{rest:0{digits}d}"


def _srt_time(seconds):
    hours, rest = _clock(seconds, ",", 3)
    return f"{hours:02d}:{rest}"


def _ass_time(seconds):
    hours, rest = _clock(seconds, ".", 2)
    return f"{hours}:{rest}"


def srt(cues):
    return "\n".join(f"{n}\n{_srt_time(c.start)} --> {_srt_time(c.end)}\n" + "\n".join(c.lines) + "\n"
                     for n, c in enumerate(cues, start=1))


def write_srt(cues, path):
    with open(path, "w", encoding="utf-8-sig", newline="\r\n") as f:  # the mark tells old players it is UTF-8
        f.write(srt(cues))


def _ass_text(line):
    return line.replace("\\", "\\\u2060").replace("{", "\\{").replace("}", "\\}")


def ass(cues, language):
    width, height = VIDEO_SIZE
    font = _FONTS.get(language, "Segoe UI")
    head = (f"[Script Info]\nScriptType: v4.00+\nPlayResX: {width}\nPlayResY: {height}\nWrapStyle: 2\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, Bold, BorderStyle, "
            "Outline, Shadow, Alignment, MarginL, MarginR, MarginV\n"
            f"Style: Default,{font},52,&H00FFFFFF,&H00000000,&H00000000,0,1,2,0,5,40,40,40\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Text\n")
    return head + "".join(f"Dialogue: 0,{_ass_time(c.start)},{_ass_time(c.end)},Default,"
                          + "\\N".join(_ass_text(line) for line in c.lines) + "\n" for c in cues)


def write_video(audio_path, cues, language, seconds, path, check=lambda: None):
    """
    An MP4 with the audio of the file and the subtitles drawn over a plain background. `check` is called while ffmpeg
    works and may raise to stop it; an unfinished video is deleted.
    """
    width, height = VIDEO_SIZE
    finished = False
    with tempfile.TemporaryDirectory(prefix="ocr_translator_") as folder:
        with open(os.path.join(folder, "subtitles.ass"), "w", encoding="utf-8") as f:
            f.write(ass(cues, language))
        command = [audio.ffmpeg_path(), "-v", "error", "-nostdin", "-y",
                   "-f", "lavfi", "-i", f"color=c={BACKGROUND}:s={width}x{height}:r={VIDEO_FPS}",
                   "-protocol_whitelist", "file,pipe", "-i", os.path.abspath(audio_path),
                   "-map", "0:v", "-map", "1:a:0", "-vf", "ass=subtitles.ass", "-t", f"{seconds:.3f}",
                   "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-crf", "26", "-pix_fmt", "yuv420p",
                   "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", os.path.abspath(path)]
        # ffmpeg runs in the folder of the subtitles: a Windows path inside a filter would need escaping
        with open(os.path.join(folder, "errors.txt"), "w+b") as errors:
            process = subprocess.Popen(command, cwd=folder, stdout=subprocess.DEVNULL, stderr=errors,
                                       creationflags=audio.NO_WINDOW)
            try:
                while process.poll() is None:
                    check()
                    time.sleep(0.1)
                if process.returncode:
                    errors.seek(0)
                    raise RuntimeError(f"The video could not be made: {audio._last_line(errors.read())}")
                finished = True
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                if not finished and os.path.exists(path):
                    os.remove(path)
