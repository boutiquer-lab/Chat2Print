import unittest
import zlib
from unittest import mock

import numpy as np

import support  # noqa: F401

import toolpath

GCODE = """; FEATURE: Custom
G1 X5 Y5 E9
; CHANGE_LAYER
; Z_HEIGHT: 0.2
; LAYER_HEIGHT: 0.2
; FEATURE: Custom
G1 X0 Y0 E3
G1 X10 Y10 F30000
; FEATURE: Outer wall
; LINE_WIDTH: 0.5
G1 X20 Y10 E.5
G1 X20 Y20 E.5
G1 X19 Y20 E-.4
T2
; LAYER_HEIGHT: 0.3
; FEATURE: Sparse infill
G1 X30 Y20 F9000
G3 X30 Y20 I5 J0 E1
; CHANGE_LAYER
; Z_HEIGHT: 0.4
; LAYER_HEIGHT: 0.2
; FEATURE: Something new
G2 X40 Y20 I5 J0 E1
G3 Z.8 I1 J1 P1 F30000
G1 X41 E.1 ; comment X99
"""


class ToolpathTest(unittest.TestCase):
    def setUp(self):
        self.paths = toolpath.parse(GCODE)

    def test_only_extrusion_is_kept(self):
        p = self.paths
        self.assertEqual(p["kind"].tolist(), [toolpath.OUTER, toolpath.INFILL, toolpath.OTHER, toolpath.OTHER][:len(p["kind"])])
        self.assertEqual((p["tool"][:3].tolist(), p["layer"][:3].tolist(), p["width"][0]), ([0, 2, 2], [0, 0, 1], 50))
        self.assertEqual(p["points"][:3].tolist(), [[1000, 1000], [2000, 1000], [2000, 2000]])
        self.assertAlmostEqual(p["extruded"], 3.1)
        self.assertEqual((p["z"].tolist(), p["h"].tolist()), ([0.2, 0.4], [0.2, 0.2]))
        self.assertEqual(p["points"][-1].tolist(), [4100, 2000])

    def test_arcs(self):
        start, end = np.cumsum(self.paths["size"])[:2]
        circle = self.paths["points"][start:end]
        self.assertTrue(np.allclose(np.hypot(*(circle - [3500, 2000]).T), 500, atol=1.5))
        self.assertGreater(len(circle), 20)
        half = self.paths["points"][end:end + self.paths["size"][2]]
        self.assertGreater(half[:, 1].max(), 2490)  # G2 는 시계 방향: 왼쪽에서 오른쪽으로 갈 때 위로 돈다
        self.assertGreaterEqual(half[:, 1].min(), 1999)

    def test_simplify_keeps_shape(self):
        angle = np.linspace(0, 6, 3001)
        circle = np.rint(np.column_stack((np.cos(angle), np.sin(angle))) * 5000 + 6000).astype(np.int64)
        zigzag = np.array([[0, 0], [1000, 0], [0, 0], [1000, 0]])
        paths = {k: np.zeros(2, np.int64) for k in ("layer", "kind", "tool", "width")}
        small = toolpath.simplify({**paths, "size": np.array([3001, 4]), "points": np.vstack((circle, zigzag))}, 4)
        self.assertLess(small["size"][0], 400)
        self.assertEqual(small["points"][small["size"][0]:].tolist(), zigzag.tolist())  # 되돌아가는 선은 지우지 않는다
        a, b = small["points"][:small["size"][0] - 1], small["points"][1:small["size"][0]]
        self.assertLess(5000 - np.hypot(*((a + b) / 2 - 6000).T).min(), 25)  # 0.25mm 안
        self.assertEqual((small["points"][0].tolist(), a.shape[0] + 1), (circle[0].tolist(), small["size"][0]))

    def test_pack_and_limit(self):
        raw = zlib.decompress(toolpath.pack(self.paths))
        runs, points = np.frombuffer(raw, "<u4", 2)
        body = np.frombuffer(raw, "<u2", offset=8)
        self.assertEqual((runs, points, len(body)), (len(self.paths["size"]), len(self.paths["points"]), 4 * runs + 2 * points))
        self.assertEqual((np.cumsum(body[4 * runs:4 * runs + points].astype(int)) & 0xFFFF).tolist(), self.paths["points"][:, 0].tolist())
        layers = np.repeat(np.arange(100), 1)
        many = {"z": np.arange(100) * .2, "h": np.full(100, .2), "layer": layers, "size": np.full(100, 3), **{k: np.zeros(100, np.int64) for k in ("kind", "tool", "width")},
                "points": np.tile([[0, 0], [1000, 0], [1000, 1000]], (100, 1))}
        with mock.patch.object(toolpath, "MAX_SEGMENTS", 60):
            small, step = toolpath.overview(many)
        self.assertLessEqual(toolpath.segments(small), 60)
        self.assertGreater(step, 1)
        self.assertEqual(small["layer"][-1], 99)


if __name__ == "__main__":
    unittest.main()
