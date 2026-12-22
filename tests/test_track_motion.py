from fractions import Fraction
import importlib.util
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from ae_rpc import compile_jsx
from infer_camera_intrinsics import infer_intrinsics
from track_motion import ae_plan, camera_ae_transform, camera_bootstrap, camera_pose, track

HAS_OPENCV = importlib.util.find_spec("cv2") is not None and importlib.util.find_spec("numpy") is not None
if HAS_OPENCV:
    import cv2 as cv
    import numpy as np


@unittest.skipUnless(HAS_OPENCV, "optional OpenCV tracking stack")
class MotionTrackingTests(unittest.TestCase):
    def test_infers_focal_from_held_out_views_and_refuses_single_plane(self):
        rng = np.random.default_rng(619)
        width, height, focal = 960, 720, 820.
        calibration = np.array([[focal, 0, width / 2], [0, focal, height / 2], [0, 0, 1]])
        points = rng.uniform([-3, -2, 5], [3, 2, 13], (400, 3))
        motion = [
            ([.08, -.18, .04], [-.8, -.3, .18]),
            ([-.16, -.05, .02], [-.4, -.8, .27]),
            ([.14, .08, -.09], [1, -.3, .43]),
            ([.18, -.1, .01], [-.75, .6, -.25]),
            ([-.12, -.19, .06], [.8, -.38, -.31]),
            ([.08, .17, -.08], [1.0, -.4, .21]),
            ([-.14, .05, .03], [.83, .38, .24]),
            ([.07, -.21, .03], [-.89, .23, .62]),
        ]

        def pairs(cloud, camera=calibration):
            anchor = cv.projectPoints(cloud, np.zeros(3), np.zeros(3), camera, None)[0][:, 0]
            result = [None]
            for rotation, translation in motion:
                xy = cv.projectPoints(cloud, np.array(rotation), np.array(translation), camera, None)[0][:, 0]
                xy += rng.normal(0, .08, xy.shape)
                xy[::41] += 40
                result.append((anchor, xy, np.arange(len(cloud))))
            return result

        intrinsics, evidence = infer_intrinsics(cv, np, pairs(points), width, height, width, height)
        self.assertIsNotNone(intrinsics, evidence)
        np.testing.assert_allclose(intrinsics, [focal, focal, width / 2, height / 2], atol=12)
        self.assertGreaterEqual(len(evidence["heldOutFrames"]), 3)
        self.assertLess(max(row["p75EpipolarErrorPx"] for row in evidence["heldOutFrames"]), 1)

        mixed = pairs(points)
        alternate = calibration.copy()
        alternate[0, 0] = alternate[1, 1] = 1060
        mixed[2::2] = pairs(points, alternate)[2::2]
        intrinsics, evidence = infer_intrinsics(cv, np, mixed, width, height, width, height)
        self.assertIsNone(intrinsics)
        self.assertEqual(evidence["reason"], "HELD_OUT_VIEWS_DISAGREE")

        points[:, 2] = 8
        intrinsics, evidence = infer_intrinsics(cv, np, pairs(points), width, height, width, height)
        self.assertIsNone(intrinsics)
        self.assertEqual(evidence["reason"], "INSUFFICIENT_NONPLANAR_VIEWS")

    def test_planar_anchor_recovers_after_occlusion_and_splits_native_tracks(self):
        rng = np.random.default_rng(7)
        plate = cv.GaussianBlur(rng.integers(0, 256, (288, 384), dtype=np.uint8), (3, 3), 0)
        shift = np.array([[1., .01, 13.], [-.01, 1., 9.], [.00008, -.00011, 1.]])
        moved = cv.warpPerspective(plate, shift, (384, 288))
        rows, _ = track(cv, np, np.stack([plate, np.zeros_like(plate), moved]),
                        384, 288, "planar", [65, 55, 240, 175])
        self.assertIsNone(rows[1])
        expected = cv.perspectiveTransform(np.array([[65., 55.], [305, 55], [65, 230], [305, 230]])[None], shift)[0]
        np.testing.assert_allclose(rows[2]["points"][:4], expected, atol=1.5)
        plan = ae_plan(Path("input.mov"), Path("output.aep"), 0, Fraction(24), 384, 288, "planar", rows)
        actions = plan["actions"]
        self.assertEqual([a["time"] for a in actions if a["op"] == "addKeyframe"], [0] * 5 + [2/24] * 5)
        self.assertEqual(next(a for a in actions if a.get("name") == "Center 1" and a["op"] == "setLayerTiming")["outPoint"], 1/24)
        self.assertIn("Measured motion", compile_jsx(plan, Path("receipt.json")))
        pinned = ae_plan(Path("input.mov"), Path("output.aep"), 0, Fraction(24), 384, 288,
                         "planar", rows, Path("graphic.png"))
        attach = next(a for a in pinned["actions"] if a["op"] == "addEffect")
        self.assertEqual(attach["name"], "Insert 1")
        self.assertEqual(attach["effectName"], "Measured Corner Pin")

        similarity, _ = track(cv, np, np.stack([plate, moved]), 384, 288, "similarity", [65, 55, 240, 175])
        motion = ae_plan(Path("input.mov"), Path("output.aep"), 0, Fraction(24), 384, 288,
                         "similarity", similarity)
        scales = [action["value"] for action in motion["actions"]
                  if action["op"] == "addKeyframe" and action["path"][-1] == "ADBE Scale"]
        self.assertEqual(len(scales), 2)
        self.assertTrue(all(len(value) == 3 and value[2] == 100 for value in scales))

    def test_camera_pose_recovers_shared_scale_and_rejects_planar_scene(self):
        rng = np.random.default_rng(12)
        points = rng.uniform([-2, -1.5, 4.5], [3, 1.5, 12], size=(170, 3))
        calibration = np.array([[620., 0., 320.], [0., 615., 240.], [0., 0., 1.]])
        t1 = np.array([-.9, .03, .02])
        t2 = np.array([-.54, .19, -.12])
        r1 = np.array([.02, -.055, .007])
        r2 = np.array([.012, -.04, -.02])

        def views(cloud):
            return [cv.projectPoints(cloud, rotation, translation, calibration, None)[0][:, 0]
                    for rotation, translation in [(np.zeros(3), np.zeros(3)), (r1, t1), (r2, t2)]]

        a, b, c = views(points)
        landmarks = camera_bootstrap(cv, np, calibration, a, b, np.arange(len(points)))
        self.assertIsNotNone(landmarks)
        ordered = list(landmarks)
        pose = camera_pose(cv, np, np.array([landmarks[i] for i in ordered]), c[ordered], calibration, 640 * 480)
        self.assertIsNotNone(pose)
        rotation, _ = cv.Rodrigues(r2)
        np.testing.assert_allclose(pose["centerWorld"], -rotation.T @ t2 / np.linalg.norm(t1), atol=.015)

        position, degrees = camera_ae_transform(pose, 640, 480, 1000)
        axes = (np.array([1., 0., 0.]), np.array([0., 1., 0.]), np.array([0., 0., 1.]))
        rx, ry, rz = [cv.Rodrigues(angle * axis)[0] for angle, axis in zip(np.radians(degrees), axes)]
        world = np.array([320., 240., 0.]) + np.array([landmarks[i] for i in ordered]) * 1000
        reconstructed = (world - position) @ (rz @ ry @ rx)
        pixels = reconstructed @ calibration.T
        np.testing.assert_allclose(pixels[:, :2] / pixels[:, 2, None], c[ordered], atol=.1)
        actions = ae_plan(Path("input.mov"), Path("solved.aep"), 0, Fraction(24), 640, 480,
                          "camera", [pose, pose], intrinsics=(620., 620., 320., 240.))["actions"]
        self.assertTrue(next(action for action in actions if action["op"] == "addCamera")["oneNode"])
        self.assertIn("ADBE Camera Zoom", compile_jsx({"actions": actions}, Path("receipt.json")))

        planar = points.copy()
        planar[:, 2] = 6
        a, b, _ = views(planar)
        self.assertIsNone(camera_bootstrap(cv, np, calibration, a, b, np.arange(len(points))))
