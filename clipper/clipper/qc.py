"""Automated quality gate for a rendered clip, plus a contact sheet for visual review."""
import os
import re

from .common import media_info, need, run
from .subs import GLYPH, dw, is_note, rw


def _parse_intervals(err, kind):
    out = []
    if kind == "black":
        for m in re.finditer(r"black_start:([\d.]+) black_end:([\d.]+) black_duration:([\d.]+)", err):
            out.append((float(m.group(1)), float(m.group(3))))
    elif kind == "silence":
        for m in re.finditer(r"silence_end: ([\d.]+) \| silence_duration: ([\d.]+)", err):
            out.append((float(m.group(1)) - float(m.group(2)), float(m.group(2))))
    elif kind == "freeze":
        starts = [float(x) for x in re.findall(r"freeze_start: ([\d.]+)", err)]
        durs = [float(x) for x in re.findall(r"freeze_duration: ([\d.]+)", err)]
        out = list(zip(starts, durs))
    return out


def _ts(x):
    h, m, s = x.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


_KAKASI = None


_REPEAT = re.compile(r"(.{2,6}?)\1+")


def _norm(t, read=True):
    """Compare by sound, not spelling: punctuation dropped, kanji read as hiragana (read=True)
    and katakana folded to hiragana (ASR writes 「お前」「ヤバイ」 for the telop's 「おまえ」「やばい」).
    Immediate repeats collapse to one (「やばい」×4 vs ×3 heard is not a timing error)."""
    global _KAKASI
    if read:
        try:   # read kanji BEFORE dropping punctuation: 「お前、食べる」 joined becomes おぜんしょく…
            if _KAKASI is None:
                import pykakasi
                _KAKASI = pykakasi.kakasi()
            t = "".join(x["hira"] for x in _KAKASI.convert(t))
        except ImportError:
            pass
    t = re.sub(r"[\s、。！？!?…「」『』（）()・,.~〜ー]", "", t)
    t = "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in t)
    return _REPEAT.sub(r"\1", t)


def _cover(text, heard):
    """Share of the telop's sounds found in what was heard; the reading converter can misread
    run-together ASR text, so the better of 'read' and 'as written' counts."""
    import difflib
    best = 0.0
    for read in (True, False):
        t, h = _norm(text, read), _norm(heard, read)
        if t:
            sm = difflib.SequenceMatcher(None, t, h)
            best = max(best, sum(x.size for x in sm.get_matching_blocks()) / len(t))
    return best


def asr_sync(path, ass_path, model="medium"):
    """Re-transcribe the finished video and check every subtitle against what is actually heard.

    Returns (score, bad): score is the share of subtitles whose characters are mostly heard
    inside their own window (±0.4 s)."""
    import subprocess
    import difflib
    import numpy as np
    from .transcribe import _cuda_dll_paths
    _cuda_dll_paths()  # Windows: pip's cuBLAS/cuDNN DLLs are not on the loader path otherwise
    from faster_whisper import WhisperModel
    p = subprocess.run([need("ffmpeg"), "-loglevel", "error", "-i", path, "-ac", "1", "-ar", "16000",
                        "-f", "f32le", "-"], stdout=subprocess.PIPE, check=True)
    audio = np.frombuffer(p.stdout, dtype=np.float32)
    try:
        import ctranslate2
        dev = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
    except Exception:
        dev = "cpu"
    m = WhisperModel(model, device=dev, compute_type="float16" if dev == "cuda" else "int8")
    segs, _ = m.transcribe(audio, language="ja", word_timestamps=True, vad_filter=True,
                           condition_on_previous_text=False)
    words = [w for s in segs for w in (s.words or [])]
    events = []
    for line in open(ass_path, encoding="utf-8-sig"):
        if line.startswith("Dialogue: 2,") and ",SubInner," in line:
            f = line.split(",")
            body = re.sub(r"\{[^}]*\}", "", line.rstrip("\n").split(",", 9)[9]).replace("\\N", "")
            events.append((_ts(f[1]), _ts(f[2]), body.strip()))
    ok, bad, checked = 0, [], 0
    for a, b, text in events:
        heard = "".join(w.word for w in words if a - 0.6 <= (w.start + w.end) / 2 <= b + 0.6)
        if not _norm(text) or is_note(text):
            continue  # （…） is a translation of game/English audio, not a transcript of speech
        checked += 1
        cover = _cover(text, heard)
        if cover >= 0.6:
            ok += 1
        else:
            bad.append({"at": round(a, 2), "sub": text, "heard": heard, "cover": round(cover, 2)})
    return (ok / checked if checked else 1.0), bad


_FACE_FILES = {}


def _face(st, family, size):
    """PIL font at the size libass really draws `family` at: libass scales a face so ascent + descent
    equal the ASS size, i.e. em = size * unitsPerEm / (winAscent + winDescent)."""
    from PIL import ImageFont
    from .common import fonts_dir
    if not _FACE_FILES:
        from fontTools.ttLib import TTFont
        d = fonts_dir(st)
        for f in os.listdir(d):
            if f.lower().endswith((".ttf", ".otf")):
                try:
                    t = TTFont(os.path.join(d, f), lazy=True)
                    name = t["name"].getDebugName(1)
                    o = t["OS/2"]
                    _FACE_FILES[name] = (os.path.join(d, f), t["head"].unitsPerEm / (o.usWinAscent + o.usWinDescent))
                except Exception:
                    pass
    path, ratio = _FACE_FILES.get(family) or _FACE_FILES.get(st["font_telop"]) or next(iter(_FACE_FILES.values()))
    return ImageFont.truetype(path, max(1, round(size * ratio)))


def _caption_frame_checks(txt, fmt, st, W, add):
    """Owner 2026-12-08 (long videos: captions too big, too long, off the frame, too fast).
    caption_width: every caption row's drawn width (real font metrics, largest \\fscx, outline) stays
    inside the frame, and for long videos inside 80 % of it. caption_pace (long only): a caption is on
    screen 1.0 s or more and asks at most 9 characters a second; more than 10 % of lines over is a fail."""
    styles = {}
    for m in re.finditer(r"^Style: ([^,]+),([^,]+),(\d+),(?:[^,]*,){13}(\d+)", txt, re.M):
        styles[m.group(1)] = (m.group(2), int(m.group(3)), int(m.group(4)))
    limit = W * (0.80 if fmt == "long" else 1.0)
    over, off, pace, n = [], [], [], 0
    for m in re.finditer(r"^Dialogue: \d+,([^,]+),([^,]+),(SubOuter|Eyecatch),[^,]*,\d+,\d+,\d+,[^,]*,(.*)$", txt, re.M):
        a, b, sty, body = m.groups()
        if "\\p1" in body or sty not in styles:
            continue
        family, size, outline = styles[sty]
        tags = "".join(re.findall(r"\{([^}]*)\}", body))
        fn = re.findall(r"\\fn([^\\}]+)", tags)
        sc = [int(v) for v in re.findall(r"\\fscx(\d+)", tags)]
        bo = re.findall(r"\\bord(\d+)", tags)
        text = re.sub(r"\{[^}]*\}", "", body)
        rows = [r for r in text.split("\\N") if r]
        if not rows:
            continue
        ft = _face(st, fn[-1] if fn else family, size)
        w = max(ft.getlength(r) for r in rows) * (max(sc) / 100 if sc else 1.0) + 2 * int(bo[-1] if bo else outline)
        label = f"{a[2:]}『{text.replace(chr(92) + 'N', '')[:12]}』{w:.0f}px"
        if w > W:
            off.append(label)
        elif w > limit:
            over.append(label)
        if sty == "SubOuter":
            n += 1
            d = _ts(b) - _ts(a)
            chars = len(re.sub(r"\s", "", text.replace("\\N", "")))
            if d < 1.0 or chars / max(d, 0.01) > 9.0:
                pace.append(f"{a[2:]}『{text.replace(chr(92) + 'N', '')[:10]}』{d:.1f}秒{chars}字")
    # caption_icon (owner 2026-12-10): a caption must not cover a speaker's round icon at all
    # (「文字で隠れた配信者とそのリスナーに失礼」). subs.py writes each icon as a `Comment: …,Card,…,x y size`
    # line; the caption box is its drawn width × rows × font size at its largest scale.
    cards = [(_ts(a), _ts(b), *map(int, v.split())) for a, b, v in
             re.findall(r"^Comment: \d+,([^,]+),([^,]+),Card,[^,]*,\d+,\d+,\d+,[^,]*,(.*)$", txt, re.M)]
    hits = []
    if cards:
        for m in re.finditer(r"^Dialogue: \d+,([^,]+),([^,]+),SubOuter,[^,]*,\d+,\d+,\d+,[^,]*,(.*)$", txt, re.M):
            a, b, body = _ts(m.group(1)), _ts(m.group(2)), m.group(3)
            family, size, outline = styles["SubOuter"]
            tags = "".join(re.findall(r"\{([^}]*)\}", body))
            pm = re.search(r"\\an(\d)\\pos\((-?\d+),(-?\d+)\)", tags)
            text = re.sub(r"\{[^}]*\}", "", body)
            rows = [r for r in text.split("\\N") if r]
            if not pm or not rows:
                continue
            an, px, py = int(pm.group(1)), int(pm.group(2)), int(pm.group(3))
            k = max([int(v) for v in re.findall(r"\\fscx(\d+)", tags)] or [100]) / 100
            fn = re.findall(r"\\fn([^\\}]+)", tags)
            ft = _face(st, fn[-1] if fn else family, size)
            w = max(ft.getlength(r) for r in rows) * k + 2 * outline
            h = len(rows) * size * k
            x0 = px - w / 2 if an in (2, 5, 8) else px if an in (1, 4, 7) else px - w
            y0 = py - h if an in (1, 2, 3) else py - h / 2 if an in (4, 5, 6) else py
            for ca, cb, cx, cy, cs in cards:
                if a < cb and ca < b and x0 < cx + cs and cx < x0 + w and y0 < cy + cs and cy < y0 + h:
                    hits.append(f"{m.group(1)[2:]}『{text.replace(chr(92) + 'N', '')[:10]}』")
                    break
        add("caption_icon", not hits, f"字幕が丸アイコンに重なる {len(hits)}行 {hits[:3]}")
    lim_txt = f"画面幅の80%＝{limit:.0f}px" if fmt == "long" else f"画面幅 {W}px"
    add("caption_width", not off and not over,
        f"画面からはみ出す {len(off)}行・{lim_txt}を超える {len(over)}行 {(off + over)[:3]}")
    if fmt == "long" and n:
        add("caption_pace", len(pace) <= n * 0.10,
            f"速すぎる字幕 {len(pace)}/{n}行（1.0秒未満か毎秒9字超。1割まで） {pace[:3]}")


def check(path, fmt, st, ass_path=None, sheet_path=None, asr_model=None, opening=0.0, fade_ok=0.0):
    """opening: seconds of channel intro/teaser at the start (its designed fades are not defects).
    fade_ok: black spans up to this long are the game's own fades (respawn, loading), a warning only."""
    q, cfg = st["qc"], st[fmt]
    info = media_info(path)
    res = {"file": path, "format": fmt, "checks": [], "pass": True}

    def add(name, ok, detail, hard=True):
        res["checks"].append({"name": name, "ok": bool(ok), "detail": detail, "hard": hard})
        if hard and not ok:
            res["pass"] = False

    W, H = cfg["size"]
    add("resolution", (info["width"], info["height"]) == (W, H), f"{info['width']}x{info['height']}（期待 {W}x{H}）")
    add("codec", info["vcodec"] == "h264" and info["acodec"] == "aac", f"{info['vcodec']}/{info['acodec']}")
    add("fps", info["fps"] >= 23.9, f"{info['fps']:.2f}fps")
    d = info["duration"]
    if fmt == "short":
        add("duration", cfg["min_sec"] <= d <= cfg["max_sec"], f"{d:.1f}秒（{cfg['min_sec']}〜{cfg['max_sec']}）")
    else:
        add("duration", d >= cfg["min_sec"], f"{d:.1f}秒（{cfg['min_sec']}秒以上）")
        # Owner 2026-11-22: about 10 minutes is the floor to aim for (a guide, so a warning only).
        tgt = cfg.get("target_min_sec", 600)
        add("duration_target", d >= tgt, f"{d / 60:.1f}分（目安 {tgt // 60}分以上）", hard=False)

    err = run([need("ffmpeg"), "-hide_banner", "-nostats", "-i", path,
               "-filter_complex", "[0:a]ebur128=peak=true[a];[0:v]blackdetect=d=0.2:pix_th=0.06,"
               "freezedetect=n=0.003:d=1.0[v]", "-map", "[a]", "-map", "[v]", "-f", "null", "-"])
    lufs = re.findall(r"I:\s+(-?[\d.]+) LUFS", err)
    peak = re.findall(r"Peak:\s+(-?[\d.]+) dBFS", err)
    li = float(lufs[-1]) if lufs else -99
    tp = float(peak[-1]) if peak else 0
    target = st["audio"]["lufs"]
    add("loudness", abs(li - target) <= q["lufs_tolerance"], f"{li:.1f} LUFS（目標 {target}±{q['lufs_tolerance']}）")
    add("true_peak", tp <= -0.9, f"{tp:.1f} dBTP（-1.0以下）")
    black = [b for b in _parse_intervals(err, "black") if b[1] > q["max_black_sec"] and b[0] > opening + 0.3]
    fades = [b for b in black if b[1] <= fade_ok]
    black = [b for b in black if b[1] > fade_ok]
    add("black_frames", not black, f"{len(black)}箇所 {black[:3]}")
    if fades:
        add("game_fades", False, f"ゲーム側の暗転 {len(fades)}箇所 {fades[:3]}（{fade_ok}秒以下は警告のみ）", hard=False)
    freeze = [f for f in _parse_intervals(err, "freeze") if f[1] > q["max_freeze_sec"]]
    add("frozen_video", not freeze, f"{len(freeze)}箇所 {freeze[:3]}", hard=False)

    err2 = run([need("ffmpeg"), "-hide_banner", "-nostats", "-i", path, "-af",
                "silencedetect=n=-45dB:d=0.5", "-vn", "-f", "null", "-"])
    sil = [s for s in _parse_intervals(err2, "silence") if s[1] > q["max_silence_sec"]]
    add("dead_air", not sil, f"{len(sil)}箇所 {[(round(a, 1), round(b, 1)) for a, b in sil[:3]]}")

    if ass_path and os.path.exists(ass_path):
        txt = open(ass_path, encoding="utf-8-sig").read()
        limit = q["max_line_chars_short"] if fmt == "short" else q["max_line_chars_long"]
        long_rows = []
        for m in re.finditer(r"^Dialogue: 2,[^,]*,[^,]*,SubInner,[^,]*,\d+,\d+,\d+,,(.*)$", txt, re.M):
            body = re.sub(r"\{[^}]*\}", "", m.group(1))
            long_rows += [r for r in body.split("\\N") if rw(r) > limit]
        add("subtitle_line_length", not long_rows, f"{len(long_rows)}行が{limit}字超 {long_rows[:3]}")
        # Owner 2026-12-06: never break a word between rows or between subtitles (「皆さんこん／にちは」).
        # Fails when a row starts with a character no word starts with; suspected phrase cuts (BudouX,
        # also flags some ordinary sentence ends) are a warning listed for the reviewer.
        from .subs import _cuts_phrase
        bodies = [re.sub(r"\{[^}]*\}", "", m.group(1)) for m in
                  re.finditer(r"^Dialogue: 2,[^,]*,[^,]*,SubInner,[^,]*,\d+,\d+,\d+,,(.*)$", txt, re.M)]
        in_row = [f"{a[-5:]}／{b[:5]}" for t in bodies for a, b in zip(t.split("\\N"), t.split("\\N")[1:])
                  if _cuts_phrase(a, b)]
        between = [f"{a.replace(chr(92) + 'N', '')[-5:]}／{b.replace(chr(92) + 'N', '')[:5]}" for a, b in zip(bodies, bodies[1:])
                   if not re.search(r"[。！？!?…]$", a) and _cuts_phrase(a.replace(chr(92) + "N", ""), b.replace(chr(92) + "N", ""))]
        # Hard: a row that starts with a character no Japanese word starts with (っき試して, ーどうだい).
        BSN = chr(92) + "N"
        rows = [r.strip() for t in bodies for r in t.split(BSN) if r.strip()]
        scraps = [r[:6] for r in rows if r[0] in "っッーゃゅょャュョぁぃぅぇぉんン～〜"]
        add("subtitle_starts_mid_word", not scraps, f"語の途中から始まる字幕 {len(scraps)}件 {scraps[:4]}")
        add("subtitle_word_break", len(in_row) + len(between) <= max(2, len(bodies) // 20),
            f"語の途中で切れている疑い 改行{len(in_row)}件・字幕の切れ目{len(between)}件/{len(bodies)} {(in_row + between)[:4]}",
            hard=False)
        if fmt == "short":
            # Every text element's real box (from the ASS events) must stay clear of the
            # YouTube Shorts UI: the bottom strip (title, buttons) and the right column.
            sf = cfg["safe"]
            limit_y, limit_x = H - sf["bottom_px"], W - sf["right_px"]
            sizes = {"Hook": cfg["hook"]["font_size"], "Band": cfg["band"]["font_size"], "Label": 46,
                     "SubInner": cfg["subs"]["font_size"]}
            off, right = [], []
            for m in re.finditer(r"^Dialogue: \d+,[^,]*,[^,]*,(Hook|Band|Label|SubInner),[^\n]*?"
                                 r"\\pos\((\d+),(\d+)\)([^\n]*?)\}([^\n]*)$", txt, re.M):
                style_, x, y, tags, body = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4), m.group(5)
                body = re.sub(r"\{[^}]*\}", "", body)
                rows = body.split("\\N")
                scales = [int(v) for v in re.findall(r"\\fscx(\d+)", tags)]
                fs = sizes[style_] * (max(scales) / 100 if scales else 1.0)
                hgt = len(rows) * fs * 1.15
                bottom = y if style_ == "SubInner" else (y + hgt if style_ == "Hook" else y + hgt / 2)
                half_w = max(dw(r) for r in rows) * fs * GLYPH / 2   # real glyph width, not the font size
                if bottom > limit_y:
                    off.append(f"{style_}『{body[:10]}』下端{bottom:.0f}px")
                if bottom > H * 0.55 and x + half_w > limit_x:
                    right.append(f"{style_}『{body[:10]}』右端{x + half_w:.0f}px")
            add("safe_area_bottom", not off, f"{len(off)}件 {off[:3]}（下端{limit_y}px以内）")
            # The like/comment column only covers the lower right; reference channels run big
            # captions under it, so this is a warning, not a failure.
            add("safe_area_right", not right, f"{len(right)}件 {right[:3]}（右端{limit_x}px以内）", hard=False)

    if ass_path and os.path.exists(ass_path):
        _caption_frame_checks(open(ass_path, encoding="utf-8").read(), fmt, st, W, add)

    if asr_model and ass_path and os.path.exists(ass_path):
        score, bad = asr_sync(path, ass_path, asr_model)
        add("subtitle_sync", score >= 0.9, f"{score:.0%} の字幕が音声と一致 {bad[:3]}")
        res["sync_bad"] = bad   # every mismatch, for review

    if sheet_path:
        every = q["contact_sheet_every_sec"]
        n = max(1, int(d / every))
        cols = 6 if fmt == "short" else 4
        rows = -(-n // cols)
        scale = "scale=216:-1" if fmt == "short" else "scale=480:-1"
        run([need("ffmpeg"), "-y", "-hide_banner", "-i", path, "-vf",
             f"fps=1/{every},{scale},tile={cols}x{rows}:padding=4:color=white", "-frames:v", "1", sheet_path])
        res["contact_sheet"] = sheet_path
    return res
