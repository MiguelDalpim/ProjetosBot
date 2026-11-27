# ✂️ Bot de Cortes Automáticos com IA (Twitch → Shorts/Reels/TikTok → Telegram)

Este bot grava lives da Twitch, usa IA local para achar os melhores momentos, edita cortes verticais
em 9:16 com legendas em português e envia tudo para o seu Telegram.

Tudo roda **no seu PC com Windows**. As ferramentas são gratuitas e não há nenhum serviço pago obrigatório.

> **Importante:** grave somente streamers que autorizaram a gravação e a reutilização do conteúdo. O bot só grava
> canais que estão na lista `streamers_autorizados`.

---

## 1. Instalação (uma vez)

1. Extraia a pasta do projeto em um lugar fixo. Por exemplo: `C:\BotCortes`.
2. Dê dois cliques em **`instalar.bat`**. Ele instala e configura sozinho:
   - Python 3.11, FFmpeg e Ollama (via `winget`);
   - o modelo de IA `qwen2.5:7b` (cerca de 4,7 GB);
   - as dependências Python, numa pasta isolada `.venv`;
   - as bibliotecas CUDA, se houver uma placa NVIDIA (o Whisper fica muito mais rápido);
   - o modelo do Whisper.
3. Crie o bot do Telegram:
   - No Telegram, abra o **@BotFather**, envie `/newbot` e escolha um nome.
   - Copie o token que ele devolver e cole em `TELEGRAM_BOT_TOKEN=` no arquivo **`.env`**.
4. Abra o arquivo **`config\settings.yaml`** e coloque os canais autorizados:
   ```yaml
   streamers_autorizados:
     - nomedocanal
   ```
5. Dê dois cliques em **`iniciar.bat`**. O painel abre no navegador.
6. No Telegram, mande `/start` para o seu bot. Ele responde com o seu **chat_id**. Coloque esse número em
   `TELEGRAM_CHAT_ID=` no `.env`, feche o programa e abra de novo.

Para conferir se está tudo certo, use **`verificar.bat`**.

## 2. Uso

| Onde | Como |
|---|---|
| Painel (http://127.0.0.1:8765) | Digite o canal e clique em **Iniciar captura** |
| Telegram | `/gravar nomedocanal` |

- Se o canal estiver offline, o bot espera e começa a gravar **assim que a live abrir**.
- Se a live cair, ele tenta reconectar. Se a live não voltar em 10 minutos, a sessão é encerrada.
- Os cortes chegam no Telegram conforme ficam prontos, **durante a live**, com cerca de 5 a 10 minutos de atraso.
- Para testar sem live, arraste um vídeo já gravado (VOD autorizado) para cima de **`processar_video.bat`**.

### Comandos do Telegram

| Comando | O que faz |
|---|---|
| `/start` | Mostra a ajuda (ou o seu chat_id, na primeira vez) |
| `/gravar canal` | Inicia a captura |
| `/parar` | Encerra a captura (os últimos trechos ainda são processados) |
| `/status` | Gravação, contagens, IA, Whisper |
| `/cortes` | Últimos cortes produzidos |
| `/enviar 12` | Reenvia o corte nº 12 |
| `/config` | Mostra as preferências |
| `/config duracao 30,60` · `/config nota 70` · `/config auto não` | Altera as preferências |
| `/autorizar canal` | Adiciona um streamer autorizado |

Cada corte chega com o streamer, a duração, a nota, a categoria, o **motivo da escolha**, uma descrição e os botões
✅ Aprovar e ❌ Descartar.

### Layout do vídeo (por streamer)

Na aba **Layout do vídeo** do painel:

- **Tela inteira + fundo desfocado** (padrão): não corta nada. É o mais seguro para jogos com HUD.
- **Recorte central**: ideal para Just Chatting.
- **Facecam em cima + jogo embaixo**: clique em *Carregar prévia* e arraste sobre a imagem para marcar a câmera.
  - Opção *Preencher*: o jogo ocupa a parte de baixo inteira (corta as laterais).
  - Opção *Inteiro*: o jogo aparece sem cortes, com um fundo desfocado.

## 3. Como funciona

```
 Streamlink ──► FFmpeg (segmentos de 5 min, .ts)      IRC da Twitch (chat)
        │                    │                                │
        ▼                    ▼                                ▼
  ┌───────────────────── SQLite (fila + estado) ──────────────────────┐
  │ segmento: gravado → processando → transcrito → analisando → analisado
  │ corte:    candidato → renderizando → pronto → enviado
  └───────────────────────────────────────────────────────────────────┘
        │ Pipeline (uma tarefa pesada por vez)
        ├─ Processamento: áudio 16 kHz + quadros 160x90 (FFmpeg) → volume, grito, movimento, troca de cena
        ├─ Whisper (faster-whisper): transcrição + idioma + tempo por palavra
        ├─ IA: picos de áudio/chat/fala/visual → LLM local avalia (nota, categoria, motivo, início/fim)
        ├─ Cortes: bordas em começo/fim de frase, sem repetições, 30/45/60 s
        ├─ Tradução (LLM) + legendas .ass + layout 9:16 + zoom + remoção de silêncios
        └─ Validação (ffprobe) → só então "pronto"
                │
     Barramento de eventos ──► Telegram (envio + comandos) · Painel (WebSocket)
```

**Nota de cada momento (0–100):** é uma soma ponderada de quatro sinais, com pesos ajustáveis em `ia.pesos`:

| Sinal | Peso | O que mede |
|---|---|---|
| Áudio | 25% | Picos de volume e gritos, comparados ao **padrão daquele streamer** |
| Chat | 25% | Explosão de mensagens e reações (KEKW, LUL, Pog, "clip it"...) |
| Fala | 35% | Nota dada pelo LLM depois de ler a transcrição e o chat |
| Visual | 15% | Movimento e troca de cena |

Sem Ollama, a fala é avaliada por heurística (risadas, exclamações, expressões fortes) e não há tradução.

**Resistência a falhas:**
- Os segmentos `.ts` continuam legíveis mesmo se o PC desligar.
- Ao reabrir, o bot registra os arquivos órfãos, retoma o processamento e volta a gravar a mesma sessão.
- Nada é enviado antes de o ffprobe validar o vídeo.
- Os arquivos brutos de sessões já processadas são apagados depois de 24 h (`armazenamento.manter_segmentos_horas`).

## 4. Estrutura

```
app/
  core/          config, banco (SQLite), eventos, logs, FFmpeg
  capture/       gravador (Streamlink/tela), segmentos, chat, gerente
  processing/    sinais de áudio/vídeo, Whisper
  ai/            sinais, LLM (Ollama), avaliação, bordas dos cortes, deduplicação
  translation/   tradução e legendas
  editing/       layouts 9:16, renderização e validação
  telegram_bot/  API do Telegram e comandos
  dashboard/     painel web (Starlette + WebSocket)
  pipeline.py    worker que liga tudo
  main.py        entrada / linha de comando
config/settings.yaml   todas as preferências
data/                  sessões gravadas, cortes (data/clips) e banco
logs/                  bot.log e erros.log (rotação diária)
tests/                 testes automáticos (pytest)
```

## 5. Desempenho (PC com 32 GB de RAM)

| Situação | Whisper | Comportamento |
|---|---|---|
| GPU NVIDIA (6 GB ou mais) | `large-v3-turbo` na GPU | Acompanha a live com folga |
| Sem GPU NVIDIA | `small` na CPU (int8) | Acompanha a live na maioria das CPUs de 6 núcleos ou mais |

- Usa metade dos núcleos da CPU para o Whisper, para não travar o PC.
- Usa o encoder de vídeo da GPU (NVENC/QuickSync/AMF) quando houver.
- A gravação via Streamlink **não reencoda**, por isso quase não gasta CPU.
- Uma hora de live em 1080p60 ocupa cerca de 3 a 4 GB em disco.
- Se a CPU ficar pesada, defina `transcricao.modelo: base` ou `ia.modelo_llm: qwen2.5:3b`.

## 6. Problemas comuns

| Sintoma | Solução |
|---|---|
| "não está em streamers_autorizados" | Adicione o canal no `settings.yaml`, no painel ou com `/autorizar` |
| IA indisponível | Abra o Ollama (ícone na bandeja) ou rode `ollama pull qwen2.5:7b` |
| Vídeo maior que 50 MB no Telegram | Reduza `edicao.bitrate_max_mbps` (o bot já calcula para caber em 48 MB) |
| Legendas sem acento ou com fonte errada | Troque `legendas.fonte` por outra instalada (ex.: "Segoe UI Black") |
| Anúncios gravados no corte | Coloque `TWITCH_OAUTH_TOKEN` no `.env`, se você for inscrito ou Turbo |
| Captura de tela sem som | Rode `python -m app dispositivos` e configure `captura.tela.dispositivo_audio` |

Todos os erros ficam em `logs\erros.log`.

## 7. Modo captura de tela (opcional)

Mude `captura.modo` para `tela` no painel. Esse modo grava a tela (ou uma janela, pelo título) com FFmpeg
`gdigrab`, mais o áudio de um dispositivo DirectShow ("Mixagem estéreo" ou `virtual-audio-capturer`). Ele não lê o
chat. O Streamlink continua sendo a opção recomendada.

## 8. Testes

```
.venv\Scripts\python -m pytest -q
```

Os testes cobrem:
- gravação com uma "live" sintética, segmentação e linha do tempo contínua;
- pipeline completo (análise, corte, layouts, legendas e validação);
- bot do Telegram contra um servidor falso.
