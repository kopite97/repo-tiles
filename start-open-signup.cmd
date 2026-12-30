@echo off
setlocal
pushd "%~dp0"
if not exist ".venv\Scripts\python.exe" goto setup
if not exist "node_modules\echarts\dist\echarts.min.js" goto setup
echo RepoTiles Open Signup   http://127.0.0.1:8775/
echo Notion preview http://127.0.0.1:8775/notion
echo Local simulation only. Press Ctrl+C to stop.
".venv\Scripts\python.exe" -m h4 --open-signup
if errorlevel 1 pause
popd
exit /b
:setup
echo Please install the local dependencies as described in h4/README.md.
pause
popd
exit /b 1
