@echo off
rem pralph - Windows launcher (UTF-8 mode, so prompts and state files are not read as cp1252)
"%~dp0..\.venv\Scripts\python.exe" -I -X utf8 -m pralph %*
