"""Regression tests for defects found in independent review (each reproduced before the fix)."""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import numpy as np  # noqa: E402

from clipper.analyze import _smooth, analyze  # noqa: E402
from clipper.chat import normalize_chat  # noqa: E402
from clipper.cli import main  # noqa: E402
from clipper.common import glossary, media_info, save_json, save_yaml, style  # noqa: E402
from clipper.render import render_clip  # noqa: E402
from clipper.subs import auto_lines, dw, wrap  # noqa: E402
from clipper.timeline import Mapper, keep_ranges  # noqa: E402


def _ff(*args):
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args], check=True)


def _vod(path, dur, audio="sine=f=330", fps=30):
    a = ["-f", "lavfi", "-i", f"{audio}:d={dur}"] if audio else []
    _ff("-f", "lavfi", "-i", f"testsrc2=s=1280x720:r={fps}:d={dur}", *a,
        "-c:v", "libx264", "-preset", "ultrafast", *(["-c:a", "aac"] if audio else []), "-shortest", path)


def test_render_picks_video_not_info_json():
    wd = tempfile.mkdtemp()
    _vod(os.path.join(wd, "source.mp4"), 20)
    open(os.path.join(wd, "source.info.json"), "w").write("{}")
    open(os.path.join(wd, "source.live_chat.json"), "w").write("")
    r = render_clip(wd, {"id": "a", "format": "short", "start": 2, "end": 18, "trim_silence": False, "subs": []},
                    style(), glossary(), os.path.join(wd, "out", "a.mp4"), [])
    assert media_info(r["out"])["height"] == 1920


def test_bgm_offset_and_switch_at_peak():
    wd = tempfile.mkdtemp()
    _vod(os.path.join(wd, "source.mp4"), 20, audio=None)
    a, b = os.path.join(wd, "calm.wav"), os.path.join(wd, "hype.wav")
    # A short first track that has to loop: its timestamps restart at every loop, which once let
    # it keep playing under the second track (two BGMs at once).
    _ff("-f", "lavfi", "-i", "sine=f=440:d=4", a)
    _ff("-f", "lavfi", "-i", "sine=f=880:d=30", b)
    r = render_clip(wd, {"id": "e", "format": "short", "start": 1, "end": 17, "trim_silence": False, "subs": [],
                         "bgm": a, "bgm_offset": 2, "bgm_switch": {"at": 10, "bgm": b, "offset": 3}},
                    style(), glossary(), os.path.join(wd, "out", "e.mp4"), [])
    info = media_info(r["out"])
    assert info["has_audio"] and abs(info["duration"] - 16) < 0.5
    import numpy as np
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", r["out"], "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
                         capture_output=True).stdout
    x = np.frombuffer(pcm, np.float32)

    def level(t, hz):
        spec = np.abs(np.fft.rfft(x[int(t * 8000):int(t * 8000) + 8000]))
        return spec[hz - 10:hz + 10].max()
    assert level(5, 440) > 10 * level(5, 880)      # before the switch: only the first track
    assert level(12, 880) > 10 * level(12, 440)    # after it (output 9 s): only the second


def test_variety_effects_and_bgm_rest():
    """Zoom styles, flash, shout/whisper telops, SE from the list (key / cat) and a BGM rest span."""
    wd = tempfile.mkdtemp()
    _vod(os.path.join(wd, "source.mp4"), 20, audio=None)
    a = os.path.join(wd, "calm.wav")
    _ff("-f", "lavfi", "-i", "sine=f=440:d=30", a)
    clip = {"id": "v", "format": "short", "start": 1, "end": 15, "trim_silence": False, "bgm": a,
            "bgm_rest": [[6, 10]], "flash": [3], "auto_se": True,
            "zoom": [{"at": 2, "style": "shake", "focus": [0.3, 0.4]}, {"at": 11, "style": "push", "dur": 2}],
            "se": [{"at": 4, "cat": "fail"}, {"at": 12, "key": "success_correct1"}],
            "subs": [{"text": "やばい", "start": 2, "end": 3, "emph": True, "tone": "shout"},
                     {"text": "こごえ", "start": 4, "end": 5, "tone": "whisper"}]}
    r = render_clip(wd, clip, style(), glossary(), os.path.join(wd, "out", "v.mp4"), [])
    info = media_info(r["out"])
    assert info["has_audio"] and abs(info["duration"] - 14) < 0.5
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", r["out"], "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
                         capture_output=True).stdout
    x = np.frombuffer(pcm, np.float32)

    def level(t, hz=440):
        spec = np.abs(np.fft.rfft(x[int(t * 8000):int(t * 8000) + 4000]))
        return spec[hz // 2 - 10:hz // 2 + 10].max()
    assert level(1.0) > 20 * level(7.0)    # BGM rests over output 5..9 s
    assert level(11.5) > 20 * level(7.0)   # and comes back after


def test_short_outro_appended():
    from clipper.render import add_outro
    wd = tempfile.mkdtemp()
    _vod(os.path.join(wd, "source.mp4"), 12)
    card = os.path.join(wd, "card.mp4")
    _ff("-f", "lavfi", "-i", "color=c=purple:s=540x960:r=30:d=3", "-f", "lavfi", "-i", "sine=f=660:d=3", "-shortest", card)
    r = render_clip(wd, {"id": "o", "format": "short", "start": 1, "end": 9, "trim_silence": False, "subs": []},
                    style(), glossary(), os.path.join(wd, "out", "o.mp4"), [])
    d0 = r["duration"]
    add_outro(r["out"], r, card, r["out"], style())
    info = media_info(r["out"])
    assert abs(info["duration"] - (d0 + 3)) < 0.3 and abs(r["duration"] - info["duration"]) < 0.2, (d0, info, r)
    assert info["width"] == 1080 and info["height"] == 1920


def test_bgm_spot_then_back_to_base():
    """bgm_spots: the spot song plays for `dur`, the base fades out under it and comes back after."""
    wd = tempfile.mkdtemp()
    _vod(os.path.join(wd, "source.mp4"), 20, audio=None)
    a, b = os.path.join(wd, "base.wav"), os.path.join(wd, "spot.wav")
    _ff("-f", "lavfi", "-i", "sine=f=440:d=30", a)
    _ff("-f", "lavfi", "-i", "sine=f=880:d=30", b)
    r = render_clip(wd, {"id": "s", "format": "short", "start": 1, "end": 15, "trim_silence": False, "subs": [],
                         "auto_se": False, "bgm": a, "bgm_spots": [{"at": 6, "bgm": b, "dur": 4}]},
                    style(), glossary(), os.path.join(wd, "out", "s.mp4"), [])
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", r["out"], "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
                         capture_output=True).stdout
    x = np.frombuffer(pcm, np.float32)

    def level(t, hz):
        spec = np.abs(np.fft.rfft(x[int(t * 8000):int(t * 8000) + 4000]))
        return spec[hz // 2 - 10:hz // 2 + 10].max()
    assert level(2, 440) > 10 * level(2, 880)      # base only
    assert level(7, 880) > 10 * level(7, 440)      # the spot (output 5..9 s), base faded out
    assert level(11.5, 440) > 10 * level(11.5, 880)  # back to the base


def test_bgm_gaps_mode_rests_through_talk():
    """bgm_mode: gaps — the BGM is silent through a long run of talk and plays in the gap after it."""
    wd = tempfile.mkdtemp()
    _vod(os.path.join(wd, "source.mp4"), 22, audio=None)
    a = os.path.join(wd, "base.wav")
    _ff("-f", "lavfi", "-i", "sine=f=440:d=30", a)
    subs = [{"start": 1 + 1.5 * k, "end": 2.2 + 1.5 * k, "text": f"せりふ{k}"} for k in range(8)]   # 1..12.7 s
    r = render_clip(wd, {"id": "g", "format": "short", "start": 0, "end": 20, "trim_silence": False, "subs": subs,
                         "auto_se": False, "bgm": a, "bgm_mode": "gaps", "tail_trim": False, "lead_trim": False,
                         "game_music": "off"},
                    style(), glossary(), os.path.join(wd, "out", "g.mp4"), [])
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", r["out"], "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
                         capture_output=True).stdout
    x = np.frombuffer(pcm, np.float32)

    def rms(t):
        return float(np.sqrt(np.mean(x[int(t * 8000):int(t * 8000) + 4000] ** 2)))
    assert rms(16.5) > 8 * rms(7.0)   # talk (output ~1..12.7 s): rested; after it: the BGM is back


def test_silent_and_no_audio_sources_render():
    wd = tempfile.mkdtemp()
    _vod(os.path.join(wd, "source.mp4"), 20, audio=None)
    r = render_clip(wd, {"id": "b", "format": "short", "start": 1, "end": 17, "trim_silence": False, "subs": []},
                    style(), glossary(), os.path.join(wd, "out", "b.mp4"), [])
    assert media_info(r["out"])["has_audio"]


def test_short_vod_analyze_and_edge_highlight():
    assert len(_smooth(np.zeros(31), 60)) == 31
    wd = tempfile.mkdtemp()
    src = os.path.join(wd, "source.mp4")
    # flat quiet audio with a loud burst at t=10..12 near the start
    _vod(src, 90, audio="aevalsrc='0.02*sin(2*PI*300*t)+0.4*between(t,10,12)*sin(2*PI*300*t)'")
    out = analyze(wd, src, 90, style(), glossary())
    assert abs(out["candidates"][0]["peak"] - 11) <= 4, out["candidates"][0]
    wd2 = tempfile.mkdtemp()
    _vod(os.path.join(wd2, "source.mp4"), 30)
    analyze(wd2, os.path.join(wd2, "source.mp4"), 30, style(), glossary())


def test_grid_segments_keep_av_sync():
    wd = tempfile.mkdtemp()
    _vod(os.path.join(wd, "source.mp4"), 200)
    segs = [[100 + i, 100.6 + i] for i in range(80)]
    r = render_clip(wd, {"id": "c", "format": "short", "start": 100, "end": 180, "segments": segs, "subs": []},
                    style(), glossary(), os.path.join(wd, "out", "c.mp4"), [])
    p = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                        "stream=nb_read_frames", "-of", "csv=p=0", r["out"]], capture_output=True, text=True)
    frames = int(p.stdout.strip())
    assert abs(frames / r["fps"] - r["duration"]) < 0.1, (frames, r["duration"])


def test_apostrophe_in_paths():
    base = tempfile.mkdtemp(prefix="O'Brien, [x] ")
    wd = os.path.join(base, "work's")
    os.makedirs(wd)
    _vod(os.path.join(wd, "source.mp4"), 12)
    r = render_clip(wd, {"id": "d", "format": "short", "start": 1, "end": 11, "trim_silence": False,
                         "hook": "テスト", "subs": [{"start": 2, "end": 5, "text": "字幕"}]},
                    style(), glossary(), os.path.join(wd, "out", "d.mp4"), [])
    assert os.path.exists(r["out"]) and os.path.exists(r["ass"])


def test_twitch_chat_with_long_header():
    d = {"FileInfo": {"Version": 1}, "video": {"description": "x" * 5000},
         "comments": [{"content_offset_seconds": 3.5, "message": {"body": "LUL"}}]}
    p = os.path.join(tempfile.mkdtemp(), "c.json")
    json.dump(d, open(p, "w"), indent=2)
    assert normalize_chat(p) == [{"t": 3.5, "text": "LUL"}]


def test_subtitle_edges():
    assert wrap("あ\nい\nう", 11, 2) == ["あ", "いう"]
    ws = [{"start": i * .2, "end": i * .2 + .18, "word": c} for i, c in enumerate("これはいけるかもしれない。")]
    assert all(len(l["text"]) > 2 for l in auto_lines(ws, 0, 10, 11, {"replace": {}}))
    assert all(dw(r) <= 11 for r in wrap("ThisIsAVeryLongEnglishWordWithoutSpaces", 11, 2)[:1])
    # a line one or two characters too wide stays one row rather than splitting a compound (リア|充)
    assert wrap("リア充なんだよな", 7, 2) == ["リア充なんだよな"]


def test_segments_sorted_and_validated():
    r = keep_ranges({"start": 0, "end": 20, "segments": [[10, 12], [0, 2], [1, 3]]}, [], {})
    assert r == [[0.0, 3.0], [10.0, 12.0]]
    assert Mapper(r).to_out_clamped(1) == 1.0
    try:
        keep_ranges({"id": "x", "start": 0, "end": 5, "segments": [[8, 9]]}, [], {})
        raise AssertionError("empty segments accepted")
    except ValueError:
        pass


def test_cli_rejects_bad_pick_and_empty_qc():
    wd = tempfile.mkdtemp()
    save_json(os.path.join(wd, "candidates.json"), {"candidates": [{"short": {"start": 0, "end": 5},
                                                                    "long": {"start": 0, "end": 5}, "peak": 2}]})
    for argv in (["draft", wd, "--pick", "3"], ["qc", wd]):
        save_yaml(os.path.join(wd, "clips.yaml"), {"clips": []})
        try:
            main(argv)
            raise AssertionError(f"{argv} should fail")
        except SystemExit as e:
            assert e.code not in (0, None), argv


def test_align_script_times_proofread_lines():
    # Whisper JA tokens straddle words (「いいねーう」「ちやっちまえ」); proofread lines get char timings,
    # a repeated phrase does not pull the match ahead, notes are timed by neighbours, no overlaps.
    from clipper.subs import align_script
    toks = ["いいねーう", "ちやっちまえ、", "戦力バブリタイム", "戦力バブリタイムは", "私の", "全", "力バブリタイムって", "何すんの?"]
    words, t = [], 0.0
    for tk in toks:
        words.append({"start": t, "end": t + 1.0, "word": tk})
        t += 1.5
    script = ["いいねー", "うちやっちまえ", "全力バブリタイム", "（ゲーム音声）", "全力バブリタイムは私の", "*全力バブリタイムって何すんの？"]
    lines, warn = align_script(words, 0, t, script)
    assert not [w for w in warn if w.startswith("未一致")], warn
    assert [ln["text"] for ln in lines][1] == "うちやっちまえ"
    assert lines[2]["start"] < 4.6, lines[2]          # first 戦力バブリタイム, not the later 全力
    assert lines[5].get("emph") and lines[5]["start"] > 7.4, lines[5]  # the 全 token at 7.5 s
    for a, b in zip(lines, lines[1:]):
        assert a["end"] <= b["start"] + 1e-6, (a, b)


def test_cut_silences_removes_dead_air_inside_word_spans():
    from clipper.timeline import cut_silences
    # One stretched token kept 4204-4208 although only silence was there.
    out = cut_silences([[4199.0, 4212.0]], [(4204.6, 3.4), (4210.0, 0.6)], keep=[])
    assert out == [[4199.0, 4204.8], [4207.8, 4212.0]], out
    # A forced keep (silent game-over screen) is never cut.
    assert cut_silences([[10.0, 30.0]], [(15.0, 5.0)], keep=[(14.0, 21.0)]) == [[10.0, 30.0]]


def test_keep_ranges_survive_silence_trim():
    # A silent game-over screen between two lines must stay when listed in `keep`.
    tl = style()["timeline"]
    words = [{"start": 10.0, "end": 11.0, "word": "a"}, {"start": 30.0, "end": 31.0, "word": "b"}]
    clip = {"start": 9, "end": 32, "trim_silence": True}
    base = keep_ranges(clip, words, tl)
    assert not any(a <= 20 <= b for a, b in base), base
    kept = keep_ranges(dict(clip, keep=[[18, 24]]), words, tl)
    assert any(a <= 18 and 24 <= b for a, b in kept), kept
    assert not any(a <= 15 <= b for a, b in kept), kept


def test_transcript_loops_and_prompt_echo_removed():
    # A 3 h stream came back with "きた" x200 and the prompt sentence echoed as speech.
    from clipper.transcribe import clean_transcript
    words = [{"start": i * 0.2, "end": i * 0.2 + 0.2, "word": "きた"} for i in range(200)]
    words += [{"start": 50 + i * 0.2, "end": 50.2 + i * 0.2, "word": w} for i, w in enumerate(["やば", "い", "あった", "。"])]
    words += [{"start": 60 + i, "end": 60.5 + i, "word": w} for i, w in enumerate(["後半", "は", "Call", " of", " Duty", "。"])]
    segs = [{"start": 0, "end": 40, "text": "きた" * 200}, {"start": 50, "end": 51, "text": "やばいあった。"},
            {"start": 60, "end": 66, "text": "後半はCall of Duty。後半はCall of Duty。"}]
    s2, w2, dropped = clean_transcript(segs, words, "ろあろああの配信。後半はCall of Duty。")
    assert [w["word"] for w in w2] == ["きた"] * 4 + ["やば", "い", "あった", "。"], [w["word"] for w in w2]
    assert len(s2) == 2 and s2[0]["text"] == "きた" * 4 and dropped == 196 + 6
    # Real short repeats survive.
    short = [{"start": i, "end": i + 1, "word": "やばい"} for i in range(3)]
    assert len(clean_transcript([], short, None)[1]) == 3


def test_review_findings_transcript_and_align():
    # Independent review of the local-run commit; each case reproduced before the fix.
    from clipper.transcribe import clean_transcript, collapse_loops
    from clipper.subs import align_script
    prompt = "雀魂、役満、国士無双、テンパイ、おばあちゃん"
    # 1. A shouted single term is speech, not a prompt echo.
    segs = [{"start": 0, "end": 1, "text": "国士無双！"}, {"start": 2, "end": 3, "text": "おばあちゃん！"}]
    words = [{"start": 0, "end": 1, "word": "国士無双！"}, {"start": 2, "end": 3, "word": "おばあちゃん！"}]
    s2, w2, _ = clean_transcript(segs, words, prompt)
    assert len(s2) == 2 and len(w2) == 2
    # 2. A real chant keeps its time span after collapsing.
    chant = [{"start": 10 + i * 0.4, "end": 10.3 + i * 0.4, "word": "きた"} for i in range(8)]
    kept = collapse_loops(chant)
    assert len(kept) == 4 and kept[-1]["end"] == chant[-1]["end"]
    # 9. Digits never collapse.
    s3, _, _ = clean_transcript([{"start": 0, "end": 1, "text": "賞金100000円"}], [], None)
    assert s3[0]["text"] == "賞金100000円"
    # 3. A line missing from the transcript does not steal letters from later lines.
    toks = [("おはよう", 0), ("ちょっとまって", 4), ("いやいやいや", 7), ("ばか", 9)]
    ws = [{"start": t, "end": t + 1.5, "word": w} for w, t in toks]
    lines, warn = align_script(ws, 0, 12, ["おはよう", "やばいやばい", "ちょっとまって", "いやいやいや", "ばか"])
    by = {ln["text"]: ln for ln in lines}
    assert 3.8 <= by["ちょっとまって"]["start"] <= 4.1, by["ちょっとまって"]
    assert by["いやいやいや"]["end"] - by["いやいやいや"]["start"] >= 0.7
    assert any("やばいやばい" in w for w in warn), warn
    # 4. Consecutive notes share the gap and never push the next spoken line late.
    ws = [{"start": 0, "end": 1.0, "word": "おはようございます"}, {"start": 3.0, "end": 4.0, "word": "それでは始めます"}]
    lines, _ = align_script(ws, 0, 5, ["おはようございます", "（BGM）", "(英語音声)", "それでは始めます"])
    assert all(b["end"] - b["start"] > 0.3 for b in lines[1:3]), lines
    assert 2.9 <= lines[3]["start"] <= 3.0, lines[3]
    # Katakana telop vs hiragana ASR, and a line after long unscripted talk.
    ws = [{"start": 0, "end": 1, "word": "あ、きも、きも"}]
    ws += [{"start": 2 + i, "end": 2.8 + i, "word": "なになになにぐろいしぬしぬ"} for i in range(10)]
    ws += [{"start": 20, "end": 22, "word": "ゾンビモードだったね"}]
    lines, warn = align_script(ws, 0, 23, ["キモ！キモ！", "*ゾンビモード\nだったね"])
    assert not warn and lines[0]["start"] < 1 and lines[1]["start"] >= 19.9, (lines, warn)
    # An exact line after an unscripted (dropped) stretch that also contains the next line's
    # common words is still a match.
    ws = [{"start": 0, "end": 1, "word": "だから暴力振ってんだ"},
          {"start": 2, "end": 8, "word": "このネタやばいやばいやばい一生使うから食べ"},
          {"start": 8, "end": 10, "word": "ちゃうよ食べちゃうよ"}, {"start": 10, "end": 12, "word": "やばいやばいやばい"}]
    lines, warn = align_script(ws, 0, 12, ["だから暴力振ってんだ", "食べちゃうよ、食べちゃうよ", "やばいやばいやばい"])
    assert not warn and lines[2]["start"] >= 9.9, (lines, warn)
    # Kanji variant: the telop's 詰んだ against the ASR's 積んだ.
    lines, warn = align_script([{"start": 0, "end": 2, "word": "積んだ!積んだ!積んだ!"}], 0, 3, ["詰んだ！詰んだ！詰んだ！"])
    assert not warn and lines[0]["start"] < 0.5, (lines, warn)


def test_telops_never_lead_the_voice():
    # Whisper word starts run early; a telop starting in silence moves to the speech onset.
    from clipper.subs import align_script
    ws = [{"start": 1.0, "end": 3.0, "word": "こんにちは"}, {"start": 4.0, "end": 6.0, "word": "さようなら"}]
    speech = [(1.6, 2.9), (4.5, 5.9)]
    lines, _ = align_script(ws, 0, 7, ["こんにちは", "さようなら"], speech)
    assert lines[0]["start"] == 1.6 and lines[1]["start"] == 4.5, lines
    assert lines[0]["end"] <= lines[1]["start"]
    # Already inside speech: unchanged (no 0.05 s lead either).
    lines, _ = align_script(ws, 0, 7, ["こんにちは"], [(0.5, 3.0)])
    assert lines[0]["start"] == 1.0, lines


def test_progress_page():
    from clipper.progress import Progress, current
    d = tempfile.mkdtemp()
    p = Progress(d, "テスト", [("align", "時刻合わせ", 10), ("r:c01", "書き出し c01", 30)])
    assert current() is p
    p.start("align"); p.done("align"); p.start("r:c01"); p.set_frac("r:c01", 0.5)
    data = json.load(open(os.path.join(d, "progress.json"), encoding="utf-8"))
    assert 0.5 < data["overall"] < 0.7 and data["steps"][1]["state"] == "run", data
    page = open(os.path.join(d, "progress.html"), encoding="utf-8").read()
    assert "実行中" in page and "http-equiv='refresh'" in page
    p.finish(True, "全クリップ合格")
    page = open(os.path.join(d, "progress.html"), encoding="utf-8").read()
    assert "完了" in page and "refresh" not in page and current() is None


def test_review_findings_ranges():
    from clipper.timeline import cut_silences
    tl = style()["timeline"]
    # 5. A keep that only touches a long silence does not save all of it.
    out = cut_silences([[0.0, 60.0]], [(23.5, 30.0)], keep=[(18.0, 24.0)])
    assert any(a <= 20 <= b for a, b in out) and not any(a <= 40 <= b for a, b in out), out
    # drop: a line that must not air is removed, the rest stays.
    from clipper.timeline import drop_ranges
    assert drop_ranges([[0.0, 30.0], [40.0, 50.0]], [[10, 20], [45, 60]]) == [[0.0, 10.0], [20.0, 30.0], [40.0, 45.0]]
    # 8. No transcript words + keep: the whole clip stays.
    assert keep_ranges({"start": 0, "end": 60, "keep": [[18, 24]]}, [], tl) == [[0.0, 60.0]]


def test_speaker_card_for_named_partner():
    """A named partner with a bank icon gets a card; in long format their line moves top-left beside it.
    The host gets no card. Uses a temporary voice bank."""
    from clipper import voicebank as vb
    from PIL import Image
    wd = tempfile.mkdtemp()
    old = vb.BANK
    vb.BANK = os.path.join(wd, "voices")
    try:
        os.makedirs(vb.BANK)
        icon = os.path.join(wd, "p.png")
        Image.new("RGB", (64, 64), (200, 30, 60)).save(icon)
        save_yaml(os.path.join(vb.BANK, "bank.yaml"), {"相方": {"icon": icon, "color": "#E0364B"}, "主": {"icon": icon}})
        _vod(os.path.join(wd, "source.mp4"), 12)
        subs = [{"start": 1.0, "end": 3.0, "text": "主のせりふ", "speaker": "主"},
                {"start": 4.0, "end": 6.0, "text": "相方のせりふ", "speaker": "相方"}]
        for fmt in ("long", "short"):
            out = os.path.join(wd, "out", f"{fmt}.mp4")
            render_clip(wd, {"id": fmt, "format": fmt, "start": 0, "end": 10, "trim_silence": False, "host": "主",
                             "tail_trim": False, "lead_trim": False, "subs": subs},
                        style(), glossary(), out, [])
            ass = open(os.path.splitext(out)[0] + ".ass", encoding="utf-8-sig").read()
            partner = [l for l in ass.splitlines() if "相方のせりふ" in l]
            host = [l for l in ass.splitlines() if "主のせりふ" in l]
            assert partner and host
            assert all("\\an7" in l for l in partner) == (fmt == "long")
            assert not any("\\an7" in l for l in host)
            assert "4B36E0" in "".join(partner)   # the partner's bank colour (ASS is BGR)
        from clipper.render import card_speakers
        assert list(card_speakers({"host": "主", "subs": subs})) == ["相方"]
    finally:
        vb.BANK = old


def test_solo_stream_unifies_speakers():
    from clipper.cli import unify_solo
    spec = {"package": {"solo": True}, "clips": [{"subs": [
        {"text": "a", "speaker": "相手"}, {"text": "b", "speaker": "読み上げ"},
        {"text": "c", "speaker": "相手", "_forced": True}, {"text": "d", "speaker": "配信者"}]}]}
    assert unify_solo(spec) == 1
    assert [ln["speaker"] for ln in spec["clips"][0]["subs"]] == ["配信者", "読み上げ", "相手", "配信者"]


def test_auto_subs_never_cross_a_cut():
    # 2026-12-06: a long cut mid-sentence showed words from the removed part (subtitle_sync 87%).
    from clipper.render import build_clip_lines
    words = [{"start": i * 0.5, "end": i * 0.5 + 0.45, "word": ch} for i, ch in enumerate("あいうえおかきくけこさしすせそたちつてと")]
    clip = {"start": 0.0, "end": 10.0, "segments": [[0.0, 2.0], [6.0, 8.0]]}
    lines = build_clip_lines(clip, words, {"replace": {}}, {"long": {"subs": {"max_chars_per_line": 20}}}, "long")
    text = "".join(ln["text"] for ln in lines)
    assert text == "あいうえ" + "すせそた", text
    assert all(0.0 <= ln["start"] < 2.0 or 6.0 <= ln["start"] < 8.0 for ln in lines), lines


def test_auto_subs_never_split_a_word():
    # 2026-12-06 owner: 「皆さんこん／にちは」「確／かにえ」「中／指」 all over an auto-subtitled long video.
    # Whisper gives sub-word tokens; subtitles must be packed from whole phrases.
    from clipper.subs import auto_lines, wrap, _breaks
    if not _breaks("皆さんこんにちは") or 3 not in _breaks("皆さんこんにちは"):
        return   # BudouX not installed: the heuristic fallback is covered by older tests
    toks = ["皆さんこん", "にちは今日", "は中", "指を立て", "ますが中", "指は立てません確", "かに"]
    words, t = [], 0.0
    for tk in toks:
        words.append({"start": t, "end": t + 0.1 * len(tk), "word": tk})
        t += 0.1 * len(tk) + 0.02
    lines = auto_lines(words, 0.0, t + 1, 8, {"replace": {}})
    for a, b in zip(lines, lines[1:]):
        assert not (a["text"].endswith("こん") and b["text"].startswith("にち")), lines
        assert not (a["text"].endswith("中") and b["text"].startswith("指")), lines
        assert not (a["text"].endswith("確") and b["text"].startswith("か")), lines
    assert "".join(l["text"] for l in lines) == "".join(toks), lines
    assert wrap("立体感があるのよねめっちゃいいんだよねこれで", 12, 2)[1][:1] != "れ"


def test_qc_flags_rows_starting_mid_word():
    from clipper.subs import _cuts_phrase
    assert _cuts_phrase("皆さんこん", "にちは")
    assert not _cuts_phrase("一方的に蹂躙", "できるって")



def test_pause_never_cuts_before_small_tsu_or_n():
    # Whisper sometimes leaves a pause inside a word (クソドヤ⏸っちゃった, おも⏸んない). A line must
    # never start with っ/ん/ゃ…: those characters cannot begin a word.
    from clipper.subs import auto_lines
    ws = [{"word": "マジでクソドヤ", "start": 0.0, "end": 1.0}, {"word": "っちゃった最近", "start": 1.8, "end": 2.6},
          {"word": "おも", "start": 4.0, "end": 4.3}, {"word": "んない話するやつ", "start": 5.0, "end": 6.0}]
    lines = auto_lines(ws, 0, 7, 16, {"replace": {}})
    assert not any(l["text"][:1] in "っんゃゅょー" for l in lines), lines
    assert "".join(l["text"] for l in lines) == "マジでクソドヤっちゃった最近おもんない話するやつ", lines


def test_segment_head_drops_word_tail():
    # A cut that lands inside a word leaves its tail (っちゃった) at the head of the segment, with no
    # word before it to join: it is dropped, like half a word at the edge.
    from clipper.subs import auto_lines
    ws = [{"word": "っちゃった", "start": 0.0, "end": 0.5}, {"word": "最近の話なんやけど", "start": 0.9, "end": 2.0}]
    lines = auto_lines(ws, 0, 3, 16, {"replace": {}})
    assert lines and not any(l["text"][:1] in "っんゃゅょー" for l in lines), lines
    assert "最近の話なんやけど" in "".join(l["text"] for l in lines), lines

def test_pause_inside_kanji_word_never_cuts():
    # 2026-12-06 月赴ゐぶき c06l: Whisper put 0.45 s inside 地元 and 2.3 s inside 阪神; the subtitles
    # read 「…なんとなく地」「元愛っちゅうやつですか阪」「神なんか優勝したん?」.
    from clipper.subs import auto_lines
    ws = [{"word": "なんとなく", "start": 0.0, "end": 0.6}, {"word": "地", "start": 0.6, "end": 1.6},
          {"word": "元愛っちゅうやつですか", "start": 2.05, "end": 3.0}, {"word": "阪", "start": 3.0, "end": 3.9},
          {"word": "神なんか優勝したん?", "start": 6.2, "end": 7.4}]
    lines = auto_lines(ws, 0, 8, 20, {"replace": {}})
    texts = [l["text"] for l in lines]
    joined = "|".join(texts)
    assert "地|元" not in joined and "阪|神" not in joined, texts
    assert not any(t.endswith(("地", "阪")) for t in texts), texts


def test_quotative_tte_stays_with_the_line_before():
    # 2026-12-06 うらめ c04l: 「食べてたかな?うん。」「っていうぐらい。」— a line started with っ.
    from clipper.subs import auto_lines
    ws = [{"word": c, "start": round(i * 0.15, 2), "end": round(i * 0.15 + 0.15, 2)}
          for i, c in enumerate("食べてたかな?うん。っていうぐらい。もういらない")]
    lines = auto_lines(ws, 0, 10, 20, {"replace": {}})
    assert not any(l["text"][:1] in "っんゃゅょー" for l in lines), lines


def test_long_hiragana_run_never_overflows_a_row():
    # 2026-12-07 c05l: BudouX gave one 30-char phrase; after an early split the rest + next word
    # was kept without re-checking, and a 24-char row failed QC.
    from clipper.subs import auto_lines, dw, wrap
    t = "ねお疲れ様です乾杯いただきますかーうめいやまあなんかさなんかね"
    ws = [{"word": c, "start": round(i * 0.4, 2), "end": round(i * 0.4 + 0.4, 2)} for i, c in enumerate(t)]
    lines = auto_lines(ws, 0, 20, 20, {"replace": {}})
    assert "".join(l["text"] for l in lines) == t, lines
    assert all(dw(r) <= 20 for l in lines for r in wrap(l["text"], 20, 2)), lines


def test_full_body_art_goes_bust_up():
    # 2026-12-07 owner: a talk thumbnail without the streamer, text over her face, was rejected.
    # Official full-body art is cut to head-and-chest; the icon crop sits on the head.
    from PIL import Image, ImageDraw
    from clipper.thumb import _bust, _face_box, _is_full_body
    art = Image.new("RGBA", (300, 1000), (0, 0, 0, 0))
    d = ImageDraw.Draw(art)
    d.rectangle([150, 0, 270, 120], fill=(120, 20, 40, 255))        # hat on top, as in real 立ち絵
    d.ellipse([160, 110, 260, 250], fill=(255, 220, 200, 255))     # face, right of centre
    d.rectangle([60, 180, 290, 990], fill=(40, 40, 60, 255))       # body + coat
    assert _is_full_body(art)[0]
    b = _bust(art)
    assert b.height < 0.5 * 1000 and b.width == 231, b.size
    x0, y0, x1, y1 = _face_box(art)
    assert x1 - x0 == y1 - y0 and y0 < 180 < y1 and x0 < 210 < x1, (x0, y0, x1, y1)
    sq = Image.new("RGBA", (400, 400), (255, 0, 0, 255))
    assert not _is_full_body(sq)[0] and _bust(sq) is sq


def test_kana_words_never_split_by_budoux():
    # 2026-12-07 c06l: BudouX cut なんと|なく and おば|あちゃん, so a row read 「なく地元愛…」.
    from clipper.subs import _breaks, wrap
    t = "阪神とオリックスぐらいかななんとなく地元愛っちゅうやつですか"
    rows = wrap(t, 20, 2)
    assert "".join(rows) == t and not any(r.startswith("なく") for r in rows), rows
    s = "あの徘徊してるおばあちゃんと同じような感じ"
    assert not any(s[:i].endswith("おば") for i in _breaks(s)), _breaks(s)



def test_bgm_rests_chain_volume_filters():
    # 120 rest windows in one volume expression made ffmpeg fail with "Cannot allocate memory"
    # (2026-12-06 c05l). The product is split over chained volume filters of at most REST_TERMS terms.
    from clipper.render import REST_TERMS, rest_volume_chain
    rests = [(i * 10.0, i * 10.0 + 4.0) for i in range(40)]
    chain, out = rest_volume_chain(rests, "bgmX")
    assert len(chain) == -(-40 // REST_TERMS) > 1, chain
    labels = ["bgmX"] + [f"bgmR{k}" for k in range(len(chain))]
    for k, f in enumerate(chain):
        assert f.startswith(f"[{labels[k]}]volume='") and f.endswith(f":eval=frame[{labels[k + 1]}]"), f
        assert f.count("clip(min(") <= REST_TERMS
    assert sum(f.count("clip(min(") for f in chain) == 40 and out == labels[-1]
    assert rest_volume_chain([], "bgmX") == ([], "bgmX")


def test_segment_edge_inside_word_stops_build():
    # 2026-12-07: c06l started a scene at できるか|も (first telop 「も、頑張れば…」) and c04l ended one
    # at ほんと|に. preflight stops the build and points to the nearest sentence/clause boundary.
    from clipper.timeline import edge_problems, splits_word
    def ws(*items):
        return [{"start": a, "end": b, "word": w} for a, b, w in items]
    words = ws((10.0, 10.5, "でき"), (10.5, 10.6, "る"), (10.6, 10.7, "か"), (10.7, 10.85, "も、"),
               (10.9, 11.2, "頑張れ"), (11.2, 11.3, "ば"), (11.3, 11.6, "ごめ"), (11.6, 11.7, "ん"),
               (12.5, 12.9, "ですけど"), (12.9, 13.2, "ただ"), (13.2, 13.5, "まあ"))
    probs = edge_problems(words, [[10.65, 11.62]])
    assert [p[0] for p in probs] == [10.65, 11.62], probs      # か|も and ごめ|ん
    assert probs[0][3] == 10.88, probs                         # just after 「も、」
    assert edge_problems(words, [[10.88, 12.95]]) == []        # after 、 / at ですけど|ただ
    # a 28 s ASR token over gunfire (1127 c08l 9095) is not running speech
    gun = ws((100.0, 100.3, "もう"), (100.3, 100.5, "1"), (100.5, 100.7, "た"), (100.7, 128.6, "た"),
             (128.7, 129.0, "キユフィ"), (129.0, 129.2, "さん"))
    assert edge_problems(gun, [[110.0, 129.3]]) == [], edge_problems(gun, [[110.0, 129.3]])
    assert splits_word("ごめ", "んウバさん")                     # っ/ん start: caught even without janome
    from clipper.timeline import _tokenizer
    if _tokenizer() is not None:
        assert splits_word("言うはずないと思", "って、パッて")
        assert splits_word("ご飯食べ", "たのに。いや")
        assert not splits_word("あんまりないんですけど", "ただまあ地域的に")
        assert not splits_word("ハイジャックじゃん", "OKなになに")


def test_segment_edge_inside_word_across_asr_pause():
    # 2026-12-07: the ASR put a 1.1 s pause inside あなた (nekuro c05l 2033.4|2034.5) and 0.5 s inside
    # やりましょう (ibuki c01l 691.63); the gap-only rule let both edges through, the telop split the word.
    from clipper.timeline import edge_problems, splits_morpheme, _tokenizer
    if _tokenizer() is None:
        return
    def ws(*items):
        return [{"start": a, "end": b, "word": w} for a, b, w in items]
    anata = ws((1.8, 2.0, "思った"), (2.0, 2.3, "けど"), (2.3, 3.2, "あ"), (4.3, 4.5, "なた"),
               (4.5, 4.7, "どう"), (4.7, 4.9, "だった"))
    assert [p[0] for p in edge_problems(anata, [[0.0, 3.4]])] == [3.4]
    yari = ws((0.2, 0.5, "という"), (0.5, 0.8, "所存"), (0.8, 1.0, "で"), (1.0, 1.3, "ござ"), (1.3, 1.5, "る"), (1.5, 2.3, "や"), (2.8, 2.9, "り"), (2.9, 3.3, "ましょう"))
    assert [p[0] for p in edge_problems(yari, [[0.0, 2.6]])] == [2.6]
    assert edge_problems(yari, [[0.0, 1.52]]) == []                 # after ござる
    # a long pause is a real stop, and a particle after a pause is how people talk
    late = ws((1.0, 1.3, "けど"), (1.3, 1.6, "あ"), (3.5, 3.7, "なた"))
    assert edge_problems(late, [[0.0, 2.5]]) == []
    assert not splits_morpheme("俺", "の背中")
    assert splits_morpheme("ござるや", "りましょう")
    # a stretched ending (かな…あ, 1107 c06l 467.0) and janome's unknown kana runs are not words
    assert not splits_morpheme("選べるんじゃないかな", "あ、お金のマー")
    assert not splits_morpheme("好きでしょってそう", "なんだえ、待ってやば")
    # the suggested boundary must itself pass (0926 c01s: 「福 0.6 s 井」 was offered and failed again)
    fukui = ws((0.0, 0.3, "福"), (0.3, 0.5, "井、"), (0.7, 0.9, "ダ"), (0.9, 1.0, "メ"), (1.0, 1.3, "か"),
               (1.3, 2.3, "福"), (2.9, 3.3, "井、"), (3.6, 4.2, "まあ"))
    probs = edge_problems(fukui, [[0.0, 2.5]])
    assert probs and probs[0][3] is not None and edge_problems(fukui, [[0.0, probs[0][3]]]) == [], probs


def test_game_fades_are_a_warning_but_long_black_still_fails():
    # 1105 c05l: CoD respawn fades of ~0.75 s are in the source; a render gap is longer
    from clipper.qc import check
    st = style()
    d = tempfile.mkdtemp()
    v = os.path.join(d, "v.mp4")
    W, H = st["long"]["size"]
    _ff("-f", "lavfi", "-i", f"testsrc2=s={W}x{H}:r=30:d=3", "-f", "lavfi", "-i", f"color=c=black:s={W}x{H}:r=30:d=0.75",
        "-f", "lavfi", "-i", f"testsrc2=s={W}x{H}:r=30:d=3", "-f", "lavfi", "-i", "sine=f=330:d=6.75",
        "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]", "-map", "[v]", "-map", "3:a",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", v)
    def get(r, name):
        return [c for c in r["checks"] if c["name"] == name]
    r = check(v, "long", st)
    assert not get(r, "black_frames")[0]["ok"]
    r = check(v, "long", st, fade_ok=1.0)
    assert get(r, "black_frames")[0]["ok"] and get(r, "game_fades")[0]["hard"] is False
    r = check(v, "long", st, fade_ok=0.5)
    assert not get(r, "black_frames")[0]["ok"]


def test_telop_tones_filler_face_and_numbers():
    # owner 12/7: よいしょ・ふぅ are not content (small, faint); punch lines get the impact face;
    # 60キル・3万円 stand out inside an ordinary line. telop_tones: false keeps the old look (A/B control).
    from clipper.subs import build_ass, is_filler
    assert is_filler("よいしょ") and is_filler("ふぅ…") and is_filler("えーと") and is_filler("んー")
    assert not is_filler("え！？") and not is_filler("よし") and not is_filler("あのね") and not is_filler("上手い")
    # a drawn-out vowel is surprise, not a breath: keep it at full size
    assert not is_filler("えーーー") and not is_filler("はぁ〜〜") and not is_filler("うーーん")
    st = style()
    lines = [{"start": 0.0, "end": 1.0, "text": "よいしょ", "filler": True, "speaker": "配信者"},
             {"start": 1.0, "end": 2.0, "text": "来月は3万円です", "speaker": "配信者"},
             {"start": 2.0, "end": 3.0, "text": "うち1丁前すぎだろ", "emph": True}]
    on = [l for l in build_ass("short", st, {}, lines, 4.0, "letterbox").splitlines() if "SubInner" in l and l.startswith("Dialogue")]
    off = [l for l in build_ass("short", st, {"telop_tones": False}, lines, 4.0, "letterbox").splitlines()
           if "SubInner" in l and l.startswith("Dialogue")]
    assert "\\fscx66" in on[0] and "\\alpha&H50&" in on[0]
    assert "}3万円{" in on[1] and "}3万円{" not in off[1]
    assert "\\fnDela Gothic One" in on[2] and "\\fn" not in off[2]
    assert "\\fscx66" not in off[0]

def test_cover_headline_with_split_quotes_fits_the_frame():
    # 『ああ、／鶏の餌ね』: each line keeps one bracket, which is drawn, so it must be measured too
    from clipper.common import style
    from clipper.thumb import _fit, _text_layer, design
    dz = design(style(), "t:c01s", None, None, "caption")
    for lines in (["『ああ、", "鶏の餌ね』"], ["『ヒラメを", "喰いに行きます』"]):
        f, size = _fit(dz, lines, 1080 - 60, int(1920 * 0.27), 270)
        for ln in lines:
            layer, pad = _text_layer(ln, f, size, dz)
            assert layer.width - 2 * pad <= 1020, (ln, size, layer.width - 2 * pad)


def test_late_original_moves_earlier_only_when_ctc_agrees():
    # 1018 c04l 2026-12-08: in game noise the original estimate was 0.4-0.8 s LATE; W and CTC both
    # pointed earlier (QC heard 「ーいとしとれー突っ切る」 under 「ちょーいと失礼…」).
    from clipper.align_ctc import combine_timing
    def mk():
        return [{"start": 10.7, "end": 12.0, "text": "ちょーいと失礼"}, {"start": 14.0, "end": 15.0, "text": "次"}]
    lines = mk()
    combine_timing(lines, [(10.16, 11.5), None], [(10.54, 11.6), None], None, 0.0, 20.0)
    assert lines[0]["start"] == 10.16, lines[0]                    # W + CTC agree → earlier
    lines = mk()   # the speech detector misses the soft onset under game noise: no snap back
    combine_timing(lines, [(10.16, 11.5), None], [(10.54, 11.6), None], [(10.6, 13.0), (14.0, 15.0)], 0.0, 20.0)
    assert lines[0]["start"] == 10.16, lines[0]
    lines = mk()
    combine_timing(lines, [(10.16, 11.5), None], [None, None], None, 0.0, 20.0)
    assert lines[0]["start"] == 10.7, lines[0]                     # W alone may be stretched early → keep
    lines = mk()
    combine_timing(lines, [(10.16, 11.5), None], [(11.6, 12.0), None], None, 0.0, 20.0)
    assert lines[0]["start"] == 10.7, lines[0]                     # CTC far after W → disagree → keep


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("OK", name)

