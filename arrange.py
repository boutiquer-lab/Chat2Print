"""만든 모델들에서 물체를 골라 한 베드에 겹치지 않게 놓는다."""
import json

import numpy as np
import trimesh
from trimesh.path.packing import rectangles_single

GAP = 5           # 물체 사이 간격 (mm)
TOUCH = 0.5       # 위에서 볼 때 이보다 가까운 조각은 한 물체로 본다 (mm)
MAX_BODIES = 500  # 조각이 이보다 많으면 나누지 않는다


def load_parts(folder):
    """모델의 정보와 색별 메시. 메시 순서는 ams_slots 순서다."""
    info = json.loads((folder / "info.json").read_text(encoding="utf-8"))
    slots = info.get("ams_slots", [])
    files = [folder / "model.stl"] if len(slots) == 1 else [folder / f"part{i}.stl" for i in range(1, len(slots) + 1)]
    if not files or not all(f.exists() for f in files):
        raise ValueError(f"{folder.name} 은 예전 버전에서 만들어 옮길 수 없습니다. 다시 만드세요.")
    return info, [trimesh.load(f) for f in files]


def split(meshes, objects):
    """물체마다 [(색 번호(1부터), 메시)]."""
    return [[(color, mesh if len(own) == len(mesh.faces) else mesh.submesh([own], append=True, repair=False))
             for color, (mesh, own) in enumerate(zip(meshes, faces), 1) if len(own)] for _, faces in objects]


def find_objects(meshes):
    """따로 옮길 수 있는 물체들: [(범위, 메시마다 면 번호)]. 위에서 볼 때 겹치는 조각(글자, 속 빈 공간, 맞물린 부품)은 함께 묶는다."""
    labels, lows, highs = [], [], []
    for mesh in meshes:
        label = trimesh.graph.connected_component_labels(mesh.face_adjacency, node_count=len(mesh.faces))
        count = label.max() + 1
        low, high = np.full((count, 3), np.inf), np.full((count, 3), -np.inf)
        np.minimum.at(low, label, mesh.triangles.min(axis=1))
        np.maximum.at(high, label, mesh.triangles.max(axis=1))
        labels.append(label + sum(len(l) for l in lows))
        lows.append(low)
        highs.append(high)
    low, high = np.vstack(lows), np.vstack(highs)
    if len(low) > MAX_BODIES:
        group = np.zeros(len(low), dtype=int)
    else:
        near = (low[:, None, :2] <= high[None, :, :2] + TOUCH).all(axis=2)
        group = trimesh.graph.connected_component_labels(np.argwhere(near & near.T), node_count=len(low))
    found = []
    for g in range(group.max() + 1):
        mine = group == g
        found.append((np.array([low[mine].min(axis=0), high[mine].max(axis=0)]), [np.flatnonzero(mine[label]) for label in labels]))
    return sorted(found, key=lambda item: tuple(item[0][0]))


def describe(slots, objects, names=()):
    """물체 목록. names 는 [(이름, 범위)] 로, 여러 모델을 모은 베드에서 물체의 출처를 알려준다."""
    result = []
    for number, (bounds, faces) in enumerate(objects, 1):
        center = bounds.mean(axis=0)
        name = next((n for n, box in names if (box[0][:2] <= center[:2]).all() and (center[:2] <= box[1][:2]).all()), None)
        result.append({"number": number, **({"name": name} if name else {}), "size_mm": [round(float(v), 1) for v in np.ptp(bounds, axis=0)],
                       "center_xy_mm": [round(float(v), 1) for v in center[:2]],
                       "ams_slots": [slot for slot, f in zip(slots, faces) if len(f)]})
    return result


def take(folder, numbers, slots):
    """고른 물체들: [{슬롯: 메시}]. 하나씩 원점과 바닥에 맞춰 놓는다. slots 는 색 순서대로 쓸 새 슬롯이다."""
    _, meshes = load_parts(folder)
    objects = find_objects(meshes)
    wrong = [n for n in numbers or [] if not 1 <= n <= len(objects)]
    if wrong:
        raise ValueError(f"{folder.name} 에 {wrong[0]}번 물체가 없습니다. 물체는 {len(objects)}개입니다. show_model 로 번호를 확인하세요.")
    chosen = []
    for bounds, faces in objects if not numbers else [objects[n - 1] for n in dict.fromkeys(numbers)]:
        by_slot = {}
        for mesh, own, slot in zip(meshes, faces, slots):
            if len(own):
                by_slot.setdefault(slot, []).append(mesh.submesh([own], append=True, repair=False).apply_translation(-bounds[0]))
        chosen.append({slot: trimesh.util.concatenate(group) for slot, group in by_slot.items()})
    return chosen


def bounds_of(piece):
    boxes = np.array([mesh.bounds for mesh in piece.values()])
    return np.array([boxes[:, 0].min(axis=0), boxes[:, 1].max(axis=0)])


def pack(pieces, bed):
    """겹치지 않게 놓은 새 조각들. 필요하면 90도 돌린다. 다 들어가지 않으면 None."""
    sizes = np.array([np.ptp(bounds_of(p), axis=0)[:2] for p in pieces]) + GAP
    random, best = np.random.default_rng(1), None
    for turn in range(40):  # 놓는 순서를 바꿔 보며 가장 좁게 모이는 배치를 고른다
        spots, used = rectangles_single(sizes, size=np.array(bed[:2]) + GAP, shuffle=turn > 0, random=random)
        if used.all():
            area = np.prod(np.ptp(spots.reshape(-1, 2), axis=0))
            if best is None or area < best[0] - 1e-6:
                best = area, spots
    if best is None:
        return None
    placed = []
    for piece, size, spot in zip(pieces, sizes, best[1]):
        move = np.eye(4)
        if not np.allclose(np.ptp(spot, axis=0), size):  # 90도 돌려서 들어간 자리
            move = trimesh.transformations.rotation_matrix(np.pi / 2, (0, 0, 1))
            move[0, 3] = size[1] - GAP
        move[:2, 3] += spot[0]
        placed.append({slot: mesh.copy().apply_transform(move) for slot, mesh in piece.items()})
    return placed
