@echo off
rem Собирает dist\StreamButler (PyInstaller) и установщик dist\StreamButler-Setup-<версия>.exe
chcp 65001 >nul
cd /d "%~dp0.."
call .venv\Scripts\activate.bat || exit /b 1
python -m pip install -q pyinstaller pillow || exit /b 1
python packaging\make_icon.py || exit /b 1
python -m PyInstaller packaging\StreamButler.spec --noconfirm --distpath dist --workpath build || exit /b 1
for /f %%v in ('python -c "import clipper; print(clipper.__version__)"') do set VER=%%v
set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" (
  echo Inno Setup 6 не найден: поставь его ^(winget install JRSoftware.InnoSetup^) и запусти снова.
  exit /b 1
)
"%ISCC%" /DAppVersion=%VER% packaging\StreamButler.iss || exit /b 1
echo Готово: dist\StreamButler-Setup-%VER%.exe
