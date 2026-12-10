"""Named voices: who is talking, by name, in a collab with any number of people.

The stream-wide diarization (diarize.py) only knows two roles (配信者/相手) and leans on pitch, so a
collab of three women, or two men, was guessed. Here each liver's voice is enrolled once from a
stretch of a solo stream, and every line is matched against the voices of the clip's cast.

  voices/bank.yaml      name -> {color, icon, enrolled: [source notes]}
  voices/<name>.npy     exemplar embeddings (CAM++ windows of that voice, L2-normalized)

Model: 3D-Speaker CAM++ (zh/en, 200k speakers). The diarization model (wespeaker resnet34) does not
tell livers apart across streams: held-out test 2026-12-06, 3 livers, a different stream each:
resnet34 45-54% per window; CAM++ 97% per 1.5 s window, 100% by 5-window vote.

Scoring: mean of the top-K cosine similarities to a voice's exemplars (a nearest-neighbour vote is
steadier than one centroid when a liver has a calm voice and a screaming voice).

CLI:
  python -m clipper voice-enroll <name> <youtube-url|file> --start 120 --dur 600 [--color #hex] [--icon path]
  python -m clipper voice-list
"""
import os
import subprocess

import numpy as np

from .common import ROOT, load_yaml, need, save_yaml

BANK = os.path.join(ROOT, "voices")
MODEL = os.path.join(ROOT, "models", "3dspeaker_campplus_zh_en_advanced.onnx")
MODEL_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
             "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx")
DIM = 192
WIN, HOP = 1.5, 0.75
TOPK = 12
MAX_EX = 1200          # exemplars kept per voice (oldest dropped first)
THRESHOLD = 0.40       # best score below this: nobody in the cast (game voice, BGM, a guest)
MARGIN = 0.04          # best - second below this: too close to call (held-out: precision 100%, 92% kept)


def _extractor():
    import sherpa_onnx
    if not os.path.exists(MODEL):
        import urllib.request
        os.makedirs(os.path.dirname(MODEL), exist_ok=True)
        urllib.request.urlretrieve(MODEL_URL, MODEL + ".part")
        os.replace(MODEL + ".part", MODEL)
    return sherpa_onnx.SpeakerEmbeddingExtractor(
        sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=MODEL, num_threads=4, provider="cpu"))


def _bank():
    p = os.path.join(BANK, "bank.yaml")
    return (load_yaml(p) or {}) if os.path.exists(p) else {}


def info(name):
    return _bank().get(name) or {}


def names():
    return list(_bank())


def exemplars(name):
    p = os.path.join(BANK, f"{name}.npy")
    X = np.load(p) if os.path.exists(p) else None
    return X if X is not None and X.ndim == 2 and X.shape[1] == DIM else None   # other model: re-enroll


def fetch_audio(url, start, dur, out_dir=None):
    """A stretch of a YouTube video's audio as a local file (only that section is downloaded)."""
    out_dir = out_dir or os.path.join(BANK, "_src")
    os.makedirs(out_dir, exist_ok=True)
    vid = url.rstrip("/").split("v=")[-1].split("/")[-1][:11]
    out = os.path.join(out_dir, f"{vid}_{int(start)}_{int(dur)}.m4a")
    if not os.path.exists(out):
        subprocess.run([need("yt-dlp"), "--no-warnings", "--no-progress", "-f", "ba[ext=m4a]/ba",
                        "--download-sections", f"*{int(start)}-{int(start + dur)}", "--force-keyframes-at-cuts",
                        "-o", out, url], check=True, capture_output=True)
    return out


def windows(src, start=0.0, dur=None):
    """(times, embeddings) of 1.5 s speech windows of `src` (VAD inside)."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    from .diarize import SR, _embed, _pcm
    from .common import media_info
    dur = dur or (media_info(src)["duration"] - start)
    ex = _extractor()
    opts = VadOptions(threshold=0.5, min_speech_duration_ms=400, min_silence_duration_ms=250, speech_pad_ms=30)
    T, E = [], []
    s0 = start
    while s0 < start + dur:
        d = min(600.0, start + dur - s0)
        audio = _pcm(src, s0, d)
        for seg in get_speech_timestamps(audio, opts):
            a, b = seg["start"] / SR, seg["end"] / SR
            for w0 in ([a] if b - a < WIN else np.arange(a, b - WIN + 1e-6, HOP)):
                x = audio[int(w0 * SR):int(min(b, w0 + WIN) * SR)]
                if len(x) >= 0.5 * SR:
                    T.append(s0 + w0)
                    E.append(_embed(ex, x))
        s0 += d
    return np.array(T), (np.stack(E) if E else np.zeros((0, DIM), np.float32))


def main_voice(E, k=3):
    """The solo streamer's own windows: the largest cluster (others are game voices, music, TTS)."""
    from .diarize import _kmeans
    if len(E) < 3 * k:
        return E
    lab, C = _kmeans(E, k)
    big = int(np.bincount(lab, minlength=k).argmax())
    keep = E[lab == big]
    # drop the cluster's own outliers (laughs into the mic, a game line that slipped in)
    s = keep @ C[big]
    return keep[s >= np.quantile(s, 0.15)]


def enroll(name, src, start=0.0, dur=600.0, color=None, icon=None, note=None):
    if src.startswith("http"):
        note = note or f"{src} {int(start)}+{int(dur)}"
        src, start = fetch_audio(src, start, dur), 0.0
    _, E = windows(src, start, dur)
    V = main_voice(E)
    if len(V) < 40:   # 40 windows ≈ 30 s of clean speech; CAM++ held 97% with ~80
        raise ValueError(f"{name}: 声の区間が少なすぎます（{len(V)}窓）。別の配信・区間で登録してください")
    os.makedirs(BANK, exist_ok=True)
    old = exemplars(name)
    allv = V if old is None else np.concatenate([old, V])
    np.save(os.path.join(BANK, f"{name}.npy"), allv[-MAX_EX:].astype(np.float32))
    b = _bank()
    ent = b.get(name) or {}
    if color:
        ent["color"] = color
    if icon:
        ent["icon"] = icon
    ent.setdefault("enrolled", []).append(note or src)
    b[name] = ent
    save_yaml(os.path.join(BANK, "bank.yaml"), b)
    return len(V)


class Matcher:
    def __init__(self, cast):
        self.cast = [n for n in cast if exemplars(n) is not None]
        self.ex = {n: exemplars(n) for n in self.cast}

    def scores(self, v):
        out = {}
        for n, X in self.ex.items():
            s = X @ v
            k = min(TOPK, len(s))
            out[n] = float(np.mean(np.partition(s, -k)[-k:]))
        return out

    def best(self, v):
        """(name or None, best score, margin over the runner-up)."""
        sc = sorted(self.scores(v).items(), key=lambda kv: -kv[1])
        if not sc:
            return None, 0.0, 0.0
        top, s1 = sc[0]
        s2 = sc[1][1] if len(sc) > 1 else -1.0
        if s1 < THRESHOLD:
            return None, s1, s1 - s2
        return top, s1, s1 - s2


def label_named(src, clips, cast, host=None, chat_norm=None):
    """Set ln['speaker'] to a cast member's name on every line of `clips` that the voice settles.

    Per line: "@名前:" (hand-set) wins; a chat message is 読み上げ; else the line's audio (or its
    middle 0.6 s when shorter) is matched against the cast. Unsure lines keep whatever the role
    labelling gave them, mapped to names when that is unambiguous (配信者 → host; 相手 → the only
    other cast member). Returns {name: lines} plus "_unsure"."""
    from .diarize import SR, _embed, _pcm, is_chat_line
    from .subs import is_note
    m = Matcher(cast)
    ex = _extractor()
    others = [n for n in m.cast if n != host]
    count = {}
    for c in clips:
        subs = [ln for ln in c.get("subs") or [] if not is_note(ln["text"])]
        if not subs:
            continue
        a0 = float(c["start"])
        audio = _pcm(src, a0, float(c["end"]) - a0)
        for ln in subs:
            if ln.get("_forced") or (chat_norm and is_chat_line(ln["text"], chat_norm, at=ln.get("start"))):
                continue
            s, e = float(ln["start"]), float(ln["end"])
            if e - s < 0.6:
                mid = (s + e) / 2
                s, e = mid - 0.3, mid + 0.3
            x = audio[max(0, int((s - a0) * SR)):max(0, int((e - a0) * SR))]
            who, s1, mg = (None, 0.0, 0.0)
            if len(x) >= 0.4 * SR:
                who, s1, mg = m.best(_embed(ex, x))
            if who and mg >= MARGIN:
                ln["speaker"], ln["speaker_conf"] = who, round(min(0.98, 0.55 + mg * 4 + (s1 - THRESHOLD)), 2)
            else:
                role = ln.get("speaker")
                if role == "配信者" and host:
                    ln["speaker"] = host
                elif role == "相手" and len(others) == 1:
                    ln["speaker"] = others[0]
                ln.setdefault("speaker", host or "配信者")   # no role labelling ran (e.g. no diar.npz)
                ln["speaker_conf"] = min(float(ln.get("speaker_conf", 0.5)), 0.55)
                count["_unsure"] = count.get("_unsure", 0) + 1
            count[ln["speaker"]] = count.get(ln["speaker"], 0) + 1
    return count


def fetch_icon(name, channel_url, size=800):
    """The channel's avatar (uncropped, high resolution) as voices/icons/<name>.png; sets bank icon."""
    import json
    import urllib.request
    r = subprocess.run([need("yt-dlp"), "-J", "--flat-playlist", "--playlist-items", "0", "--no-warnings",
                        channel_url], capture_output=True, text=True, encoding="utf-8", check=True)
    th = {t.get("id"): t["url"] for t in json.loads(r.stdout).get("thumbnails") or []}
    url = th.get("avatar_uncropped")
    if not url:
        raise ValueError(f"{channel_url}: アイコンが見つかりません")
    url = url.split("=")[0] + f"=s{size}"   # googleusercontent size suffix
    os.makedirs(os.path.join(BANK, "icons"), exist_ok=True)
    rel = os.path.join("voices", "icons", f"{name}.png")
    out = os.path.join(ROOT, rel)
    from PIL import Image
    import io
    with urllib.request.urlopen(url, timeout=30) as f:
        Image.open(io.BytesIO(f.read())).convert("RGB").save(out)
    b = _bank()
    b.setdefault(name, {})["icon"] = rel.replace("\\", "/")
    save_yaml(os.path.join(BANK, "bank.yaml"), b)
    return out
