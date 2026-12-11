"""Cut the streamer's own moving avatar out of the stream, frame by frame (owner 2026-12-11, 椎名 Shorts:
「アバターを同じぐらい大きく配置すべき。その上で字幕を置く」).

The result is a video in OUTPUT time (same cuts as the clip), twice the crop's width: the left half is the
colour with a white sticker outline already painted in, the right half is the alpha. render.py scales it and
lays it over the lower half of the Short. Cached in <wd>/cache by its settings.

live_avatar (package or clip):
  rect: [x, y, w, h]      where the avatar sits in the source frame, 0..1 (include the whole hair / raised hand)
  key:  [["#RRGGBB", tol], ...]  optional: flat background colours the model keeps (a pink stream frame, a dark
                          car). Enclosed spots of that colour (the inside of the mouth, pupils) are put back.
  exclude: [[[x, y], ...], ...]  optional polygons of the crop (0..1) that are never the avatar (a prop ring,
                          a car frame touching the hair)
  margin: 22              how far outside its usual place the avatar may go, px. Small (5) for one that barely
                          moves: background touching the hair is then cut tight. Large for one that sways.
  outline: 7              white outline, source pixels
  pad: [l, t, r, b]       optional, 0..1 of the frame: the model also sees this much around rect (clamped to the
                          frame). A close crop of a dark hat on a dark game loses the hat; with context it stays.
  gamma: 0.5              optional: brighten what the model sees (never the picture) when hat / hair are as dark
                          as the background
"""
import hashlib
import json
import os
import subprocess
import sys

VERSION = 4
FPS = 30
# Own venv with onnxruntime-directml (GPU, ~10x faster); falls back to this interpreter on the CPU.
VENV = r"E:\claude\_venv_matte\Scripts\python.exe"
MODEL = os.path.join(os.path.expanduser("~"), ".u2net", "isnet-anime.onnx")


def ensure(wd, src, spec, sw, sh, off, end, vf):
    """Path of the cut-out video for this clip, made when missing. `vf` is render's own cut chain."""
    x, y, w, h = (float(v) for v in spec["rect"])
    cw, ch = int(sw * w) // 2 * 2, int(sh * h) // 2 * 2
    cx, cy = min(int(sw * x), sw - cw), min(int(sh * y), sh - ch)
    job = {"src": src, "off": off, "end": end, "vf": f"{vf},fps={FPS},crop={cw}:{ch}:{cx}:{cy}",
           "w": cw, "h": ch, "key": spec.get("key"), "exclude": spec.get("exclude"), "outline": int(spec.get("outline", 7)),
           "margin": int(spec.get("margin", 22)), "v": VERSION}
    if spec.get("pad"):         # only when set, so the caches of other clips stay valid
        l, t, r, b = (float(v) for v in spec["pad"])
        l, t = min(int(sw * l), cx), min(int(sh * t), cy)
        r, b = min(int(sw * r), sw - cw - cx), min(int(sh * b), sh - ch - cy)
        job["vf"] = f"{vf},fps={FPS},format=bgr24,crop={cw + l + r}:{ch + t + b}:{cx - l}:{cy - t}"
        job["pad"] = [l, t, r, b]
    if spec.get("gamma"):
        job["gamma"] = float(spec["gamma"])
    tag = hashlib.sha1(json.dumps(job, sort_keys=True).encode()).hexdigest()[:12]
    out = os.path.join(wd, "cache", f"live_avatar_{tag}.mkv")
    if not os.path.exists(out):
        os.makedirs(os.path.dirname(out), exist_ok=True)
        py = VENV if os.path.exists(VENV) else sys.executable
        print("  本人アバターの切り抜き中…", flush=True)
        subprocess.run([py, os.path.abspath(__file__), out], input=json.dumps(job), text=True, encoding="utf-8",
                       check=True)
    return out, cw, ch


def _main(out):
    import cv2
    import numpy as np
    import onnxruntime as ort
    job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    w, h = job["w"], job["h"]
    prov = [p for p in ("DmlExecutionProvider", "CPUExecutionProvider") if p in ort.get_available_providers()]
    net = ort.InferenceSession(MODEL, providers=prov)
    name = net.get_inputs()[0].name
    dec = subprocess.Popen(["ffmpeg", "-v", "error", "-ss", f"{job['off']:.3f}", "-to", f"{job['end']:.3f}", "-i", job["src"],
                            "-an", "-vf", job["vf"], "-f", "rawvideo", "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE)
    tmp = out + ".tmp.mkv"
    enc = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{2 * w}x{h}",
                            "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", "10",
                            "-pix_fmt", "yuv444p", tmp], stdin=subprocess.PIPE)
    mean = np.array([0.485, 0.456, 0.406], np.float32)
    keys = []
    for c, tol in job.get("key") or []:
        hx = c.lstrip("#")
        keys.append((np.array([int(hx[i:i + 2], 16) for i in (4, 2, 0)], np.float32), float(tol)))
    ex = np.zeros((h, w), np.uint8)
    for poly in job.get("exclude") or []:
        cv2.fillPoly(ex, [np.array([[px * w, py * h] for px, py in poly], np.int32)], 1)
    ex = ex > 0
    R = 7                                   # frames on each side for the temporal vote
    ell = lambda r: cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))

    pl, pt, pr, pb = job.get("pad") or (0, 0, 0, 0)
    fw, fh = w + pl + pr, h + pt + pb       # what ffmpeg hands over: the crop plus its context
    gm = job.get("gamma")
    lut = (255 * (np.arange(256) / 255.0) ** gm).astype(np.uint8) if gm else None

    def matte(full):
        f = full[pt:pt + h, pl:pl + w]
        seen = cv2.LUT(full, lut) if gm else full
        rgb = cv2.resize(seen, (1024, 1024), interpolation=cv2.INTER_LINEAR)[:, :, ::-1].astype(np.float32)
        rgb = rgb / max(rgb.max(), 1e-6) - mean
        p = net.run(None, {name: rgb.transpose(2, 0, 1)[None].astype(np.float32)})[0][0, 0]
        p = (p - p.min()) / max(p.max() - p.min(), 1e-6)
        a = cv2.resize(p, (fw, fh), interpolation=cv2.INTER_LINEAR)[pt:pt + h, pl:pl + w]
        a = np.clip((a - 0.45) / 0.45, 0, 1)            # half-kept background goes away
        if keys:
            kk = np.zeros((h, w), np.uint8)
            for c, tol in keys:
                kk |= (np.abs(f.astype(np.float32) - c).max(axis=2) < tol).astype(np.uint8)
            kk = cv2.dilate(cv2.morphologyEx(kk, cv2.MORPH_OPEN, ell(2)), ell(2))
            a0, a = a, np.where(kk > 0, 0, a).astype(np.float32)
            n, lab, st, _ = cv2.connectedComponentsWithStats((a < 0.5).astype(np.uint8), connectivity=4)
            for q in range(1, n):
                x, y, bw, bh, area = st[q]
                if area < 1500 and x > 0 and y > 0 and x + bw < w and y + bh < h:
                    a = np.where(lab == q, a0, a)        # enclosed: part of the avatar
        a[ex] = 0
        return (a * 255).astype(np.uint8)

    def largest(b):
        n, lab, st, _ = cv2.connectedComponentsWithStats(b.astype(np.uint8))
        return (lab == 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA]))).astype(np.uint8) if n > 1 else b.astype(np.uint8)

    def finish(f, a8, votes, env):
        a = a8.astype(np.float32) / 255 * env
        # Only what was the avatar in most of the neighbouring frames stays: one-frame leaks never flash.
        gate = (np.mean([v > 127 for v in votes], axis=0) > 0.5).astype(np.uint8) * env
        gate = largest(cv2.morphologyEx(gate, cv2.MORPH_OPEN, ell(5)))      # and no thin lines of the frame
        a = a * cv2.dilate(gate, ell(9))
        a = np.maximum(a, cv2.erode(gate, ell(9)).astype(np.float32))      # and one-frame holes never blink
        a = a * cv2.dilate(largest(cv2.morphologyEx((a > 0.3).astype(np.uint8), cv2.MORPH_OPEN, ell(2))), ell(2))
        inner = cv2.GaussianBlur(cv2.erode(a, ell(1)), (3, 3), 0)          # drop the coloured fringe
        ol = job["outline"]
        ring = cv2.GaussianBlur(cv2.dilate((a > 0.5).astype(np.float32), ell(ol)), (3, 3), 0) if ol else inner
        col = f * inner[..., None] + 255.0 * (1 - inner[..., None])
        al = np.maximum(ring, inner)
        enc.stdin.write(np.hstack([col, np.repeat(al[..., None] * 255, 3, axis=2)]).clip(0, 255).astype(np.uint8).tobytes())

    # All frames in memory: a 60 s clip is about 1,800 crops, ~1.5 GB.
    frames, mats = [], []
    while True:
        raw = dec.stdout.read(fw * fh * 3)
        if len(raw) < fw * fh * 3:
            break
        full = np.frombuffer(raw, np.uint8).reshape(fh, fw, 3)
        frames.append(full[pt:pt + h, pl:pl + w].copy() if job.get("pad") else full)
        mats.append(matte(full))
    n = len(frames)
    if n:
        # Where the avatar is in at least a quarter of the clip, plus a margin for its sway.
        occ = np.zeros((h, w), np.float32)
        for m in mats:
            occ += m > 127
        mg = job["margin"]
        env = cv2.dilate((occ >= (0.25 if mg > 10 else 0.5) * n).astype(np.uint8), ell(mg))
        for i in range(n):
            finish(frames[i], mats[i], mats[max(0, i - R):i + R + 1], env)
    enc.stdin.close()
    if enc.wait() or not n:
        sys.exit("live_avatar: encode failed")
    os.replace(tmp, out)
    print(f"  本人アバター {n}フレーム（{prov[0]}）")


if __name__ == "__main__":
    _main(sys.argv[1])
