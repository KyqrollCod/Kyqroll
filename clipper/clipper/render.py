"""Render a clip spec to a finished MP4 (short 9:16 or long 16:9)."""
import json
import os
import re
import tempfile

import math
import shutil
import subprocess

from .common import (ROOT, ff_escape, filter_script_args, fonts_dir, load_json, media_info, need, run,
                     source_path)
from .subs import auto_lines, build_ass
from .pace import auto_punch, coverage, cut_quiet, lines_after_opening, opening_line, split_to_fit
from .timeline import Mapper, cut_silences, drop_ranges, keep_ranges


def _vbv(enc):
    """Cap the bitrate so fast-moving games (CoD at 60 fps) don't come out 10x larger than calm ones."""
    mr = str(enc.get("maxrate") or "")
    if not mr:
        return []
    unit = {"k": 1_000, "m": 1_000_000}.get(mr[-1:].lower(), 1)
    num = float(mr.rstrip("MmKk")) * unit
    return ["-maxrate", mr, "-bufsize", str(int(num * 2))]


def _asset(path, kind):
    if os.path.isabs(path) and os.path.exists(path):
        return path
    for base in (os.path.join(ROOT, "assets", kind), ROOT):
        p = os.path.join(base, path)
        if os.path.exists(p):
            return p
    raise FileNotFoundError(f"素材が見つかりません: {path}（assets/{kind}/ に置く）")


def _fill(label_in, rect, W, H, src_w, src_h, label_out):
    """Crop a normalized rect from the source and scale it to fill WxH exactly."""
    x, y, w, h = (min(max(float(v), 0.0), 1.0) for v in rect)
    w, h = max(0.01, min(w, 1 - x)), max(0.01, min(h, 1 - y))
    cw, ch = max(2, int(src_w * w) // 2 * 2), max(2, int(src_h * h) // 2 * 2)
    cx, cy = int(src_w * x), int(src_h * y)
    return (f"[{label_in}]crop={cw}:{ch}:{cx}:{cy},scale={W}:{H}:force_original_aspect_ratio=increase:"
            f"flags=lanczos,crop={W}:{H}[{label_out}]")


def tree_expr(terms, op, k=8):
    """Join ffmpeg expression terms as a balanced tree of parenthesized groups.

    ffmpeg's expression parser has a nesting-depth limit (a flat chain of ~100 terms fails with
    "Cannot allocate memory" in ffmpeg 7.1+/9), and a long stream with many cuts easily has more.
    Groups of k keep the depth at log_k(n)."""
    terms = list(terms)
    if not terms:
        return ""
    while len(terms) > 1:
        terms = ["(" + op.join(terms[i:i + k]) + ")" for i in range(0, len(terms), k)]
    return terms[0]


def _zoom_term(z):
    a, b, k = z["out_start"], z["out_end"], z["scale"] - 1
    win = f"between(t\\,{a:.3f}\\,{b:.3f})"
    if z.get("style") == "push":    # slow push-in over the whole span (tension, a reveal)
        return f"{k:.3f}*clip((t-{a:.3f})/{max(0.2, b - a):.3f}\\,0\\,1)*{win}"
    return f"{k:.3f}*{win}"         # punch / shake: instant punch-in


def _zoom_expr(zooms):
    if not zooms:
        return None
    return f"(1+{tree_expr((_zoom_term(z) for z in zooms), '+')})"


def _focus_expr(zooms, base, axis):
    """Per-zoom focus point (0..1 across the frame), else the clip's focus."""
    terms = [f"{float(z['focus'][axis]) - base:.3f}*between(t\\,{z['out_start']:.3f}\\,{z['out_end']:.3f})"
             for z in zooms if z.get("focus")]
    return f"({base}+{tree_expr(terms, '+')})" if terms else str(base)


def _shake_expr(zooms, amp=14):
    """Camera shake for the first 0.4 s of `style: shake` zooms (an impact, a scream)."""
    terms = [f"{amp}*sin(t*71)*between(t\\,{z['out_start']:.3f}\\,{z['out_start'] + 0.4:.3f})"
             for z in zooms if z.get("style") == "shake"]
    return tree_expr(terms, "+") if terms else "0"


def _zoomed(label_in, W, H, zooms, label_out, focus=(0.5, 0.5)):
    """Zoom on output-time intervals (punch / push / shake); output stays WxH."""
    expr = _zoom_expr(zooms)
    if not expr:
        return f"[{label_in}]null[{label_out}]"
    fx, fy = _focus_expr(zooms, focus[0], 0), _focus_expr(zooms, focus[1], 1)
    sh = _shake_expr(zooms)
    return (f"[{label_in}]scale=w='trunc({W}*{expr}/2)*2':h='trunc({H}*{expr}/2)*2':eval=frame:flags=lanczos,"
            f"crop={W}:{H}:x='clip((iw-{W})*{fx}+{sh}\\,0\\,iw-{W})':"
            f"y='clip((ih-{H})*{fy}+0.6*({sh})\\,0\\,ih-{H})'[{label_out}]")


def build_clip_lines(clip, words, gl, st, fmt):
    """Subtitle lines in source time: the spec's own (proofread) lines, else all auto.

    The speech the hand lines leave uncaptioned is filled from the transcript into a proofreading
    draft (clip["_fill_draft"] → out/<id>_fill.txt). Only `subs_fill: true` burns those lines in:
    2026-12-07 the 1127 rebuild showed raw ASR fills on screen (「わりなんだそう」「絵の裏うわ」)
    and they failed subtitle_sync, so the editor proofreads them into the script instead."""
    sc = st[fmt]["subs"]
    # Per segment: a line built across a cut would carry words from the part that was removed.
    spans = clip.get("segments") or [[clip["start"], clip["end"]]]
    if clip.get("subs") is not None:
        if not words or clip.get("subs_fill") is False:
            return clip["subs"]
        from .pace import fill_lines
        filled = fill_lines(clip["subs"], words, spans, sc["max_chars_per_line"], gl)
        if clip.get("subs_fill") is True:
            return filled
        clip["_fill_draft"] = [ln for ln in filled if ln.get("_fill")]
        return clip["subs"]
    out = []
    for a, b in spans:
        out += auto_lines(words, float(a), float(b), sc["max_chars_per_line"], gl)
    return out


def auto_se(clip, lines, zooms, mp, st, fmt="short", taken=()):
    """Automatic cues in output time, sparse and varied (owner 2026-11-23: SE は適量・バリエーション多め):
    zoom → whoosh, shout line → surprise, emph line → pop, chat read aloud → read, and in Shorts the
    first keep (visual payoff) → impact. Each category rotates through the SE list per clip, and cues
    keep a minimum gap from each other and from hand-placed SE (`taken`)."""
    import zlib
    from .audiogen import SE_LEVEL, se_pick
    cfg = st[fmt]
    min_gap = float(cfg.get("se_min_gap", 3.0 if fmt == "short" else 6.0))
    per_min = float(cfg.get("se_per_min", 4 if fmt == "short" else 2))
    cues = []
    for z in zooms:
        cues.append((max(0.0, z["out_start"] - 0.18), "whoosh", 1))
    if fmt == "short":
        for k in (clip.get("keep") or [])[:1]:
            cues.append((mp.to_out_clamped(float(k[0])), "impact", 1))
    for ln in lines:
        if ln.get("speaker") == "読み上げ":   # just before the reading, never over its first syllables
            cues.append((max(0.0, ln["start"] - 0.45), "read", 2))
        elif ln.get("tone") == "shout":
            cues.append((ln["start"], "surprise", 0))
        # (emph lines no longer get an automatic pop: owner 2026-11-27, SE only where they land)
    cues.sort(key=lambda c: (c[0], c[2]))
    seed = zlib.crc32(str(clip.get("id", "")).encode())
    out, used, n_cat = [], list(taken), {}
    cap = max(2, int(mp.duration / 60 * per_min))
    for t, cat, _ in cues:
        if len(out) >= cap or any(abs(t - u) < min_gap for u in used):
            continue
        n = n_cat.get(cat, 0)
        n_cat[cat] = n + 1
        out.append((se_pick(cat, seed + n), t, SE_LEVEL.get(cat, 0.3) * float(cfg.get("se_gain", 1.0))))
        used.append(t)
    return out


def make_badge(label, color, size, st, path, bubble=False):
    """Round name badge (partner) or speech bubble (chat read aloud), as an RGBA PNG."""
    from PIL import Image, ImageDraw, ImageFont
    s = 4
    S = size * s
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    col = tuple(int(color.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    if bubble:
        d.rounded_rectangle([6 * s, 30 * s, S - 6 * s, S - 60 * s], radius=40 * s, fill=col + (240,),
                            outline=(255, 255, 255, 255), width=8 * s)
        d.polygon([(S * 0.25, S - 64 * s), (S * 0.18, S - 14 * s), (S * 0.42, S - 64 * s)], fill=col + (240,))
    else:
        d.ellipse([6 * s, 6 * s, S - 6 * s, S - 6 * s], fill=col + (235,), outline=(255, 255, 255, 255), width=10 * s)
    font = ImageFont.truetype(os.path.join(fonts_dir(st), st["font_telop_file"]), 10)
    fs = 10
    for fs in range(int(S * 0.34), 10, -4):
        font = ImageFont.truetype(os.path.join(fonts_dir(st), st["font_telop_file"]), fs)
        if d.textlength(label, font=font) <= S * 0.78:
            break
    cy = (S - 30 * s) / 2 if bubble else S / 2
    d.text((S / 2, cy), label, font=font, fill=(255, 255, 255, 255), anchor="mm",
           stroke_width=max(2, fs // 12), stroke_fill=(20, 20, 30, 255))
    im.resize((size, size), Image.LANCZOS).save(path)
    return path


def card_slot(cfg, fmt, rows=2):
    """Where a speaker card sits: short = left, just above the subtitle block; long = top-left."""
    cd = cfg.get("card") or {}
    size = int(cd.get("size", 200 if fmt == "short" else 170))
    if fmt == "long":
        return int(cd.get("x", 36)), int(cd.get("y", 30)), size
    bottom = int(cfg["subs"]["bottom_y"])
    fs = int(cfg["subs"]["font_size"])
    y = int(cd.get("y", bottom - rows * fs * 1.12 - size - int(cd.get("gap", 14))))
    return int(cd.get("x", 36)), y, size


def card_speakers(clip):
    """Named speakers that get a card: in the voice bank with an icon, and not the channel's host
    (the host is on screen already). `cards: false` on a clip turns them off."""
    if clip.get("cards") is False:
        return {}
    from .voicebank import info
    out = {}
    for ln in clip.get("subs") or []:
        n = ln.get("speaker")
        if n and n not in out and n != clip.get("host") and n not in ("配信者", "相手", "読み上げ", "default"):
            ic = info(n).get("icon")
            if ic:
                out[n] = ic
    return out


def make_card(icon, color, size, path, name=None, st=None):
    """Round icon with a white ring and an outer ring in the speaker's colour (RGBA PNG)."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    s = 3
    S = size * s
    col = tuple(int(color.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)) if color else (255, 255, 255)
    src = icon if os.path.isabs(icon) else os.path.join(ROOT, icon)
    im = ImageOps.fit(Image.open(src).convert("RGB"), (S, S), Image.LANCZOS)
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, S - 1, S - 1], fill=255)
    out = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(out)
    d.ellipse([0, 0, S - 1, S - 1], fill=col + (255,))                       # outer colour ring
    r1 = int(S * 0.035)
    d.ellipse([r1, r1, S - 1 - r1, S - 1 - r1], fill=(255, 255, 255, 255))   # white ring
    r2 = int(S * 0.075)
    inner = im.resize((S - 2 * r2, S - 2 * r2), Image.LANCZOS)
    m2 = mask.resize(inner.size, Image.LANCZOS)
    out.paste(inner, (r2, r2), m2)
    if name and st:
        fs = int(S * 0.15)
        font = ImageFont.truetype(os.path.join(fonts_dir(st), st["font_telop_file"]), fs)
        tw = d.textlength(name, font=font)
        pw, ph = tw + fs * 0.9, fs * 1.35
        x0, y0 = (S - pw) / 2, S - ph * 0.95
        d.rounded_rectangle([x0, y0, x0 + pw, y0 + ph], radius=ph / 2, fill=col + (255,), outline=(255, 255, 255, 255),
                            width=max(2, s * 2))
        d.text((S / 2, y0 + ph / 2), name, font=font, fill=(255, 255, 255, 255), anchor="mm",
               stroke_width=max(2, fs // 10), stroke_fill=(20, 20, 30, 255))
    out.resize((size, size), Image.LANCZOS).save(path)
    return path


def speaker_cards(clip, lines, cfg, fmt, st, tmp):
    """[(png, lines of that speaker, (x, y))] for every carded speaker who talks in the clip."""
    from .voicebank import info
    res = []
    if not (cfg.get("card") or {}).get("enabled", True):
        return res
    x, y, size = card_slot(cfg, fmt)
    bd = (clip.get("_av") or {}).get("badge")
    if fmt == "short" and bd:          # avatar/stack layouts: the card takes the partner badge's spot
        x, y, size = int(bd["x"]), int(bd["y"]), int(bd.get("size", size))
    for k, (name, icon) in enumerate(card_speakers(clip).items()):
        spans = [ln for ln in lines if ln.get("speaker") == name]
        if not spans:
            continue
        color = (cfg.get("speakers") or {}).get(name) or info(name).get("color") or "#FFFFFF"
        png = make_card(icon, color, size, os.path.join(tmp, f"card_{k}.png"),
                        name=(cfg.get("card") or {}).get("show_name", False) and name or None, st=st)
        res.append((png, spans, (x, y)))
    return res


def source_silences(src, start, end, noise="-45dB", min_dur=1.0):
    """(start, duration) of audible silences in [start, end], in source time. Same threshold as
    the qc dead_air check, so what qc would flag is what gets cut."""
    p = subprocess.run([need("ffmpeg"), "-hide_banner", "-nostats", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
                        "-i", src, "-vn", "-af", f"silencedetect=n={noise}:d={min_dur}", "-f", "null", "-"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    out = []
    for m in re.finditer(r"silence_end: ([\d.]+) \| silence_duration: ([\d.]+)", p.stderr):
        e, d = float(m.group(1)), float(m.group(2))
        out.append((start + e - d, d))
    return out

REST_TERMS = 16   # BGM rest windows per volume filter (ffmpeg expressions fail past ~100 terms)


def rest_volume_chain(rests, base):
    """Filters that fade the BGM out over each (a, b) rest window (output seconds, 0.8 s ramps).

    ffmpeg's expression parser gives up on a product of ~100+ terms (reported as "Cannot allocate
    memory", 2026-12-06 c05l with 120 rests), so the product is chained over volume filters of at most
    REST_TERMS factors each; the gain is the same. Returns (filter lines, output label)."""
    out = []
    for k in range(0, len(rests), REST_TERMS):
        f = "*".join(f"(1-clip(min((t-{a - 0.8:.3f})/0.8\\,({b + 0.8:.3f}-t)/0.8)\\,0\\,1))"
                     for a, b in rests[k:k + REST_TERMS])
        nxt = f"bgmR{k // REST_TERMS}"
        out.append(f"[{base}]volume='{f}':eval=frame[{nxt}]")
        base = nxt
    return out, base

_FILLER = re.compile(r"^(?:(?:えー+と?|えっと|えと|あー+|あ+|あの+ー*|うーん|うん+|まあ|まぁ|んー+|なんか)[、。,.\s！？!?ー〜]*)+")


def trim_lead_filler(clip, words, max_skip=3.0, min_left=10.0):
    """Shorts open on content (owner 2026-11-25, from the Gemini review): when the first words after
    `start` are only filler (えっと / あー / うん / まあ …) or silence, move `start` to 0.2 s before
    the first real word. Never more than `max_skip` seconds and never below `min_left` seconds left.
    Returns the new start (unchanged when nothing to trim)."""
    a, b = float(clip["start"]), float(clip["end"])
    toks = [w for w in words if a - 0.05 <= float(w["start"]) < a + max_skip + 2]
    if not toks:
        return a
    text, owner = "", []
    for k, w in enumerate(toks):
        t = str(w.get("word", "")).strip()
        text += t
        owner += [k] * len(t)
    m = _FILLER.match(text)
    k = owner[m.end()] if m and m.end() < len(owner) else 0
    first = float(toks[k]["start"])
    new = max(a, first - 0.2)
    if new - a < 0.4 or new - a > max_skip or b - new < min_left:
        return a
    return round(new, 3)


def render_clip(wd, clip, st, gl, out_path, words):
    fmt = clip.get("format", "short")
    if fmt == "short" and clip.get("tail_trim", True) and clip.get("subs") and not clip.get("segments"):
        # End right after the punchline (content review 2026-11-27: "オチの後が長い" on many Shorts):
        # the last spoken line + 1.0 s, or the end of the last keep (a visual payoff) + 0.5 s.
        ends = [float(l["end"]) for l in clip["subs"] if l.get("end") is not None]
        keeps = [float(k[1]) for k in clip.get("keep") or []]
        if ends:
            new_end = max(max(ends) + 1.3, (max(keeps) + 0.5) if keeps else 0.0)   # 1.3 s: the aligned end of the last line can run short
            if new_end < float(clip["end"]) - 1.5 and new_end - float(clip["start"]) >= 15.0:
                print(f"  {clip.get('id')}: オチの後を {float(clip['end']) - new_end:.1f}秒カット")
                clip = {**clip, "end": round(new_end, 3)}
    if fmt == "short" and clip.get("lead_trim", True) and words and not clip.get("segments"):
        new = trim_lead_filler(clip, words)
        if new != float(clip["start"]):
            print(f"  {clip.get('id')}: 冒頭のつなぎ言葉・間を {new - float(clip['start']):.1f}秒カット")
            clip = {**clip, "start": new, "_lead_trimmed": round(new - float(clip["start"]), 2)}
    cfg = st[fmt]
    W, H = cfg["size"]
    src = clip.get("source") or source_path(wd)
    info = media_info(src)
    fps = min(cfg["fps"], round(info["fps"])) or 30
    layout = clip.get("layout") or (cfg.get("layout") if fmt == "short" else "full")
    if fmt == "short" and not clip.get("layout") and clip.get("avatar_style"):
        layout = "avatar"   # an avatar_style implies the avatar layout (layout_fixed alone used to drop it)

    # Snap every range to the frame grid so the video frames kept by select, the audio samples
    # kept by aselect and the Mapper used for telops all agree exactly (no drift across cuts).
    ranges = []
    kept = keep_ranges(clip, words, st["timeline"])
    if clip.get("trim_silence", True) and not clip.get("segments") and info["has_audio"]:
        kept = cut_silences(kept, source_silences(src, float(clip["start"]), float(clip["end"])),
                            keep=[tuple(map(float, k)) for k in clip.get("keep") or []],
                            min_segment=st["timeline"]["min_segment"])
    if clip.get("drop"):
        kept = drop_ranges(kept, clip["drop"], st["timeline"]["min_segment"])
    # B (reference channels): no long stretch without talk; the moment before and after stays.
    # Horror / exploration longs keep their silence (`trim_silence: false`, 9/26 8番出口) unless the
    # clip sets max_quiet itself.
    mq = float((clip["max_quiet"] if "max_quiet" in clip else
                st["timeline"].get("max_quiet", 6.0) if clip.get("trim_silence", True) else 0) or 0)
    if mq and words:
        before = sum(b - a for a, b in kept)
        kept = cut_quiet(kept, words, mq, float(st["timeline"].get("quiet_leave", 1.5)),
                         keep=[tuple(map(float, k)) for k in clip.get("keep") or []],
                         min_segment=st["timeline"]["min_segment"])
        cut = before - sum(b - a for a, b in kept)
        if cut > 0.5:
            print(f"  {clip.get('id')}: 話していない{mq:.0f}秒超の間を詰めて {cut:.1f}秒カット")
    for a, b in kept:
        a2, b2 = math.floor(a * fps + 1e-6) / fps, math.ceil(b * fps - 1e-6) / fps
        if b2 > a2:
            ranges.append([round(a2, 6), round(b2, 6)])
    if not ranges:
        raise ValueError(f"{clip.get('id')}: 残る区間がありません（start/end/segments を確認）")
    mp = Mapper(ranges)
    dur = mp.duration

    lines = []
    sc_ = cfg["subs"]
    for ln in split_to_fit(build_clip_lines(clip, words, gl, st, fmt), sc_["max_chars_per_line"], sc_.get("max_lines", 2),
                           words):
        sp = mp.span(float(ln["start"]), float(ln["end"]))
        if sp:
            lines.append({**ln, "start": sp[0], "end": sp[1]})
    if sc_.get("min_on_sec"):   # long (owner 2026-12-08 「字幕が早い」): no caption under 1 s / over 9 chars/s
        from .subs import pace_lines
        lines, merged = pace_lines(lines, float(sc_["min_on_sec"]), float(sc_.get("max_cps", 9.0)),
                                   sc_["max_chars_per_line"], sc_.get("max_lines", 2), dur)
        if merged:
            print(f"  {clip.get('id')}: 短すぎる字幕 {merged}行を隣の行とまとめた")

    if fmt == "short" and layout in ("avatar", "stack"):
        base_av = dict(cfg.get("avatar") or {})
        if layout == "stack":
            base_av.update({k: v for k, v in (cfg.get("stack") or {}).items() if k in ("game_y", "hook_y", "subs_bottom_y", "badge")})
        preset = (cfg.get("avatar_presets") or {}).get(clip.get("avatar_style") or "standard") or {}
        clip = {**clip, "_av": {**base_av, **(preset if layout == "avatar" else {}), **(clip.get("avatar_cfg") or {})}}

    zooms = []
    for z in clip.get("zoom") or []:
        o = mp.to_out_clamped(float(z["at"]))
        zooms.append({"scale": float(z.get("scale", 1.18)), "out_start": o,
                      "out_end": min(dur, o + float(z.get("dur", 1.5))),
                      "style": z.get("style", "punch"), "focus": z.get("focus")})
    if clip.get("auto_punch", cfg.get("auto_punch", True)) and lines:   # long: off (owner 2026-12-08)
        ae, az = auto_punch(lines, zooms, dur, fmt, cfg)
        if ae or az:
            print(f"  {clip.get('id')}: 反応の強い行に 強調色 {ae}行・ズーム {az}か所 を自動で追加")

    # Chapters (owner 2026-12-06: 「今何の話をしてるのか」 — a heading for each topic, an eye-catch
    # between topics, and timestamps in the description). `chapters: [{at: <source sec>, title}]`.
    chapters = []
    for c in clip.get("chapters") or []:
        o = mp.to_out_clamped(float(c["at"]))
        if o < dur - 3 and str(c.get("title") or "").strip():
            chapters.append({"out": round(o, 2), "title": str(c["title"]).strip(),
                             "eyecatch": bool(c.get("eyecatch", clip.get("eyecatch", True)))})
    chapters.sort(key=lambda c: c["out"])
    clip = {**clip, "_chapters": chapters}

    tmp = tempfile.mkdtemp(prefix="clip_")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    ass_path = os.path.splitext(out_path)[0] + ".ass"   # kept next to the MP4: qc reads it
    with open(ass_path, "w", encoding="utf-8-sig") as fh:
        fh.write(build_ass(fmt, st, clip, lines, dur, layout))

    # Seek straight to the clip window so a 3-hour VOD is never decoded end to end.
    off = max(0.0, math.floor((ranges[0][0] - 1.0) * fps) / fps)
    win_end = ranges[-1][1] + 1.0
    inputs = ["-ss", f"{off:.3f}", "-to", f"{win_end:.3f}", "-i", src]
    rel = [(a - off, b - off) for a, b in ranges]
    g = []
    # 1) One decode path: keep frames inside the ranges, then re-time them back to back.
    #    (Parallel trim branches make ffmpeg buffer the whole window in memory.)
    # Half-open [a, b): a closed range would keep one extra frame per cut on the frame grid.
    sel = tree_expr((f"gte(t\\,{a - 0.5 / fps:.6f})*lt(t\\,{b - 0.5 / fps:.6f})" for a, b in rel), "+")
    asel = tree_expr((f"gte(t\\,{a:.6f})*lt(t\\,{b:.6f})" for a, b in rel), "+")
    # gamma: brighten a dark source (3D horror games) before any layout crop. 1.0 = unchanged.
    gam = float(clip.get("gamma", 1.0))
    eq = f",eq=gamma={gam:.2f}" if abs(gam - 1.0) > 1e-3 else ""
    cut_vf = f"fps={fps},select='{sel}',setpts=N/{fps}/TB{eq}"
    g.append(f"[0:v]{cut_vf}[cv]")
    if info["has_audio"]:
        # 1 ms audio frames make the cut sample-accurate enough, and 8 ms fades at every seam
        # (a product of ramps around each boundary) avoid clicks.
        bounds = sorted({round(x, 3) for ab in rel for x in ab})
        ramp = tree_expr((f"min(1\\,abs(t-{b:.3f})/0.008)" for b in bounds), "*")
        g.append(f"[0:a]aresample=48000,asetnsamples=n=48:p=0,volume='{ramp}':eval=frame,aselect='{asel}',"
                 f"asetpts=N/SR/TB[ca]")
    else:
        g.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={dur:.3f}[ca]")

    bg = cfg.get("background", "#000000").lstrip("#")
    sw, sh = info["width"], info["height"]
    # 2) Layout.
    if fmt == "long" and float(clip.get("game_scale", 1.0)) < 1.0:
        # Game shrunk (e.g. 0.8) at `game_y` over a blurred, darkened copy of itself, so the telop band
        # below never covers the game's own text box (人生ゲーム etc. tell the story in that box).
        gs = float(clip["game_scale"])
        gw, gh = int(W * gs) // 2 * 2, int(H * gs) // 2 * 2
        g.append("[cv]split=2[lb0][lg0]")
        g.append(f"[lb0]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                 f"boxblur=30:2,eq=brightness=-0.22,setsar=1[lbg]")
        g.append(f"[lg0]scale={gw}:{gh}:force_original_aspect_ratio=decrease:flags=lanczos,setsar=1[lfg]")
        g.append(f"[lbg][lfg]overlay=(W-w)/2:{int(clip.get('game_y', 0))}[base]")
        g.append(_zoomed("base", W, H, zooms, "comp", tuple(clip.get("zoom_focus", (0.5, 0.5)))))
    elif fmt == "long" and clip.get("view_rect"):
        # F (reference channels): the stream's chat panel / frame is cropped away. view_rect is the
        # normalized [x, y, w, h] of the source to show; it is fitted to the frame over a blurred copy.
        x, y, w, h = (min(max(float(v), 0.0), 1.0) for v in clip["view_rect"])
        cw, ch = max(2, int(sw * w) // 2 * 2), max(2, int(sh * h) // 2 * 2)
        cx, cy = int(sw * x), int(sh * y)
        g.append(f"[cv]crop={cw}:{ch}:{cx}:{cy},split=2[vb0][vf0]")
        g.append(f"[vb0]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                 f"boxblur=30:2,eq=brightness=-0.22,setsar=1[vbg]")
        g.append(f"[vf0]scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos,setsar=1[vfg]")
        g.append("[vbg][vfg]overlay=(W-w)/2:(H-h)/2[base]")
        g.append(_zoomed("base", W, H, zooms, "comp", tuple(clip.get("zoom_focus", (0.5, 0.5)))))
    elif fmt == "long":
        g.append(f"[cv]scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos,"
                 f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=0x{bg},setsar=1[base]")
        g.append(_zoomed("base", W, H, zooms, "comp", tuple(clip.get("zoom_focus", (0.5, 0.5)))))
    elif layout == "crop":
        cx = float(clip.get("crop_center_x", cfg["crop"]["center_x"]))
        cw = min(sw, int(sh * 9 / 16)) // 2 * 2
        ch = min(sh, int(cw * 16 / 9)) // 2 * 2
        x = int(max(0, min(sw - cw, sw * cx - cw / 2)))
        g.append(f"[cv]crop={cw}:{ch}:{x}:{(sh - ch) // 2},scale={W}:{H}:force_original_aspect_ratio=increase:"
                 f"flags=lanczos,crop={W}:{H},setsar=1[base]")
        g.append(_zoomed("base", W, H, zooms, "comp", tuple(clip.get("zoom_focus", (0.5, 0.4)))))
    elif layout == "split":
        sp = cfg["split"]
        face_h = int(clip.get("face_h", sp["face_h"])) // 2 * 2   # per clip: a bigger face wipe (owner 2026-12-08)
        if clip.get("game_rect") == "background":
            # Lower part plain: the whole game sits on top (e.g. a 4:3 RPG with its own text box) and
            # any crop of it for the lower part would show the map scrolling behind the captions.
            g.append(_fill("cv", clip.get("face_rect", sp["face"]), W, face_h, sw, sh, "face"))
            g.append(f"color=c=0x{bg}:s={W}x{H - face_h}:r={fps}:d={dur:.3f},setsar=1[game]")
        else:
            g.append("[cv]split=2[cv1][cv2]")
            g.append(_fill("cv1", clip.get("face_rect", sp["face"]), W, face_h, sw, sh, "face"))
            g.append(_fill("cv2", clip.get("game_rect", sp["game"]), W, H - face_h, sw, sh, "game0"))
            g.append(_zoomed("game0", W, H - face_h, zooms, "game", tuple(clip.get("zoom_focus", (0.5, 0.5)))))
        g.append("[face][game]vstack=inputs=2,setsar=1[comp]")
    elif layout in ("avatar", "stack"):
        # avatar: blurred game fills the canvas, the game itself sits in a band near the top, and the
        # streamer's stand-in art overlaps the lower half. `avatar_style` picks a preset composition
        # (standard / big_game / left / small) so a stream's Shorts don't all look the same.
        # stack: the whole game on top and a zoomed detail of it (`stack_focus` [x, y, w, h], 0..1)
        # filling the lower panel: the HUD, a kill feed, a character, the scoreboard.
        av = clip["_av"]
        src_lbl, gsw, gsh = "cv", sw, sh
        if clip.get("view_rect") and layout == "avatar":
            # Shorts too: show only the game area of a stream layout (e.g. OMORI inside a purple
            # stream frame at 47% width), so the game band fills the width. [x, y, w, h], 0..1.
            x_, y_, w_, h_ = (min(max(float(v), 0.0), 1.0) for v in clip["view_rect"])
            gsw, gsh = max(2, int(sw * w_) // 2 * 2), max(2, int(sh * h_) // 2 * 2)
            g.append(f"[cv]crop={gsw}:{gsh}:{int(sw * x_)}:{int(sh * y_)}[cvr]")
            src_lbl = "cvr"
        g.append(f"[{src_lbl}]split=3[cvb][cvg][cvd]" if layout == "stack" else f"[{src_lbl}]split=2[cvb][cvg]")
        g.append(f"[cvb]scale={W}:{H}:force_original_aspect_ratio=increase:flags=bilinear,crop={W}:{H},"
                 f"boxblur={av['bg_blur']}:2,eq=brightness=-{av['bg_dim']},setsar=1[bgv]")
        vw, vh = W, int(W * gsh / gsw) // 2 * 2
        gz = float(av.get("game_zoom", 1.0))
        if gz > 1.0:   # a taller game band: scale up and trim the sides
            zh = int(vh * gz) // 2 * 2
            g.append(f"[cvg]scale=-2:{zh}:flags=lanczos,crop={W}:{zh},setsar=1[gv0]")
            vh = zh
        else:
            g.append(f"[cvg]scale={vw}:{vh}:flags=lanczos,setsar=1[gv0]")
        g.append(_zoomed("gv0", vw, vh, zooms, "gv", tuple(clip.get("zoom_focus", (0.5, 0.5)))))
        g.append(f"[bgv][gv]overlay=0:{av['game_y']}[comp0]")
        if layout == "stack":
            stk = {**cfg["stack"], **(clip.get("stack_cfg") or {})}   # per clip: panel_y / panel_h / margin
            py, ph = int(stk["panel_y"]), int(stk["panel_h"])
            g.append(_fill("cvd", clip.get("stack_focus", stk["focus"]), W - 2 * int(stk["margin"]), ph, sw, sh, "det0"))
            g.append(f"[det0]drawbox=x=0:y=0:w=iw:h=ih:color={stk['frame_color']}:t=6[det]")
            g.append(f"[comp0][det]overlay={int(stk['margin'])}:{py}[compS]")
            g.append("[compS]null[comp0s]")
            cur_stack = "comp0s"
        else:
            cur_stack = "comp0"
        cur_av = cur_stack
        art = clip.get("avatar") if layout == "avatar" or clip.get("stack_avatar") else None
        faces = clip.get("avatar_faces") if layout == "avatar" else None
        live = clip.get("live_avatar") if layout == "avatar" else None
        if live:
            # The streamer's own moving avatar, cut out of the stream and shown as big as the game
            # (owner 2026-12-11). `live_avatar: {rect, key}`; its height / x / y come from the preset.
            from .live_avatar import ensure
            lv, lw, lh = ensure(wd, src, live, sw, sh, off, win_end, cut_vf)
            inputs += ["-i", lv]
            li = len([x for x in inputs if x == "-i"]) - 1
            ah = int(av["height"])
            g.append(f"[{li}:v]fps={fps},split=2[lvc0][lva0]")
            g.append(f"[lvc0]crop={lw}:{lh}:0:0,scale=-2:{ah}:flags=lanczos,format=gbrp[lvc]")
            g.append(f"[lva0]crop={lw}:{lh}:{lw}:0,scale=-2:{ah}:flags=lanczos,format=gray[lva]")
            g.append("[lvc][lva]alphamerge,format=rgba[lvi]")
            # x: "right" = flush with the right edge (the stream itself cuts the hair there)
            lx = "W-w" if av.get("x") == "right" else av["x"]
            g.append(f"[{cur_stack}][lvi]overlay=x={lx}:y={H - ah + int(av['bottom_overflow'])}:eof_action=repeat[clive]")
            cur_av = "clive"
        elif faces:
            # A drawn character that moves (owner 2026-12-10, reference @rada_8oku: 「キャラを動かしたり
            # 見せ方を工夫してる」). `avatar_faces: <folder under assets/images>` holding normal / talk /
            # excited / laugh / shock / quiet .png. Each host line picks a face: laugh (笑/ww/はは), shock
            # (! shout), excited (* emphasis), quiet (~ whisper), else the mouth flaps between talk and
            # normal. Motion: slides in at the start, breathes when idle, hops while talking, shakes on a shout.
            fdir = _asset(faces, "images")
            ah = int(av["height"])
            y0 = H - ah + int(av["bottom_overflow"])
            host = [ln for ln in lines if ln.get("speaker") in (clip.get("avatar_speaker", "配信者"), None, "default")]

            have = {os.path.splitext(f)[0] for f in os.listdir(fdir) if f.endswith(".png")}
            # `face_map: {<part of a line>: <face>}` picks a face by hand (owner 2026-12-11: more expressions,
            # matching what is said); everything else falls back to the words and the tone below.
            fmap = clip.get("face_map") or {}
            for part, k in fmap.items():
                if k not in have:
                    raise ValueError(f"{clip.get('id')}: face_map の表情「{k}」がありません（{', '.join(sorted(have))}）")
                if not any(part in ln.get("text", "").replace("\n", "") for ln in host):
                    raise ValueError(f"{clip.get('id')}: face_map の「{part}」が本人の字幕にありません")
            used_faces = {}

            def _pick(*keys):
                """The next available face of a group, rotating, so one mood doesn't always look the same."""
                ks = [k for k in keys if k in have] or ["talk"]
                used_faces[keys] = used_faces.get(keys, -1) + 1
                return ks[used_faces[keys] % len(ks)]

            def _face(ln):
                txt, tone = ln.get("text", "").replace("\n", ""), ln.get("tone")
                for part, k in fmap.items():
                    if part in txt:
                        return k
                for rx, ks in ((r"笑|[wｗ]{2}|はは|ハハ|ふふ|草", ("laugh", "grin")), (r"泣|つら|辛い|悲し|しくしく", ("cry", "bigcry")),
                               (r"怒|キレ|ふざけ|ムカ|許さ|うるさ|うるせ|バカ|おい[!！]?$", ("angry", "furious", "fired")),
                               (r"やば|ヤバ|焦|まず[いっ]|マズ|助けて|待って", ("yabai", "panic")),
                               (r"終わった|無理|最悪|死ん", ("melt", "limit", "cry")), (r"最高|勝った|やった|ナイス|天才", ("good", "party", "strong")),
                               (r"[?？]\s*$", ("think", "question", "surprised"))):
                    if any(k in have for k in ks) and re.search(rx, txt):
                        return _pick(*ks)
                if tone == "shout":
                    return _pick("shock", "scream", "fired")
                if tone == "whisper":
                    return _pick("quiet", "silent")
                if tone or ln.get("emph"):
                    return _pick("excited", "cheer", "strong")
                return "talk"
            # One face at a time on a timeline. A face stays through the pause after its line (up to 2.5 s);
            # going straight back to the smile made 「うるさい」 and a death screen look cheerful.
            track = []
            hl = sorted(host, key=lambda x: x["start"])
            for i, ln in enumerate(hl):
                k = _face(ln)
                nx = hl[i + 1]["start"] if i + 1 < len(hl) else 1e9
                hold = min(nx, ln["end"] + (0.15 if k == "talk" else 2.5))
                track.append((max(0.0, ln["start"]), max(hold, ln["start"] + 0.1), k))
            # `face_at: [[<source sec>, <face>, <dur>]]`: a reaction where the streamer says nothing (a partner's
            # line, a death, a reveal). It takes over whatever the lines picked for that span.
            for sec, k, d_ in clip.get("face_at") or []:
                if k not in have:
                    raise ValueError(f"{clip.get('id')}: face_at の表情「{k}」がありません（{', '.join(sorted(have))}）")
                a0 = mp.to_out_clamped(float(sec))
                b0 = a0 + float(d_)
                cut = []
                for a_, b_, f_ in track:
                    cut += [(x_, y_, f_) for x_, y_ in ((a_, min(b_, a0)), (max(a_, b0), b_)) if y_ - x_ > 0.05]
                track = sorted(cut + [(a0, b0, k)])
            spans = {}
            for a_, b_, k in track:
                spans.setdefault(k, []).append(f"(gte(t\\,{a_:.3f})*lt(t\\,{b_:.3f}))")
            talk_all = tree_expr((f"between(t\\,{ln['start']:.3f}\\,{ln['end']:.3f})" for ln in host), "+") or "0"
            shout = tree_expr([f"between(t\\,{ln['start']:.3f}\\,{ln['end']:.3f})" for ln in host
                               if ln.get("tone") == "shout"], "+") or "0"
            # A small jump whenever the face changes.
            changes = [a_ for i, (a_, _, k) in enumerate(track) if k != "talk" and (i == 0 or track[i - 1][2] != k)]
            jump = tree_expr([f"max(0\\,1-abs(t-{c:.3f}-0.09)/0.12)" for c in changes], "+") or "0"
            hop = float(av.get("talk_bob", 0)) or 22.0
            yexpr = (f"{y0}+8*sin(2*PI*0.8*t)-{hop}*abs(sin(2*PI*3.2*t))*min(1\\,{talk_all})-{float(av.get('jump', 46))}*min(1\\,{jump})"
                     f"+520*max(0\\,(0.35-t)/0.35)")
            xexpr = f"{av['x']}+14*sin(2*PI*16*t)*min(1\\,{shout})"
            enables = {k: tree_expr(v, "+") for k, v in spans.items() if k != "talk"}
            any_special = tree_expr(list(enables.values()), "+") or "0"
            flap = "lt(mod(t*7\\,2)\\,1)"   # mouth open half the time while talking
            plain = tree_expr(spans.get("talk", []), "+") or "0"
            enables["talk"] = f"min(1\\,{plain})*{flap}"
            enables["normal"] = f"1-min(1\\,{any_special})-min(1\\,{plain})*{flap}"
            cur_f = cur_stack
            for k, en in enables.items():
                path = os.path.join(fdir, f"{k}.png")
                if not os.path.exists(path):
                    continue
                inputs += ["-loop", "1", "-i", path]
                fi = len([x for x in inputs if x == "-i"]) - 1
                flip = ",hflip" if av.get("flip") else ""
                g.append(f"[{fi}:v]scale=-1:{ah}:flags=lanczos,format=rgba{flip}[face_{k}]")
                g.append(f"[{cur_f}][face_{k}]overlay=x='{xexpr}':y='{yexpr}':eval=frame:"
                         f"enable='gt({en}\\,0)':shortest=1[cf_{k}]")
                cur_f = f"cf_{k}"
            cur_av = cur_f
        elif art:
            inputs += ["-loop", "1", "-i", _asset(art, "images")]
            idx_av = len([x for x in inputs if x == "-i"]) - 1
            ah = int(av["height"])
            talk = tree_expr((f"between(t\\,{ln['start']:.3f}\\,{ln['end']:.3f})" for ln in lines
                              if ln.get("speaker") == clip.get("avatar_speaker", "配信者")), "+") or "0"
            y0 = H - ah + int(av["bottom_overflow"])
            bob = float(av.get("talk_bob", 0))
            yexpr = f"{y0}-{bob}*abs(sin(2*PI*3.2*t))*min(1\\,{talk})" if bob else str(y0)
            flip = ",hflip" if av.get("flip") else ""
            g.append(f"[{idx_av}:v]scale=-1:{ah}:flags=lanczos,format=rgba{flip}[avi]")
            g.append(f"[{cur_stack}][avi]overlay=x={av['x']}:y='{yexpr}':eval=frame:shortest=1[comp1]")
            cur_av = "comp1"
        # Wipe: the streamer's round icon over the game's lower-left corner for the whole clip, so a
        # still game screen still shows who is talking (owner 2026-12-09, らっだぁ shorts: 「動きのない
        # ゲームだと味気ない。アイコンを字幕と一緒にワイプみたいに」). `wipe: {icon, size, x, y, color}`.
        wp = clip.get("wipe")
        if wp and wp.get("icon"):
            wsz = int(wp.get("size", av.get("wipe_size", 250)))
            png = make_card(wp["icon"], wp.get("color", "#4FD4FF"), wsz, os.path.join(tmp, "wipe.png"))
            inputs += ["-loop", "1", "-i", png]
            wi = len([x for x in inputs if x == "-i"]) - 1
            wx = int(wp.get("x", av.get("wipe_x", 28)))
            wy = int(wp.get("y", av.get("wipe_y", int(av["game_y"]) + vh - wsz - 12)))
            g.append(f"[{cur_av}][{wi}:v]overlay=x={wx}:y={wy}:shortest=1[cwipe]")
            cur_av = "cwipe"
        # Partner / chat-TTS badges while they speak (left side, clear of the YouTube UI).
        badges = []
        for who, label, colkey in ((clip.get("partner_speaker", "相手"), clip.get("partner_name"), "相手"),
                                   ("読み上げ", "コメント", "読み上げ")):
            spans = [ln for ln in lines if ln.get("speaker") == who]
            if not spans or not label:
                continue
            png = make_badge(label, cfg["speakers"].get(colkey, "#3EA8FF"), int(av["badge"]["size"]), st,
                             os.path.join(tmp, f"badge_{colkey}.png"), bubble=(who == "読み上げ"))
            badges.append((png, spans))
        for k, (png, spans) in enumerate(badges):
            inputs += ["-loop", "1", "-i", png]
            bi = len([x for x in inputs if x == "-i"]) - 1
            en = tree_expr((f"between(t\\,{ln['start']:.3f}\\,{ln['end']:.3f})" for ln in spans), "+")
            g.append(f"[{cur_av}][{bi}:v]overlay=x={av['badge']['x']}:y={av['badge']['y']}:"
                     f"enable='{en}':shortest=1[cb{k}]")
            cur_av = f"cb{k}"
        g.append(f"[{cur_av}]null[comp]")
    else:  # letterbox
        band = cfg["band"]
        hk_y = cfg["hook"]["y"]
        # never run into the text below: the hook when it sits under the video, else the captions
        max_h = ((hk_y - 20 - cfg["video_y"]) if hk_y > cfg["video_y"]
                 else (H - cfg["safe"]["bottom_px"] - 250 - cfg["video_y"]))
        vw, vh = W, int(W * sh / sw) // 2 * 2
        if vh > max_h:                                      # tall/vertical source: fit by height
            vh = max_h // 2 * 2
            vw = int(vh * sw / sh) // 2 * 2
        g.append(f"[cv]scale={vw}:{vh}:flags=lanczos,setsar=1[vid0]")
        g.append(_zoomed("vid0", vw, vh, zooms, "vid", tuple(clip.get("zoom_focus", (0.5, 0.5)))))
        g.append(f"color=c=0x{bg}:s={W}x{H}:r={fps}:d={dur:.3f}[bg0]")
        if clip.get("band_text"):
            g.append(f"[bg0]drawbox=x=0:y={band['y']}:w={W}:h={band['h']}:color=0x{band['color'].lstrip('#')}:t=fill[bg1]")
        else:
            g.append("[bg0]null[bg1]")
        g.append(f"[bg1][vid]overlay={(W - vw) // 2}:{cfg['video_y']}:shortest=1[comp]")

    # 3) Image overlays (memes, stickers) on output time.
    cur = "comp"
    idx = len([x for x in inputs if x == "-i"])   # next input index (layouts may have added images)
    for k, ov in enumerate(clip.get("overlays") or []):
        inputs += ["-loop", "1", "-i", _asset(ov["file"], "images")]
        o = mp.to_out_clamped(float(ov["at"]))
        e = min(dur, o + float(ov.get("dur", 2.0)))
        ow = int(W * float(ov.get("w", 0.45)))
        x = int(W * float(ov.get("x", 0.5)) - ow / 2)
        y = int(H * float(ov.get("y", 0.45)))
        g.append(f"[{idx}:v]scale={ow}:-1,format=rgba[ov{k}]")
        g.append(f"[{cur}][ov{k}]overlay={x}:{y}-h/2:enable='between(t\\,{o:.3f}\\,{e:.3f})':shortest=1[o{k}]")
        cur, idx = f"o{k}", idx + 1

    # 3b) Speaker cards: the round icon of a named collab partner while they talk (competitor study
    #     2026-12-06: biiino / V好きの一般人 / 白瀬 all show the partner's icon with their lines).
    for k, (png, spans, (cx_, cy_)) in enumerate(speaker_cards(clip, lines, cfg, fmt, st, tmp)):
        inputs += ["-loop", "1", "-i", png]
        en = tree_expr((f"between(t\\,{ln['start']:.3f}\\,{ln['end']:.3f})" for ln in spans), "+")
        g.append(f"[{cur}][{idx}:v]overlay=x={cx_}:y={cy_}:enable='{en}':shortest=1[sc{k}]")
        cur, idx = f"sc{k}", idx + 1

    # 4) Subtitles and text.
    # Flash: a two-step white flash at hand-picked moments (an impact, a reveal). `flash: [<source sec>]`
    for k, fsec in enumerate(clip.get("flash") or []):
        o = mp.to_out_clamped(float(fsec))
        g.append(f"[{cur}]eq=brightness=0.45:enable='between(t\\,{o:.3f}\\,{o + 0.05:.3f})',"
                 f"eq=brightness=0.18:enable='between(t\\,{o + 0.05:.3f}\\,{o + 0.14:.3f})'[fl{k}]")
        cur = f"fl{k}"
    g.append(f"[{cur}]ass=filename={ff_escape(ass_path)}:fontsdir={ff_escape(fonts_dir(st))},"
             f"format=yuv420p[outv]")

    # 5) Sound effects mixed on output time: hand-placed ones plus automatic cues.
    # Hand-placed SE: {at, key} (a sound of the SE list), {at, cat} (a category, varied per clip) or {at, file}.
    from .audiogen import SE_LEVEL, se_catalog, se_path, se_pick
    se_items, secat = [], se_catalog()
    for n, se in enumerate(clip.get("se") or []):
        if se.get("key"):
            path, cat = se_path(se["key"]), (secat.get(se["key"]) or {}).get("cat")
        elif se.get("cat"):
            import zlib
            path, cat = se_pick(se["cat"], zlib.crc32(str(clip.get("id", "")).encode()) + n), se["cat"]
        else:
            path, cat = _asset(se["file"], "se"), None
        vol = float(se.get("volume", (SE_LEVEL.get(cat, st["audio"]["se_volume"]) if cat else st["audio"]["se_volume"])
                           * float(cfg.get("se_gain", 1.0))))
        se_items.append((path, mp.to_out_clamped(float(se["at"])), vol))
    if clip.get("auto_se", cfg.get("auto_se", False)):
        se_items += auto_se(clip, lines, zooms, mp, st, fmt, taken=[t for _, t, _ in se_items])
    se_labels = []
    for k, (path, o, vol) in enumerate(se_items):
        inputs += ["-i", path]
        g.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,volume={vol},"
                 f"adelay={int(o * 1000)}:all=1[se{k}]")
        se_labels.append(f"[se{k}]")
        idx += 1
    g.append("[ca]aformat=channel_layouts=stereo[ca2]")
    # 6) BGM under everything, ducked by the voice (sidechain) so speech always wins.
    voice, beds = "ca2", []
    bgm = clip.get("bgm", cfg.get("bgm"))
    # Game's own music (owner 2026-11-25: check BGM overlap strictly). AST tags the source in 1 s hops.
    # auto: our BGM rests wherever the game already plays music; when that covers half the clip or
    # more, no BGM is added at all (the game's music is the bed). off: no check (not recommended).
    gm_mode = str(clip.get("game_music", cfg.get("game_music", "auto")))
    game_music = {"mode": gm_mode, "cover": 0.0, "spans_out": [], "bgm_dropped": False}
    if bgm and str(bgm).lower() != "none" and gm_mode == "auto":
        from .gamemusic import music_spans
        spans = []
        # Only the kept segments: a summary that picks scenes from a 4-hour stream (1018 c04l, start 130
        # → end 13976) ran the classifier over the whole window for over an hour before rendering.
        segs = clip.get("segments") or [[clip["start"], clip["end"]]]
        found = [s for a_, b_ in segs for s in music_spans(wd, src, float(a_), float(b_))]
        for a_, b_ in found:
            oa, ob = mp.to_out_clamped(float(a_)), mp.to_out_clamped(float(b_))
            if ob - oa > 0.8:
                spans.append((oa, ob))
        cover = sum(b_ - a_ for a_, b_ in spans) / max(dur, 1.0)
        game_music.update(cover=round(cover, 3), spans_out=[[round(a_, 2), round(b_, 2)] for a_, b_ in spans])
        # A clip may raise this (game_music_max_cover: 1.0) to keep our BGM in the gaps between the
        # game's songs: a menu-driven game with music only on some screens otherwise leaves dead air
        # (0926 c05l, メアリ姫の奪還: 51 % game music, 10 silent spans → dead_air fail).
        if cover >= float(clip.get("game_music_max_cover", cfg.get("game_music_max_cover", 0.5))):
            game_music["bgm_dropped"] = True
            print(f"  {clip.get('id')}: ゲーム内の曲が {cover * 100:.0f}% → 後付けBGMなし（ゲームの曲を活かす）")
            bgm = None
    if bgm and str(bgm).lower() != "none":
        from .audiogen import bgm_path

        from .audiogen import music_catalog
        cat = music_catalog()

        def _bgm_file(name):
            return name if os.path.isabs(str(name)) else bgm_path(str(name))

        def _gain(name):   # songs from the music list are evened out to the built-in BGM's loudness
            return float((cat.get(str(name)) or {}).get("gain_db") or 0.0)
        for nm in [bgm] + ([clip["bgm_switch"]["bgm"]] if clip.get("bgm_switch") else []) + \
                [sp["bgm"] for sp in clip.get("bgm_spots") or []]:
            if fmt != "short" and (cat.get(str(nm)) or {}).get("shorts_only"):
                raise ValueError(f"{clip.get('id')}: 曲「{nm}」はショート専用です（横型には使えません。曲リストを参照）")
        # Owner 2026-11-23: a long video's base song must be calm so the viewer can feel when things
        # heat up; energetic songs (大慌て, おどれグロッケンシュピール, battle, jingles) are spots only.
        if fmt != "short" and str(bgm) in cat and not cat[str(bgm)].get("long_base"):
            raise ValueError(f"{clip.get('id')}: 曲「{bgm}」はスポット用です（横型の土台の曲は 曲リストの「横型の土台OK」から選び、"
                             f"盛り上がる所だけ bgm_spots: [{{at, bgm, dur}}] で鳴らす）")
        db = float(clip.get('bgm_db', cfg.get('bgm_db', -22))) + _gain(bgm)
        # bgm_offset: start the track this many seconds in (a song's hook, not its intro).
        # bgm_switch {at: <source sec>, bgm, offset}: cross to a second track at the peak (転),
        # e.g. comical build-up → tension/hype from the moment things blow up.
        sw = clip.get("bgm_switch") or None
        t_sw = mp.to_out_clamped(float(sw["at"])) if sw else None
        if t_sw is not None and not (1.0 < t_sw < dur - 1.0):
            t_sw = None
        x = 0.4
        fo = 0.3 if fmt == "short" else 1.2   # Shorts loop: end on the punchline, not a long fade
        inputs += ["-stream_loop", "-1", "-ss", f"{float(clip.get('bgm_offset', 0)):.3f}", "-i", _bgm_file(bgm)]
        end1 = (t_sw + x) if t_sw is not None else dur
        g.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,asetpts=N/SR/TB,"
                 f"volume={db}dB,atrim=duration={end1:.3f},"
                 f"afade=t=in:d=0.6,afade=t=out:st={max(0.0, end1 - (x if t_sw is not None else fo)):.3f}"
                 f":d={x if t_sw is not None else fo}[bgmA]")
        idx += 1
        if t_sw is not None:
            inputs += ["-stream_loop", "-1", "-ss", f"{float(sw.get('offset', 0)):.3f}", "-i", _bgm_file(sw["bgm"])]
            db2 = float(sw.get("db", float(clip.get('bgm_db', cfg.get('bgm_db', -22))))) + _gain(sw["bgm"])
            g.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,asetpts=N/SR/TB,"
                     f"volume={db2}dB,atrim=duration={dur - t_sw:.3f},"
                     f"afade=t=in:d={x},afade=t=out:st={max(0.0, dur - t_sw - fo):.3f}:d={fo},"
                     f"adelay={int(t_sw * 1000)}:all=1[bgmB]")
            g.append("[bgmA][bgmB]amix=inputs=2:normalize=0:duration=longest[bgmX]")
            idx += 1
        else:
            g.append("[bgmA]anull[bgmX]")
        idx -= 1   # the shared `idx += 1` below accounts for the last BGM input
        # bgm_rest [[a, b], ...] (source sec): the BGM fades out over these spans and comes back after
        # (a fight where the game audio carries it, a quiet beat before the punchline).
        rests = [(mp.to_out_clamped(float(a)), mp.to_out_clamped(float(b))) for a, b in clip.get("bgm_rest") or []]
        rests = [(a, b) for a, b in rests if b - a > 0.5]
        rests += [tuple(x) for x in game_music["spans_out"]]   # never over the game's own music
        # bgm_mode: gaps (owner 2026-12-06, 椎名 channel: "BGM only at the right moments, never in the
        # way of the voices"): the BGM rests through every run of talk of 8 s or more and is heard only
        # in the intro, the pauses, scene changes and after a punchline.
        if str(clip.get("bgm_mode", cfg.get("bgm_mode", "bed"))) == "gaps":
            run_a = run_b = None
            talk = []
            for ln in sorted(lines, key=lambda l: l["start"]):
                if run_b is not None and ln["start"] - run_b <= 1.2:
                    run_b = max(run_b, ln["end"])
                else:
                    if run_a is not None:
                        talk.append((run_a, run_b))
                    run_a, run_b = ln["start"], ln["end"]
            if run_a is not None:
                talk.append((run_a, run_b))
            rests += [(a, b - 0.5) for a, b in talk if b - a >= 8.0]
        # bgm_spots [{at, bgm, dur, offset, db}]: a spot song for `dur` seconds from `at` (source sec), then
        # back to the base song. The base fades out under each spot, so only one song plays at a time.
        spots = []
        for sp in clip.get("bgm_spots") or []:
            o = mp.to_out_clamped(float(sp["at"]))
            d = min(float(sp.get("dur", 20)), dur - o)
            clash = sum(max(0.0, min(o + d, b_) - max(o, a_)) for a_, b_ in game_music["spans_out"])
            if clash > 0.3 * d:
                print(f"  {clip.get('id')}: スポット曲 {sp['bgm']}（{o:.0f}秒〜）はゲーム内の曲と重なるので鳴らさない")
                continue
            if d > 1.5:
                spots.append((o, d, sp))
        rests += [(o + 0.4, o + d - 0.4) for o, d, _ in spots]
        sp_labels = []
        for k, (o, d, sp) in enumerate(spots):
            inputs += ["-stream_loop", "-1", "-ss", f"{float(sp.get('offset', 0)):.3f}", "-i", _bgm_file(sp["bgm"])]
            idx += 1
            dbs = float(sp.get("db", clip.get("bgm_db", cfg.get("bgm_db", -22)))) + _gain(sp["bgm"])
            g.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,asetpts=N/SR/TB,volume={dbs}dB,"
                     f"atrim=duration={d:.3f},afade=t=in:d=0.5,afade=t=out:st={max(0.0, d - 1.0):.3f}:d=1.0,"
                     f"adelay={int(o * 1000)}:all=1[bsp{k}]")
            sp_labels.append(f"[bsp{k}]")
        base = "bgmX"
        if rests:
            chain, base = rest_volume_chain(rests, base)
            g += chain
        if sp_labels:
            g.append(f"[{base}]{''.join(sp_labels)}amix=inputs={1 + len(sp_labels)}:normalize=0:duration=first[bgmS]")
            base = "bgmS"
        g.append("[ca2]asplit=2[cav][cak]")
        g.append(f"[{base}][cak]sidechaincompress=threshold=0.008:ratio=12:attack=20:release=450:makeup=1[bgd]")
        voice, beds = "cav", ["[bgd]"]
        idx += 1
    if se_labels or beds:
        n = 1 + len(se_labels) + len(beds)
        g.append(f"[{voice}]{''.join(se_labels)}{''.join(beds)}amix=inputs={n}:normalize=0:duration=first[am]")
        aud = "am"
    else:
        aud = "ca2"
    g.append(f"[{aud}]atrim=duration={dur:.3f}[outa]")

    graph = os.path.join(tmp, "graph.txt")
    with open(graph, "w", encoding="utf-8") as fh:
        fh.write(";\n".join(g))

    enc = st["encode"]
    venc = ["-c:v", enc["encoder"]]
    if enc["encoder"] == "libx264":
        venc += ["-preset", os.environ.get("CLIPPER_PRESET", enc["preset"]), "-crf", str(enc["crf"]), "-profile:v", "high", *_vbv(enc),
                 "-threads", str(max(2, (os.cpu_count() or 8) // 2))]   # leave half the CPU to the rest of the PC
    else:
        venc += ["-preset", "p6", "-cq", str(enc["crf"]), "-b:v", "0"]
    stage1 = os.path.join(tmp, "stage1.mp4")
    from .progress import current
    prog, prog_args = current(), []
    if prog:  # live percentage on the progress page
        pfile = os.path.join(tmp, "ffprogress.txt")
        prog_args = ["-progress", pfile, "-nostats"]
        prog.watch_ffmpeg(f"r:{clip.get('id')}", pfile, dur)
    run([need("ffmpeg"), "-y", "-hide_banner", *prog_args, *inputs, *filter_script_args(graph),
         "-map", "[outv]", "-map", "[outa]", "-r", str(fps), *venc, "-pix_fmt", "yuv420p",
         "-c:a", "pcm_s16le", "-t", f"{dur:.3f}", "-f", "mov", stage1])
    if prog:
        prog.stop_watch()

    # 6) Two-pass loudness normalization (EBU R128) + true-peak limiter, video stream copied.
    part = out_path + ".part.mp4"   # never write over a file a browser may be playing
    normalize_loudness(stage1, part, st)
    replace_when_free(part, out_path)

    report = {"id": clip.get("id"), "format": fmt, "layout": layout, "out": out_path, "game_music": game_music,
              "duration": round(dur, 2), "segments": len(ranges),
              "chapters": [{"out": c["out"], "title": c["title"]} for c in clip.get("_chapters") or []],
              "removed_sec": round(float(clip["end"]) - float(clip["start"]) - dur, 2),
              "lines": len(lines), "fps": fps}
    report["ass"] = ass_path
    report["caption_cover"] = coverage(words, ranges, mp, lines, dur) if words else None
    # Auto-filled lines are raw ASR: list them for the editor to proofread into the script.
    fills = [ln for ln in lines if ln.get("_fill")]
    report["filled_lines"] = len(fills)
    if not fills:   # draft only: source-time lines placed at their output time for the editor
        for ln in clip.get("_fill_draft") or []:
            t = mp.to_out(float(ln["start"]))
            if t is not None:
                fills.append({**ln, "start": t})
    report["fill_draft"] = len(fills) - report["filled_lines"] if not report["filled_lines"] else 0
    if fills:
        with open(os.path.splitext(out_path)[0] + "_fill.txt", "w", encoding="utf-8") as f:
            f.write("# 台本にない発話を自動で字幕にした行（文字起こしそのまま）。誤りは台本に正しく書き足す。\n"
                    "# 出力時刻\t元動画の秒\t字幕\n")
            for ln in fills:
                f.write(f"{int(ln['start'] // 60)}:{ln['start'] % 60:04.1f}\t{ln.get('_src', '')}\t"
                        f"{ln['text'].replace(chr(10), '')}\n")
    # Output-time positions of each line (the page links unsure lines to the exact moment) and
    # of the punchlines (the long-video teaser is cut from them).
    report["line_times"] = {}
    for ln in lines:
        report["line_times"].setdefault(ln["text"].replace("\n", ""), round(ln["start"], 2))
    report["punch"] = {"emph": sum(1 for ln in lines if ln.get("emph") or ln.get("tone") == "shout"),
                       "zoom": len(zooms), "per_min": round(60 / max(dur, 1), 3)}
    report["emph_out"] = [[round(ln["start"], 2), round(ln["end"], 2)] for ln in lines if ln.get("emph")]
    # Where every sound effect and zoom lands (output time, before any opening is added), so a reviewer
    # can check each cue against the line it belongs to (owner 2026-12-08: SE in meaningless places).
    report["se_out"] = [[round(o, 2), os.path.basename(p)] for p, o, _ in se_items]
    report["zoom_out"] = [[round(z["out_start"], 2), z.get("style")] for z in zooms]
    report["open_line"] = opening_line(lines)
    report["ranges"] = ranges
    if fmt == "short":   # a cold open moves lines to the front: open_line is recomputed from these
        report["lines_out"] = [[round(ln["start"], 2), round(ln["end"], 2), ln["text"], ln.get("speaker")]
                               for ln in lines]
    if fmt == "short" and not report["open_line"]["ok"] and not clip.get("cold_open"):
        print(f"  {clip.get('id')}: 冒頭が弱い（最初の字幕 {report['open_line']['first_at']}秒「{report['open_line']['text']}」）"
              " → 話題がわかる一文から始める（_編集手順.md 冒頭ルール）")
    shutil.rmtree(tmp, ignore_errors=True)   # stage1 is uncompressed audio: hundreds of MB
    return report


def normalize_loudness(src, dst, st):
    """Two-pass EBU R128 to the style target; video stream copied."""
    au, enc = st["audio"], st["encode"]
    target = f"I={au['lufs']}:TP={au['true_peak']}:LRA={au['lra']}"
    err = run([need("ffmpeg"), "-hide_banner", "-i", src, "-vn", "-af", f"loudnorm={target}:print_format=json",
               "-f", "null", "-"])
    m = json.loads(err[err.rfind("{"):err.rfind("}") + 1])
    try:
        ok = math.isfinite(float(m["input_i"])) and float(m["input_i"]) > -70
    except (TypeError, ValueError):
        ok = False
    ln = (f"loudnorm={target}:measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}:"
          f"measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true," if ok else "")
    # A limiter that keeps the true peak lowers the loudness, and AAC raises peaks again. One
    # setting cannot satisfy both, so: encode, measure the result, correct the gain, repeat.
    lim = 10 ** ((au["true_peak"] - 0.5) / 20)
    gain, target = 0.0, float(au["lufs"])
    for _ in range(5):   # 2026-11-27: 3 rounds of ±3 dB were not always enough (a long ended at -17 LUFS)
        run([need("ffmpeg"), "-y", "-hide_banner", "-i", src, "-c:v", "copy", "-af",
             # limit at 4x the sample rate: catches inter-sample peaks that AAC would turn into overs
             f"{ln}volume={gain:.2f}dB,aresample=192000,alimiter=limit={lim:.3f}:level=false:attack=2:release=60,"
             f"aresample=48000", "-c:a", "aac", "-b:a", enc["audio_bitrate"], "-movflags", "+faststart", dst])
        i_lufs, tp = measure_loudness(dst)
        if i_lufs is None or (abs(i_lufs - target) <= 0.5 and tp <= -1.1):
            break
        if tp > -1.1:
            lim *= 10 ** ((-1.2 - tp) / 20)          # peaks over: limit harder
        gain += max(-6.0, min(6.0, target - i_lufs))  # loudness off: correct the gain
    return dst


def measure_loudness(path):
    """(integrated LUFS, true peak dBTP) of a file's audio, as qc measures it."""
    err = run([need("ffmpeg"), "-hide_banner", "-nostats", "-i", path, "-vn", "-af", "ebur128=peak=true",
               "-f", "null", "-"])
    i = re.findall(r"I:\s+(-?[\d.]+) LUFS", err)
    tp = re.findall(r"Peak:\s+(-?[\d.]+|-inf) dBFS", err)
    try:
        return float(i[-1]), float(tp[-1])
    except (IndexError, ValueError):
        return None, None


def replace_when_free(src, dst, tries=30):
    """os.replace that waits out Windows file locks (a browser tab or the page server still
    streaming the previous version of the video)."""
    import time
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(1.0)
    raise PermissionError(f"{dst} が開かれたままで上書きできません。ブラウザの動画タブを閉じてから再実行してください")


def pick_teaser(report, max_total=8.0, max_each=2.8, count=3):
    """Up to `count` punchline moments, spread over the video, for a cold open before the intro."""
    spans = [s for s in report.get("emph_out") or [] if s[1] - s[0] >= 0.6]
    if not spans:
        return []
    dur = report["duration"]
    picked = []
    for k in range(count):            # one from each part of the video
        part = [s for s in spans if k * dur / count <= s[0] < (k + 1) * dur / count]
        if part:
            s = max(part, key=lambda x: x[1] - x[0])
            a = max(0.0, s[0] - 0.25)
            picked.append([a, min(dur, a + max_each, s[1] + 0.45)])
    out, total = [], 0.0
    for a, b in picked:
        if total + (b - a) > max_total:
            break
        out.append([round(a, 3), round(b, 3)])
        total += b - a
    return out


def add_opening(main_path, report, intro, out_path, st, teaser=True, spans=None):
    """Long videos: [teaser of punchlines] + [channel intro] + [main]. The ASS used by qc is shifted
    by the opening length so the speech/telop check still lines up. Shorts pass `spans` (output
    time) for a cold open: the topic sentence first, then the story (分析と改善.md §8)."""
    enc = st["encode"]
    if spans is None:
        spans = pick_teaser(report) if teaser else []
    # Every teaser span and the main video are separate, input-seeked inputs. Trimming them all
    # from one input made ffmpeg hold every decoded frame up to the latest teaser span in memory
    # (tens of GB for a span 6-7 minutes in), which stalled the whole PC.
    inputs, g, parts = [], [], []
    for k, (a, b) in enumerate(spans):
        inputs += ["-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", main_path]
        g.append(f"[{k}:v]setpts=PTS-STARTPTS,fps=60,format=yuv420p,setsar=1[tv{k}]")
        g.append(f"[{k}:a]asetpts=PTS-STARTPTS,afade=t=in:d=0.05,"
                 f"afade=t=out:st={max(0.0, b - a - 0.12):.3f}:d=0.12[ta{k}]")
        parts.append(f"[tv{k}][ta{k}]")
    opening = sum(b - a for a, b in spans)
    if intro and os.path.exists(intro):
        n = len(spans)
        inputs += ["-i", intro]
        g.append(f"[{n}:v]scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,"
                 "fps=60,format=yuv420p,setsar=1[iv]")
        g.append(f"[{n}:a]aresample=48000,aformat=channel_layouts=stereo,loudnorm=I={st['audio']['lufs']}:"
                 f"TP={st['audio']['true_peak']}[ia]")
        parts.append("[iv][ia]")
        opening += media_info(intro)["duration"]
    if not parts:
        return None
    m = len(spans) + (1 if intro and os.path.exists(intro) else 0)
    inputs += ["-i", main_path]
    g.append(f"[{m}:v]fps=60,format=yuv420p,setsar=1[mv]")
    g.append(f"[{m}:a]aformat=channel_layouts=stereo[ma]")
    parts.append("[mv][ma]")
    g.append(f"{''.join(parts)}concat=n={len(parts)}:v=1:a=1[v][a]")
    tmp_out = out_path + ".tmp.mp4"
    venc = ["-c:v", enc["encoder"]]
    if enc["encoder"] == "libx264":
        venc += ["-preset", os.environ.get("CLIPPER_PRESET", enc["preset"]), "-crf", str(enc["crf"]), *_vbv(enc),
                 "-threads", str(max(2, (os.cpu_count() or 8) // 2))]
    run([need("ffmpeg"), "-y", "-hide_banner", *inputs, "-filter_complex", ";".join(g), "-map", "[v]", "-map", "[a]",
         *venc, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", enc["audio_bitrate"], "-movflags", "+faststart", tmp_out])
    # The intro and teaser change the programme loudness: normalize the joined video as a whole.
    normalize_loudness(tmp_out, out_path + ".norm.mp4", st)
    os.remove(tmp_out)
    replace_when_free(out_path + ".norm.mp4", out_path)
    # Shift every subtitle event by the opening length (qc compares them with what it hears).
    ass = report["ass"]
    txt = open(ass, encoding="utf-8-sig").read()

    def sh(m):
        def ts(x):
            h, mi, s = x.split(":")
            return int(h) * 3600 + int(mi) * 60 + float(s)

        def fmt(v):
            h, rem = divmod(v, 3600)
            mi, s = divmod(rem, 60)
            return f"{int(h)}:{int(mi):02d}:{s:05.2f}"
        return f"{m.group(1)}: {m.group(2)},{fmt(ts(m.group(3)) + opening)},{fmt(ts(m.group(4)) + opening)},"
    # `Comment:` lines carry the speaker icons' times for qc caption_icon: shift them too.
    txt = re.sub(r"(Dialogue|Comment): (\d+),([^,]+),([^,]+),", sh, txt)
    with open(ass, "w", encoding="utf-8-sig") as fh:
        fh.write(txt)
    report.update(opening=round(opening, 2), teaser=spans, duration=round(report["duration"] + opening, 2))
    if report.get("lines_out"):
        report["open_line"] = opening_line(lines_after_opening(report["lines_out"], spans, opening))
    report["line_times"] = {k: round(v + opening, 2) for k, v in report.get("line_times", {}).items()}
    return out_path



def add_outro(main_path, report, outro, out_path, st):
    """Shorts: append the end card (e.g. 「Twitchで配信中！」) after the punchline. The card is scaled
    to the Short's canvas and frame rate; the joined video is loudness-normalized as a whole."""
    if not (outro and os.path.exists(outro)):
        return None
    enc = st["encode"]
    info = media_info(main_path)
    W, H, fps = info["width"], info["height"], report.get("fps") or 60
    g = [f"[0:v]fps={fps},format=yuv420p,setsar=1[mv]", "[0:a]aformat=channel_layouts=stereo[ma]",
         f"[1:v]scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,"
         f"fps={fps},format=yuv420p,setsar=1[ov]",
         f"[1:a]aresample=48000,aformat=channel_layouts=stereo,loudnorm=I={st['audio']['lufs']}:"
         f"TP={st['audio']['true_peak']}[oa]",
         "[mv][ma][ov][oa]concat=n=2:v=1:a=1[v][a]"]
    tmp_out = out_path + ".tmp.mp4"
    venc = ["-c:v", enc["encoder"]]
    if enc["encoder"] == "libx264":
        venc += ["-preset", os.environ.get("CLIPPER_PRESET", enc["preset"]), "-crf", str(enc["crf"]), *_vbv(enc),
                 "-threads", str(max(2, (os.cpu_count() or 8) // 2))]
    run([need("ffmpeg"), "-y", "-hide_banner", "-i", main_path, "-i", outro, "-filter_complex", ";".join(g),
         "-map", "[v]", "-map", "[a]", *venc, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", enc["audio_bitrate"],
         "-movflags", "+faststart", tmp_out])
    normalize_loudness(tmp_out, out_path + ".norm.mp4", st)
    os.remove(tmp_out)
    replace_when_free(out_path + ".norm.mp4", out_path)
    extra = media_info(out_path)["duration"] - info["duration"]
    report.update(outro=round(extra, 2), duration=round(report["duration"] + extra, 2))
    return out_path

def load_words(wd):
    p = os.path.join(wd, "transcript.json")
    if not os.path.exists(p):
        return []
    return load_json(p).get("words", [])


def safe_name(s):
    return re.sub(r"[^\w\-]+", "_", s)[:40]
