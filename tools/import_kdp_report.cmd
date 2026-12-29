@echo off
rem AK-39: drag a KDP report (.xlsx or .csv) onto this file, or onto the
rem "Drop KDP report here" desktop shortcut. With no file, it imports
rem everything in data\kdp_reports\inbox.
rem AK-181: use the same Python as the KDP scheduled tasks. Bare "python" can be
rem the Microsoft Store stub, which refuses to run.
cd /d "%~dp0.."
set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not exist "%PY%" set "PY=py -3"
%PY% tools\agents\g7_outcome_sampler.py import %* --pause
