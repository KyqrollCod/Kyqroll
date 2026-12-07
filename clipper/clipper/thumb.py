"""Long-video thumbnails in the shape popular JP clip channels use: huge outlined text, gradient key word 『』."""
import io
import subprocess
import os
import re

from PIL import Image, ImageDraw, ImageFont

from .common import fonts_dir, need


def grab_frame(src, t):
    p = subprocess.run([need("ffmpeg"), "-hide_banner", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", src,
                        "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"], stdout=subprocess.PIPE, check=True)
    return Image.open(io.BytesIO(p.stdout)).convert("RGB")


def _cover(img, W, H):
    r = max(W / img.width, H / img.height)
    img = img.resize((int(img.width * r + 0.5), int(img.height * r + 0.5)), Image.LANCZOS)
    x, y = (img.width - W) // 2, (img.height - H) // 2
    return img.crop((x, y, x + W, y + H))


def _runs(text):
    """Split 'バケモノ役満『ドラ一色』' into [(text, is_key)]: the word inside 『』 is the key."""
    out, pos = [], 0
    for m in re.finditer(r"『([^』]+)』", text):
        if m.start() > pos:
            out.append((text[pos:m.start()], False))
        out += [("『", False), (m.group(1), True), ("』", False)]
        pos = m.end()
    if pos < len(text):
        out.append((text[pos:], False))
    return out


def _trim_bars(img, thr=14, keep=0.6):
    """Cut black letterbox / pillarbox bars (a stream layout with a black strip above the game)."""
    m = img.convert("L").point(lambda v: 255 if v > thr else 0)
    rows = [y for y in range(m.height) if m.crop((0, y, m.width, y + 1)).getbbox()]
    if not rows:
        return img
    y0, y1 = rows[0], rows[-1] + 1
    # require a solid bar: the whole row is near-black, not just a dark scene
    bb = m.getbbox() or (0, 0, img.width, img.height)
    x0, x1 = bb[0], bb[2]
    if (x1 - x0) < img.width * keep or (y1 - y0) < img.height * keep:
        return img
    if (x0, y0, x1, y1) == (0, 0, img.width, img.height):
        return img
    return img.crop((x0, y0, x1, y1))


def lift_dark(img, target=105.0, max_gain=2.2):
    """Night levels and horror games give near-black frames that vanish in a feed. When the mean
    luminance is low, brighten toward `target` (gamma-like, so highlights do not clip first)."""
    import math
    from PIL import ImageStat
    mean = ImageStat.Stat(img.convert("L")).mean[0]
    if mean >= target * 0.8:
        return img
    goal = min(target, mean * max_gain)
    # Pure gamma: 255 stays 255 and bright HUD/faces compress instead of clipping to white.
    gamma = max(0.35, math.log(goal / 255) / math.log(max(mean, 1.0) / 255))
    lut = [int(255 * (i / 255) ** gamma + 0.5) for i in range(256)]
    return img.point(lut * 3)


STYLES = ("caption", "quotes", "face", "comment", "drama", "bubbles", "talk")
AUTO_STYLES = ("caption", "quotes", "face", "comment")   # drama (heavy mincho) only when asked: serious / horror
# Owner 2026-11-23: modelled on popular JP clip channels — text is the hero (heavy gothic, thick black
# outline + thin outer edge, gradient key words), stacked quotes with speaker icons, a big cut-out face.
# Readable and loud first; originality from the streamer's blue / Twitch purple accents and icons.
# bubbles (2026-12-05, from the top まじめにヤバシティ clip thumbnails): white speech bubbles with lines
# said in the clip across the top, a small context line + a huge payoff line at the bottom, the member's
# name as the key word in their official colour (palette = member). No character art (guideline).
# talk (2026-12-06, from @biiino_ch / @kirinuki_001 / @Vsukinoippanjin): the actual line said is the
# hero. Top: a small situation line on a plate (「途中から」「叶の後に」). Middle: the conversation as
# speaker-icon rows. Bottom: the punchline line, huge, in the key colour. The streamer's art big on
# the right, same place every time. The frame is zoomed in (thumbnail_focus) so stream overlays such
# as the chat box fall outside. thumbnail_text = "situation\npunchline" (one line → punchline only).


def _h(s):
    import hashlib
    return int(hashlib.md5(str(s).encode("utf-8")).hexdigest()[:8], 16)


def _pick(salt, seed, n_items, step=1):
    """Pick for seed "<stream>:<clip id>": a per-stream start plus the clip number, so the long videos
    of one stream never share a style/palette/font, and streams start at different places."""
    stream, _, cid = str(seed).rpartition(":")
    n = int(re.sub(r"\D", "", cid) or 0)
    return (_h(f"{salt}:{stream or seed}") + n * step) % n_items


def design(st, seed="", font=None, palette=None, style=None):
    th, fonts = st["thumbnail"], st.get("fonts") or {}
    pals = th.get("palettes") or {}
    auto = [k for k in th.get("auto_palettes") or sorted(pals) if k in pals] or ["red"]
    pk = palette if palette in pals else ("mono" if style == "drama" and "mono" in pals else auto[_pick("pal", seed, len(auto), 2)])
    cands = th.get("fonts") or ["mplus1p"]
    fk = font if font in fonts else (th.get("drama_font", "zenmincho") if style == "drama" else cands[_pick("font", seed, len(cands))])
    ffile = (fonts.get(fk) or [st["font_impact_file"]])[0]
    p = {"text": ["#FFFFFF", "#FFFFFF"], "key": ["#FF5A5A", "#C80000"], "stroke": "#000000", "outer": "#FFFFFF",
         "accent": "#E8202A", **(pals.get(pk) or {})}
    return {"font": os.path.join(fonts_dir(st), ffile), "font_key": fk, "palette": pk, **p}


def make_thumbnail(src, t, text, st, out_path, sticker=None, style=None, avatar=None, focus=None, seed="",
                   font=None, palette=None, quotes=None, partner=None, tag=None, host=None, zoom=None):
    """style: caption / quotes / face / comment / drama (unset → rotates per stream + clip number).
    quotes: [{"text", "speaker"}] lines said in the clip (for quotes / comment)."""
    style = style if style in STYLES else AUTO_STYLES[_pick("style", seed, len(AUTO_STYLES))]
    if style == "face" and not (avatar and os.path.exists(avatar)):
        style = "caption"
    if style in ("quotes", "comment", "bubbles") and not quotes:
        style = "caption"
    dz = design(st, seed, font, palette, style)
    _ICON_FONT["host"] = host
    W, H = st["thumbnail"]["size"]
    from PIL import ImageEnhance
    fr = lift_dark(_trim_bars(grab_frame(src, t)))
    if style == "talk" or focus or zoom:
        fx, fy = focus or (0.40, 0.45)                 # zoom in: overlays at the frame edges fall away
        z = max(1.0, float(zoom or 1.25))      # thumbnail_zoom: more zoom drops more of the edges
        cw, ch = int(fr.width / z), int(fr.height / z)
        x0 = int(min(max(0, fr.width * fx - cw / 2), fr.width - cw))
        y0 = int(min(max(0, fr.height * fy - ch / 2), fr.height - ch))
        fr = fr.crop((x0, y0, x0 + cw, y0 + ch))
    img = _cover(fr, W, H)
    img = ImageEnhance.Color(img).enhance(1.25)
    img = ImageEnhance.Contrast(img).enhance(1.08).convert("RGBA")
    lines = _lines(text, 3 if style == "face" else 2, split_at=5 if style == "face" else 9)
    if style == "talk":
        _talk(img, [x for x in str(text).replace("\\n", "\n").split("\n") if x.strip()], quotes or [], dz,
              avatar, partner)
    elif style == "bubbles":
        _shade(img, "bottom")
        _caption2(img, lines, dz)
        _bubbles(img, quotes[:3], dz)
    elif style == "drama":
        img = _vignette(ImageEnhance.Brightness(img.convert("RGB")).enhance(0.55)).convert("RGBA")
        f, size = _fit(dz, lines, W - 120, int(H * 0.62), 230)
        _block(img, lines, f, size, dz, W // 2, int(H * 0.52), anchor="mm")
    elif style == "face":
        _shade(img, "left")
        _sticker(img, avatar, dz, right=True, height=H * 0.92, bottom=0.06, inset=0.70)
        f, size = _fit(dz, lines, int(W * 0.64), int(H * 0.80), 210)
        _block(img, lines, f, size, dz, 36, H - 30, anchor="ld")
    else:
        _shade(img, "bottom")
        plain = "".join(lines).replace("『", "").replace("』", "")
        hl = ["".join(lines)] if style in ("quotes", "comment") and len(plain) <= 13 else lines
        budget = 0.44 if style not in ("quotes", "comment") else (0.30 if len(hl) == 1 else 0.40)
        f, size = _fit(dz, hl, W - 48, int(H * budget), 210)
        _block(img, hl, f, size, dz, W // 2, H - 22, anchor="md")
        top = H - 22 - int(size * 1.08 * len(hl))
        if style == "quotes":
            _quotes(img, quotes[:2], dz, avatar, partner, bottom=top - 10)
        elif style == "comment":
            q = quotes[0]
            _comment(img, q["text"], dz, bottom=top - 16, speaker=q.get("speaker") or "配信者", avatar=avatar,
                     partner=partner)
    _tag(img, dz, tag)
    img.convert("RGB").save(out_path, quality=95)
    return out_path


# ---------------------------------------------------------------------------------------------- parts
def _lines(text, max_lines, split_at=9):
    lines = [x for x in str(text).replace("\\n", "\n").split("\n") if x.strip()] or [str(text)]
    if len(lines) == 1 and len(lines[0].replace("『", "").replace("』", "")) > split_at and max_lines > 1:
        s = lines[0]
        k, e = s.find("『"), s.find("』")
        if 2 < k < len(s) - 2:
            cut = k
        elif 0 <= e < len(s) - 2:
            cut = e + 1
        else:
            cut = _jp_cut(s)
        lines = [s[:cut], s[cut:]]
    return lines[:max_lines]


def _jp_cut(s):
    """Where to break a Japanese line in two: right after a particle or punctuation (が/を/に/で/は/
    の/と/へ/も/て/、/！/？/→/…) closest to the middle, never inside a word (owner 2026-11-27:
    「マニュア／ル係」「顔でボタ／ン」). Falls back to the middle, nudged off small kana."""
    mid = len(s) / 2
    best = None
    for i in range(2, len(s) - 1):
        if s[i - 1] in "がをにではのとへもて、！？!?→…" and s[i] not in "』」）！？!?ー〜、。ゃゅょっャュョッ":
            if best is None or abs(i - mid) < abs(best - mid):
                best = i
    if best is not None and abs(best - mid) <= len(s) * 0.3:
        return best
    # next best: a word start (hiragana followed by kanji / katakana), e.g. 喋り疲れた｜直後に
    def kind(c):
        return "h" if "ぁ" <= c <= "ゟ" else ("k" if ("一" <= c <= "鿿" or "ァ" <= c <= "ヿ") else "o")
    ws = [i for i in range(2, len(s) - 1) if kind(s[i - 1]) == "h" and kind(s[i]) == "k"]
    if ws:
        w = min(ws, key=lambda i: abs(i - mid))
        if abs(w - mid) <= len(s) * 0.3:
            return w
    cut = len(s) // 2
    while cut < len(s) - 1 and s[cut] in "』」）！？ー〜、。ゃゅょっャュョッ":
        cut += 1
    return cut


def _font(dz, size):
    return ImageFont.truetype(dz["font"], size)


def _w(f, line):
    # Measure exactly what _text_layer draws: a 『 or 』 whose partner is on the other line is drawn
    # (12/7: 『ああ、／鶏の餌ね』 was measured without it and ran 230 px off the cover).
    d = ImageDraw.Draw(Image.new("L", (1, 1)))
    return sum(d.textlength(s, font=_af(f, s))
               for s, _ in _split_ascii([(s, k) for s, k in _runs(line) if s not in ("『", "』")]))


def _fit(dz, lines, max_w, max_h, start):
    size = start
    while size > 40:
        f = _font(dz, size)
        if max(_w(f, ln) for ln in lines) + size * 0.4 <= max_w and size * 1.08 * len(lines) <= max_h:
            return f, size
        size -= 4
    return _font(dz, size), size


def _grad(w, h, c1, c2):
    g = Image.new("RGBA", (w, h))
    a, b = Image.new("RGBA", (w, h), c1), Image.new("RGBA", (w, h), c2)
    mask = Image.linear_gradient("L").resize((w, h))
    return Image.composite(b, a, mask)


_FW = {c: chr(ord(c) + 0xFEE0) for c in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz!?%+&#"}


def _split_ascii(runs):
    """Split runs so ASCII letters/digits become their own pieces (drawn with the Latin face)."""
    import re as _re
    out = []
    for s, k in runs:
        for piece in _re.findall(r"[0-9A-Za-z%+#&]+|[^0-9A-Za-z%+#&]+", s):
            out.append((piece, k))
    return out


_AF = {}


def _af(f, s):
    """Font for a piece: ASCII letters/digits use Dela Gothic One (its Latin is compact and as heavy
    as the kana, owner 2026-11-27: 「1v1」 looked thin), scaled up a little; everything else uses f."""
    import re as _re
    if not _re.fullmatch(r"[0-9A-Za-z%+#&]+", s):
        return f
    key = (f.path, f.size)
    if key not in _AF:
        dela = os.path.join(os.path.dirname(f.path), "DelaGothicOne-Regular.ttf")
        _AF[key] = ImageFont.truetype(dela if os.path.exists(dela) else f.path, int(f.size * 1.12))
    return _AF[key]


def _full_width(t):
    """Half-width letters and digits are thin in Japanese display fonts; the full-width forms are as
    heavy as the kana around them (owner 2026-11-27: 「1v1」 looked thin and lost its punch)."""
    return "".join(_FW.get(c, c) for c in t)


def _text_layer(line, f, size, dz, fill=None):
    """One line: drop shadow, thin outer edge, thick black outline, gradient fill (key word in 『』
    gets the key gradient, the brackets themselves are dropped)."""
    from PIL import ImageFilter
    runs = _split_ascii([(s, k) for s, k in _runs(line) if s not in ("『", "』")])
    sw = max(5, int(size * 0.14))
    so = sw + max(3, int(size * 0.05)) if dz.get("outer") else sw
    pad = so + 12
    w = int(sum(ImageDraw.Draw(Image.new("L", (1, 1))).textlength(s, font=_af(f, s)) for s, _ in runs)) + pad * 2
    h = int(size * 1.25) + pad * 2
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    shadow = Image.new("L", (w, h), 0)
    outer = Image.new("L", (w, h), 0)
    inner = Image.new("L", (w, h), 0)
    ds, do, di = ImageDraw.Draw(shadow), ImageDraw.Draw(outer), ImageDraw.Draw(inner)
    x = pad
    fills = []
    for s, key in runs:
        fo = _af(f, s)
        yo = pad - (int(f.size * 0.10) if fo is not f else 0)
        ds.text((x + 5, yo + 7), s, font=fo, fill=255, stroke_width=so, stroke_fill=255)
        do.text((x, yo), s, font=fo, fill=255, stroke_width=so, stroke_fill=255)
        di.text((x, yo), s, font=fo, fill=255, stroke_width=sw, stroke_fill=255)
        m = Image.new("L", (w, h), 0)
        ImageDraw.Draw(m).text((x, yo), s, font=fo, fill=255)
        fills.append((m, dz["key"] if key else (fill or dz["text"])))
        x += ImageDraw.Draw(Image.new("L", (1, 1))).textlength(s, font=fo)
    layer.paste(Image.new("RGBA", (w, h), (0, 0, 0, 150)), (0, 0), shadow.filter(ImageFilter.GaussianBlur(6)))
    if dz.get("outer"):
        layer.paste(Image.new("RGBA", (w, h), dz["outer"]), (0, 0), outer)
    layer.paste(Image.new("RGBA", (w, h), dz["stroke"]), (0, 0), inner)
    top, bot = pad + int(size * 0.15), pad + int(size * 1.05)
    for m, cols in fills:
        c1, c2 = (cols, cols) if isinstance(cols, str) else cols
        g = Image.new("RGBA", (w, h), c1)
        g.paste(_grad(w, max(2, bot - top), c1, c2), (0, top))
        g.paste(Image.new("RGBA", (w, h - bot), c2), (0, bot)) if h - bot > 0 else None
        layer.paste(g, (0, 0), m)
    return layer, pad


def _block(img, lines, f, size, dz, x, y, anchor="md", fill=None):
    """Stack lines. anchor: md = centre-bottom at (x, y); mm = centre-middle; ld = left-bottom."""
    layers = [_text_layer(ln, f, size, dz, fill) for ln in lines]
    lh = int(size * 1.08)
    total = lh * len(lines)
    y0 = y - total if anchor in ("md", "ld") else y - total // 2
    for k, (ly, pad) in enumerate(layers):
        lx = x - ly.width // 2 if anchor in ("md", "mm") else x - pad
        img.alpha_composite(ly, (int(lx), int(y0 + k * lh - pad - size * 0.12)))


def _shade(img, side):
    W, H = img.size
    g = Image.linear_gradient("L")
    if side == "bottom":
        m = g.resize((W, int(H * 0.55))).point(lambda v: int(v * 0.78))
        img.alpha_composite(Image.merge("RGBA", (*[Image.new("L", m.size, 0)] * 3, m)), (0, H - m.height))
    else:
        m = g.rotate(90, expand=True).resize((int(W * 0.7), H)).point(lambda v: int(v * 0.62))
        img.alpha_composite(Image.merge("RGBA", (*[Image.new("L", m.size, 0)] * 3, m)), (0, 0))


def _vignette(img):
    from PIL import ImageFilter
    W, H = img.size
    m = Image.new("L", (W, H), 0)
    ImageDraw.Draw(m).ellipse([-W * 0.15, -H * 0.25, W * 1.15, H * 1.25], fill=255)
    m = m.filter(ImageFilter.GaussianBlur(90))
    return Image.composite(img, Image.new("RGB", (W, H), (0, 0, 0)), m)


def _sticker(img, art_path, dz, right=True, height=None, bottom=0.10, inset=0.80, bust=False):
    """The streamer's art as a cut-out sticker: white outline + soft shadow, big on one side.
    bust: full-body standing art is cut to head-and-chest first (the face must read)."""
    from PIL import ImageFilter
    W, H = img.size
    art = Image.open(art_path).convert("RGBA")
    if bust:
        art = _bust(art)
    r = (height or H * 1.12) / art.height
    art = art.resize((int(art.width * r), int(art.height * r)), Image.LANCZOS)
    a = art.split()[3]
    edge = a.filter(ImageFilter.MaxFilter(17))
    x = W - int(art.width * inset) if right else -int(art.width * (1 - inset))
    y = H - art.height + int(H * bottom)
    sh = Image.new("RGBA", art.size, (0, 0, 0, 0))
    sh.putalpha(edge.filter(ImageFilter.GaussianBlur(10)).point(lambda v: int(v * 0.6)))
    img.alpha_composite(sh, (x + 8, y + 10))
    rim = Image.new("RGBA", art.size, dz.get("outer") or "#FFFFFF")
    rim.putalpha(edge)
    img.alpha_composite(rim, (x, y))
    img.alpha_composite(art, (x, y))


def _is_full_body(art):
    """Official standing art (宣材・立ち絵) is a tall full-body cut-out; avatar stickers are not."""
    bb = art.split()[3].getbbox() or (0, 0, art.width, art.height)
    return (bb[3] - bb[1]) > 1.3 * (bb[2] - bb[0]), bb


def _bust(art, keep=0.42):
    """Head-to-chest crop of full-body art, so the face reads at thumbnail size."""
    full, bb = _is_full_body(art)
    if not full:
        return art
    h = int((bb[3] - bb[1]) * keep)
    x0, x1 = bb[0], bb[2]
    if x1 - x0 > 0.9 * h:
        # a wide pose (raised arm, open coat) would reach into the text: keep a window on the face,
        # fading the cut sides so no straight white rim shows
        fx = (_face_box(art)[0] + _face_box(art)[2]) / 2
        half = int(0.45 * h)
        x0 = int(min(max(bb[0], fx - half), bb[2] - 2 * half))
        x1 = x0 + 2 * half
    out = art.crop((x0, bb[1], x1, bb[1] + h))
    fade = max(1, int(out.width * 0.08))
    a = out.split()[3]
    for side, cut in ((0, x0 > bb[0]), (1, x1 < bb[2])):
        if cut:
            g = Image.linear_gradient("L").rotate(90 if side == 0 else -90, expand=True).resize((fade, out.height))
            box = (0, 0, fade, out.height) if side == 0 else (out.width - fade, 0, out.width, out.height)
            a.paste(Image.composite(a.crop(box), Image.new("L", (fade, out.height), 0), g), box[:2])
    out.putalpha(a)
    return out


def _face_box(art):
    """Square around the face of full-body art: the alpha mass in the head band picks the centre."""
    full, bb = _is_full_body(art)
    if not full:
        w, h = art.size
        return (int(w * .15), int(h * .10), int(w * .80), int(h * .75))
    h = bb[3] - bb[1]
    side = int(h * 0.17)
    band = art.split()[3].crop((bb[0], bb[1] + int(h * 0.08), bb[2], bb[1] + int(h * 0.22)))
    cols = [sum(band.crop((x, 0, x + 1, band.height)).getdata()) for x in range(band.width)]
    tot = sum(cols) or 1
    cx = bb[0] + sum(i * v for i, v in enumerate(cols)) / tot
    top = bb[1] + int(h * 0.07)
    x0 = int(min(max(0, cx - side / 2), art.width - side))
    return (x0, top, x0 + side, top + side)


def _icon(kind, avatar, label, accent, size, image=None):
    """Square speaker icon: `image` (a face cut from the stream, per quote), else the streamer's face
    from her art, else a coloured tile with an initial: the label, the host's name (package
    `streamer`, so a solo stream without art gets 「春」 rather than 「？」), or the speaker's own name."""
    if image and os.path.exists(image):
        art = Image.open(image).convert("RGBA")
        w, h = art.size
        m = min(w, h)
        ic = art.crop(((w - m) // 2, (h - m) // 2, (w - m) // 2 + m, (h - m) // 2 + m)).resize((size, size), Image.LANCZOS)
    elif kind == "配信者" and avatar and os.path.exists(avatar):
        art = Image.open(avatar).convert("RGBA")
        ic = art.crop(_face_box(art)).resize((size, size), Image.LANCZOS)
        bg = Image.new("RGBA", (size, size), "#D9F3FF")
        bg.alpha_composite(ic)
        ic = bg
    else:
        ic = Image.new("RGBA", (size, size), "#FF8A1F" if kind == "相手" else (accent if kind == "配信者" else "#8A8F98"))
        d = ImageDraw.Draw(ic)
        name = label or (_ICON_FONT.get("host") if kind == "配信者" else
                         (kind if kind not in ("相手", "読み上げ", "リスナー") else ""))
        ch = (name or "？")[:1]
        f = ImageFont.truetype(_ICON_FONT["path"], int(size * 0.62)) if _ICON_FONT["path"] else None
        if f:
            d.text((size / 2, size / 2), ch, font=f, fill="#FFFFFF", anchor="mm")
    frame = Image.new("RGBA", (size + 12, size + 12), "#FFFFFF")
    frame.alpha_composite(ic, (6, 6))
    ImageDraw.Draw(frame).rectangle([0, 0, size + 11, size + 11], outline=accent, width=4)
    return frame


_ICON_FONT = {"path": None, "host": None}


def _quotes(img, quotes, dz, avatar, partner, bottom):
    """Up to two lines said in the clip, stacked above the headline, each with its speaker icon."""
    _ICON_FONT["path"] = dz["font"]
    W, H = img.size
    rows = []
    for q in quotes:
        txt = str(q.get("text", "")).strip()
        if txt:
            rows.append((txt, q.get("speaker") or "配信者"))
    if not rows:
        return
    size = 78
    f = _font(dz, size)
    while size > 44 and max(_w(f, t) for t, _ in rows) > W * 0.78:
        size -= 4
        f = _font(dz, size)
    lh = int(size * 1.35)
    y = bottom - lh * len(rows)
    fills = [["#FFFFFF", "#FFFFFF"], dz["key"]]
    for k, (txt, spk) in enumerate(rows):
        ic = _icon(spk, avatar, partner if spk == "相手" else ("リスナー" if spk == "読み上げ" else ""), dz["accent"], int(size * 1.05))
        img.alpha_composite(ic, (28, int(y + k * lh)))
        ly, pad = _text_layer(txt, f, size, {**dz, "key": fills[k % 2]}, fill=fills[k % 2])
        img.alpha_composite(ly, (28 + ic.width + 14 - pad, int(y + k * lh - pad - size * 0.05)))


def _talk(img, lines, quotes, dz, avatar, partner):
    """talk style: situation plate (top-left), speaker-icon conversation rows, huge punchline (bottom),
    the streamer's art big on the right."""
    from PIL import ImageFilter
    _ICON_FONT["path"] = dz["font"]
    W, H = img.size
    has_art = bool(avatar and os.path.exists(avatar))
    # smooth left-to-right darkening that fades to nothing (no seam where it ends)
    gw = int(W * 0.78)
    m = Image.linear_gradient("L").rotate(90, expand=True).resize((gw, H)).point(lambda v: int(((255 - v) / 255) ** 1.4 * 150))
    img.alpha_composite(Image.merge("RGBA", (*[Image.new("L", m.size, 0)] * 3, m)), (0, 0))
    _shade(img, "bottom")
    full = has_art and _is_full_body(Image.open(avatar).convert("RGBA"))[0]
    if full:
        # the stream frame becomes a soft backdrop (its own avatar, clock and overlays would fight the
        # text and the art), then the official art goes bust-up at the bottom right, face clear of the text
        from PIL import ImageEnhance
        bg = ImageEnhance.Brightness(img.convert("RGB").filter(ImageFilter.GaussianBlur(6))).enhance(0.78)
        img.paste(bg.convert("RGBA"), (0, 0))
        _sticker(img, avatar, dz, right=True, height=H * 1.0, bottom=0.0, inset=0.88, bust=True)
    elif has_art:
        _sticker(img, avatar, dz, right=True, height=H * 0.98, bottom=0.08, inset=0.62)
    text_w = int(W * (0.60 if full else 0.70 if has_art else 0.94))
    ctx, punch = (lines[0], lines[-1]) if len(lines) >= 2 else (None, (lines or [""])[0])
    if "『" not in punch:
        punch = "『" + punch + "』"
    # punchline: as big as fits (one line, or two if it is long)
    pl = [punch] if len(punch) <= 12 else ["『" + x.replace("『", "").replace("』", "") + "』"
                                            for x in _lines(punch.replace("『", "").replace("』", ""), 2, 9)]
    # with bust-up art the punchline may run across her chest (the face sits higher), as the
    # reference channels do: bigger words, less dead space on the left
    f, size = _fit(dz, pl, (int(W * 0.84) if full else text_w) - 20, int(H * 0.40), 230)
    _block(img, pl, f, size, dz, 26, H - 24, anchor="ld")
    top_of_punch = H - 24 - int(size * 1.08 * len(pl))
    # situation plate, top-left (leave the tag corner free)
    y = 82
    if ctx:
        cs = 66 if full else 54
        cf = _font(dz, cs)
        while cs > 32 and _w(cf, ctx) > text_w - 60:
            cs -= 2
            cf = _font(dz, cs)
        d = ImageDraw.Draw(img)
        tw = int(_w(cf, ctx))
        d.rounded_rectangle([22, y, 22 + tw + 40, y + int(cs * 1.45)], radius=12, fill="#FFFFFF")
        d.text((42, y + int(cs * 1.45) // 2), ctx.replace("『", "").replace("』", ""), font=cf, fill="#111111",
               anchor="lm")
        y += int(cs * 1.45) + 18
    # conversation rows between the plate and the punchline
    rows = [(str(q.get("text", "")).strip(), q.get("speaker") or "配信者", q.get("icon")) for q in quotes
            if str(q.get("text", "")).strip()][:2]
    if rows:
        room = top_of_punch - 10 - y
        qs = 80 if full else 64
        qf = _font(dz, qs)
        row_w = int(W * 0.68) if full else text_w
        while qs > 36 and (max(_w(qf, r[0]) for r in rows) > row_w - qs * 1.3 - 40 or qs * 1.3 * len(rows) > room):
            qs -= 4
            qf = _font(dz, qs)
        lh = int(qs * 1.3)
        y0 = top_of_punch - 10 - lh * len(rows) if room > lh * len(rows) else y
        if full and room > lh * len(rows):     # no dead band under the plate: rows sit mid-way
            y0 = y + (room - lh * len(rows)) // 2
        for k, (txt, spk, icon) in enumerate(rows):
            ic = _icon(spk, avatar, partner if spk == "相手" else ("リスナー" if spk == "読み上げ" else ""),
                       dz["accent"], int(qs * 0.95), image=icon)
            img.alpha_composite(ic, (26, int(y0 + k * lh)))
            col = ("#FFFFFF", "#FFE14D")[k % 2] if full else "#FFFFFF"   # rows told apart by colour
            ly, pad = _text_layer(txt, qf, qs, {**dz, "outer": None}, fill=col)
            img.alpha_composite(ly, (26 + ic.width + 12 - pad, int(y0 + k * lh - pad - qs * 0.08)))


def _caption2(img, lines, dz):
    """Bottom caption: one line → huge; two lines → a smaller context line over a huge payoff line."""
    W, H = img.size
    if len(lines) == 1:
        f, size = _fit(dz, lines, W - 40, int(H * 0.30), 220)
        _block(img, lines, f, size, dz, W // 2, H - 14, anchor="md")
        return
    f2, s2 = _fit(dz, lines[-1:], W - 40, int(H * 0.27), 200)
    f1, s1 = _fit(dz, lines[:1], W - 80, int(s2 * 0.66), int(s2 * 0.66))
    _block(img, lines[-1:], f2, s2, dz, W // 2, H - 14, anchor="md")
    _block(img, lines[:1], f1, s1, dz, W // 2, H - 14 - int(s2 * 1.06), anchor="md")


def _bubbles(img, quotes, dz):
    """Up to three white speech bubbles (lines said in the clip) across the top: right, left, right."""
    W, H = img.size
    d0 = ImageDraw.Draw(img)
    spots = [("r", 22), ("l", 96), ("r", 200)]
    for k, q in enumerate(q for q in quotes if str(q.get("text", "")).strip()):
        if k >= len(spots):
            break
        rows = [x for x in str(q["text"]).replace("\\n", "\n").split("\n") if x.strip()][:2]
        size = 58
        f = _font(dz, size)
        while size > 34 and max(d0.textlength(r, font=f) for r in rows) > W * 0.40:
            size -= 2
            f = _font(dz, size)
        tw = int(max(d0.textlength(r, font=f) for r in rows))
        bw, bh = tw + 56, int(size * 1.22 * len(rows) + 40)
        side, y = spots[k]
        x = W - bw - 26 if side == "r" else 26
        card = Image.new("RGBA", (bw + 12, bh + 40), (0, 0, 0, 0))
        d = ImageDraw.Draw(card)
        tx = int(bw * (0.28 if side == "r" else 0.72))
        tail = [(tx - 18, bh - 6), (tx + 18, bh - 6), (tx + (-26 if side == "r" else 26), bh + 30)]
        d.rounded_rectangle([6, 6, bw + 6, bh + 6], radius=30, fill=(0, 0, 0, 90))   # soft drop
        d.polygon(tail, fill="#FFFFFF", outline="#111111", width=5)
        d.rounded_rectangle([0, 0, bw, bh], radius=30, fill="#FFFFFF", outline="#111111", width=5)
        d.polygon([(tx - 13, bh - 8), (tx + 13, bh - 8), (tx + (-20 if side == "r" else 20), bh + 22)], fill="#FFFFFF")
        col = q.get("color") or "#111111"
        for i, r in enumerate(rows):
            d.text((bw // 2, 20 + int(size * 1.22 * (i + 0.5))), r, font=f, fill=col, anchor="mm")
        img.alpha_composite(card, (int(x), int(y)))


def _comment(img, text, dz, bottom, speaker="配信者", avatar=None, partner=None):
    """A card holding one line said in the clip, with who said it: the streamer's face + her name,
    the partner's tile + name, or the listener icon + 'コメント' for a chat line read aloud."""
    W, H = img.size
    size = 64
    f = _font(dz, size)
    while size > 40 and _w(f, text) > W * 0.70:
        size -= 4
        f = _font(dz, size)
    tw = int(_w(f, text))
    bw, bh = tw + 200, int(size * 1.9)
    x, y = 30, bottom - bh
    card = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle([0, 0, bw - 1, bh - 1], radius=26, fill="#FFFFFF", outline="#111111", width=5)
    r = int(bh * 0.36)
    cx, cy = 26 + r, bh // 2
    lf = _font(dz, 24)
    if speaker == "読み上げ":
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill="#4A90E2")
        d.ellipse([cx - r * 0.36, cy - r * 0.62, cx + r * 0.36, cy + r * 0.1], fill="#FFFFFF")
        d.pieslice([cx - r * 0.7, cy + r * 0.05, cx + r * 0.7, cy + r * 1.3], 180, 360, fill="#FFFFFF")
        name, col = "コメント", "#4A90E2"
    else:
        _ICON_FONT["path"] = dz["font"]
        ic = _icon(speaker, avatar, partner or "", dz["accent"], 2 * r - 12)
        m = Image.new("L", ic.size, 0)
        ImageDraw.Draw(m).ellipse([0, 0, ic.width - 1, ic.height - 1], fill=255)
        card.paste(ic, (cx - ic.width // 2, cy - ic.height // 2 - 6), m)
        name = "ろあろああ" if speaker == "配信者" else (partner or "")
        col = dz["accent"]
    if name:
        d.text((cx, bh - 6), name, font=lf, fill=col, anchor="md")
    d.text((cx + r + 22, bh // 2), text, font=f, fill="#111111", anchor="lm")
    img.alpha_composite(card, (x, y))


def _tag(img, dz, txt=None):
    """Small channel tag top-left in the accent colour (the series' own mark). `txt` comes from the
    package's `thumb_tag` (e.g. 【切り抜き】, which the まじめにヤバシティ guideline requires on thumbnails)."""
    W, H = img.size
    size = 30 if not txt else 40
    txt = txt or "ろあろああ"
    f = _font(dz, size)
    d = ImageDraw.Draw(img)
    w = int(d.textlength(txt, font=f))
    h = int(size * 1.55)
    d.rounded_rectangle([18, 16, 18 + w + 30, 16 + h], radius=10, fill=dz["accent"])
    d.text((18 + 15, 16 + h // 2), txt, font=f, fill="#FFFFFF", anchor="lm")


def make_short_cover(src, t, text, st, out_path, avatar=None, seed="", palette=None, font=None, focus=None, tag=None):
    """Vertical cover for a Short (1080x1920). Owner 2026-11-27: the first version was weak (small
    text, dark frame). Now: the payoff frame zoomed in and brightened so the situation reads at a
    glance, a huge two-line headline on a dark plate across the top (the second line, the payoff,
    in the key gradient), the streamer's art small in a corner as a reaction, the channel tag."""
    from PIL import ImageEnhance
    W, H = 1080, 1920
    dz = design(st, seed, font, palette, "caption")
    fr = lift_dark(grab_frame(src, t), target=125.0, max_gain=3.0)
    fx, fy = focus or (0.5, 0.5)
    z = 1.35                                           # zoom into the action
    cw, ch = int(fr.width / z), int(fr.height / z)
    x0 = int(min(max(0, fr.width * fx - cw / 2), fr.width - cw))
    y0 = int(min(max(0, fr.height * fy - ch / 2), fr.height - ch))
    img = _cover(fr.crop((x0, y0, x0 + cw, y0 + ch)), W, H)
    img = ImageEnhance.Color(img).enhance(1.3)
    img = ImageEnhance.Contrast(img).enhance(1.12)
    img = ImageEnhance.Brightness(img).enhance(1.08).convert("RGBA")
    raw = [x for x in str(text).replace("\\n", "\n").split("\n") if x.strip()]
    if len(raw) == 1:
        raw = _lines(raw[0], 2, split_at=7)
    if len(raw) >= 2 and not any("『" in x for x in raw):
        raw = raw[:-1] + ["『" + raw[-1] + "』"]          # the payoff line gets the key colour
    lines = raw[:3]
    f, size = _fit(dz, lines, W - 60, int(H * 0.27), 270)
    plate_h = int(size * 1.08 * len(lines) + size * 0.75)
    plate = Image.new("RGBA", (W, plate_h + 40), (0, 0, 0, 0))
    ImageDraw.Draw(plate).rectangle([0, 0, W, plate_h], fill=(0, 0, 0, 175))
    g = Image.linear_gradient("L").resize((W, 40)).point(lambda v: int(175 * (255 - v) / 255))
    plate.paste(Image.new("RGBA", (W, 40), (0, 0, 0, 175)), (0, plate_h), g)
    img.alpha_composite(plate, (0, int(H * 0.05)))
    _block(img, lines, f, size, dz, W // 2, int(H * 0.05) + int(size * 0.35) + int(size * 1.08 * len(lines)), anchor="md")
    if avatar and os.path.exists(avatar):
        _sticker(img, avatar, dz, right=True, height=H * 0.26, bottom=0.02, inset=0.78)
    _tag(img, dz, tag)
    img.convert("RGB").save(out_path, quality=92)
    return out_path


def best_frame(src, a, b, n=10):
    """Pick the most telling frame in [a, b] for a cover: not too dark or washed out, colourful and
    detailed (a fight, a car, a board) rather than a wall, a black loading screen or a menu of text.
    Score = contrast + colourfulness + edge density, with dark/blank frames rejected."""
    import numpy as np
    from PIL import ImageFilter
    best, best_t = -1.0, (a + b) / 2
    for k in range(n):
        t = a + (b - a) * (k + 0.5) / n
        try:
            im = grab_frame(src, t).resize((320, 180))
        except Exception:
            continue
        x = np.asarray(im, dtype=np.float32)
        lum = x.mean(axis=2)
        if lum.mean() < 35 or lum.mean() > 225:
            continue
        rg, yb = x[..., 0] - x[..., 1], 0.5 * (x[..., 0] + x[..., 1]) - x[..., 2]
        colour = float(np.sqrt(rg.std() ** 2 + yb.std() ** 2) + 0.3 * np.sqrt(rg.mean() ** 2 + yb.mean() ** 2))
        edges = float(np.asarray(im.convert("L").filter(ImageFilter.FIND_EDGES), dtype=np.float32).mean())
        score = lum.std() * 0.6 + colour * 0.8 + edges * 2.0 + min(lum.mean(), 140) * 0.25
        if score > best:
            best, best_t = score, t
    return best_t
