@echo off
set "ROOT=C:\Users\benny.bolognino\Desktop\multirec bb lightrun"

start "MultiRec Video Server" cmd /k "cd /d ""%ROOT%"" && (python .\multirec_video_server.py || py .\multirec_video_server.py)"
timeout /t 2 >nul
start "" "%ROOT%\MultiRec_Video.html"
exit
