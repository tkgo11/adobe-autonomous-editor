from fractions import Fraction
import importlib.util
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from ae_rpc import compile_jsx
from track_motion import ae_plan, camera_ae_transform, camera_bootstrap, camera_pose, track

HAS_OPENCV = importlib.util.find_spec("cv2") is not None and importlib.util.find_spec("numpy") is not None
if HAS_OPENCV:
    import cv2 as cv
    import numpy as np


@unittest.skipUnless(HAS_OPENCV, "optional OpenCV tracking stack")
class MotionTrackingTests(unittest.TestCase):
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
