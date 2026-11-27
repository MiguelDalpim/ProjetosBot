@echo off
title Bot de Cortes - processar video gravado
cd /d "%~dp0"
if "%~1"=="" (
  echo Arraste um arquivo de video para cima deste .bat
  pause
  exit /b 1
)
set /p CANAL=Nome do canal do streamer (precisa estar autorizado): 
".venv\Scripts\python.exe" -m app processar "%~1" --canal %CANAL%
pause
