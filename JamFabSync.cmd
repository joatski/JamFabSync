@echo off
rem Double-click to open the JamFabSync window. Arguments are passed on, e.g.  JamFabSync.cmd sync
py "%~dp0jamfabsync.py" %*
if errorlevel 1 pause
