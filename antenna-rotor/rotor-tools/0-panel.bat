@echo off
rem Control panel: buttons in your browser (Peltrack, track, park, sun cal, Pluto).
rem After it starts, open http://localhost:8080 in a browser. Keep this window open
rem while you use the panel; closing it stops the panel.
"%~dp0venv-sat\Scripts\python.exe" "%~dp0panel.py"
pause
