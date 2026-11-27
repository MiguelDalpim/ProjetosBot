@echo off
title Instalador - Bot de Cortes
cd /d "%~dp0"
echo Instalando o Bot de Cortes. Isso pode levar alguns minutos na primeira vez...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\setup.ps1"
echo.
pause
