# PyInstaller spec for the portable build (folder with OCR Translator.exe).
# Build with build_exe.bat.
import os
from PyInstaller.utils.hooks import collect_all

ROOT = os.path.dirname(os.path.abspath(SPEC))

datas, binaries, hiddenimports = [], [], []

# Packages that load data files, native extensions or modules by name at run time.
for package in ("rapidocr", "onnxruntime", "pypdfium2", "pypdfium2_raw", "pypdf", "jamdict", "jamdict_data", "fugashi", "unidic_lite", "keyring", "imageio_ffmpeg",
                "openvino", "openvino_genai", "openvino_tokenizers"):
    try:
        d, b, h = collect_all(package)
    except Exception as error:  # optional ones (dictionary) may be missing: the app works without them
        print(f"[spec] {package} not collected: {error}")
        continue
    datas += d
    binaries += b
    hiddenimports += h

hiddenimports += ["keyring.backends.Windows", "win32ctypes.core"]
hiddenimports += ["core.whisper_process"]
datas += [(os.path.join(ROOT, "glossary.example.json"), "."), (os.path.join(ROOT, ".env.example"), ".")]

a = Analysis(
    [os.path.join(ROOT, "app", "main.py")],
    pathex=[os.path.join(ROOT, "app")],  # `core` and `ui` are packages inside app/
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "IPython", "pytest", "matplotlib", "notebook", "torch",
              "openvino_telemetry"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="OCR Translator",
    console=False,  # no black window
    upx=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    name="OCR Translator",
    upx=False,
)
