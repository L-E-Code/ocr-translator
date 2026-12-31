"""
Check of the packaged program: loads the OCR engines and reads a test image, then writes `selftest.txt` next to the
program. Run it with `"OCR Translator.exe" --selftest` (or `python app/main.py --selftest`); the exit code is 0 when
everything works. It exists because a frozen build can miss a data file or a DLL that only a real read would need.
"""
import os
import traceback
from pathlib import Path

import cv2
import numpy as np

from core.paths import root_path


def _test_image(text):
    canvas = np.full((120, 560, 3), 255, dtype=np.uint8)
    cv2.putText(canvas, text, (15, 82), cv2.FONT_HERSHEY_SIMPLEX, 2.0, (0, 0, 0), 4)
    return canvas


def _imports():
    import PyQt6.QtWidgets  # noqa: F401
    import keyring  # noqa: F401
    import fugashi  # noqa: F401
    import jamdict  # noqa: F401
    return "PyQt6, keyring, fugashi, jamdict"


def _rapidocr(lang):
    from core.ocr import RapidOCREngine
    engine = RapidOCREngine(lang=lang)
    engine.warm_up()
    gray = cv2.cvtColor(_test_image("HELLO 2024"), cv2.COLOR_BGR2GRAY)
    text = " ".join(t for _, t, _ in engine._read_raw(gray))
    assert "2024" in text.replace(" ", ""), f"unexpected reading: {text!r}"
    return f"read {text!r}"


def _japanese():
    """The default Japanese reader; also downloads its model if it is missing."""
    from core.ocr import RapidJapaneseEngine
    engine = RapidJapaneseEngine()
    engine.warm_up()
    text = " ".join(item[1] for item in engine.extract_text_boxes(_japanese_image()))
    assert "テスト" in text, f"unexpected reading: {text!r}"
    return f"read {text!r}"


def _bundled_ocr():
    """Without the network (OCR_SELFTEST_OFFLINE=1): the models that come inside the rapidocr package."""
    import rapidocr

    models = Path(rapidocr.__file__).resolve().parent / "models"
    detector = models / "PP-OCRv6_det_small.onnx"
    recognizer = models / "PP-OCRv6_rec_small.onnx"
    for path in (detector, recognizer):
        if not path.is_file():
            raise FileNotFoundError(f"Bundled RapidOCR model missing: {path.name}")
    reader = rapidocr.RapidOCR(params={"Global.use_cls": False, "Det.model_path": str(detector),
                                       "Rec.model_path": str(recognizer)})
    latin = reader(_test_image("HELLO 2024"))
    latin_text = " ".join(latin.txts or ())
    assert "2024" in latin_text.replace(" ", ""), f"unexpected reading: {latin_text!r}"
    japanese = reader(cv2.cvtColor(_japanese_image(), cv2.COLOR_RGB2BGR))
    japanese_text = " ".join(japanese.txts or ())
    assert "テスト" in japanese_text, f"unexpected reading: {japanese_text!r}"
    return f"read {latin_text!r} and {japanese_text!r} from bundled models"


def _japanese_image():
    """ "テストです" drawn with a Japanese font of Windows."""
    from PIL import Image, ImageDraw, ImageFont
    fonts = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    font = os.environ.get("OCR_SELFTEST_JAPANESE_FONT")
    if not font:
        candidates = [os.path.join(fonts, name) for name in ("YuGothB.ttc", "meiryo.ttc", "msgothic.ttc")]
        font = next((path for path in candidates if os.path.isfile(path)), None)
    if not font:
        raise RuntimeError("No Japanese font found; set OCR_SELFTEST_JAPANESE_FONT to a Japanese font file.")
    canvas = Image.new("RGB", (560, 120), "white")
    ImageDraw.Draw(canvas).text((30, 28), "テストです", font=ImageFont.truetype(font, 56), fill="black")
    return np.array(canvas)


def _pdf():
    """Writes a one-page PDF made in memory and reads it back, which loads the PDFium library of the build."""
    import tempfile
    from core import inputs, outputs, pdf_rewrite
    with tempfile.TemporaryDirectory() as folder:
        page = inputs.Page("selftest.pdf", 0, 1, "selftest", _test_image("PDF 2024"), None, (420.0, 90.0))
        writer = outputs.writer_for("selftest.pdf", folder, "xx")
        writer.add(page, page.image)
        writer.close(True)
        path = writer.written[0]
        rewritten = os.path.join(folder, "rewritten.pdf")
        pdf_rewrite.save(pdf_rewrite.new_writer(pdf_rewrite.prepare(path), [0]), rewritten, None, {})
        pages = list(inputs.iter_pages(rewritten, pdf_dpi=72))
        assert len(pages) == 1 and pages[0].image.shape[1] >= 400, "the PDF did not come back as one page"
        return f"wrote and read a {pages[0].image.shape[1]}x{pages[0].image.shape[0]} px page"


def _audio():
    """
    Draws a subtitle on a video, which runs the ffmpeg of the build, and starts the process of Whisper. Its model is only
    loaded (and downloaded, if needed) with OCR_SELFTEST_WHISPER=1.
    """
    import os
    import tempfile
    import wave
    from core import speech, subtitles
    whisper = speech.LocalWhisper()
    try:
        cards = [card[1] for card in whisper._ask("devices")]
        if os.environ.get("OCR_SELFTEST_WHISPER") == "1":
            whisper.prepare()
    finally:
        whisper.release()
    with tempfile.TemporaryDirectory() as folder:
        source, target = os.path.join(folder, "a.wav"), os.path.join(folder, "a.mp4")
        with wave.open(source, "wb") as f:
            f.setnchannels(1), f.setsampwidth(2), f.setframerate(16000)
            f.writeframes(bytes(32000))
        subtitles.write_video(source, [subtitles.Cue(0.0, 1.0, ["test"])], "en", 1.0, target)
        return f"wrote a video of {os.path.getsize(target)} bytes; Whisper can use {', '.join(cards) or 'the processor'}"


def run():
    """Runs every check, writes selftest.txt and returns the exit code."""
    lines, ok = [], True
    ocr_checks = (
        ("RapidOCR (Chinese, zh-cn and zh-tw)", lambda: _rapidocr("zh-cn")),
        ("RapidOCR (Korean)", lambda: _rapidocr("ko")),
        ("RapidOCR (Latin: en, pt and es)", lambda: _rapidocr("en")),
        ("RapidOCR (Japanese)", _japanese),
    )
    if os.environ.get("OCR_SELFTEST_OFFLINE") == "1":
        ocr_checks = (("RapidOCR (bundled models)", _bundled_ocr),)
    checks = (("imports", _imports), *ocr_checks, ("PDF (pypdfium2)", _pdf), ("Audio (ffmpeg and Whisper)", _audio))
    for name, check in checks:
        try:
            lines.append(f"OK    {name}: {check()}")
        except Exception:
            ok = False
            lines.append(f"FAIL  {name}\n{traceback.format_exc()}")
    lines.append("RESULT: " + ("all checks passed" if ok else "something failed"))
    with open(root_path("selftest.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return 0 if ok else 1
