#!/usr/bin/env python3
"""Face-aware crop + caption placement for HHS Clips.

The old pipeline always centre-cropped to 9:16 and burned captions at
bottom-centre (ASS Alignment=2, MarginV=110). Two ways that fails on
talking-head video:

1. The centre crop can miss the speaker entirely. A Zoom gallery
   recording puts the speakers at the edges of the frame (Chandler
   cx~312, Shayne cx~960 in a 1280-wide frame) and the middle 405 px
   are the black gap between them — old clips showed a whiteboard and
   a shoulder, no face at all.
2. With a face centred low/large in frame, the bottom caption band
   lands on the chin/mouth. Brendon's rule: words must never be on
   the speaker's face.

This module fixes both with one face pass per clip window:

- Sample frames (~1 fps) and detect faces with OpenCV YuNet
  (models/face_detection_yunet_2023mar.onnx — OpenCV 5 removed the
  legacy Haar CascadeClassifier, so Haar is not an option here).
- Cluster detections into tracks by centre distance; score each track
  by mouth-region motion (frame difference in the lower third of the
  face box) so the crop follows the ACTIVE speaker, not just the
  biggest face. The anchor is the median box of the winning track,
  so the frame never jumps around.
- Crop: the 9:16 window is centred on the anchor face (clamped to
  the frame), instead of the frame centre.
- Caption band: the face box is mapped into the 720x1280 output and
  the band is chosen from it — bottom when the face is high/middle,
  top when the face is low, and a letterbox strip below the picture
  when the face fills the frame so neither band fits. The caption
  rectangle is guaranteed not to intersect the face rectangle
  (see tests/test_face_place.py).

Everything in here degrades gracefully: no cv2, no model file, or no
face found all return the old behaviour (centre crop, bottom
captions) instead of failing the job. cv2 is imported lazily, inside
the functions that need it, so importing this module never requires
OpenCV.

Geometry contract with the cutter (clipper.caption_style): the
caption band math here assumes FontSize and MarginV are REAL output
pixels — which is only true because the style sets
PlayResX=720,PlayResY=1280 to match the frame. Without PlayRes,
libass scales both ~4.4x (default PlayRes 384x288) and the text
renders ~90 px tall across the speaker's mouth no matter which band
this module picks. If the style ever changes, update
CAPTION_LINE_PX / the band constants here to match what renders.
"""

import math
from pathlib import Path

OUT_W, OUT_H = 720, 1280
# Caption geometry for FontSize=22 burned-in text: up to 2 lines,
# ~30 px per line, plus a safety margin around the face.
CAPTION_LINES_MAX = 2
CAPTION_LINE_PX = 30
CAPTION_MARGIN_PX = 24
CAPTION_BAND_PX = CAPTION_LINES_MAX * CAPTION_LINE_PX + CAPTION_MARGIN_PX
BOTTOM_MARGIN_V = 110
TOP_MARGIN_V = 110
LETTERBOX_PAD_PX = 160

YU_NET_MODEL = "face_detection_yunet_2023mar.onnx"
SCORE_THRESHOLD = 0.6


def default_model_path():
    return str(Path(__file__).resolve().parent / "models" / YU_NET_MODEL)


def crop_width(src_h):
    """9:16 crop width for a source of height src_h, even (yuv420-safe)."""
    return max(2, (int(src_h * 9 / 16) // 2) * 2)


def choose_crop_x(face_cx, src_w, src_h):
    """Centre the 9:16 crop on the face centre, clamped to the frame."""
    cw = crop_width(src_h)
    if src_w <= cw:
        return 0
    x = int(round(face_cx - cw / 2))
    return max(0, min(src_w - cw, x))


def rects_overlap(a, b):
    """True when rectangles (x, y, w, h) intersect (touching is fine)."""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def map_face_to_output(face, crop_x, src_w, src_h):
    """Map a source-coords face box into 720x1280 output coords."""
    cw = crop_width(src_h)
    sx = OUT_W / cw
    sy = OUT_H / src_h
    x, y, w, h = face["x"], face["y"], face["w"], face["h"]
    return {"x": (x - crop_x) * sx, "y": y * sy,
            "w": w * sx, "h": h * sy,
            "cx": (x + w / 2 - crop_x) * sx, "cy": (y + h / 2) * sy}


def caption_rect(band, pad_bottom=0):
    """Conservative rectangle the burned-in text can occupy.

    Bottom: text sits MarginV above the bottom edge, up to 2 lines.
    Top: same, mirrored. Letterbox: the whole pad strip below the
    picture (the video is scaled down, so the strip is all black).
    """
    text_h = CAPTION_LINES_MAX * CAPTION_LINE_PX
    if band == "top":
        return (0, TOP_MARGIN_V, OUT_W, text_h)
    if band == "letterbox":
        return (0, OUT_H - pad_bottom, OUT_W, pad_bottom)
    return (0, OUT_H - BOTTOM_MARGIN_V - text_h, OUT_W, text_h)


def choose_band(face_out):
    """Pick the caption band from the face box in output coords.

    Bottom when the face ends at least a margin above the bottom
    caption band; top when the face starts at least a margin below
    the top band; letterbox when the face fills the frame so neither
    band is clear. Returns (band, alignment, margin_v, pad_bottom).
    """
    fx, fy, fw, fh = (face_out["x"], face_out["y"],
                      face_out["w"], face_out["h"])
    face_bottom = fy + fh
    face_top = fy
    bottom_rect = caption_rect("bottom")
    top_rect = caption_rect("top")
    # Bottom band is clear when the face (plus margin) ends above it.
    if face_bottom + CAPTION_MARGIN_PX <= bottom_rect[1]:
        return ("bottom", 2, BOTTOM_MARGIN_V, 0)
    # Top band is clear when the face (plus margin) starts below it.
    if face_top - CAPTION_MARGIN_PX >= top_rect[1] + top_rect[3]:
        return ("top", 8, TOP_MARGIN_V, 0)
    return ("letterbox", 2, 40, LETTERBOX_PAD_PX)


def choose_placement(face, src_w, src_h):
    """Full placement for one anchor face (or None for the old default).

    Returns a dict the cutter consumes: crop_x, band, ASS alignment,
    MarginV, letterbox pad, and the face/caption rects in output
    coords (for tests and the manifest).
    """
    if not face:
        return {"band": "bottom", "alignment": 2, "margin_v": BOTTOM_MARGIN_V,
                "pad_bottom": 0, "crop_x": None, "face_out": None,
                "caption_rect": caption_rect("bottom"), "face": None}
    crop_x = choose_crop_x(face["cx"], src_w, src_h)
    face_out = map_face_to_output(face, crop_x, src_w, src_h)
    band, alignment, margin_v, pad_bottom = choose_band(face_out)
    return {"band": band, "alignment": alignment, "margin_v": margin_v,
            "pad_bottom": pad_bottom, "crop_x": crop_x,
            "face_out": {k: round(v, 1) for k, v in face_out.items()},
            "caption_rect": caption_rect(band, pad_bottom),
            "face": {k: round(v, 1) for k, v in face.items()}}


# ---------------------------------------------------------------- detection

def _detector(video_w, video_h, model_path=None):
    """YuNet face detector, or None when cv2/the model is unavailable."""
    try:
        import cv2
    except ImportError:
        return None
    path = model_path or default_model_path()
    if not Path(path).exists():
        return None
    try:
        return cv2.FaceDetectorYN_create(
            path, "", (int(video_w), int(video_h)),
            score_threshold=SCORE_THRESHOLD)
    except Exception:
        return None


def _mouth_motion(prev_gray, gray, face):
    """Mean frame difference in the mouth region (lower third of the
    face box) — the talking face moves its mouth, the listening face
    mostly does not. 0.0 when there is no previous frame."""
    if prev_gray is None:
        return 0.0
    import cv2
    x, y, w, h = (int(face["x"]), int(face["y"]),
                  int(face["w"]), int(face["h"]))
    mx, my = max(0, x), max(0, y + int(h * 0.6))
    mw, mh = min(w, gray.shape[1] - mx), min(int(h * 0.4),
                                             gray.shape[0] - my)
    if mw <= 0 or mh <= 0:
        return 0.0
    diff = cv2.absdiff(prev_gray[my:my + mh, mx:mx + mw],
                       gray[my:my + mh, mx:mx + mw])
    return float(diff.mean())


def sample_faces(video_path, start, end, step=1.0, model_path=None):
    """Detect faces on frames sampled every `step` seconds in
    [start, end). Returns a list of samples:
    {"t": seconds, "faces": [{"x","y","w","h","score","cx","cy",
    "motion": mouth-motion vs the previous sampled frame}]}.
    Empty list when detection is unavailable (caller falls back).
    """
    import cv2
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return []
    src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    detector = _detector(src_w, src_h, model_path)
    if detector is None:
        cap.release()
        return []
    samples, prev_gray = [], None
    t = float(start)
    while t < end:
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
        ok, frame = cap.read()
        if not ok or frame is None:
            t += step
            continue
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        _, faces = detector.detect(frame)
        found = []
        if faces is not None:
            for f in faces:
                x, y, w, h = (float(f[0]), float(f[1]),
                              float(f[2]), float(f[3]))
                face = {"x": x, "y": y, "w": w, "h": h,
                        "score": float(f[14]),
                        "cx": x + w / 2, "cy": y + h / 2}
                face["motion"] = _mouth_motion(prev_gray, gray, face)
                found.append(face)
        samples.append({"t": round(t, 2), "faces": found})
        prev_gray = gray
        t += step
    cap.release()
    return samples


def pick_active_face(samples, src_w, src_h):
    """Cluster sampled detections into tracks (same face across time)
    and pick the active speaker: the track with the most mouth motion;
    ties/lifeless tracks fall back to the largest median box.
    Returns the anchor face dict (median box) or None.
    """
    tracks = []  # each: {"boxes": [...], "motion": float}
    for s in samples:
        for face in s["faces"]:
            best, best_d = None, 1e9
            for tr in tracks:
                last = tr["boxes"][-1]
                d = math.hypot(face["cx"] - last["cx"],
                               face["cy"] - last["cy"])
                if d < best_d:
                    best, best_d = tr, d
            # Same face if its centre moved < 120 px since last sighting.
            if best is not None and best_d < 120:
                best["boxes"].append(face)
                best["motion"] += face.get("motion", 0.0)
            else:
                tracks.append({"boxes": [face],
                               "motion": face.get("motion", 0.0)})
    # A track that appears once is a false positive, not a speaker.
    tracks = [tr for tr in tracks if len(tr["boxes"]) >= 2]
    if not tracks:
        return None, []

    def median_box(tr):
        boxes = sorted(tr["boxes"], key=lambda b: b["cx"])
        mid = boxes[len(boxes) // 2]
        xs = sorted(b["x"] for b in tr["boxes"])
        ys = sorted(b["y"] for b in tr["boxes"])
        ws = sorted(b["w"] for b in tr["boxes"])
        hs = sorted(b["h"] for b in tr["boxes"])
        n = len(tr["boxes"])
        return {"x": xs[n // 2], "y": ys[n // 2], "w": ws[n // 2],
                "h": hs[n // 2], "score": mid["score"],
                "cx": xs[n // 2] + ws[n // 2] / 2,
                "cy": ys[n // 2] + hs[n // 2] / 2,
                "samples": n, "motion": round(tr["motion"], 1)}

    scored = [(tr["motion"], median_box(tr)) for tr in tracks]
    # The talking face wins on motion; a still frame (or a photo)
    # falls back to the biggest face.
    scored.sort(key=lambda m: (m[0], m[1]["w"] * m[1]["h"]), reverse=True)
    anchor = scored[0][1]
    others = [b for _, b in scored[1:]]
    return anchor, others


def placement_for_window(video_path, start, end, src_w, src_h,
                         step=1.0, model_path=None):
    """Full per-clip placement: sample faces, pick the active speaker,
    choose crop + caption band. Never raises — any failure returns
    the old default placement with a note in `diagnostics`.
    """
    diagnostics = {"faces_found": 0, "tracks": 0, "anchor": None,
                   "method": "default (no face data)"}
    try:
        samples = sample_faces(video_path, start, end, step=step,
                               model_path=model_path)
    except Exception as exc:  # cv2 problems must not fail the job
        diagnostics["method"] = f"default (face scan failed: {exc})"
        return choose_placement(None, src_w, src_h), diagnostics
    diagnostics["faces_found"] = sum(len(s["faces"]) for s in samples)
    if not diagnostics["faces_found"]:
        diagnostics["method"] = "default (no face detected)"
        return choose_placement(None, src_w, src_h), diagnostics
    anchor, others = pick_active_face(samples, src_w, src_h)
    diagnostics["tracks"] = 1 + len(others)
    if anchor is None:
        diagnostics["method"] = "default (no stable face track)"
        return choose_placement(None, src_w, src_h), diagnostics
    diagnostics["anchor"] = anchor
    diagnostics["method"] = "face-aware"
    return choose_placement(anchor, src_w, src_h), diagnostics
