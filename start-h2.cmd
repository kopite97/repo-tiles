@echo off
setlocal
pushd "%~dp0"
if not exist ".venv\Scripts\python.exe" goto setup
echo RepoTiles H2   http://127.0.0.1:8773/
echo Offline demo only. Press Ctrl+C to stop.
".venv\Scripts\python.exe" -m h2
if errorlevel 1 pause
popd
exit /b
:setup
echo Please install the local dependencies as described in README.md.
pause
popd
exit /b 1
