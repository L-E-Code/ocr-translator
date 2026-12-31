@echo off
setlocal
cd /d "%~dp0"
title Build - OCR Translator

:: Builds the portable version (folder dist\OCR Translator\ with OCR Translator.exe).
:: The result can be zipped and shared: the user only needs to extract it and run the .exe.
:: Set OCR_BUILD_NO_PAUSE=1 for a build with nobody at the keyboard.
:: The build writes about 1.5 GB. In a folder synced by OneDrive or Dropbox it can fail with "Access denied"; set
:: OCR_BUILD_DIR (for example C:\ocrbuild) to put dist\ and build\ there instead of next to this file.

set OUT=.
if defined OCR_BUILD_DIR set OUT=%OCR_BUILD_DIR%

set PY=.venv\Scripts\python.exe
if not exist "%PY%" (
    echo [ERROR] .venv not found. Run install.bat first.
    goto :error
)

echo [1/2] Installing PyInstaller...
"%PY%" -m pip install --quiet pyinstaller || goto :error

echo [2/2] Building (this takes several minutes and the folder is large)...
"%PY%" -m PyInstaller ocr_translator.spec --clean --noconfirm --distpath "%OUT%\dist" --workpath "%OUT%\build" || goto :error

echo.
echo ======================================================
echo  Done: %OUT%\dist\OCR Translator\OCR Translator.exe
echo ======================================================
if not defined OCR_BUILD_NO_PAUSE pause
exit /b 0

:error
echo.
echo [ERROR] The build failed. See the messages above.
if not defined OCR_BUILD_NO_PAUSE pause
exit /b 1
