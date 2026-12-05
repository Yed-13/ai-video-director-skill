#!/usr/bin/env python3
"""orphans.py <video> [threshold]  — find cuts and 1–3 frame "orphan" shots between them.

Why: generated clips often contain internal cuts. If an edit-in point lands 1–2 frames before
such a cut, the previous shot's tail flashes on screen. Every rough cut must report 0 orphans.

Output: every detected cut (frame, seconds, diff), the shortest segment, the orphans list.
Exit code 1 when orphans are found, so it can gate a build script.
Anime impact frames (2–3 inverted black/white frames on a hit) also show up as orphans:
look at the frames (select='between(n,A-3,A+5)',tile) before treating one as an edit error.
Needs ffmpeg/ffprobe and numpy.
"""
import subprocess, sys
import numpy as np

v = sys.argv[1]
TH = float(sys.argv[2]) if len(sys.argv) > 2 else 14
W, H = 64, 114
fps_s = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=r_frame_rate',
                        '-of', 'csv=p=0', v], capture_output=True, text=True).stdout.strip()
num, den = (fps_s.split('/') + ['1'])[:2]
fps = float(num) / float(den or 1)
raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', v, '-vf', f'scale={W}:{H},format=gray', '-fps_mode', 'passthrough',
                      '-f', 'rawvideo', '-'], capture_output=True).stdout
fr = np.frombuffer(raw, np.uint8).reshape(-1, H, W).astype(float)
n = len(fr)
d = np.r_[0, [np.abs(fr[i] - fr[i - 1]).mean() for i in range(1, n)]]


def local(i):
    nb = [d[j] for j in range(max(1, i - 4), min(n, i + 5)) if j != i]
    return np.median(nb) if nb else 0


cuts = [i for i in range(1, n) if d[i] > max(TH, 2.5 * local(i))]
print(f'{v}: {n} frames @ {fps:.3f} fps, {len(cuts)} cuts')
for c in cuts:
    print(f'  cut at frame {c} ({c / fps:.2f}s) diff {d[c]:.1f}')
bounds = list(zip([0] + cuts, cuts + [n]))
orph = [(a, b - a) for a, b in bounds if b - a <= 3]
print('shortest segment:', min(b - a for a, b in bounds), 'frames')
print('orphans (start frame, start s, length):', [(a, round(a / fps, 2), L) for a, L in orph] or 'none')
sys.exit(1 if orph else 0)
