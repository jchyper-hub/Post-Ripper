@echo off
setlocal
set "PR_APP=%~dp0output\post-ripper\Post Ripper\Post Ripper.exe"
if not exist "%PR_APP%" (
  echo The Post Ripper executable has not been built.
  echo See README.md for the build command.
  pause
  exit /b 1
)
if exist "%~dp0connection.local.json" (
  start "" "%PR_APP%" --profile "%~dp0connection.local.json"
) else (
  start "" "%PR_APP%"
)
