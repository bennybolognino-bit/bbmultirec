@echo off
title MultiRec Broadcast - Backend Server
color 0A
echo.
echo  ================================================
echo   MultiRec Broadcast - Avvio Server Backend
echo  ================================================
echo.

:: Controlla se Python e' installato
python --version >nul 2>&1
if errorlevel 1 (
    echo  ERRORE: Python non trovato. Installalo da https://www.python.org
    pause
    exit /b 1
)

:: Installa dipendenze se mancanti
echo  Controllo dipendenze...
pip install websockets sounddevice numpy --quiet --exists-action i

echo.
echo  Avvio server su ws://localhost:8765 ...
echo  Apri MultiRec_Broadcast.html nel browser.
echo  Premi Ctrl+C per fermare.
echo.

python multirec_server.py

pause
