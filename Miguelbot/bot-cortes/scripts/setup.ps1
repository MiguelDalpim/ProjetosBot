# =====================================================================
#  Instalador do Bot de Cortes (Windows 10/11)
#  Instala: Python 3.11, FFmpeg, Ollama + modelo de IA, dependências
#  Python, suporte a GPU NVIDIA (se houver) e baixa o modelo do Whisper.
# =====================================================================
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$LlmModel = "qwen2.5:7b"

function Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }
function Ok($msg)   { Write-Host "    OK  $msg" -ForegroundColor Green }
function Warn($msg) { Write-Host "    !!  $msg" -ForegroundColor Yellow }

function Refresh-Path {
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machine;$user"
}

function Has($cmd) { return [bool](Get-Command $cmd -ErrorAction SilentlyContinue) }

function Winget-Install($id, $name) {
    if (-not (Has "winget")) {
        throw "O winget não foi encontrado. Atualize o 'Instalador de Aplicativo' pela Microsoft Store e rode de novo."
    }
    Write-Host "    Instalando $name (pode demorar)..."
    winget install --id $id -e --accept-source-agreements --accept-package-agreements --silent | Out-Host
    Refresh-Path
}

# ---------------------------------------------------------------- Python
Step "Python 3.11"
$PyExe = $null; $PyArgs = @()
if (Has "py") {
    try { & py -3.11 --version *> $null; if ($LASTEXITCODE -eq 0) { $PyExe = "py"; $PyArgs = @("-3.11") } } catch {}
}
if (-not $PyExe) {
    Winget-Install "Python.Python.3.11" "Python 3.11"
    $cand = Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\python.exe"
    if (Test-Path $cand) { $PyExe = $cand }
    elseif (Has "py") { $PyExe = "py"; $PyArgs = @("-3.11") }
    else { throw "Python 3.11 não encontrado após a instalação. Reinicie o PC e rode de novo." }
}
Ok ("Python: " + (& $PyExe @PyArgs --version 2>&1))

# ---------------------------------------------------------------- FFmpeg
Step "FFmpeg"
if (-not (Has "ffmpeg")) { Winget-Install "Gyan.FFmpeg" "FFmpeg" }
if (-not (Has "ffmpeg")) {
    $found = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Recurse -Filter ffmpeg.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($found) {
        $bin = $found.DirectoryName
        Add-Content -Path (Join-Path $Root ".env") -Value "FFMPEG_PATH=$bin\ffmpeg.exe`nFFPROBE_PATH=$bin\ffprobe.exe" -ErrorAction SilentlyContinue
        $env:Path = "$bin;$env:Path"
    } else { throw "FFmpeg não encontrado após a instalação." }
}
Ok ((ffmpeg -version | Select-Object -First 1))

# ---------------------------------------------------------------- Ollama
Step "Ollama (IA local) + modelo $LlmModel"
$ollama = (Get-Command ollama -ErrorAction SilentlyContinue).Source
if (-not $ollama) {
    Winget-Install "Ollama.Ollama" "Ollama"
    $ollama = (Get-Command ollama -ErrorAction SilentlyContinue).Source
    if (-not $ollama) { $ollama = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe" }
}
if (Test-Path $ollama) {
    # garante que o serviço está rodando
    try { Invoke-WebRequest -UseBasicParsing "http://localhost:11434/api/tags" -TimeoutSec 3 | Out-Null }
    catch { Start-Process -FilePath $ollama -ArgumentList "serve" -WindowStyle Hidden; Start-Sleep 5 }
    Write-Host "    Baixando o modelo $LlmModel (~4,7 GB, só na primeira vez)..."
    & $ollama pull $LlmModel | Out-Host
    Ok "Ollama pronto"
} else {
    Warn "Ollama não pôde ser instalado. O bot funciona sem ele (com avaliação mais simples e sem tradução)."
}

# ---------------------------------------------------------------- venv
Step "Ambiente Python do projeto (.venv)"
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    & $PyExe @PyArgs -m venv .venv
}
$vpy = Join-Path $Root ".venv\Scripts\python.exe"
& $vpy -m pip install --upgrade pip --quiet
& $vpy -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "Falha ao instalar as dependências Python." }
Ok "Dependências instaladas"

# ---------------------------------------------------------------- GPU NVIDIA
Step "GPU"
if (Has "nvidia-smi") {
    $gpu = (nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>$null | Select-Object -First 1)
    Ok "NVIDIA detectada: $gpu"
    Write-Host "    Instalando bibliotecas CUDA para o Whisper..."
    & $vpy -m pip install nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*"
} else {
    Warn "Sem GPU NVIDIA: o Whisper vai rodar na CPU (modelo 'small'). Funciona, só é mais lento."
}

# ---------------------------------------------------------------- .env
Step "Configuração"
if (-not (Test-Path ".env")) { Copy-Item ".env.example" ".env" }
elseif (-not (Select-String -Path ".env" -Pattern "TELEGRAM_BOT_TOKEN" -Quiet)) {
    Get-Content ".env.example" | Add-Content ".env"
}
Ok "Arquivo .env pronto (coloque o token do Telegram nele)"

# ---------------------------------------------------------------- Whisper
Step "Baixando o modelo do Whisper (primeira vez)"
& $vpy -c "from app.core.logging_setup import setup_logging; setup_logging(); from app.processing.transcribe import Transcriber; Transcriber().load()"
if ($LASTEXITCODE -ne 0) { Warn "Não consegui baixar agora; ele será baixado no primeiro uso." }

Step "Verificação final"
& $vpy -m app verificar

Write-Host "`nInstalação concluída!" -ForegroundColor Green
Write-Host "1) Abra o arquivo .env e coloque o TELEGRAM_BOT_TOKEN (crie o bot no @BotFather)."
Write-Host "2) Em config\settings.yaml, coloque os streamers autorizados."
Write-Host "3) Dê dois cliques em iniciar.bat.`n"
