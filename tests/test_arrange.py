"""물체 나누기와 자동 배치."""
import unittest

import support  # 가장 먼저: 실제 설정을 쓰지 않게 한다

import numpy as np
import trimesh

import arrange


def box(size, at=(0, 0, 0)):
    return trimesh.creation.box(size).apply_translation(np.array(size) / 2 + at)


class ArrangeTest(unittest.TestCase):
    def test_what_is_one_object(self):
        shell = trimesh.util.concatenate([box((20, 20, 20)), box((10, 10, 10), (5, 5, 5)).copy()])  # 속이 빈 물체의 안쪽 면
        self.assertEqual(len(arrange.find_objects([shell])), 1)
        self.assertEqual(len(arrange.find_objects([box((50, 20, 2)), box((5, 5, 1), (3, 3, 2))])), 1)  # 판 위의 글자
        self.assertEqual(len(arrange.find_objects([box((9, 9, 2)), box((9, 9, 2), (0, 0, 30))])), 1)  # 위아래로 떨어진 것
        apart = arrange.find_objects([trimesh.util.concatenate([box((9, 9, 2), (20, 0, 0)), box((9, 9, 2))])])
        self.assertEqual([b[0][0] for b, _ in apart], [0, 20])
        dust = trimesh.util.concatenate([box((1, 1, 1), (3 * i, 0, 0)) for i in range(arrange.MAX_BODIES + 1)])
        self.assertEqual(len(arrange.find_objects([dust])), 1)

    def test_pack(self):
        random = np.random.default_rng(3)
        for bed in ((250, 250, 250), (320, 310, 320)):
            pieces = [{1: box((*random.uniform(10, 60, 2), 5))} for _ in range(14)] + [{1: box((90, 20, 3)), 2: box((5, 5, 1), (80, 10, 3))}]
            placed = arrange.pack(pieces, bed)
            boxes = [arrange.bounds_of(p) for p in placed]
            low, high = np.min(boxes, axis=(0, 1)), np.max(boxes, axis=(0, 1))
            self.assertTrue((high - low <= np.array(bed) + 1e-6).all())
            for i, a in enumerate(boxes):
                self.assertAlmostEqual(a[0][2], 0)
                for b in boxes[:i]:
                    self.assertTrue(((a[0] >= b[1] + arrange.GAP - 1e-6) | (b[0] >= a[1] + arrange.GAP - 1e-6))[:2].any())
            for before, after in zip(pieces, placed):
                for slot in before:
                    self.assertAlmostEqual(before[slot].volume, after[slot].volume, places=3)  # 뒤집히지 않는다
        self.assertIsNotNone(arrange.pack([{1: box((250, 250, 9))}], (250, 250, 250)))
        self.assertIsNotNone(arrange.pack([{1: box((100, 240, 9))}, {1: box((240, 100, 9))}], (250, 250, 250)))  # 돌려야 들어간다
        self.assertIsNone(arrange.pack([{1: box((200, 200, 9))}] * 2, (250, 250, 250)))


if __name__ == "__main__":
    unittest.main()
