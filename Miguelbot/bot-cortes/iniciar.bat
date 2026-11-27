@echo off
title Bot de Cortes
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Rode primeiro o instalar.bat
  pause
  exit /b 1
)

:menu
cls
echo ==========================================
echo            BOT DE CORTES
echo ==========================================
echo.
echo   [1] Iniciar o bot
echo   [2] Apagar os cortes salvos (videos prontos)
echo   [3] Apagar as gravacoes brutas (libera mais espaco)
echo   [4] Apagar tudo (cortes + gravacoes)
echo   [5] Sair
echo.
choice /c 12345 /n /m "Escolha uma opcao: "
if errorlevel 5 exit /b 0
if errorlevel 4 goto tudo
if errorlevel 3 goto gravacoes
if errorlevel 2 goto cortes
goto iniciar

:iniciar
".venv\Scripts\python.exe" -m app
pause
goto menu

:cortes
echo.
echo Isso apaga TODOS os videos de cortes da pasta data\clips.
echo Os cortes que ja chegaram no Telegram continuam la.
choice /c SN /m "Tem certeza"
if errorlevel 2 goto menu
".venv\Scripts\python.exe" -m app limpar --cortes
pause
goto menu

:gravacoes
echo.
echo Isso apaga as gravacoes brutas das lives ja encerradas (data\sessions).
echo Depois disso nao da mais para usar /refazer nesses cortes.
choice /c SN /m "Tem certeza"
if errorlevel 2 goto menu
".venv\Scripts\python.exe" -m app limpar --gravacoes
pause
goto menu

:tudo
echo.
echo Isso apaga os cortes salvos E as gravacoes brutas.
echo Os cortes que ja chegaram no Telegram continuam la.
choice /c SN /m "Tem certeza"
if errorlevel 2 goto menu
".venv\Scripts\python.exe" -m app limpar --cortes --gravacoes
pause
goto menu
