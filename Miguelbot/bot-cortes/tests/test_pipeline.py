"""Teste ponta a ponta com um vídeo sintético (sem Whisper/Ollama reais)."""
import json
import subprocess
import time

from app.capture import segments
from app.core import db, ffmpeg_utils
from app.core.config import cfg
from app.pipeline import Pipeline


class FakeTranscriber:
    """Finge o Whisper: frases em inglês com tempos por palavra."""
    def transcribe(self, wav, language=None):
        segs = []
        t = 1.0
        lines = ["so we are just walking around here", "looking for loot in this building",
                 "wait what is that", "oh my god no way bro", "let's go that was insane",
                 "chat did you see that", "okay okay calm down", "back to the game now"]
        dur = 60.0
        i = 0
        while t < dur - 4:
            text = lines[i % len(lines)]
            words, wt = [], t
            for w in text.split():
                words.append({"start": round(wt, 2), "end": round(wt + 0.3, 2), "word": " " + w})
                wt += 0.35
            segs.append({"start": t, "end": round(wt, 2), "text": text, "words": words})
            t = wt + 1.5
            i += 1
        return {"language": "en", "language_prob": 0.99, "segments": segs}


def make_source(path, seconds=130):
    # vídeo 1920x1080 com troca de cena aos 70s, grito (volume alto) aos 70–73s e silêncio 20–25s
    vid = (f"testsrc2=s=1920x1080:r=30:d=70[a];smptebars=s=1920x1080:r=30:d={seconds - 70}[b];"
           "[a][b]concat=n=2:v=1:a=0[v]")
    aud = (f"sine=f=220:d={seconds}:sample_rate=48000,volume=0.5,"
           "volume='if(between(t,70,73),12,if(between(t,20,25),0,1))':eval=frame[aout]")
    ffmpeg_utils.run(["-f", "lavfi", "-i", "nullsrc", "-filter_complex", f"{vid};{aud}",
                      "-map", "[v]", "-map", "[aout]", "-c:v", "libx264", "-preset", "ultrafast",
                      "-g", "60", "-c:a", "aac", "-t", str(seconds), "-y", str(path)], timeout=300)


def test_end_to_end(env):
    src = env / "fonte.mp4"
    make_source(src)
    sid = db.insert("sessions", channel="exemplo_streamer", mode="streamlink", status="gravando",
                    started_at=time.time(), dir=str(env / "data" / "sessions" / "s1"))
    sdir = env / "data" / "sessions" / "s1"
    sdir.mkdir(parents=True)
    run_id = db.insert("runs", session_id=sid, wall_start=time.time(), offset_s=0, first_index=0)
    run = db.q1("SELECT * FROM runs WHERE id=?", run_id)
    # mesmo muxer de segmentos usado na gravação real
    ffmpeg_utils.run(["-i", str(src), "-map", "0", "-c", "copy",
                      *segments.segment_args(sdir, run_id, 0, 60)], timeout=120)
    assert segments.poll_csv(sid, run, sdir) == 3
    db.update("sessions", sid, status="finalizada")

    cfg.set("cortes.duracoes_ativas", [30])
    cfg.set("ia.nota_minima", 20)
    p = Pipeline(transcriber=FakeTranscriber())
    for _ in range(40):
        if not p.step():
            break
    segs = db.q("SELECT status FROM segments WHERE session_id=?", sid)
    assert all(s["status"] == "analisado" for s in segs), segs
    clips = db.q("SELECT * FROM clips WHERE session_id=?", sid)
    print(json.dumps([{k: c[k] for k in ("peak_s", "start_s", "end_s", "score", "status", "category",
                                          "error")} for c in clips], indent=1, ensure_ascii=False))
    ready = [c for c in clips if c["status"] == "pronto"]
    assert ready, "nenhum corte pronto"
    # o grito aos 70s deve ser o momento escolhido
    assert any(60 <= c["peak_s"] <= 78 for c in ready)
    for c in ready:
        info = ffmpeg_utils.media_info(c["path"])
        assert (info["width"], info["height"]) == (1080, 1920)
        assert info["has_audio"]
        assert 20 <= info["duration"] <= 34
        srt = c["path"].replace(".mp4", ".srt")
        assert open(srt, encoding="utf-8").read().strip()
