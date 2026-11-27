import time

import pytest

from app.ai import boundaries, dedup, signals
from app.capture.chat import parse_privmsg
from app.core import db, ffmpeg_utils
from app.core.config import cfg, coerce
from app.editing import layouts, render
from app.translation.subtitles import TimeMap, build_cues


def test_timemap():
    tm = TimeMap([(0, 10), (12, 20)])
    assert tm(5) == 5 and tm(11) == 10 and tm(13) == 11 and tm.total == 18


def test_keep_intervals():
    k = render.keep_intervals(30, [(10, 14), (20, 20.5)], 1.5)
    assert k == [(0.0, 10.25), (13.75, 30.0)]


def test_cues_translated_and_words():
    s = [{"start": 0, "end": 2, "text": "oh my god no way", "words": [
        {"start": 0, "end": .4, "word": " oh"}, {"start": .5, "end": .9, "word": " my"},
        {"start": 1, "end": 1.4, "word": " god"}, {"start": 1.5, "end": 1.7, "word": " no"},
        {"start": 1.8, "end": 2, "word": " way"}]}]
    c1 = build_cues(s, None, 3)
    assert [c.text for c in c1] == ["oh my god", "no way"]
    c2 = build_cues(s, ["meu deus, não acredito"], 3)
    assert c2[0].start == 0 and c2[-1].end <= 2.01


def test_boundaries_snap_to_sentences():
    tr = [{"start": 40, "end": 48, "text": "a", "words": []}, {"start": 50, "end": 61, "text": "b", "words": []},
          {"start": 62, "end": 80, "text": "c", "words": []}]
    s, e = boundaries.choose(60, 30, tr, 200)
    assert s <= 50 and 25 <= e - s <= 34 and s < 58 < e


def test_dedup():
    a = {"start_s": 0, "end_s": 30, "transcript": "x", "score": 80}
    b = {"start_s": 10, "end_s": 40, "transcript": "y", "score": 70}
    c = {"start_s": 100, "end_s": 130, "transcript": "z", "score": 60}
    assert [x["score"] for x in dedup.select([a, b, c], [])] == [80, 60]


def test_chat():
    assert parse_privmsg(":user!user@user.tmi.twitch.tv PRIVMSG #canal :KEKW KEKW") == ("user", "KEKW KEKW")
    assert signals.chat_reaction_score("KEKW KEKW clip it") > 3 - 0.1


def test_config_coerce(env):
    assert coerce("cortes.duracoes_ativas", "30, 60") == [30, 60]
    assert coerce("telegram.envio_automatico", "não") is False
    with pytest.raises(ValueError):
        coerce("cortes.duracoes_ativas", "5")
    cfg.set("ia.nota_minima", "75")
    assert cfg.get("ia.nota_minima") == 75
    assert cfg.is_authorized("Exemplo_Streamer")


@pytest.mark.parametrize("layout,streamer", [
    ("facecam_game", {"cam": [0.75, 0.70, 0.22, 0.27], "game_focus_x": 0.45}),
    ("facecam_game", {"cam": [0.02, 0.05, 0.2, 0.25], "game_fit": "inteiro"}),
    ("center_crop", {}),
    ("fit_blur", {}),
])
def test_layouts_render(tmp_path, layout, streamer):
    lay = layouts.build(layout, 1920, 1080, 1080, 1920, streamer, 30, 1.12, 1.0)
    out = tmp_path / "o.mp4"
    ffmpeg_utils.run(["-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=30:d=2",
                      "-filter_complex", "[0:v]null[vin];" + lay.filter, "-map", "[vlay]",
                      "-c:v", "libx264", "-preset", "ultrafast", "-y", str(out)], timeout=120)
    info = ffmpeg_utils.media_info(out)
    assert (info["width"], info["height"]) == (1080, 1920)
    assert 0.05 < lay.sub_pos < 0.95


def test_recorder_streamlink_pipeline(env, monkeypatch):
    """Grava uma 'live' falsa (FFmpeg gerando MPEG-TS), para e confere os segmentos."""
    from app.capture.manager import CaptureManager
    from app.capture.recorder import Recorder
    cfg.set("chat.ativo", False)
    monkeypatch.setattr(cfg, "get", (lambda orig: (lambda k, d=None: 4 if k == "captura.duracao_segmento"
                                                   else orig(k, d)))(cfg.get))
    fake = [ffmpeg_utils.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-re",
            "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30", "-f", "lavfi", "-i", "sine=f=300:sample_rate=48000",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-c:a", "aac", "-f", "mpegts", "pipe:1"]
    monkeypatch.setattr(Recorder, "_streamlink_cmd", lambda self: fake)
    m = CaptureManager()
    m.start("exemplo_streamer")
    time.sleep(13)
    st = m.status()
    assert st["estado"] == "gravando"
    m.stop()
    segs = db.q("SELECT * FROM segments ORDER BY idx")
    assert len(segs) >= 3
    total = sum(s["duration_s"] for s in segs)
    assert 10 <= total <= 16
    # linha do tempo contínua
    for a, b in zip(segs, segs[1:]):
        assert abs(a["start_s"] + a["duration_s"] - b["start_s"]) < 0.2
    assert db.q1("SELECT status FROM sessions")["status"] == "finalizada"


def test_crash_recovery(env):
    """Programa caiu no meio da live: arquivos fora da lista são recuperados ao reabrir."""
    from app.capture import segments
    from app.capture.manager import CaptureManager
    cfg.set("chat.ativo", False)
    sdir = env / "data" / "sessions" / "x"
    sdir.mkdir(parents=True)
    sid = db.insert("sessions", channel="exemplo_streamer", mode="streamlink", status="gravando",
                    started_at=time.time() - 9 * 3600, dir=str(sdir))
    rid = db.insert("runs", session_id=sid, wall_start=time.time() - 9 * 3600, offset_s=0, first_index=0)
    ffmpeg_utils.run(["-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=10.5", "-c:v", "libx264", "-g", "30",
                      *segments.segment_args(sdir, rid, 0, 3)], timeout=60)
    (sdir / f"run_{rid}.csv").unlink()            # simula queda antes de a lista ser escrita
    CaptureManager().recover_on_startup()
    segs = db.q("SELECT * FROM segments WHERE session_id=? ORDER BY idx", sid)
    assert len(segs) >= 3
    for a, b in zip(segs, segs[1:]):
        assert abs(a["start_s"] + a["duration_s"] - b["start_s"]) < 0.1
    assert db.q1("SELECT status FROM sessions WHERE id=?", sid)["status"] == "finalizada"
