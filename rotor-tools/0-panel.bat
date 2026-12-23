@echo off
rem Control panel: buttons in your browser (Peltrack, track, park, sun cal, Pluto).
rem It finds a free port by itself (8080, or 8090 and up if 8080 is used by another
rem program) and opens the page in your browser. Keep this window open
rem while you use the panel; closing it stops the panel.
"%~dp0venv-sat\Scripts\python.exe" "%~dp0panel.py"
pause
