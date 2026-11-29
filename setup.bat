@echo off
chcp 65001 >nul
cd /d "%~dp0"

where py >nul 2>nul
if errorlevel 1 (
  echo Python не найден. Установи Python 3.11+ с python.org и отметь "Add to PATH".
  pause
  exit /b 1
)

rem Свежие версии Python (3.13+) могут ещё не иметь готовых сборок numpy/vosk,
rem поэтому берём проверенную: 3.12, затем 3.11.
set "PYVER="
for %%v in (3.12 3.11) do (
  if not defined PYVER (
    py -%%v -c "pass" >nul 2>nul && set "PYVER=%%v"
  )
)
if not defined PYVER (
  echo Нужен Python 3.11 или 3.12. Установи его с python.org и запусти setup.bat снова.
  pause
  exit /b 1
)

if not exist .venv (
  echo Создаю виртуальное окружение на Python %PYVER%...
  py -%PYVER% -m venv .venv
  if errorlevel 1 ( pause & exit /b 1 )
)
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip >nul
pip install -r requirements.txt
if errorlevel 1 ( pause & exit /b 1 )

rem Данные программы (настройки, токен Twitch, модели речи) живут в папке
rem пользователя, а не рядом с исходниками.
set "HOME_DIR=%APPDATA%\StreamButler"
if not exist "%HOME_DIR%\models" mkdir "%HOME_DIR%\models"
if not exist "%HOME_DIR%\models\vosk-model-small-ru-0.22" if not exist models\vosk-model-small-ru-0.22 (
  echo Скачиваю русскую модель распознавания речи ^(~45 МБ^)...
  powershell -NoProfile -Command "Invoke-WebRequest https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip -OutFile '%HOME_DIR%\models\ru.zip'; Expand-Archive '%HOME_DIR%\models\ru.zip' -DestinationPath '%HOME_DIR%\models' -Force; Remove-Item '%HOME_DIR%\models\ru.zip'"
)

if not exist "%HOME_DIR%\config.toml" if not exist config.toml copy config.example.toml "%HOME_DIR%\config.toml" >nul

echo.
echo Готово! Настройки лежат в %HOME_DIR%. Дальше:
echo   1. run.bat               - запуск, остальное настраивается в панели
echo   2. run.bat --test-mic    - проверить микрофон
pause
