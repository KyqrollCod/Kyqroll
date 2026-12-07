"""Pace rules from the reference channel analysis (分析と改善.md §7): caption every word (A),
no long stretch without talk (B), and the QC numbers for both."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from clipper.pace import coverage, cut_quiet, fill_lines  # noqa: E402
from clipper.timeline import Mapper  # noqa: E402


def ws(*items):
    return [{"start": a, "end": b, "word": w, "p": 0.9} for a, b, w in items]


def test_hand_lines_win_and_the_rest_of_the_speech_is_filled():
    # c08l 2026-12-06: 52 hand-picked lines captioned 14 % of a long video where speech was 47 %.
    words = ws((0.0, 0.4, "今日は"), (0.4, 0.9, "勝つ"), (0.9, 1.2, "ぞ。"),
               (3.0, 3.4, "うわ"), (3.4, 3.9, "地雷"), (3.9, 4.3, "置かれた。"),
               (6.0, 6.5, "ラッキー！"))
    hand = [{"start": 3.0, "end": 4.4, "text": "うわ地雷置かれた", "speaker": "配信者", "emph": True}]
    out = fill_lines(hand, words, [[0.0, 8.0]], 11, {})
    texts = [l["text"] for l in out]
    assert texts[0].startswith("今日は勝つ"), texts
    assert "うわ地雷置かれた" in texts and texts.count("うわ地雷置かれた") == 1, texts
    assert any(t.startswith("ラッキー") for t in texts), texts
    h = next(l for l in out if l["text"] == "うわ地雷置かれた")
    assert h.get("emph") and not h.get("_fill"), h                     # the hand line is kept as is
    filled = [l for l in out if l.get("_fill")]
    assert len(filled) == 2
    for f in filled:                                                   # never on screen with a hand line
        assert f["end"] <= 3.0 or f["start"] >= 4.4, f
    assert [l["start"] for l in out] == sorted(l["start"] for l in out)


def test_fill_skips_low_confidence_game_audio_and_scraps():
    words = [{"start": 1.0, "end": 2.0, "word": "ご視聴ありがとうございました", "p": 0.1},
             {"start": 5.0, "end": 5.2, "word": "あ", "p": 0.9}]
    assert fill_lines([], words, [[0.0, 8.0]], 11, {}) == []


def test_filled_line_takes_the_speaker_both_sides_agree_on():
    words = ws((0.0, 0.8, "いくよ。"), (1.5, 2.2, "まって"), (2.2, 2.6, "まって。"), (3.5, 4.2, "よし。"))
    hand = [{"start": 0.0, "end": 0.9, "text": "いくよ", "speaker": "きゅぴ"},
            {"start": 3.5, "end": 4.3, "text": "よし", "speaker": "きゅぴ"}]
    out = fill_lines(hand, words, [[0.0, 5.0]], 11, {})
    f = [l for l in out if l.get("_fill")]
    assert len(f) == 1 and f[0]["speaker"] == "きゅぴ", out


def test_long_no_speech_stretch_is_cut_but_keeps_reaction_and_forced_keep():
    words = ws((0.0, 2.0, "撃って"), (20.0, 21.0, "やった"), (40.0, 41.0, "まだ"))
    out = cut_quiet([[0.0, 45.0]], words, 6.0, 1.5)
    assert out[0][1] >= 2.0 + 1.5 - 0.2 and out[1][0] <= 20.0 - 1.5 + 0.2, out   # 1.5 s kept around talk
    assert sum(b - a for a, b in out) < 20, out
    # A forced keep (a silent payoff) survives the cut.
    kept = cut_quiet([[0.0, 45.0]], words, 6.0, 1.5, keep=[(10.0, 13.0)])
    assert any(a <= 10.0 and b >= 13.0 for a, b in kept), kept
    # Short pauses and disabled max_quiet are untouched.
    assert cut_quiet([[0.0, 5.0]], ws((0.0, 1.0, "あ"), (4.0, 5.0, "い")), 6.0, 1.5) == [[0.0, 5.0]]
    assert cut_quiet([[0.0, 45.0]], words, 0, 1.5) == [[0.0, 45.0]]


def test_coverage_counts_captioned_speech_and_longest_quiet():
    words = ws((0.0, 2.0, "一"), (4.0, 6.0, "二"), (20.0, 22.0, "三"))
    mp = Mapper([[0.0, 25.0]])
    lines = [{"start": 0.0, "end": 2.0, "text": "一"}]
    cv = coverage(words, [[0.0, 25.0]], mp, lines, 25.0)
    assert cv["speech"] == 6.0 and abs(cv["ratio"] - 2.0 / 6.0) < 0.01, cv
    assert cv["longest_quiet"] == 14.0 and cv["quiet_over_8"] == [(6.0, 14.0)], cv
    # A 5.8 s one-word token is an ASR artifact over game noise, not 5.8 s of talk (1127 c08l).
    cv = coverage(words + ws((10.0, 15.8, "か")), [[0.0, 25.0]], mp, lines, 25.0)
    assert cv["speech"] == 6.0, cv


def test_long_hand_line_is_split_into_fitting_telops():
    # C: shorts telops went to 120 px / 8 chars (reference channels); a 20-char hand line must become
    # consecutive telops cut at natural breaks, sharing its time, never a row over the width.
    from clipper.pace import split_to_fit
    from clipper.subs import rw, wrap
    ln = {"start": 10.0, "end": 14.0, "text": "目の前で地雷を置かれたんだけど、どうしたらいいの？", "emph": True}
    out = split_to_fit([ln], 8, 2)
    assert len(out) >= 2, out
    assert "".join(o["text"] for o in out) == ln["text"]
    for o in out:
        assert all(rw(r) <= 8 for r in wrap(o["text"], 8, 2)), o   # a trailing 、 may hang
        assert o["emph"]
    assert out[0]["start"] == 10.0 and out[-1]["end"] == 14.0
    assert all(a["end"] == b["start"] for a, b in zip(out, out[1:]))
    short = {"start": 1.0, "end": 2.0, "text": "やばい！"}
    assert split_to_fit([short], 8, 2) == [short]


def test_reactions_get_emphasis_and_zoom_up_to_the_reference_rate():
    # D/E: reference channels colour a reaction about twice a minute and punch in about once a minute.
    from clipper.pace import auto_punch
    lines = [{"start": float(t), "end": float(t) + 1.5, "text": x} for t, x in
             ((5, "今日はよろしく"), (20, "うわやばい！"), (40, "それでね"), (70, "ナイス！"),
              (95, "えーと"), (110, "勝った！！"), (150, "そうなんだ"))]
    lines[3]["emph"] = True                      # a hand-set one counts first
    zooms = []
    ae, az = auto_punch(lines, zooms, 120.0, "long", {})
    emph = [l["text"] for l in lines if l.get("emph")]
    assert set(emph) == {"うわやばい！", "ナイス！", "勝った！！"} or len(emph) == 4, emph
    assert "それでね" not in emph and "えーと" not in emph    # plain talk is never promoted
    assert az == 2 and all(z["_auto"] for z in zooms), zooms
    assert abs(zooms[0]["out_start"] - zooms[1]["out_start"]) >= 20


def test_rows_never_break_inside_a_morpheme():
    # 2026-12-07 うらめ c05l: 「お前お|前、お前もう」. janome vetoes cuts inside a morpheme and adds
    # bunsetsu starts as candidates; a prefix (お|ばあちゃん), a verbal noun + する (優勝|した) and
    # particles stay glued, て + auxiliary (踏んで|しまった) may break. The editor's own row break wins.
    from clipper.pace import _tokens, split_to_fit
    from clipper.subs import _breaks, wrap
    if _tokens("テスト") is None:
        return
    assert 3 not in _breaks("お前お前、お前もうやめてくれよ")
    assert wrap("お前お前、お前もうやめてくれよ", 8, 2) == ["お前お前、お前", "もうやめてくれよ"]
    b = _breaks("なんとなくおばあちゃんちに行った")
    assert 6 not in b and 3 not in b
    assert 7 not in _breaks("阪神なんか優勝したん？ほんまに")
    out = split_to_fit([{"start": 0.0, "end": 3.0, "text": "踏んではいけないものに\n踏んでしまったかも"}], 8, 2)
    assert [wrap(o["text"], 8, 2) for o in out] == [["踏んではいけない", "ものに"], ["踏んで", "しまったかも"]], out


def test_split_telops_follow_the_words_not_the_length():
    # 2026-12-07 1127 c06s: 「これはちなみに／マルチでもそうっす」 shared by length switched telops
    # 0.25 s before the second half was said, and subtitle_sync failed the clip.
    from clipper.pace import split_to_fit
    words = ws((0.0, 0.6, "これは"), (0.6, 1.0, "ちなみに"), (2.0, 3.0, "マルチでも"), (3.0, 3.8, "そうっす"))
    out = split_to_fit([{"start": 0.0, "end": 4.0, "text": "これはちなみに\nマルチでもそうっす"}], 7, 2, words)
    assert [o["text"] for o in out] == ["これはちなみに", "マルチでもそうっす"], out
    assert out[0]["end"] == 2.0 and out[1]["start"] == 2.0 and out[1]["end"] == 4.0, out
    # Words that do not line up with the text (other speech in the window): share by length.
    noisy = ws((0.0, 4.0, "あ"))
    out = split_to_fit([{"start": 0.0, "end": 4.0, "text": "これはちなみに\nマルチでもそうっす"}], 7, 2, noisy)
    assert 1.5 < out[0]["end"] < 2.0, out


def test_short_must_open_on_a_sentence_not_a_shout():
    # 2026-12-07 Studio: the five shorts over 43 % stayed all opened on a full sentence a stranger
    # can follow; shouts and silent starts stalled at the 1000-view seed audience.
    from clipper.pace import opening_line

    def L(*x):
        return [{"start": a, "end": a + 1.0, "text": t} for a, t in x]
    assert opening_line(L((0.5, "なんでそんなに"), (1.2, "武器課金してんだよ")))["ok"]   # split telops join
    assert opening_line(L((1.5, "今のキル数115だって")))["ok"]
    assert not opening_line(L((0.5, "あーっと！")))["ok"]
    assert not opening_line(L((0.5, "どんまい"), (1.0, "まじでやばい、まじでやばい")))["ok"]
    assert not opening_line(L((0.6, "食パン多くね？")))["ok"]                         # too thin to hook
    assert not opening_line(L((3.0, "今のキル数115だって")))["ok"]                    # silent start
    assert not opening_line([])["ok"]
    # A cold open puts the topic sentence first; the shout that opened the story no longer does.
    from clipper.pace import lines_after_opening
    story = [[0.3, 1.2, "やられた！", "相手"], [20.0, 22.5, "アーマーとね、リロードボタン間違えた", "配信者"]]
    assert not opening_line([{"start": s, "end": e, "text": t} for s, e, t, _ in story])["ok"]
    shown = lines_after_opening(story, [[19.8, 22.8]], 3.0)
    assert abs(shown[0]["start"] - 0.2) < 1e-6 and opening_line(shown)["ok"], shown
    assert shown[-1]["start"] == 23.0


def test_short_telop_row_stays_inside_the_frame():
    # 2026-12-07 1107 c05s: an 8-glyph emphasised row 「逃げろ！逃げろ！」 was sized with 0.65 em per glyph
    # and no outline, and its first glyph ran off the left edge of the 1080 px frame.
    import re
    from clipper.common import style
    from clipper.subs import SAFE_GLYPH, build_ass
    st = style()
    cfg, sc = st["short"], st["short"]["subs"]
    ln = {"start": 0.0, "end": 1.0, "text": "逃げろ！逃げろ！", "speaker": "配信者", "emph": True}
    ass = build_ass("short", st, {"id": "t"}, [ln], 2.0, "avatar")
    ev = [l for l in ass.splitlines() if l.startswith("Dialogue: 1,")][-1]
    x = int(re.search(r"\\pos\((\d+),", ev).group(1))
    scale = int(re.findall(r"\\fscx(\d+)", ev)[-1])
    half = 8 * sc["font_size"] * SAFE_GLYPH * scale / 100 / 2 + sc.get("outline_outer", 0)
    left = cfg["safe"].get("left_px", 40)
    assert x - half >= left - 1, (x, half, scale)
    assert x + half <= cfg["size"][0] - cfg["safe"]["right_px"] + 1, (x, half, scale)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("OK", name)
