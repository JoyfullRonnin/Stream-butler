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

if not exist models\vosk-model-small-ru-0.22 (
  echo Скачиваю русскую модель распознавания речи ^(~45 МБ^)...
  if not exist models mkdir models
  powershell -NoProfile -Command "Invoke-WebRequest https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip -OutFile models\ru.zip; Expand-Archive models\ru.zip -DestinationPath models -Force; Remove-Item models\ru.zip"
)

if not exist config.toml copy config.example.toml config.toml >nul

echo.
echo Готово! Дальше:
echo   1. Поправь config.toml ^(пароль OBS, client_id Twitch^)
echo   2. run.bat --test-mic   - проверить микрофон
echo   3. run.bat --auth       - войти в Twitch
echo   4. run.bat              - запуск
pause
