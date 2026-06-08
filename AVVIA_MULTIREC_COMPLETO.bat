@echo off
set "ROOT=C:\Users\benny.bolognino\Desktop\multirec bb lightrun"

start "MultiRec Server" cmd /k "cd /d ""%ROOT%"" && (python .\multirec_server.py || py .\multirec_server.py)"
start "" "%ROOT%\MultiRec_Broadcast.html"
exit
