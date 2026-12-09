@echo off
cd /d "%~dp0"
:loop
python bot.py
rem Retry if the bot exits (e.g. network not ready yet at login, or a crash).
echo Bot stopped. Restarting in 15 seconds... close this window to quit.
timeout /t 15 /nobreak >nul
goto loop
