@echo off
setlocal
pushd "%~dp0"
if not exist ".venv\Scripts\python.exe" goto setup
echo RepoTiles H3   http://127.0.0.1:8774/
echo Local simulation only. Press Ctrl+C to stop.
".venv\Scripts\python.exe" -m h3
if errorlevel 1 pause
popd
exit /b
:setup
echo Please install the local dependencies as described in h3/README.md.
pause
popd
exit /b 1
