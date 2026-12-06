"""Pace rules learned from the reference clip channels (editor-in-chief 2026-12-07, 分析と改善.md §7).

A: every spoken word gets a caption. Hand lines (the proofread script) win; the speech they leave
   uncaptioned is filled with auto lines, so a long video is no longer 14 % captioned.
B: no-speech stretches longer than `max_quiet` seconds are cut down, leaving `quiet_leave` seconds
   on each side (the reaction before and after), except inside forced `keep` ranges.
Plus the numbers QC checks: caption coverage of speech time and the longest no-speech stretch."""
import re

SCRAP_START = "っッーゃゅょャュョぁぃぅぇぉんン～〜"
_NORM = re.compile(r"[\s　、。,.!?！？…・「」『』（）()ー〜～*@:：]")


def _norm(t):
    return _NORM.sub("", str(t or ""))


_ENDS = re.compile(r"[、。,.!?！？…]$")


def _detached(words, covered, spans, near=0.5, cut=2.5, chain=0.35):
    """Free words (not covered by a hand line) that are a whole utterance of their own.

    A free word that runs on, without punctuation, from a covered word (gap < near) or from a word
    the segment cut away (gap < cut) is the rest of that utterance (「キル数|5」, 「キ|ル」 across a
    cut): it would show as a scrap, so it is left out, and so is everything chained to it without a
    pause (gap < chain) up to the next punctuation. The same backwards for words running into a
    covered or cut-away word."""
    ws = sorted(words, key=lambda w: float(w["start"]))
    inside = [any(float(a) <= (float(w["start"]) + float(w["end"])) / 2 <= float(b) for a, b in spans) for w in ws]
    cov = [covered(w) for w in ws]
    free = [inside[i] and not cov[i] for i in range(len(ws))]
    drop = [False] * len(ws)

    def gap(i, j):
        return float(ws[j]["start"]) - float(ws[i]["end"])

    def ends(i):
        return bool(_ENDS.search(ws[i]["word"].strip()))

    for i in range(len(ws)):               # forwards: the tail of a covered / cut-away utterance
        if not free[i] or i == 0 or ends(i - 1):
            continue
        p = i - 1
        lim = near if cov[p] else cut if not inside[p] else None
        if lim is not None and gap(p, i) < lim or drop[p] and gap(p, i) < chain:
            drop[i] = True
    for i in range(len(ws) - 1, -1, -1):   # backwards: the head of a covered / cut-away utterance
        if not free[i] or i == len(ws) - 1 or ends(i):
            continue
        n = i + 1
        lim = near if cov[n] else cut if not inside[n] else None
        if lim is not None and gap(i, n) < lim or drop[n] and gap(i, n) < chain:
            drop[i] = True
    return [w for i, w in enumerate(ws) if free[i] and not drop[i]]


_TK = []


def _tokens(text):
    """[(start, end, pos, base form)] morphemes of text (janome), or None without janome."""
    if not _TK:
        try:
            from janome.tokenizer import Tokenizer
            _TK.append(Tokenizer())
        except ImportError:
            _TK.append(None)
    if _TK[0] is None:
        return None
    out, pos = [], 0
    for tk in _TK[0].tokenize(text):
        out.append((pos, pos + len(tk.surface), tk.part_of_speech, tk.base_form))
        pos += len(tk.surface)
    return out


def _attached(pos):
    p = pos.split(",")
    return p[0] in ("助詞", "助動詞", "記号") or p[1] in ("非自立", "接尾")


def _trim_junctions(ln, allw, reach=1.5):
    """Cut a filled line back to whole words at both ends: when the transcript runs on into it
    without punctuation (gap < reach), a morpheme that spans the junction (ご|めんね, 頼|む) and the
    particles / auxiliaries hanging off the previous word (いい|ね) are dropped from the line.
    Time is shifted by the share of characters removed. None when too little is left."""
    text = str(ln["text"]).replace("\n", "")
    s, e = float(ln["start"]), float(ln["end"])
    i0 = next((i for i, w in enumerate(allw) if float(w["start"]) >= s - 0.2), None)
    if i0 is None:
        return ln
    # the words that make up the line: consecutive from i0 until their text covers the line
    k, acc = i0, ""
    while k < len(allw) and len(_norm(acc)) < len(_norm(text)):
        acc += allw[k]["word"].strip()
        k += 1
    before = ""
    if i0 > 0 and s - float(allw[i0 - 1]["end"]) < reach + 0.2 and not _ENDS.search(allw[i0 - 1]["word"].strip()):
        j = i0 - 1
        while j >= 0 and len(before) < 8 and not _ENDS.search(allw[j]["word"].strip()):
            before = allw[j]["word"].strip() + before
            j -= 1
    after = ""
    if k < len(allw) and k > i0 and float(allw[k]["start"]) - float(allw[k - 1]["end"]) < reach \
            and not _ENDS.search(text):
        j = k
        while j < len(allw) and len(after) < 8:
            after += allw[j]["word"].strip()
            if _ENDS.search(allw[j]["word"].strip()):
                break
            j += 1
    a, b = 0, len(text)
    if before:
        tk = _tokens(before + text)
        if tk is None:
            return ln
        L = len(before)
        for x, y, pos, _base in tk:
            if y <= L:
                continue
            if x < L or (x == a + L and _attached(pos)):
                a = y - L
            else:
                break
    if after:
        tk = _tokens(text + after)
        if tk is None:
            return ln
        L = len(text)
        for x, y, _pos, _base in tk:
            if x < L < y:
                b = x
                break
    a = min(a, len(text))
    while a < b and text[a] in "、。,. 　":
        a += 1
    if (a, b) == (0, len(text)):
        return ln
    kept = text[a:b].strip()
    if len(_norm(kept)) < 3:
        return None
    n = max(1, len(text))
    return {**ln, "text": kept, "start": round(s + (e - s) * a / n, 3), "end": round(e - (e - s) * (len(text) - b) / n, 3)}


def fill_lines(hand, words, spans, max_chars, gl, pad=0.25, min_p=0.35):
    """Hand lines plus auto lines for the words no hand line covers (source time).

    A word counts as covered when its middle lies within a hand line (± pad: aligned ends run a
    little short). The rest is grouped with auto_lines per span, then each filled line is
    trimmed so it never overlaps a hand line, dropped when it is a scrap (< 2 chars), a repeat of
    a nearby hand line, or mostly low-confidence words (game audio heard as speech). A filled line
    takes the speaker of the hand lines around it when both sides (within 4 s) agree."""
    from .subs import auto_lines
    hand = [dict(l) for l in hand]
    iv = sorted((float(l["start"]) - pad, float(l["end"]) + pad) for l in hand
                if l.get("start") is not None and l.get("end") is not None)

    def covered(w):
        m = (float(w["start"]) + float(w["end"])) / 2
        return any(a <= m <= b for a, b in iv)

    free = _detached([w for w in words if w["word"].strip()], covered, spans)
    extra = []
    for a, b in spans:
        extra += auto_lines(free, float(a), float(b), max_chars, gl)
    hs = sorted((l for l in hand if l.get("start") is not None), key=lambda l: float(l["start"]))
    out = []
    allw = sorted((w for w in words if w["word"].strip()), key=lambda w: float(w["start"]))
    for ln in extra:
        ln = _trim_junctions(ln, allw)
        if ln is None:
            continue
        s, e = float(ln["start"]), float(ln["end"])
        t = _norm(ln["text"])
        # Scraps: under 3 chars, or the tail of a word the hand line already took (っ/ー/ん… start;
        # QC fails a row that starts there).
        if len(t) < 3 or str(ln["text"]).lstrip()[:1] in SCRAP_START:
            continue
        near = [h for h in hs if float(h["start"]) - 4 <= e and float(h["end"]) + 4 >= s]
        if any(t in _norm(h["text"]) for h in near):
            continue
        # Mean confidence weighted by duration (a long hallucinated phrase outweighs a short real 「あ」).
        ps = [(float(w.get("p", 1.0)), max(0.05, float(w["end"]) - float(w["start"]))) for w in free
              if float(w["start"]) < e and float(w["end"]) > s]
        if ps and sum(p * d for p, d in ps) / sum(d for _, d in ps) < min_p:
            continue
        for h in near:
            hs_, he_ = float(h["start"]), float(h["end"])
            if hs_ < e and he_ > s:
                if hs_ > s:
                    e = min(e, hs_ - 0.02)
                else:
                    s = max(s, he_ + 0.02)
        if e - s < 0.4:
            continue
        prev = next((h for h in reversed(hs) if float(h["end"]) <= s + 0.05), None)
        nxt = next((h for h in hs if float(h["start"]) >= e - 0.05), None)
        new = {**ln, "start": round(s, 3), "end": round(e, 3), "_fill": True, "_src": round(s, 2)}
        new.pop("speaker", None)
        if prev and nxt and prev.get("speaker") and prev.get("speaker") == nxt.get("speaker") \
                and prev.get("speaker") != "読み上げ" and s - float(prev["end"]) <= 4 and float(nxt["start"]) - e <= 4:
            new["speaker"] = prev["speaker"]
        out.append(new)
    return sorted(hand + out, key=lambda l: float(l.get("start") or 0))


def speech_spans(words, ranges, pad=0.15, join=0.6):
    """Speech as merged source intervals inside the kept ranges."""
    sp = []
    for w in words:
        a, b = float(w["start"]) - pad, float(w["end"]) + pad
        for ra, rb in ranges:
            if b > ra and a < rb:
                sp.append([max(a, ra), min(b, rb)])
    sp.sort()
    out = []
    for a, b in sp:
        if out and a - out[-1][1] <= join:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def cut_quiet(ranges, words, max_quiet=6.0, leave=1.5, keep=(), min_segment=0.35):
    """Shorten every no-speech stretch longer than max_quiet inside the kept ranges to 2 × leave
    (the moment before and after the talk stays), except where it overlaps a forced keep."""
    if not max_quiet or not words:
        return ranges
    sp = speech_spans(words, ranges)
    if not sp:
        return ranges   # no transcript here: nothing to judge silence by
    gaps = []
    lo = ranges[0][0]
    for a, b in sp + [[ranges[-1][1], ranges[-1][1]]]:
        if a - lo > max_quiet:
            gaps.append((lo + leave, a - leave))
        lo = max(lo, b)
    cuts = []
    for ca, cb in gaps:
        parts = [(ca, cb)]
        for ka, kb in sorted(keep):
            nxt = []
            for pa, pb in parts:
                if kb <= pa or ka >= pb:
                    nxt.append((pa, pb))
                    continue
                if ka - pa > 1.0:
                    nxt.append((pa, ka))
                if pb - kb > 1.0:
                    nxt.append((kb, pb))
            parts = nxt
        cuts += parts
    out = []
    for ra, rb in ranges:
        pieces = [[ra, rb]]
        for ca, cb in cuts:
            nxt = []
            for pa, pb in pieces:
                if cb <= pa or ca >= pb:
                    nxt.append([pa, pb])
                    continue
                if ca > pa:
                    nxt.append([pa, ca])
                if cb < pb:
                    nxt.append([cb, pb])
            pieces = nxt
        out += [p for p in pieces if p[1] - p[0] >= min_segment]
    return out or ranges


def _union(iv):
    iv = sorted([a, b] for a, b in iv if b > a)
    out = []
    for a, b in iv:
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def coverage(words, ranges, mp, lines_out, duration):
    """{speech, captioned, ratio, longest_quiet, quiet_over_8} in output seconds.

    speech = output time with someone talking (word spans); captioned = the part of it with a
    subtitle on screen; longest_quiet = the longest output stretch with no speech at all.
    A single ASR word longer than 2 s is an alignment artifact, not talk (1127 c08l: 「か」 5.8 s,
    「マジ」 5.0 s over game noise); it is left out, as the segment-edge check does."""
    words = [w for w in words if float(w["end"]) - float(w["start"]) <= 2.0]
    sp = []
    for a, b in speech_spans(words, ranges, pad=0.0, join=0.3):
        s = mp.span(a, b)
        if s:
            sp.append(list(s))
    sp = _union(sp)
    cap = _union([[float(l["start"]), float(l["end"]) + 0.3] for l in lines_out])
    tot = sum(b - a for a, b in sp)
    hit = 0.0
    for a, b in sp:
        for c, d in cap:
            hit += max(0.0, min(b, d) - max(a, c))
    quiet, lo = [], 0.0
    for a, b in sp + [[duration, duration]]:
        if a - lo > 0:
            quiet.append((round(lo, 1), round(a - lo, 1)))
        lo = max(lo, b)
    longest = max((q[1] for q in quiet), default=0.0)
    return {"speech": round(tot, 1), "captioned": round(hit, 1), "ratio": round(hit / tot, 3) if tot else 1.0,
            "longest_quiet": longest, "quiet_over_8": [q for q in quiet if q[1] > 8.0][:10]}


def _cut_times(parts, s, e, words):
    """End times for consecutive telops `parts` sharing one line [s, e]: placed where the words
    actually reach each cut (2026-12-07 1127: sharing by length put 「これはちなみに」 over audio
    that had moved on, failing subtitle_sync). Falls back to sharing by length when the words
    do not line up with the text."""
    from .subs import dw
    total = [len(_norm(p)) for p in parts]
    times = []
    for w in words or ():
        if w["start"] >= s - 0.3 and w["end"] <= e + 0.3:
            n = _norm(w.get("word", ""))
            times += [w["start"] + (w["end"] - w["start"]) * k / len(n) for k in range(len(n))]
    n = sum(total)
    cuts = []
    if times and n and 0.6 <= len(times) / n <= 1.6:
        acc, last = 0, s
        for k in range(len(parts) - 1):
            acc += total[k]
            t = times[min(len(times) - 1, round(acc * len(times) / n))]
            t = min(max(t, last + 0.3), e - 0.3 * (len(parts) - 1 - k))
            cuts.append(round(t, 3))
            last = t
    else:
        tot, t = sum(dw(p) for p in parts) or 1, s
        for p in parts[:-1]:
            t = round(t + (e - s) * dw(p) / tot, 3)
            cuts.append(t)
    return cuts + [e]


def split_to_fit(lines, max_chars, max_lines=2, words=None):
    """C (bigger telops): a line that no longer fits max_lines rows of max_chars becomes several
    consecutive lines, cut at natural breaks (punctuation, phrase ends), with the time shared by
    length. An editor's explicit row break is dropped only when the line has to be split."""
    from .subs import _breaks, dw, fits, fits_len
    out = []
    for ln in lines:
        text = str(ln.get("text") or "")
        if fits_len(text, max_chars, max_lines) or ln.get("start") is None:
            out.append(ln)
            continue
        flat = text.replace("\n", "")
        if fits(flat, max_chars, max_lines):   # only the editor's row break was too wide
            out.append({**ln, "text": flat})
            continue
        if "\n" in text:
            # The editor's row breaks are the strongest cut points: one telop per row, then each
            # row on its own if it is still too wide.
            rows = [r.strip() for r in text.split("\n") if r.strip()]
            s, e = float(ln["start"]), float(ln["end"])
            t = s
            for r, nxt in zip(rows, _cut_times(rows, s, e, words)):
                out += split_to_fit([{**ln, "text": r, "start": round(t, 3), "end": nxt}], max_chars, max_lines,
                                    words)
                t = nxt
            continue
        brk = sorted(set(c for c in _breaks(flat) if 0 < c < len(flat)))
        pieces, rest = [], flat
        # pieces must wrap at natural breaks (fits), never by a hard cut inside a word (か|も)
        while rest and not fits(rest, max_chars, max_lines):
            off = len(flat) - len(rest)
            cands = [c - off for c in brk if c > off and fits(flat[off:c], max_chars, max_lines)]
            # the longest piece that fits, but never leave a scrap (< 3 chars) behind
            cands = [c for c in cands if len(rest[c:].strip()) >= 3] or cands
            if not cands:
                break
            cut = max(cands)
            pieces.append(rest[:cut].strip())
            rest = rest[cut:].strip()
        if rest:
            pieces.append(rest)
        if len(pieces) < 2:
            out.append(ln)
            continue
        s, e = float(ln["start"]), float(ln["end"])
        t = s
        for p, nxt in zip(pieces, _cut_times(pieces, s, e, words)):
            out.append({**ln, "text": p, "start": round(t, 3), "end": nxt})
            t = nxt
    return out


STRONG = re.compile(r"やば|ヤバ|うま|ナイス|最高|無理|うわ|えぇ|まじ|マジ|すご|嘘|うそ|勝った|負けた|やった|きた|来た|死ん|はぁ|は？|なんで|天才|神|えぐ|エグ|ラッキー")


def _punch_score(ln):
    t = str(ln.get("text") or "").replace("\n", "")
    if ln.get("tone") == "whisper" or ln.get("speaker") == "読み上げ" or len(_norm(t)) < 2:
        return 0
    s = 0
    s += 3 if ln.get("tone") == "shout" else 0
    s += 2 if re.search(r"[！!]+[？?]?$|[？?][！!]$", t) else 0
    s += 2 if STRONG.search(t) else 0
    s += 1 if len(_norm(t)) <= 8 else 0
    return s


def auto_punch(lines, zooms, dur, fmt, cfg):
    """D/E (reference channels): at least `auto_emph_per_min` coloured emphasis lines and
    `auto_zoom_per_min` reaction zooms. Hand-set emphasis and zooms count first; only lines that
    read as a reaction (！, a strong word, a shout) are promoted, spread out in time.
    `lines`/`zooms` are in output time; both lists are changed in place. Returns (added emph, added zooms)."""
    per_e = float(cfg.get("auto_emph_per_min", 2.0))
    per_z = float(cfg.get("auto_zoom_per_min", 1.0))
    gap_e = 5.0 if fmt == "short" else 12.0
    gap_z = 8.0 if fmt == "short" else 20.0
    cands = sorted((ln for ln in lines if _punch_score(ln) >= 2), key=lambda l: (-_punch_score(l), l["start"]))
    want_e = int(per_e * dur / 60 + 0.5)
    have = [float(l["start"]) for l in lines if l.get("emph") or l.get("tone") == "shout"]
    add_e = 0
    for ln in cands:
        if len(have) >= want_e:
            break
        if ln.get("emph") or ln.get("tone") == "shout":
            continue
        if all(abs(float(ln["start"]) - t) >= gap_e for t in have):
            ln["emph"] = True
            ln["_auto_emph"] = True
            have.append(float(ln["start"]))
            add_e += 1
    want_z = int(per_z * dur / 60 + 0.5)
    zt = [float(z["out_start"]) for z in zooms]
    add_z = 0
    for ln in cands:
        if len(zt) >= want_z:
            break
        t = float(ln["start"])
        if t < 1.0 or t > dur - 1.5:
            continue
        if all(abs(t - x) >= gap_z for x in zt):
            zooms.append({"scale": 1.15, "out_start": t, "out_end": min(dur, t + 1.2),
                          "style": "shake" if ln.get("tone") == "shout" else "punch", "focus": None, "_auto": True})
            zt.append(t)
            add_z += 1
    zooms.sort(key=lambda z: z["out_start"])
    return add_e, add_z


# G2 (2026-12-07, ろあちょき Studio 4 weeks, 43 shorts): the "stayed to watch" rate is decided in
# the first seconds. All five shorts over 43 % opened with a full sentence a stranger can follow
# (「なんでそんなに武器課金してんだよ」「今のキル数115だって」「見て見て67ダメージよ67！」);
# of 26 that opened on a shout (「やばい」「あーっと！」「どんまい」) or silence, one reached 40 %.
INTERJ = re.compile(r"^(?:(?:やば[いっ]?|ヤバ[イッ]?|あ+[ーっッ]*と?|え+[ーっ]*|う+わ+[ー]*|まじ(?:で)?|マジ(?:で)?|"
                    r"ちょっと待って|待って|どんまい|助けて|なにこれ|なんか|あれ|ほら|おい|よし|はい|ねえ|ねぇ)"
                    r"[、。，,！!？?…ー～〜\s]*)+")
_PUNCT = re.compile(r"[、。，,．.！!？?…ー～〜「」『』（）()ｗw\s]")


def opening_line(lines, first_by=1.5, window=2.0, min_chars=8):
    """The first words on screen: what the swipe decision is made on. ok when a telop starts by
    `first_by` s and the telops starting within `window` s carry a sentence of at least `min_chars`
    characters once leading interjections are stripped."""
    shown = sorted((ln for ln in lines if ln.get("speaker") != "読み上げ"), key=lambda l: l["start"])
    first = shown[0]["start"] if shown else None
    text = "".join(ln["text"].replace("\n", "") for ln in shown if ln["start"] <= window)
    body = _PUNCT.sub("", INTERJ.sub("", text))
    ok = first is not None and first <= first_by and len(body) >= min_chars
    return {"ok": ok, "first_at": None if first is None else round(first, 2), "text": text[:40], "chars": len(body)}


def lines_after_opening(lines_out, spans, opening):
    """Telops as shown once `spans` (output time) are played first and the main video follows
    `opening` seconds later. A line cut by a span edge shows only its part inside the span."""
    shown, o = [], 0.0
    for a, b in spans:
        shown += [{"start": max(s, a) - a + o, "end": min(e, b) - a + o, "text": t, "speaker": sp}
                  for s, e, t, sp in lines_out if s < b and e > a]
        o += b - a
    return shown + [{"start": s + opening, "end": e + opening, "text": t, "speaker": sp}
                    for s, e, t, sp in lines_out]
