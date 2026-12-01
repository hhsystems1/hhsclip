#!/usr/bin/env python3
"""Face-aware caption placement tests. Run: python3 -m unittest discover -s tests -v

- Band choice is pure geometry: a high/middle face -> bottom band, a
  low face -> top band, a face filling the frame -> letterbox strip.
- The caption rectangle never intersects the face rectangle for the
  podcast's real face boxes (measured with YuNet on the downloaded
  video1509614969.mp4 at t=60/600/1200/1800, both speakers).
- Regression: the OLD placement (centre crop + bottom captions) puts
  NO face in the frame for this podcast (the centre 405 px are the
  black gap between the two Zoom tiles), and on a synthetic centred
  low face the old bottom band DOES overlap the face — so these tests
  would have caught the reported bug.
- Crop clamping: a face at either edge still yields a legal crop.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import clipper
import face_place
from face_place import (OUT_H, OUT_W, caption_rect, choose_band,
                        choose_crop_x, choose_placement,
                        map_face_to_output, rects_overlap)

SRC_W, SRC_H = 1280, 720

# YuNet boxes measured on the real podcast (video1509614969.mp4).
# Chandler (left tile) and Shayne (right tile) at four timestamps.
PODCAST_FACES = [
    # t=60
    {"x": 268, "y": 289, "w": 89, "h": 110, "cx": 312, "cy": 344},
    {"x": 927, "y": 292, "w": 97, "h": 126, "cx": 975, "cy": 356},
    # t=600
    {"x": 267, "y": 272, "w": 108, "h": 148, "cx": 321, "cy": 346},
    {"x": 928, "y": 281, "w": 74, "h": 107, "cx": 966, "cy": 335},
    # t=1200
    {"x": 245, "y": 290, "w": 127, "h": 160, "cx": 309, "cy": 370},
    {"x": 930, "y": 292, "w": 82, "h": 114, "cx": 971, "cy": 348},
    # t=1800
    {"x": 254, "y": 289, "w": 116, "h": 151, "cx": 312, "cy": 365},
    {"x": 901, "y": 285, "w": 72, "h": 98, "cx": 937, "cy": 334},
]

OLD_CROP_X = (SRC_W - face_place.crop_width(SRC_H)) // 2  # 437


def face_out_for(face):
    """Face box in output coords under the NEW placement."""
    p = choose_placement(face, SRC_W, SRC_H)
    return p


class TestBandChoice(unittest.TestCase):
    def test_high_face_gets_bottom_band(self):
        face = {"x": 500, "y": 100, "w": 150, "h": 180, "cx": 575, "cy": 190}
        p = choose_placement(face, SRC_W, SRC_H)
        self.assertEqual(p["band"], "bottom")
        self.assertEqual(p["alignment"], 2)

    def test_low_face_gets_top_band(self):
        # Face whose chin nearly touches the bottom of the frame.
        face = {"x": 500, "y": 480, "w": 150, "h": 200, "cx": 575, "cy": 580}
        p = choose_placement(face, SRC_W, SRC_H)
        self.assertEqual(p["band"], "top")
        self.assertEqual(p["alignment"], 8)

    def test_frame_filling_face_gets_letterbox(self):
        face = {"x": 440, "y": 60, "w": 400, "h": 600, "cx": 640, "cy": 360}
        p = choose_placement(face, SRC_W, SRC_H)
        self.assertEqual(p["band"], "letterbox")
        self.assertGreater(p["pad_bottom"], 0)

    def test_no_face_is_old_default(self):
        p = choose_placement(None, SRC_W, SRC_H)
        self.assertEqual(p["band"], "bottom")
        self.assertIsNone(p["crop_x"])
        self.assertIsNone(p["face_out"])


class TestNoOverlap(unittest.TestCase):
    def test_podcast_faces_never_overlap_captions(self):
        for face in PODCAST_FACES:
            with self.subTest(face=face):
                p = face_out_for(face)
                self.assertIsNotNone(p["face_out"])
                rect = (p["face_out"]["x"], p["face_out"]["y"],
                        p["face_out"]["w"], p["face_out"]["h"])
                self.assertFalse(rects_overlap(rect, p["caption_rect"]),
                                 f"band={p['band']} face={rect} "
                                 f"caption={p['caption_rect']}")

    def test_podcast_faces_get_bottom_band(self):
        # Both speakers sit in the upper-middle of the frame, so the
        # clear band is the bottom one.
        for face in PODCAST_FACES:
            p = face_out_for(face)
            self.assertEqual(p["band"], "bottom")

    def test_caption_rect_stays_inside_frame(self):
        for band in ("bottom", "top", "letterbox"):
            r = caption_rect(band, face_place.LETTERBOX_PAD_PX)
            self.assertGreaterEqual(r[0], 0)
            self.assertGreaterEqual(r[1], 0)
            self.assertLessEqual(r[0] + r[2], OUT_W)
            self.assertLessEqual(r[1] + r[3], OUT_H)


class TestCropFollowsSpeaker(unittest.TestCase):
    def test_crop_centres_on_each_speaker(self):
        chandler = PODCAST_FACES[0]
        shayne = PODCAST_FACES[1]
        cx_c = choose_crop_x(chandler["cx"], SRC_W, SRC_H)
        cx_s = choose_crop_x(shayne["cx"], SRC_W, SRC_H)
        # Chandler's crop starts left of centre, Shayne's right of it.
        self.assertLess(cx_c, OLD_CROP_X)
        self.assertGreater(cx_s, OLD_CROP_X)
        # Each speaker's face centre lands in the middle of their crop.
        for face, cx in ((chandler, cx_c), (shayne, cx_s)):
            out = map_face_to_output(face, cx, SRC_W, SRC_H)
            self.assertAlmostEqual(out["cx"], OUT_W / 2, delta=40)

    def test_crop_clamps_at_frame_edges(self):
        self.assertEqual(choose_crop_x(0, SRC_W, SRC_H), 0)
        self.assertEqual(choose_crop_x(SRC_W, SRC_W, SRC_H),
                         SRC_W - face_place.crop_width(SRC_H))


class TestOldPlacementRegression(unittest.TestCase):
    def test_old_centre_crop_shows_no_speaker(self):
        """The bug as shipped: for this podcast the old centre crop
        (x=437..842) contains NEITHER speaker — both faces sit outside
        it, in the Zoom tiles at the edges."""
        cw = face_place.crop_width(SRC_H)
        for face in PODCAST_FACES:
            with self.subTest(face=face):
                self.assertFalse(
                    OLD_CROP_X <= face["cx"] <= OLD_CROP_X + cw,
                    f"face centre {face['cx']} inside old crop "
                    f"[{OLD_CROP_X}, {OLD_CROP_X + cw}]")

    def test_old_bottom_band_overlaps_a_low_centred_face(self):
        """The reported bug in its pure form: a face centred in the
        frame and low enough that bottom captions sit on it. The old
        placement (centre crop + bottom band) overlaps; the new one
        moves the band and does not."""
        face = {"x": 540, "y": 430, "w": 200, "h": 260, "cx": 640, "cy": 560}
        old_rect = map_face_to_output(face, OLD_CROP_X, SRC_W, SRC_H)
        old_caption = caption_rect("bottom")
        self.assertTrue(rects_overlap(
            (old_rect["x"], old_rect["y"], old_rect["w"], old_rect["h"]),
            old_caption), "old placement should overlap this face")
        p = choose_placement(face, SRC_W, SRC_H)
        new_rect = (p["face_out"]["x"], p["face_out"]["y"],
                    p["face_out"]["w"], p["face_out"]["h"])
        self.assertFalse(rects_overlap(new_rect, p["caption_rect"]),
                         f"new placement still overlaps: band={p['band']}")


class TestCaptionStyle(unittest.TestCase):
    """The PlayRes half of the fix: without PlayResX/Y matching the
    720x1280 frame, libass renders FontSize=22 at ~90 px and the text
    sits on the speaker's mouth whatever band face_place picks
    (proven visually on clip-02: with PlayRes the line sits at the
    bottom, clear of the face; without it, two giant lines cross the
    chin). The style must therefore carry PlayRes, and the band's
    Alignment/MarginV must follow the placement."""

    def test_style_carries_playres_matching_the_frame(self):
        for band in ("bottom", "top", "letterbox"):
            p = {"band": band, "alignment": 2 if band != "top" else 8,
                 "margin_v": 110 if band != "letterbox" else 40,
                 "pad_bottom": 160 if band == "letterbox" else 0}
            style = clipper.caption_style(p)
            self.assertIn("PlayResX=720", style)
            self.assertIn("PlayResY=1280", style)

    def test_style_follows_the_band(self):
        bottom = clipper.caption_style(
            {"band": "bottom", "alignment": 2, "margin_v": 110,
             "pad_bottom": 0})
        self.assertIn("Alignment=2", bottom)
        self.assertIn("MarginV=110", bottom)
        top = clipper.caption_style(
            {"band": "top", "alignment": 8, "margin_v": 110,
             "pad_bottom": 0})
        self.assertIn("Alignment=8", top)


class TestActiveSpeakerPick(unittest.TestCase):
    def test_motion_picks_the_talking_track(self):
        # Two stable tracks; the left one moves its mouth, the right
        # one does not. The anchor must be the moving face.
        samples = []
        for i in range(5):
            samples.append({"t": float(i), "faces": [
                {"x": 260, "y": 280, "w": 100, "h": 140, "score": 0.9,
                 "cx": 310, "cy": 350, "motion": 12.0},
                {"x": 920, "y": 280, "w": 90, "h": 120, "score": 0.9,
                 "cx": 965, "cy": 340, "motion": 0.5},
            ]})
        anchor, others = face_place.pick_active_face(samples, SRC_W, SRC_H)
        self.assertIsNotNone(anchor)
        self.assertAlmostEqual(anchor["cx"], 310, delta=10)
        self.assertEqual(len(others), 1)

    def test_single_frame_faces_are_ignored(self):
        samples = [{"t": 0.0, "faces": [
            {"x": 260, "y": 280, "w": 100, "h": 140, "score": 0.9,
             "cx": 310, "cy": 350, "motion": 0.0}]}]
        anchor, _ = face_place.pick_active_face(samples, SRC_W, SRC_H)
        self.assertIsNone(anchor)


if __name__ == "__main__":
    unittest.main()
