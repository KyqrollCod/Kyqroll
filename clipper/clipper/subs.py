"""Subtitle lines from word timestamps, and ASS documents for shorts and long videos."""
import math
import re

from .common import apply_glossary, ass_color

def dw(text):
    """Display width in full-width characters: half-width ASCII counts as ~0.55."""
    return sum(0.55 if ord(c) < 128 else 1.0 for c in text)


PUNCT_BREAK = re.compile(r"[。！？!?…]$")
# Characters no Japanese word starts with: text after a pause that begins with one of these is the
# rest of the word before the pause (クソドヤ⏸っちゃった, おも⏸んない), so the pause must not cut there.
NO_WORD_START = re.compile(r"^[っッんンゃゅょャュョぁぃぅぇぉァィゥェォー]")
SOFT_BREAK = re.compile(r"[、,，]$")


HANG = "、。，,．.！？!?…"
# A full-width glyph of the telop font is this share of the ASS font size wide. libass scales a face so
# that its ascent + descent equal the font size, so the advance is unitsPerEm / (winAscent + winDescent):
# Rounded M+ Black 1000/1395 = 0.717 (checked 2026-12-08 on a rendered long frame: 17 characters at 150
# drew 1839 px with the outline). The old 0.65 came from Zen Kaku Gothic and let long rows run off the frame.
GLYPH = 0.717
# Advance of a tone face relative to the telop face (measured with PIL on 来月の給料は3万円です: Rounded M+
# Black 0.969 em, Dela Gothic One 0.989, Zen Old Mincho Black 0.961), for keeping rows inside the frame.
FACE_ADVANCE = {"Dela Gothic One": 1.03, "Zen Old Mincho Black": 1.0}
_NUM = re.compile(r"[0-9０-９][0-9０-９,，.．]*(?:万|千|百|億)?"
                  r"(?:円|キル|デス|回|人|秒|分|時間|日|位|%|％|点|ダメージ|連勝|連敗|個|本|倍|L|kg|万)?")


def number_colour(body, colour, fill):
    """Colour each number with its unit (60キル、3万円) inside an ordinary telop row."""
    return _NUM.sub(lambda m: f"{{\\1c{ass_color(colour)}}}{m.group(0)}{{\\1c{ass_color(fill)}}}", body)
SAFE_GLYPH = 0.70   # measured advance of the shorts telop font, for keeping rows inside the frame


def rw(row):
    """Row width with hanging punctuation: a trailing 、。！？ may stick out past the limit (ぶら下げ),
    so 「置かれたんだけど、」 is an 8-char row."""
    return dw(row.rstrip(HANG)) if row.rstrip(HANG) else dw(row)


def fits_len(text, max_chars, max_lines=2):
    return all(rw(r) <= max_chars for r in wrap(text, max_chars, max_lines))


def fits(text, max_chars, max_lines=2):
    """True when the text wraps into rows that all fit AND every row break is a natural one."""
    if rw(text) <= max_chars:
        return True
    rows = wrap(text, max_chars, max_lines)
    if any(rw(r) > max_chars for r in rows):
        return False
    pos, nat = 0, set(_breaks(text))
    for r in rows[:-1]:
        pos = text.index(r, pos) + len(r)
        nxt = len(text) - len(text[pos:].lstrip())
        if nxt not in nat and pos not in nat:
            return False
    return True


def auto_lines(words, start, end, max_chars, gl, gap_break=0.35, max_lines=2):
    """Group words into subtitle events (source time).

    Sentences end on punctuation or a pause. Each sentence is then packed greedily, word by
    word, into events that are guaranteed to wrap into max_lines rows of max_chars, and
    orphan scraps (1-2 chars, usually a word whose timestamp straddles a pause) are merged
    into the neighbouring event."""
    # A word cut off by the segment edge (its middle outside) is dropped: half a word on screen
    # (「…思ってめ」) is worse than none.
    ws = phrase_atoms([w for w in words if start <= (w["start"] + w["end"]) / 2 <= end and w["word"].strip()])
    ws = [a for w in ws for a in _split_long_atom(w, max_chars)]
    # The same at the head of a segment: a cut right before っ/ん… lands inside a word, and there is
    # no previous word to join it to, so the scrap is dropped (「っちゃった」 alone reads as noise).
    while ws and NO_WORD_START.match(ws[0]["word"].strip()):
        ws = ws[1:]
    sentences, cur = [], []
    for w in ws:
        if cur and w["start"] - cur[-1]["end"] > gap_break and not NO_WORD_START.match(w["word"].strip()):
            sentences.append(cur)
            cur = []
        cur.append(w)
        if PUNCT_BREAK.search(w["word"].strip()):
            sentences.append(cur)
            cur = []
    if cur:
        sentences.append(cur)

    def text_of(ws_):
        return apply_glossary("".join(x["word"] for x in ws_).strip(), gl).strip(" 　、,")

    events = []
    for sent in sentences:
        chunk = []
        for w in sent:
            # Split at the last word boundary that is also a natural break, again and again: the part
            # kept after an early split can still overflow once w joins it (c05l 2026-12-07: a 24-char row).
            while chunk and not fits(text_of(chunk + [w]), max_chars, max_lines):
                full = text_of(chunk)
                nat = set(_breaks(full))
                k = len(chunk)
                for j in range(len(chunk) - 1, 0, -1):
                    if len(text_of(chunk[:j])) in nat:
                        k = j
                        break
                events.append(chunk[:k])
                chunk = chunk[k:]
            chunk.append(w)
        if chunk:
            events.append(chunk)

    # Orphan scraps: after sentence-final punctuation a scrap belongs to the NEXT sentence.
    merged, carry = [], []
    for i, ev in enumerate(events):
        ev = carry + ev
        carry = []
        t = text_of(ev)
        prev_t = text_of(merged[-1]) if merged else ""
        # Scraps merge whenever the rows still fit by length; a slightly less natural break beats
        # a one-character subtitle flashing on screen.
        if len(t) <= 2 and i + 1 < len(events) and (not merged or PUNCT_BREAK.search(prev_t)) \
                and fits_len(text_of(ev + events[i + 1]), max_chars, max_lines):
            carry = ev
            continue
        if merged and len(t) <= 2 and fits_len(text_of(merged[-1] + ev), max_chars, max_lines):
            merged[-1] = merged[-1] + ev
        else:
            merged.append(ev)
    if carry:
        merged.append(carry)

    lines = []
    for ev in merged:
        t = text_of(ev)
        if not t:
            continue
        # A word that straddles a pause has a stretched start; trust the last word's timing.
        s0 = ev[0]["start"]
        if len(ev) > 1 and ev[1]["start"] - ev[0]["end"] > gap_break:
            s0 = ev[1]["start"] - 0.15
        lines.append({"start": round(max(start, s0), 2), "end": round(min(end, ev[-1]["end"]), 2), "text": t})
    # Minimum on-screen time, and hold until the next line when the gap is short.
    for i, ln in enumerate(lines):
        nxt = lines[i + 1]["start"] if i + 1 < len(lines) else end
        ln["end"] = round(min(nxt, ln["end"] + 0.25), 2)  # word end times run early
        if ln["end"] - ln["start"] < 0.7:
            ln["end"] = min(nxt, ln["start"] + 0.7)
        if nxt - ln["end"] < 0.5:
            ln["end"] = nxt
    return lines


_ALIGN_SKIP = re.compile(r"[\s、。,.!！?？…「」『』（）()・~〜ー\-]")


def _akey(text):
    """Matching key: punctuation dropped, katakana folded to hiragana (ASR writes きも for キモ)."""
    t = _ALIGN_SKIP.sub("", text)
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in t)


def is_note(text):
    """A telop wholly in brackets — （英語音声の訳） or (BGM) — is a note, not a transcript line.
    Shared by align (timed by neighbours) and qc (left out of the ASR sync score)."""
    t = str(text).strip().replace("\n", "")
    return len(t) >= 2 and t[0] in "（(" and t[-1] in "）)"


_FILLER = re.compile(r"(よいしょ|よっこいしょ|よっこらしょ|どっこいしょ|ふう|ふぅ|ふ|はあ|はぁ|ほい|えと|えっと|えー|え|あの|あ|うんうん|うん|ん|んん)+")


def is_filler(text):
    """A line that is only a filler or a breath (よいしょ、ふぅ…、えーと、んー). Not a reaction: anything
    with ！ or ？ stays a normal line (「え！？」 is content), and so does a drawn-out vowel
    (「えーーー」「はぁ〜〜」): two or more ー/〜 in a row is surprise, not a breath."""
    raw = str(text).replace("\\n", "")
    if re.search(r"[ー〜~～]{2,}", raw):
        return False
    t = re.sub(r"[\s、。…・〜~～ーっッ]", "", raw)
    if not t or re.search(r"[！？!?]", t):
        return False
    return bool(_FILLER.fullmatch(t))


def snap_to_speech(t, speech, limit, reach=2.5):
    """A telop that starts during silence moves to the next speech onset (within `reach`
    seconds and before `limit`). One that starts inside speech stays."""
    if not speech or any(a - 0.05 <= t <= b for a, b in speech):
        return t
    nxt = next((a for a, _ in speech if t < a <= t + reach), None)
    return nxt if nxt is not None and nxt < limit else t


def align_script(words, start, end, script, speech=None):
    """Time hand-written telop lines against the transcript.

    Whisper's Japanese word timestamps put token boundaries mid-word (「いいねーう」「ちやっちまえ」),
    so pause-based auto lines split words. Proofreading is easier as plain text: write the
    corrected lines in order and this assigns each one the time of the characters it matches.
    A line starting with '*' is emphasized; a line in （） is a translation/note (game voice) and is
    timed by its neighbours, not matched. Returns (lines, warnings)."""
    import difflib
    ws = [w for w in words if w["end"] > start - 1 and w["start"] < end + 1 and w["word"].strip()]
    chars, times = [], []
    for w in ws:
        t = _akey(w["word"])
        if not t:
            continue
        span = max(0.01, w["end"] - w["start"])
        for i, ch in enumerate(t):
            chars.append(ch)
            times.append((w["start"] + span * i / len(t), w["start"] + span * (i + 1) / len(t)))
    stream = "".join(chars)

    def match(key, cur, limit=None):
        """(i0, i1, hit) of key in stream from cur, or (None, None, hit)."""
        hit, blocks = 0, []
        # Narrow window first: the longest-block matcher would otherwise jump to a later,
        # better-transcribed repeat of the same phrase and desync every line after it.
        # Last tier: the rest of the clip, for lines after a stretch of unscripted talk.
        for width in (int(len(key) * 1.5) + 8, len(key) * 3 + 60, len(stream)):
            win_end = min(len(stream) if limit is None else limit, cur + width)
            sm = difflib.SequenceMatcher(None, key, stream[cur:win_end], autojunk=False)
            blocks = [b for b in sm.get_matching_blocks() if b.size]
            hit = sum(b.size for b in blocks)
            if blocks and hit / len(key) >= 0.6:
                break
        spread = (blocks[-1].b + blocks[-1].size - blocks[0].b) if blocks else 0
        longest = max((b.size for b in blocks), default=0)
        # Matched chars scattered far apart, or only short scraps, are coincidences (a line
        # missing from the transcript picking letters out of the next lines), not a match.
        solid = longest >= max(min(2, len(key)), math.ceil(len(key) * 0.4))
        # Kanji variants (詰んだ/積んだ) leave only short blocks, but tightly packed ones.
        tight = hit / len(key) >= 0.6 and spread <= len(key) + 2
        if blocks and hit / len(key) >= 0.5 and spread <= max(2 * len(key), len(key) + 6) and (solid or tight):
            return cur + blocks[0].b, cur + blocks[-1].b + blocks[-1].size - 1, hit
        return None, None, hit

    items = []
    for raw in script:
        raw = str(raw).strip()
        if raw:
            text = raw.lstrip("*!~").strip()
            m = re.match(r"@([^:：\s]+)[:：]\s*", text)   # "@男性:テキスト" forces the speaker
            spk = m.group(1) if m else None
            text = text[m.end():] if m else text
            if text[:1] in "*!~":   # "@相手:*…" — a marker after the speaker prefix (it used to show on screen)
                raw = text[:1] + raw
                text = text.lstrip("*!~").strip()
            key = _akey(text)
            # '*' emphasis, '!' shout (bigger, shaken, red), '~' whisper / inner voice (small, faint)
            tone = "shout" if raw.startswith("!") else "whisper" if raw.startswith("~") else raw.startswith("*")
            items.append((tone, text, key, is_note(text) or not key, spk))
    out, warn, cur = [], [], 0
    for n, (emph, text, key, note, spk) in enumerate(items):
        ln = {"text": text, "start": None, "end": None}
        if not emph and is_filler(text):
            ln["filler"] = True     # shown small and faint when telop_tones is on (build_ass)
        if emph in ("shout", "whisper"):
            ln["tone"] = emph
            if emph == "shout":
                ln["emph"] = True
        elif emph:
            ln["emph"] = True
        if spk:
            ln["speaker"] = spk
            ln["_forced"] = True   # diarization never overrides a hand-set speaker
        if note:
            ln["_note"] = True
        else:
            i0, i1, hit = match(key, cur)
            if i0 is not None and hit / len(key) < 0.85:
                # A weak match that skips over the NEXT line's own words is a coincidence: the
                # line is missing from the transcript. (A near-exact match is never one, even if
                # common words like やばい also occur in the skipped stretch.)
                nxt = next((k for _, _, k, nt, _ in items[n + 1:] if not nt), None)
                if nxt and i0 - cur >= len(nxt) * 0.6 and match(nxt, cur, limit=i0)[0] is not None:
                    i0 = None
            if i0 is not None:
                ln["start"], ln["end"] = times[i0][0], times[i1][1]
                ln["_m"] = True          # matched in the transcript (not filled in by neighbours)
                cur = i1 + 1
            else:
                warn.append(f"未一致（{hit}/{len(key)}文字）: {text}")
        out.append(ln)
    # Notes and unmatched lines: share the gap between their timed neighbours, never past
    # the next timed line (that would push it late).
    i = 0
    while i < len(out):
        if out[i]["start"] is not None:
            i += 1
            continue
        j = i
        while j < len(out) and out[j]["start"] is None:
            j += 1
        a = out[i - 1]["end"] if i > 0 else start
        b = out[j]["start"] if j < len(out) else end
        if b - a < 0.7 * (j - i):
            warn.append(f"注釈・未一致の行に表示時間が足りません（{b - a:.1f}秒に{j - i}行）: {out[i]['text']}")
        step = max(0.0, b - a) / (j - i)
        for k in range(i, j):
            out[k]["start"], out[k]["end"] = a + step * (k - i), a + step * (k - i + 1)
        i = j
    for i in range(1, len(out)):  # keep events chronological
        out[i]["start"] = max(out[i]["start"], out[i - 1]["start"])
        out[i]["end"] = max(out[i]["end"], out[i]["start"] + 0.1)
    # Never ahead of the voice: snap spoken lines that start in silence to the speech onset.
    for i, ln in enumerate(out):
        if speech and not ln.get("_note"):
            ln["start"] = snap_to_speech(ln["start"], speech, ln["end"] - 0.25)
            if i and out[i - 1]["end"] > ln["start"]:
                out[i - 1]["end"] = max(out[i - 1]["start"] + 0.1, ln["start"])
        ln.pop("_note", None)
        ln["start"] = max(start, ln["start"])
    display_rules(out, start, end)
    return out, warn


def display_rules(out, start, end):
    """Same display rules as auto_lines: hold 0.25 s after the voice, minimum on-screen time
    (never over the next line), hold through short gaps. Starts are never moved earlier."""
    for i, ln in enumerate(out):
        nxt = out[i + 1]["start"] if i + 1 < len(out) else end
        ln["end"] = min(nxt, ln["end"] + 0.25)
        if ln["end"] - ln["start"] < 0.7:
            ln["end"] = max(ln["end"], min(nxt, ln["start"] + 0.7))
        if nxt - ln["end"] < 0.5:
            ln["end"] = max(ln["end"], nxt)
        ln["start"], ln["end"] = round(max(start, ln["start"]), 2), round(min(end, ln["end"]), 2)
    return out


def _too_fast(ln, min_on, max_cps):
    d = ln["end"] - ln["start"]
    return d < min_on or len(re.sub(r"\s", "", ln["text"])) / max(d, 0.01) > max_cps


def pace_lines(lines, min_on, max_cps, max_chars, max_lines, dur):
    """Long videos (owner 2026-12-08 「字幕が早い」): a caption shorter than `min_on` seconds or faster
    than `max_cps` chars/s joins its neighbour (same speaker, under 0.4 s apart, still within the
    rows), otherwise it stays on screen until `min_on` (never over the next caption). Output time.
    Returns (lines, number merged)."""
    out = [dict(ln) for ln in lines]
    merged, i = 0, 0

    def join(a, b):
        ta, tb = a["text"], b["text"]
        if "\n" not in ta and "\n" not in tb and rw(ta) <= max_chars and rw(tb) <= max_chars:
            text = ta + "\n" + tb
        else:
            text = ta.replace("\n", "") + tb.replace("\n", "")
            if not fits(text, max_chars, max_lines):
                return None
        ln = dict(a if len(ta) >= len(tb) else b)
        ln.update(text=text, start=a["start"], end=b["end"],
                  emph=a.get("emph") or b.get("emph"), tone=a.get("tone") or b.get("tone"))
        return ln

    while i < len(out):
        ln = out[i]
        if _too_fast(ln, min_on, max_cps) and not ln.get("speaker") == "読み上げ":
            for j in (i + 1, i - 1):
                if not 0 <= j < len(out):
                    continue
                a, b = (ln, out[j]) if j > i else (out[j], ln)
                if a.get("speaker") != b.get("speaker") or b["start"] - a["end"] > 0.4:
                    continue
                m = join(a, b)
                if m is None:
                    continue
                lo = min(i, j)
                out[lo:lo + 2] = [m]
                merged += 1
                i = lo
                break
            else:
                i += 1
            continue
        i += 1
    for k, ln in enumerate(out):
        if ln["end"] - ln["start"] < min_on:
            nxt = out[k + 1]["start"] if k + 1 < len(out) else dur
            ln["end"] = round(max(ln["end"], min(nxt, ln["start"] + min_on)), 2)
    return out, merged


def _phrases(text):
    """Japanese phrase chunks (文節-like) from BudouX; None when BudouX is not installed."""
    global _BUDOUX
    if _BUDOUX is None:
        try:
            import budoux
            _BUDOUX = budoux.load_default_japanese_parser()
        except Exception:
            _BUDOUX = False
    if not _BUDOUX or not text:
        return None
    parts = _BUDOUX.parse(text)
    inside = _inside_kana_words(text)
    if not inside:
        return parts
    out, pos = [], 0
    for ph in parts:   # a phrase boundary inside なんとなく/おばあちゃん… joins the two phrases
        if out and pos in inside:
            out[-1] += ph
        else:
            out.append(ph)
        pos += len(ph)
    return out


_BUDOUX = None


def phrase_atoms(ws, pause=0.3):
    """Merge ASR word tokens into phrase-sized atoms with times.

    Whisper's Japanese "words" are sub-word pieces (確 / かにえ, さっきさ / っき); packing them
    directly splits words between subtitles. Each character gets a time interpolated inside its
    token, the joined text is cut into BudouX phrases, and every phrase becomes one atom whose
    start/end are those of its first/last character. A phrase that spans a long pause is still one
    atom unless the gap is a clear pause (> `pause` s between tokens): there the speaker stopped,
    so the text is cut into phrases on each side separately (「嘘でしょ」⏸「国士無双…」)."""
    if not ws:
        return ws
    if _phrases("あ") is None:
        return ws
    runs, cur = [], []   # each run: [(char, start, end)], split at clear pauses
    for w in ws:
        t = w["word"]
        n = max(1, len(t))
        a, b = float(w["start"]), float(w["end"])
        if cur and a - cur[-1][2] > pause and t.strip() and _pause_may_cut(cur[-1][0], t.strip()[0]):
            runs.append(cur)
            cur = []
        for i, c in enumerate(t):
            cur.append((c, a + (b - a) * i / n, a + (b - a) * (i + 1) / n))
    if cur:
        runs.append(cur)
    out = []
    for chars in runs:
        parts = _phrases("".join(c for c, _, _ in chars)) or ["".join(c for c, _, _ in chars)]
        pos = 0
        for ph in parts:
            seg = chars[pos:pos + len(ph)]
            pos += len(ph)
            if seg:
                out.append({"word": "".join(c for c, _, _ in seg), "start": round(seg[0][1], 3),
                            "end": round(seg[-1][2], 3)})
        if pos < len(chars):   # safety: never drop text
            seg = chars[pos:]
            out.append({"word": "".join(c for c, _, _ in seg), "start": round(seg[0][1], 3), "end": round(seg[-1][2], 3)})
    # A phrase that starts with っ/ん/ゃ… is the tail of the one before (「うん。」「っていうぐらい」 is one
    # utterance: the quotative って), even across a full stop: glue it on so no line starts there.
    glued = []
    for x in out:
        if glued and NO_WORD_START.match(x["word"]):
            glued[-1] = {"word": glued[-1]["word"] + x["word"], "start": glued[-1]["start"], "end": x["end"]}
        else:
            glued.append(x)
    return glued


def _pause_may_cut(prev, cur):
    """A pause between two tokens may end a phrase only where a word can end: after punctuation or
    at hiragana → kanji/katakana/latin. Whisper puts long pauses inside
    words (地⏸元愛 0.45 s, 阪⏸神 2.3 s on 2026-12-06 月赴ゐぶき), and a kanji pair or a kana run
    must stay whole; っ/ん/ゃ… never start a word at all."""
    if NO_WORD_START.match(cur):
        return False
    if prev in PUNCT_END or prev.isspace():
        return True
    # hiragana → kanji/katakana only: 虹⏸スパ, 母⏸カード, 15⏸度 are compounds, not phrase ends
    return bool(HIRA.match(prev) and not HIRA.match(cur))


def _split_long_atom(w, max_chars):
    """An atom wider than one subtitle row cannot be wrapped at a phrase boundary; cut it at the
    particle/kana heuristic nearest the middle (times proportional), recursively."""
    t = w["word"]
    if dw(t) <= max_chars or len(t) < 4:
        return [w]
    cands = [c for c in _breaks_heuristic(t) if 2 <= c <= len(t) - 2]
    if not cands:
        # all-hiragana run with no script change (乾杯いただきますかーうめいやまあなんかさなんかね):
        # a row this wide fails QC, so cut after a long vowel mark or a sentence-final particle
        ok = [c for c in range(2, len(t) - 1) if t[c] not in NO_LINE_START and not NO_WORD_START.match(t[c])
              and c not in _inside_kana_words(t)]
        cands = [c for c in ok if t[c - 1] == "ー"] or [c for c in ok if t[c - 1] in "さねよわぞぜ"]
    if not cands:
        return [w]
    mid = len(t) / 2
    c = min(cands, key=lambda k: abs(k - mid))
    a, b = float(w["start"]), float(w["end"])
    m = a + (b - a) * c / len(t)
    return (_split_long_atom({"word": t[:c], "start": a, "end": round(m, 3)}, max_chars)
            + _split_long_atom({"word": t[c:], "start": round(m, 3), "end": b}, max_chars))


HIRA = re.compile(r"[ぁ-ゖ]")
NO_LINE_START = set("ー〜～、。！？!?…）」』ゃゅょっャュョッぁぃぅぇぉ・")
PUNCT_END = set("、。！？!?…）」』・→ 　")


def _breaks(text):
    """Positions where a line may start: phrase boundaries (BudouX) and after punctuation.
    Without BudouX: after punctuation, or where hiragana gives way to kanji/katakana/latin."""
    parts = _phrases(text)
    if parts:
        out, pos = set(), 0
        for ph in parts[:-1]:
            pos += len(ph)
            out.add(pos)
        for i in range(1, len(text)):
            if text[i - 1] in PUNCT_END:
                out.add(i)
        inside = _inside_morphemes(text)
        out |= _bunsetsu_starts(text)
        return sorted(i for i in out if 0 < i < len(text) and text[i] not in NO_LINE_START and i not in inside)
    inside = _inside_morphemes(text)
    return [i for i in _breaks_heuristic(text) if i not in inside]


_MORPH = {}
_BUN = {}


def _bunsetsu_starts(text):
    """Positions where janome starts a word that does not hang off the one before (no particle,
    auxiliary, suffix or dependent word): extra row-break candidates where BudouX's phrases are too
    long (お前|お前、|お前|もう|やめてくれよ)."""
    if text in _BUN:
        return _BUN[text]
    out = set()
    try:
        from .pace import _attached, _tokens
        tk = _tokens(text) or []
    except Exception:
        tk = []
    for k in range(1, len(tk)):
        a, _b, pos, base = tk[k]
        prev = tk[k - 1][2]
        te_aux = pos.startswith("動詞,非自立") and tk[k - 1][3] in ("て", "で")
        if (_attached(pos) and not te_aux) or prev.startswith("接頭詞"):
            continue                       # お|ばあちゃん: a prefix belongs to the next word
                                           # (踏んで|しまったかも: て + auxiliary verb may break)
        if pos.startswith("名詞") and prev.startswith("名詞"):
            continue                       # ガン|ファイト: a compound noun is one word
        if base == "する" and prev.split(",")[1] in ("サ変接続", "一般"):
            continue                       # 優勝|したん: a verbal noun and its する are one word
        out.add(a)
    out -= _inside_kana_words(text)
    if len(_BUN) > 20000:
        _BUN.clear()
    _BUN[text] = out
    return out


def _inside_morphemes(text):
    """Positions strictly inside one morpheme (janome): a row never starts there (お前お|前, 2026-12-07
    うらめ c05l). Phrase-level starts (と|いうことで) stay allowed. Empty without janome."""
    if text in _MORPH:
        return _MORPH[text]
    out = set()
    try:
        from .pace import _tokens
        tk = _tokens(text) or []
    except Exception:
        tk = []
    for a, b, _pos, _base in tk:
        out.update(range(a + 1, b))
    if len(_MORPH) > 20000:
        _MORPH.clear()
    _MORPH[text] = out
    return out


# Hiragana words BudouX has been seen to split (なんと|なく, おば|あちゃん). A row never starts inside one.
KANA_WORDS = ("なんとなく", "おばあちゃん", "おじいちゃん", "おばあさん", "おじいさん", "おねえちゃん",
              "おにいちゃん", "ありがとう", "よろしく", "ちょっと", "やっぱり", "とりあえず", "めちゃくちゃ",
              "ぐちゃぐちゃ", "いろいろ", "だんだん", "そろそろ", "なかなか", "まだまだ",
              "もちろん", "すみません", "ごめんなさい", "おめでとう", "いらっしゃい")


def _inside_kana_words(text):
    out = set()
    for w in KANA_WORDS:
        i = text.find(w)
        while i >= 0:
            out.update(range(i + 1, i + len(w)))
            i = text.find(w, i + 1)
    return out


def _breaks_heuristic(text):
    out = []
    for i in range(1, len(text)):
        prev, cur = text[i - 1], text[i]
        if cur in NO_LINE_START:
            continue
        if prev in PUNCT_END or (HIRA.match(prev) and not HIRA.match(cur)):
            out.append(i)
        # script change between two words of a compound: 国士無双|テンパイ, テンパイ|即リーチ
        elif i >= 2 and ((KANJI.match(prev) and KANJI.match(text[i - 2]) and KATA.match(cur))
                         or (KATA.match(prev) and KATA.match(text[i - 2]) and KANJI.match(cur))):
            out.append(i)
    return out


KANJI = re.compile(r"[一-鿿々]")
KATA = re.compile(r"[ァ-ヺ]")


def wrap(text, max_chars, max_lines):
    """Explicit '\\n' wins (extra rows join the last, never dropped). Otherwise balanced rows,
    breaking after punctuation, a space or a particle, so a word (国士無双) never splits."""
    if "\n" in text:
        rows = text.split("\n")
        return rows[:max_lines - 1] + ["".join(rows[max_lines - 1:])]
    if rw(text) <= max_chars:
        return [text]
    n = max(2, min(max_lines, int(-(-dw(text) // max_chars))))
    out, rest = [], text
    while rest and len(out) < n - 1:
        rows_left = n - len(out) - 1
        target = dw(rest) / (n - len(out))
        # a row of one character (…だけど|さ) is never made
        brks = [c for c in _breaks(rest) if 2 <= c <= len(rest) - 2 and rw(rest[:c]) <= max_chars]
        inside = _inside_morphemes(rest)
        heur = [c for c in _breaks_heuristic(rest) if c not in inside]
        if not out and rw(rest) <= max_chars + 2:
            # The script-change cut (テンパイ|即リーチ) is only for a phrase far too wide for one row;
            # a line that fits as one slightly wide row keeps its compound whole (0926 c03s: リア|充なんだよな)
            heur = [c for c in heur if rest[c - 1] in PUNCT_END or HIRA.match(rest[c - 1])]
        good = [c for c in brks if rw(rest[c:].strip()) <= max_chars * rows_left]
        if good:
            cut = min(good, key=lambda c: abs(dw(rest[:c]) - target))
        elif [c for c in heur if 2 <= c <= len(rest) - 1 and rw(rest[:c]) <= max_chars
              and rw(rest[c:].strip()) <= max_chars * rows_left]:
            # no phrase boundary lets the rows fit (one long BudouX phrase): a particle/kana break
            # inside it that fits beats a row that runs over the width
            cut = min((c for c in heur if 2 <= c <= len(rest) - 1 and rw(rest[:c]) <= max_chars
                       and rw(rest[c:].strip()) <= max_chars * rows_left), key=lambda c: abs(dw(rest[:c]) - target))
        elif not out and rw(rest) <= max_chars + 2:
            # one phrase a little too wide and no natural break: one slightly wide row (the telop
            # shrinks to the frame) beats a row cut inside a word (踏んでしまったか|も)
            break
        elif brks:                       # rest will overflow anyway: at least don't split a word
            cut = max(brks)
        elif [c for c in heur if 2 <= c <= len(rest) - 1 and rw(rest[:c]) <= max_chars]:
            # one phrase wider than a row: fall back to the particle/kana heuristic inside it
            cut = max(c for c in heur if 2 <= c <= len(rest) - 1 and rw(rest[:c]) <= max_chars)
        else:                            # no break at all: hard cut at the width limit
            cut, acc = 0, 0.0
            while cut < len(rest) and acc + dw(rest[cut]) <= max_chars:
                acc += dw(rest[cut])
                cut += 1
            cut = max(1, cut)
        out.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    out.append(rest)
    return out


def _ts(t):
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _esc(text):
    return text.replace("\\", "＼").replace("{", "｛").replace("}", "｝")


def _header(w, h):
    return (f"[Script Info]\nScriptType: v4.00+\nPlayResX: {w}\nPlayResY: {h}\nWrapStyle: 2\n"
            "ScaledBorderAndShadow: yes\nYCbCr Matrix: TV.709\n\n[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
            "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n")


def _style(name, font, size, fill, outline_col, outline, align=2):
    return (f"Style: {name},{font},{size},{ass_color(fill)},{ass_color(fill)},{ass_color(outline_col)},"
            f"&H80000000,0,0,0,0,100,100,0,0,1,{outline},0,{align},0,0,0,1\n")


def _event(layer, start, end, style, text):
    return f"Dialogue: {layer},{_ts(start)},{_ts(end)},{style},,0,0,0,,{text}\n"


def _bank_color(name):
    if not name:
        return None
    from .voicebank import info
    return info(name).get("color")


def build_ass(fmt, st, clip, lines_out, duration, layout):
    """lines_out: [{start, end, text, speaker, emph}] in OUTPUT time."""
    cfg = st[fmt]
    W, H = cfg["size"]
    tel, imp = st["font_telop"], st["font_impact"]
    fonts = st.get("fonts") or {}
    # Per-clip design (owner 2026-11-23): telop_font / hook_font (keys of style.yaml fonts),
    # telop_outline [outer, inner] and hook_colors [fill, outline]. Speaker fill colours stay as they are.
    if clip.get("telop_font") in fonts:
        tel = fonts[clip["telop_font"]][1]
    if clip.get("hook_font") in fonts:
        imp = fonts[clip["hook_font"]][1]
    sc = dict(cfg["subs"])
    # Telop tones (2026-12-07, owner's ideas): a filler or breath (よいしょ、ふぅ) is small and faint so it
    # never competes with what is being said; '*' and '!' lines use the impact face; numbers with their
    # unit (60キル、3万円) take the emphasis colour inside an ordinary line. `telop_tones: false` turns it
    # off per clip (the control side of an A/B).
    tones_on = clip.get("telop_tones", st.get("telop_tones", True)) is not False
    tone_fonts = dict(sc.get("tone_fonts") or {})
    tone_fonts.update(clip.get("tone_fonts") or {})
    if clip.get("telop_outline"):
        sc["outer_color"], sc["inner_color"] = clip["telop_outline"][0], clip["telop_outline"][1]
    doc = [_header(W, H)]
    doc.append(_style("SubOuter", tel, sc["font_size"], sc["outer_color"], sc["outer_color"], sc["outline_outer"]))
    doc.append(_style("SubInner", tel, sc["font_size"], cfg["speakers"].get("default", "#FFFFFF"),
                      sc["inner_color"], sc["outline_inner"]))
    if fmt == "short":
        b, hk = cfg["band"], cfg["hook"]
        doc.append(_style("Band", tel, b["font_size"], b["text_color"], b["outline_color"], b["outline"], 5))
        hc = clip.get("hook_colors") or [hk["color"], hk["outline_color"]]
        doc.append(_style("Hook", imp, hk["font_size"], hc[0], hc[1], hk["outline"], 8))
        doc.append(_style("Label", tel, 46, "#FFFFFF", "#000000", 5, 5))
    else:
        lb = cfg["label"]
        doc.append(_style("Label", tel, lb["font_size"], lb["color"], lb["outline_color"], lb["outline"], 7))
    if clip.get("_chapters"):
        ch = {**_CHAPTER_DEFAULT, **(cfg.get("chapter") or {})}
        doc.append(_style("Chapter", tel, ch["font_size"], ch["color"], ch["outline_color"], ch["outline"], 9))
        doc.append(_style("Eyecatch", imp, ch["eyecatch_size"], ch["eyecatch_color"], ch["eyecatch_outline_color"],
                          ch["eyecatch_outline"], 5))
    doc.append("\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")

    cx = W // 2
    if fmt == "short":
        b, hk = cfg["band"], cfg["hook"]
        if clip.get("band_text") and layout == "letterbox":
            doc.append(_event(5, 0, duration, "Band",
                              f"{{\\pos({cx},{b['y'] + b['h'] // 2})}}{_esc(clip['band_text'])}"))
        if clip.get("hook"):
            hook_lines = wrap(clip["hook"], hk["max_chars_per_line"], 2)
            av = clip.get("_av") or cfg.get("avatar") or {}
            hy = av.get("hook_y", hk["y"]) if layout in ("avatar", "stack") else hk["y"]
            hy = int(clip.get("hook_y", hy))   # per clip: e.g. hook in the top black area when the game's own text box sits low
            hx, hsc = cx, 100
            if cfg.get("safe") and hy + len(hook_lines) * hk["font_size"] > H * 0.55:
                # A low hook (letterbox) must stay clear of the like/comment column too.
                right, left = W - cfg["safe"]["right_px"], cfg["safe"].get("left_px", 40)
                hw = max(dw(x) for x in hook_lines) * hk["font_size"]
                if hw > right - left:
                    hsc, hw = int(100 * (right - left) / hw), right - left
                if cx + hw / 2 > right:
                    hx = int(right - hw / 2)
            fit = f"\\fscx{hsc}\\fscy{hsc}" if hsc < 100 else ""
            doc.append(_event(5, 0, duration, "Hook",
                              f"{{\\pos({hx},{hy}){fit}}}" + "\\N".join(_esc(x) for x in hook_lines)))
        if layout == "letterbox":
            for lb in cfg.get("name_labels") or []:
                col = ass_color(lb.get("color", "#FFFFFF"))
                doc.append(_event(4, 0, duration, "Label",
                                  f"{{\\pos({lb['x']},{lb['y']})\\1c{col}}}{_esc(lb['text'])}"))
    elif clip.get("label"):
        lb = cfg["label"]
        doc.append(_event(5, 0, duration, "Label", f"{{\\pos({lb['x']},{lb['y']})}}{_esc(clip['label'])}"))
    if clip.get("_chapters"):
        doc += chapter_events(clip["_chapters"], duration, cfg, W, H)

    from .render import card_slot, card_speakers
    carded = card_speakers(clip) if (cfg.get("card") or {}).get("enabled", True) else {}
    cx0, cy0, csz = card_slot(cfg, fmt)
    bd = (clip.get("_av") or {}).get("badge")      # same spot render.speaker_cards uses
    card_box = (int(bd["x"]), int(bd["y"]), int(bd.get("size", csz))) if fmt == "short" and bd else (cx0, cy0, csz)
    bottom = sc["bottom_y"]
    if layout in ("avatar", "stack"):
        bottom = (clip.get("_av") or cfg.get("avatar") or {}).get("subs_bottom_y", bottom)
    bottom = int(clip.get("subs_bottom_y", bottom))   # per clip: e.g. below the game frame in letterbox
    for ln in lines_out:
        rows = wrap(ln["text"], sc["max_chars_per_line"], sc["max_lines"])
        body = "\\N".join(_esc(r) for r in rows)
        fill = (cfg["speakers"].get(ln.get("speaker") or "default") or _bank_color(ln.get("speaker"))
                or cfg["speakers"].get("default"))
        tone = ln.get("tone")
        if tones_on and ln.get("filler") and not tone:
            tone = "whisper"
        scale = sc["emph_scale"] if ln.get("emph") else 100
        if tone == "shout":
            scale = int(sc["emph_scale"] * 1.18)
        elif tone == "whisper":
            scale = int(sc.get("whisper_scale", 66)) if tones_on else 78
        fill = sc["emph_color"] if ln.get("emph") and not ln.get("speaker") else fill
        if tone == "shout" and not ln.get("speaker"):
            fill = sc.get("shout_color", "#FF5A4E")
        if tone == "whisper" and tones_on:
            fill = sc.get("whisper_color", "#DADADA")
        kind = "shout" if tone == "shout" else "emph" if ln.get("emph") else None
        face = fonts.get(tone_fonts.get(kind) or "", [None, None])[1] if (tones_on and kind) else None
        adv = FACE_ADVANCE.get(face, 1.0) if face else 1.0
        x = cx
        if fmt == "short" and cfg.get("safe"):
            # Keep the caption clear of the Shorts like/comment column on the right: a row that
            # would cross it moves left first, and only shrinks if it is wider than the free span.
            right = W - cfg["safe"]["right_px"]
            left = cfg["safe"].get("left_px", 40)
            # a shout overshoots by 12% while it pops in: keep that peak clear too. Rounded M+ Black
            # advances ~0.70 em per full-width glyph and the outer outline adds on both sides
            # (2026-12-07 1107 c05s: 「逃げろ！逃げろ！」 estimated 0.65 em ran 20 px off the left edge).
            peak = 1.12 if tone == "shout" else 1.0
            ol = 2 * sc.get("outline_outer", 0)
            w = max(dw(r) for r in rows) * sc["font_size"] * SAFE_GLYPH * adv * scale / 100 * peak + ol
            if w > (right - left):
                scale = int(scale * (right - left - ol) / (w - ol))
                w = right - left
            if cx + w / 2 > right:
                x = int(right - w / 2)
            # Owner 2026-12-10: the caption must never cover the speaker's icon (「文字で隠れた配信者と
            # そのリスナーに失礼」). When this line's speaker card overlaps the caption block, the row
            # moves to the right of the icon and shrinks to fit the span between icon and UI column.
            if ln.get("speaker") in carded:
                bx, by, bsz = card_box
                row_h = sc["font_size"] * scale / 100      # same box qc.caption_icon uses
                top = bottom - len(rows) * row_h
                if by < bottom and by + bsz > top:
                    left2 = bx + bsz + 18
                    if w > right - left2:
                        scale = int(scale * (right - left2 - ol) / (w - ol))
                        w = right - left2
                    x = max(x, int(left2 + w / 2))
        elif fmt == "long":
            # Bigger long-video telops (reference channels): an emphasised full row must not run off
            # the 1920 px frame either.
            # Owner 2026-12-08: no row wider than 80% of the frame (reference channels stay under ~84%).
            ol = 2 * sc.get("outline_outer", 0)
            limit = W * float(sc.get("max_width_ratio", 0.80))
            w = (max(dw(r) for r in rows) * sc["font_size"] * GLYPH * adv * scale / 100
                 * (1.12 if tone == "shout" else 1.0) + ol)
            if w > limit:
                scale = int(scale * (limit - ol) / (w - ol))
        pop = f"\\fscx{int(scale * 0.82)}\\fscy{int(scale * 0.82)}\\t(0,90,\\fscx{scale}\\fscy{scale})"
        if tone == "shout":     # overshoot then settle, slightly tilted
            pop = (f"\\frz-2\\fscx{int(scale * 0.6)}\\fscy{int(scale * 0.6)}"
                   f"\\t(0,70,\\fscx{int(scale * 1.12)}\\fscy{int(scale * 1.12)})\\t(70,150,\\fscx{scale}\\fscy{scale})")
        elif tone == "whisper":
            pop = f"\\fscx{scale}\\fscy{scale}\\alpha&H50&\\fad(120,0)"
        if face:
            pop = f"\\fn{face}" + pop
        pop_out = pop_in = pop
        if tone == "whisper" and tones_on:   # thinner outlines too, so the faint line stays light
            pop_out += f"\\bord{max(3, int(sc.get('outline_outer', 14) * 0.55))}"
            pop_in += f"\\bord{max(2, int(sc.get('outline_inner', 7) * 0.55))}"
        pos = f"\\an2\\pos({x},{bottom})"
        if fmt == "long" and ln.get("speaker") in carded:
            # a carded partner's line sits beside their icon at the top-left (biiino / V好き style)
            pos = f"\\an7\\pos({cx0 + csz + 24},{cy0 + int(csz * 0.12)})"
        if ln.get("speaker") in carded:
            # where render.speaker_cards draws this speaker's icon, for qc's caption_icon check
            bx, by, bsz = card_box if fmt == "short" else (cx0, cy0, csz)
            doc.append(f"Comment: 0,{_ts(ln['start'])},{_ts(ln['end'])},Card,,0,0,0,,{bx} {by} {bsz}\n")
        doc.append(_event(1, ln["start"], ln["end"], "SubOuter", f"{{{pos}{pop_out}}}{body}"))
        inner = body
        if tones_on and not ln.get("emph") and tone != "whisper":
            inner = number_colour(body, sc["emph_color"], fill)
        doc.append(_event(2, ln["start"], ln["end"], "SubInner",
                          f"{{{pos}{pop_in}\\1c{ass_color(fill)}}}{inner}"))
    return "".join(doc)


def mid_word_breaks(lines):
    """Subtitle breaks that fall inside a phrase: between two consecutive events, or at a row
    break inside one. Returns [(before, after)] snippets for the QC report (owner 2026-12-06)."""
    bad = []
    texts = [l.replace("\\N", "\n") for l in lines]
    for i, t in enumerate(texts):
        rows = [r for r in t.split("\n") if r]
        for a, b in zip(rows, rows[1:]):
            if _cuts_phrase(a, b):
                bad.append((a[-6:], b[:6]))
        if i + 1 < len(texts):
            a, b = t.replace("\n", ""), texts[i + 1].replace("\n", "")
            if a and b and not PUNCT_BREAK.search(a) and _cuts_phrase(a, b):
                bad.append((a[-6:], b[:6]))
    return bad


def _cuts_phrase(a, b):
    a, b = a.rstrip(), b.lstrip()
    if not a or not b or a[-1] in PUNCT_END or b[0] in "「『（(":
        return False
    if HIRA.match(a[-1]) and not HIRA.match(b[0]):
        return False   # hiragana → kanji/katakana is where the next word starts
    joined = a[-12:] + b[:12]
    parts = _phrases(joined)
    if not parts:
        return False
    k, pos = len(a[-12:]), 0
    for ph in parts:
        start, pos = pos, pos + len(ph)
        if pos == k:
            return False
        if pos > k:
            lp, rp = joined[start:k], joined[k:pos]
            # A whole word on each side is fine (蹂躙／できる, ハイジャック／ハイジャック); a cut that
            # leaves a 1-2 character scrap of a word is the defect (確／かに, こん／にちは, こ／れで).
            kanji = lambda c: "一" <= c <= "鿿"
            if len(lp) >= 2 and all(kanji(c) for c in lp) and (HIRA.match(rp[0]) or kanji(rp[0])):
                return False   # a kanji word, then its verb/particle or the next kanji word
            if len(lp) >= 3 and rp[0] in "のがにをでとはもへやか":
                return False   # a row may start with a particle (してもない／のに, 似すぎる／がゆえに)
            return min(len(lp), len(rp)) <= 2
    return False


_CHAPTER_DEFAULT = {
    "font_size": 50, "color": "#FFFFFF", "outline_color": "#000000", "outline": 6,
    "plate_color": "#E8432E", "x_margin": 40, "y": 34,
    "eyecatch_size": 120, "eyecatch_color": "#FFE14D", "eyecatch_outline_color": "#1A1A1A", "eyecatch_outline": 12,
    "eyecatch_sec": 1.8, "eyecatch_band": "#000000",
}


def chapter_events(chapters, duration, cfg, W, H):
    """Topic heading (top-right, stays for the whole chapter, slides in) and an eye-catch card at
    each chapter start: a dark band across the middle with the chapter title, ~1.8 s, audio runs on.
    Reference: kirinuki_001 / V好き一般人 put the scene title on screen and in the description."""
    ch = {**_CHAPTER_DEFAULT, **(cfg.get("chapter") or {})}
    out = []
    xr, y = W - ch["x_margin"], ch["y"]
    plate = ass_color(ch["plate_color"])
    for i, c in enumerate(chapters):
        a = c["out"]
        b = chapters[i + 1]["out"] if i + 1 < len(chapters) else duration
        if b - a < 1.0:
            continue
        title = _esc(c["title"])
        tw = int(dw(c["title"]) * ch["font_size"] + 40)
        # plate behind the heading (a rounded-less box is enough at this size)
        out.append(_event(6, a, b, "Chapter",
                          f"{{\\an9\\p1\\bord0\\shad0\\1c{plate}\\1a&H18&"
                          f"\\move({xr + 14 + tw},{y - 10},{xr + 14},{y - 10},0,220)}}"
                          f"m 0 0 l {tw} 0 l {tw} {ch['font_size'] + 22} l 0 {ch['font_size'] + 22}{{\\p0}}"))
        out.append(_event(7, a, b, "Chapter",
                          f"{{\\an9\\move({xr + tw},{y},{xr - 6},{y},0,220)}}{title}"))
        if c.get("eyecatch") and b - a >= 4.0:
            e = min(b, a + float(ch["eyecatch_sec"]))
            band_h = int(ch["eyecatch_size"] * 2.1)
            by = H // 2 - band_h // 2
            out.append(_event(8, a, e, "Chapter",
                              f"{{\\an7\\pos(0,{by})\\p1\\bord0\\shad0\\1c{ass_color(ch['eyecatch_band'])}\\1a&H38&"
                              f"\\fad(120,220)}}m 0 0 l {W} 0 l {W} {band_h} l 0 {band_h}{{\\p0}}"))
            # the card title stays inside 80% of the frame too (Dela Gothic One advances 0.691 of the size)
            ew = dw(c["title"]) * ch["eyecatch_size"] * 0.70 + 2 * ch["eyecatch_outline"]
            es = min(100, int(100 * (W * 0.80) / ew))
            out.append(_event(9, a, e, "Eyecatch",
                              f"{{\\an5\\pos({W // 2},{H // 2})\\fad(120,220)\\fscx{int(es * 0.8)}\\fscy{int(es * 0.8)}"
                              f"\\t(0,160,\\fscx{es}\\fscy{es})}}{title}"))
    return out


def chapter_description(chapters, opening=0.0, min_gap=10.0):
    """YouTube description timestamps. YouTube needs 0:00 first, 3+ entries, each 10 s or longer;
    returns [] when that cannot be met (better no list than a broken one)."""
    rows = []
    for c in chapters or []:
        t = float(c["out"]) + float(opening or 0)
        if rows and t - rows[-1][0] < min_gap:
            continue
        rows.append([t, c["title"]])
    if not rows:
        return []
    if rows[0][0] > 0.5:
        if rows[0][0] < min_gap:
            rows[0][0] = 0.0
        else:
            rows.insert(0, [0.0, "ダイジェスト"])
    if len(rows) < 3:
        return []

    def ts(t):
        t = int(t)
        return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"
    return [f"{ts(t)} {title}" for t, title in rows]
