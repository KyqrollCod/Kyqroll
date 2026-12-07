"""Keep-ranges for a clip (dead air removed) and source<->output time mapping."""


def speech_ranges(words, start, end, tl):
    """Merge word spans inside [start, end] into speech ranges, padded."""
    pad, max_gap = tl["pad"], tl["max_gap"]
    spans = [(max(start, w["start"] - pad), min(end, w["end"] + pad))
             for w in words if w["end"] > start and w["start"] < end]
    spans.sort()
    merged = []
    for a, b in spans:
        if merged and a - merged[-1][1] <= max_gap:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def keep_ranges(clip, words, tl):
    """Ranges of source time that survive into the clip.

    Explicit clip["segments"] win. Otherwise, with trim_silence, long silences are
    shortened to keep_gap (split evenly so both sides keep a breath). clip["keep"] lists
    source ranges that survive trimming even without speech (a game-over screen, a monster
    reveal: the visual payoff is often silent)."""
    start, end = float(clip["start"]), float(clip["end"])
    if clip.get("segments"):
        # Explicit segments: clamp to the clip, sort, merge overlaps (output is chronological).
        segs = sorted([max(start, float(a)), min(end, float(b))] for a, b in clip["segments"])
        out = []
        for a, b in segs:
            if b <= a:
                continue
            if out and a <= out[-1][1]:
                out[-1][1] = max(out[-1][1], b)
            else:
                out.append([a, b])
        if not out:
            raise ValueError(f"{clip.get('id')}: segments が start〜end の範囲に1つもありません")
        return out
    if not clip.get("trim_silence", True):
        return [[start, end]]
    sp = speech_ranges(words, start, end, tl)
    if not sp:
        return [[start, end]]  # no transcript here: keep everything, not just the `keep` spans
    forced = sorted([max(start, float(a)), min(end, float(b))] for a, b in (clip.get("keep") or []))
    if forced:
        merged = []
        for a, b in sorted(sp + [r for r in forced if r[1] > r[0]]):
            if merged and a <= merged[-1][1] + tl["max_gap"]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        sp = merged
    if not sp:
        return [[start, end]]
    keep, half = [], tl["keep_gap"] / 2
    for i, (a, b) in enumerate(sp):
        a2 = a - (half if i else 0)
        b2 = b + (half if i < len(sp) - 1 else 0)
        keep.append([max(start, a2), min(end, b2)])
    # Let the ending breathe: the reaction after the last word is often the payoff.
    keep[-1][1] = max(keep[-1][1], min(end, keep[-1][1] + 0.6))
    out = []
    for a, b in keep:
        if out and a <= out[-1][1] + 0.01:
            out[-1][1] = max(out[-1][1], b)
        elif b - a >= tl["min_segment"]:
            out.append([a, b])
    return out or [[start, end]]


def cut_silences(ranges, silences, keep=(), margin=0.2, min_len=1.0, min_segment=0.35):
    """Remove audible dead air from keep-ranges.

    Word timestamps can stretch one token across a silent pause (a lobby screen with no game
    sound), so ranges built from words alone still contain >1 s of silence. `silences` are
    (start, duration) in source time from ffmpeg silencedetect; each one longer than min_len is
    cut down to `margin` on both sides, except inside forced `keep` ranges."""
    cuts = []
    for s, d in silences:
        a, b = s + margin, s + d - margin
        if d < min_len or b <= a:
            continue
        # Subtract the forced keeps from the cut; what is left of a long silence is still cut.
        parts = [(a, b)]
        for ka, kb in sorted(keep):
            nxt = []
            for pa, pb in parts:
                if kb <= pa or ka >= pb:
                    nxt.append((pa, pb))
                    continue
                if ka - pa >= min_len - 2 * margin:
                    nxt.append((pa, ka))
                if pb - kb >= min_len - 2 * margin:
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


def drop_ranges(ranges, drops, min_segment=0.35):
    """Remove clip["drop"] spans (a line that must not air, off-topic chatter) from kept ranges.
    Works with silence trimming and with explicit segments alike."""
    out = []
    for ra, rb in ranges:
        pieces = [[ra, rb]]
        for da, db in sorted((float(a), float(b)) for a, b in drops):
            nxt = []
            for pa, pb in pieces:
                if db <= pa or da >= pb:
                    nxt.append([pa, pb])
                    continue
                if da > pa:
                    nxt.append([pa, da])
                if db < pb:
                    nxt.append([db, pb])
            pieces = nxt
        out += [p for p in pieces if p[1] - p[0] >= min_segment]
    return out


class Mapper:
    """Maps source time to output time across the kept ranges."""

    def __init__(self, ranges):
        self.ranges = ranges
        self.offsets, acc = [], 0.0
        for a, b in ranges:
            self.offsets.append(acc)
            acc += b - a
        self.duration = acc

    def to_out(self, t):
        """Output time for source time t, or None if t falls in a removed gap."""
        for (a, b), off in zip(self.ranges, self.offsets):
            if a <= t <= b:
                return off + (t - a)
        return None

    def to_out_clamped(self, t):
        for (a, b), off in zip(self.ranges, self.offsets):
            if t < a:
                return off
            if t <= b:
                return off + (t - a)
        return self.duration

    def span(self, s, e):
        """Map a source interval to output, clipped to kept material."""
        os_, oe = self.to_out_clamped(s), self.to_out_clamped(e)
        return (os_, oe) if oe - os_ > 0.05 else None



_TOKENIZER = []


def _tokenizer():
    """janome (pure Python, bundled IPADIC) or None when it is not installed."""
    if not _TOKENIZER:
        try:
            from janome.tokenizer import Tokenizer
            _TOKENIZER.append(Tokenizer())
        except ImportError:
            _TOKENIZER.append(None)
    return _TOKENIZER[0]


def _attaches(pos):
    """POS (IPADIC) of a token that belongs to the word before it: a bunsetsu never starts with it."""
    p = pos.split(",")
    return p[0] in ("助詞", "助動詞") or p[1] in ("非自立", "接尾")


def splits_word(before, after):
    """True when a cut between `before` and `after` (spoken text) lands inside a word or bunsetsu:
    inside one morpheme (思|って, ごめ|ん, ベ|スト), or before a particle, auxiliary or suffix
    (食べ|たのに, 俺|の背中). Without janome only っ/ん/small-kana starts are caught."""
    from .subs import NO_WORD_START
    if NO_WORD_START.match(after):
        return True
    tk = _tokenizer()
    if tk is None or not before or not after:
        return False
    at = 0
    for t in tk.tokenize(before + after):
        if at == len(before):
            return _attaches(t.part_of_speech)
        at += len(t.surface)
        if at > len(before):
            return True
    return False


def splits_morpheme(before, after):
    """True when a cut between `before` and `after` lands inside one morpheme (あ|なた, や|りましょう).
    Unlike splits_word, a particle after the cut does not count: after a real pause (俺…|の) that is
    how people talk."""
    from .subs import NO_WORD_START
    if NO_WORD_START.match(after):
        return True
    tk = _tokenizer()
    if tk is None or not before or not after:
        return False
    at = 0
    for t in tk.tokenize(before + after):
        at += len(t.surface)
        if at == len(before):
            return False
        if at > len(before):
            # A stretched ending (かな…|あ → なあ) is not a word, and an unknown run of kana that
            # janome glued together (ょってそうなんだえ) says nothing about where words end.
            return (t.part_of_speech.split(",")[0] not in ("助詞", "助動詞")
                    and str(getattr(t, "node_type", "")).lower() != "unknown")
    return False


def edge_problems(words, segments, gap=0.15, reach=8.0, pause=1.5):
    """Explicit segment edges that cut inside running speech (2026-12-06: c06l/c05l/c04l edges
    clipped word tails; the audio and the first telop both started mid-word).

    An edge is bad when the words on either side run together (gap < `gap` s), the one before ends
    no sentence or clause, and the cut splits a word or bunsetsu (splits_word). Plain phrase joins
    (…ですけど|ただ) pass: gap alone flagged 125 of 406 edges in the 12/7 archive, BudouX misses
    most boundaries in unpunctuated speech, and ASR token times are too rough to place an edge
    inside one token. Returns [(edge_time, before_text, after_text, suggestion)], suggestion being
    the nearest boundary within `reach` s (a word ending in 。！？…、 or a pause >= 0.35 s), or None."""
    from .subs import PUNCT_BREAK, SOFT_BREAK
    # A token longer than 2 s is not speech: ASR stretches one syllable over gunfire or music
    # (1127 c08l: 「た」 at 9088.58-9116.46), and an edge inside it would look like running talk.
    ws = sorted((w for w in words if w.get("word", "").strip() and w["end"] - w["start"] <= 2.0),
                key=lambda w: w["start"])
    mids = [(w["start"] + w["end"]) / 2 for w in ws]

    def ends_clause(w):
        t = w["word"].strip()
        return bool(PUNCT_BREAK.search(t) or SOFT_BREAK.search(t))

    def cut_ok(i):
        # The same test the edge check applies below: a suggestion it would flag again is no use
        # (0926 c01s: 福 0.4 s 井 was offered as "the nearest boundary" and failed the next build).
        g = ws[i + 1]["start"] - ws[i]["end"]
        if ends_clause(ws[i]):
            return True
        if g < 0.35:
            return False
        before = "".join(w["word"].strip() for w in ws[max(0, i - 5):i + 1])
        after = "".join(w["word"].strip() for w in ws[i + 1:i + 7])
        return not (g < pause and splits_morpheme(before, after))

    def nearest_boundary(t):
        best = None
        for i in range(len(ws) - 1):
            if abs(ws[i]["end"] - t) > reach:
                continue
            g = ws[i + 1]["start"] - ws[i]["end"]
            if cut_ok(i):
                at = round(ws[i]["end"] + min(g / 2, 0.15), 2)
                if best is None or abs(at - t) < abs(best - t):
                    best = at
        return best

    out = []
    for a, b in segments:
        for t in (float(a), float(b)):
            i = next((k for k, m in enumerate(mids) if m >= t), None)
            if i is None or i == 0:
                continue
            prev, nxt = ws[i - 1], ws[i]
            before = "".join(w["word"].strip() for w in ws[max(0, i - 6):i])
            after = "".join(w["word"].strip() for w in ws[i:i + 6])
            g = nxt["start"] - prev["end"]
            # ASR also puts pauses inside one word (12/7: あ 1.1 s なた, や 0.5 s りましょう): a cut
            # there still splits the word, so inside-one-morpheme cuts count up to `pause` s.
            if not ends_clause(prev) and ((g < gap and splits_word(before, after))
                                          or (g < pause and splits_morpheme(before, after))):
                out.append((t, before[-10:], after[:10], nearest_boundary(t)))
    return out
