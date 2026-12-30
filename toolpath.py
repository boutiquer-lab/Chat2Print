"""슬라이싱 결과(G-code)를 대화창의 3D 화면이 그릴 수 있는 작은 자료로 바꾼다.

겉에서 보이는 선만 단순하게 줄인 '개요' 와, 층 하나를 자세히 담은 '층 자료' 두 가지를 만든다.
좌표는 0.01mm 단위 정수이고, 자료는 deflate 로 압축한 little-endian uint16 이다 (pack 참고).
"""
import json
import math
import os
import re
import threading
import zipfile
import zlib

import numpy as np

VERSION = 1                  # 형식을 바꾸면 올린다. 예전 캐시는 다시 만든다.
MAX_SEGMENTS = 200_000       # 아이폰에서도 부드럽게 돌아갈 개요 크기
OUTER, INNER, INFILL, SOLID, SURFACE, SUPPORT, TOWER, OTHER = range(8)
KINDS = {"Outer wall": OUTER, "Inner wall": INNER, "Sparse infill": INFILL, "Internal solid infill": SOLID,
         "Floating vertical shell": SOLID, "Gap infill": SOLID, "Top surface": SURFACE, "Bottom surface": SURFACE,
         "Support": SUPPORT, "Support interface": SUPPORT, "Support transition": SUPPORT, "Brim": SUPPORT, "Skirt": SUPPORT,
         "Prime tower": TOWER}  # 나머지(Bridge, Overhang wall 등)는 OTHER
VISIBLE = (OUTER, SURFACE, SUPPORT, TOWER, OTHER)
WORD = re.compile(r"([XYEIJ])(-?\d*\.?\d+)")
locks, guard, recent = {}, threading.Lock(), {}


def arc(x, y, nx, ny, i, j, clockwise):
    """G2/G3 를 짧은 직선으로 나눈 점들 (시작점 제외)."""
    cx, cy, radius = x + i, y + j, math.hypot(i, j)
    start, turn = math.atan2(y - cy, x - cx), math.atan2(ny - cy, nx - cx)
    sweep = (start - turn if clockwise else turn - start) % math.tau or math.tau
    count = max(1, min(64, math.ceil(sweep / (2 * math.acos(max(0.0, 1 - 0.02 / max(radius, 0.03)))))))  # 오차 0.02mm
    step = (-sweep if clockwise else sweep) / count
    return [(cx + radius * math.cos(start + step * k), cy + radius * math.sin(start + step * k)) for k in range(1, count)] + [(nx, ny)]


def parse(gcode):
    """압출하며 움직인 선을 이어진 묶음(run)으로 모은다. 준비 동작과 필라멘트 교체(Custom)는 뺀다."""
    zs, heights, runs, xs, ys = [], [], [], [], []     # runs: (층, 시작 위치, 종류, 색, 폭)
    x = y = extruded = 0.0
    kind, tool, width, joined = None, 0, 42, False
    for line in gcode.split("\n"):
        head = line[:3]
        if head in ("G1 ", "G0 ", "G2 ", "G3 "):
            words = dict(WORD.findall(line.partition(";")[0]))
            nx, ny = float(words.get("X", x)), float(words.get("Y", y))
            amount = float(words.get("E", 0))
            curved = "I" in words or "J" in words
            if amount > 0 and kind is not None and zs and (curved or nx != x or ny != y):
                if not joined:
                    runs.append((len(zs) - 1, len(xs), kind, tool, width))
                    xs.append(x)
                    ys.append(y)
                    joined = True
                for px, py in arc(x, y, nx, ny, float(words.get("I", 0)), float(words.get("J", 0)), head == "G2 ") if curved else ((nx, ny),):
                    xs.append(px)
                    ys.append(py)
                extruded += amount
            elif nx != x or ny != y:
                joined = False
            x, y = nx, ny
        elif head[:1] == "T" and line.strip() in ("T0", "T1", "T2", "T3"):
            tool, joined = int(line.strip()[1]), False
        elif head[:1] == ";":
            if line.startswith("; FEATURE: "):
                name = line[11:].strip()
                kind, joined = None if name == "Custom" else KINDS.get(name, OTHER), False
            elif line.startswith("; LINE_WIDTH: "):
                width, joined = min(255, round(float(line[14:]) * 100)), False
            elif line.startswith("; Z_HEIGHT: "):
                zs.append(float(line[12:]))
                joined = False
            elif line.startswith("; LAYER_HEIGHT: ") and len(heights) < len(zs):  # 층 안에서 또 나오면 무시한다
                heights.append(float(line[16:]))
    if not runs or len(zs) != len(heights):
        raise ValueError("슬라이싱 결과에서 출력 경로를 읽지 못했습니다")
    runs = np.array(runs, np.int64)
    sizes = np.diff(np.append(runs[:, 1], len(xs)))
    points = np.rint(np.column_stack((xs, ys)) * 100).astype(np.int64)
    return {"z": np.array(zs), "h": np.array(heights), "extruded": extruded,
            "layer": runs[:, 0], "kind": runs[:, 2], "tool": runs[:, 3], "width": runs[:, 4], "size": sizes, "points": points}


def select(paths, keep):
    """keep 이 참인 run 만 남긴다."""
    mask = np.repeat(keep, paths["size"])
    return {**paths, **{k: paths[k][keep] for k in ("layer", "kind", "tool", "width", "size")}, "points": paths["points"][mask]}


def simplify(paths, tolerance):
    """이웃 두 점을 잇는 선에서 tolerance(0.01mm 단위) 안에 있는 점을 번갈아 지운다."""
    points, size = paths["points"], paths["size"]
    for _ in range(12):
        ends = np.cumsum(size)
        order = np.arange(len(points)) - np.repeat(ends - size, size)      # run 안에서 몇 번째 점인지
        inner = np.flatnonzero((order % 2 == 1) & (order < np.repeat(size, size) - 1))
        a, p, b = points[inner - 1], points[inner], points[inner + 1]
        chord, offset = b - a, p - a
        square = (chord ** 2).sum(1)
        length = np.maximum(square, 1)
        along = (chord * offset).sum(1)
        distance = np.abs(chord[:, 0] * offset[:, 1] - chord[:, 1] * offset[:, 0]) / np.sqrt(length)
        drop = inner[(square > 0) & (distance <= tolerance) & (along >= 0) & (along <= length)]
        if len(drop) < len(points) * 0.005:
            break
        keep = np.ones(len(points), bool)
        keep[drop] = False
        size = np.add.reduceat(keep, ends - size)
        points = points[keep]
    return {**paths, "points": points, "size": size}


def segments(paths):
    return int((paths["size"] - 1).sum())


def overview(paths):
    """겉에서 보이는 선만 상한 안으로 줄인다. 돌려주는 step 은 벽을 몇 층마다 하나씩 남겼는지."""
    paths, step, tolerance = select(paths, np.isin(paths["kind"], VISIBLE)), 1, 4
    paths = simplify(paths, tolerance)
    while segments(paths) > MAX_SEGMENTS and tolerance < 30:
        tolerance *= 2
        paths = simplify(paths, tolerance)
    whole, last = paths, len(paths["z"]) - 1
    while segments(paths) > MAX_SEGMENTS and step < 16:
        step += 1
        kept = (whole["layer"] % step == step - 1) | (whole["layer"] == last)
        paths = select(whole, kept | (whole["kind"] == SURFACE) if step < 6 else kept)
    return paths, step


def pack(paths):
    """[run 수, 점 수] (uint32) 뒤에 층, 점 개수, 종류+색*16, 폭, x 차이, y 차이를 차례로 붙인다."""
    points = paths["points"]
    delta = np.diff(points, axis=0, prepend=np.zeros((1, 2), np.int64))
    columns = (paths["layer"], paths["size"], paths["kind"] + paths["tool"] * 16, paths["width"], delta[:, 0], delta[:, 1])
    body = b"".join((c & 0xFFFF).astype("<u2").tobytes() for c in columns)
    return zlib.compress(np.array([len(paths["size"]), len(points)], "<u4").tobytes() + body, 9)


def load(folder):
    """모델 폴더의 3D 자료. 처음 볼 때 만들어 폴더에 저장해 둔다."""
    cache = folder / f"view-{VERSION}.npz"
    with guard:
        lock = locks.setdefault(folder.name, threading.Lock())
    with lock:
        if folder.name in recent:
            return recent[folder.name]
        if not cache.exists():
            with zipfile.ZipFile(folder / "model.gcode.3mf") as z:
                paths = parse(z.read("Metadata/plate_1.gcode").decode("utf-8", "replace"))
            outline, step = overview(paths)
            detail = simplify(paths, 2)
            low, high = paths["points"].min(0), paths["points"].max(0)
            if low.min() < 0 or high.max() > 65535:
                raise ValueError("출력 경로가 베드 밖에 있습니다")
            temporary = folder / f"view-{os.getpid()}.tmp"
            with open(temporary, "wb") as file:
                np.savez_compressed(file, outline=np.frombuffer(pack(outline), np.uint8), step=step,
                                    **{k: detail[k] for k in ("z", "h", "layer", "kind", "tool", "width", "size")},
                                    points=detail["points"].astype(np.uint16))
            os.replace(temporary, cache)
        with np.load(cache) as file:
            data = {k: file[k] for k in file.files}
        data["points"] = data["points"].astype(np.int64)
        with guard:
            while len(recent) >= 2:
                recent.pop(next(iter(recent)))
            recent[folder.name] = data
        return data


def describe(folder, bed):
    """화면이 처음에 받는 정보."""
    data, info = load(folder), json.loads((folder / "info.json").read_text(encoding="utf-8"))
    move, objects = info.get("offset"), info.get("objects", [])
    labels = [[o["number"], round(o["center_xy_mm"][0] + move[0], 1), round(o["center_xy_mm"][1] + move[1], 1), o["size_mm"][2]]
              for o in objects] if move and len(objects) > 1 else []  # 화면에 띄울 물체 번호와 자리
    return {"labels": labels, "name": info["name"], "printer": info["printer"], "minutes": info["minutes"], "grams": info["grams"],
            "size_mm": info["size_mm"], "colors": info.get("colors") or ["#8E9089"], "bed": list(bed[:2]), "step": int(data["step"]),
            "z": [round(float(v), 2) for v in data["z"]], "h": [round(float(v), 2) for v in data["h"]]}


def layer(folder, number):
    """number(0부터) 층의 모든 선."""
    data = load(folder)
    if not 0 <= number < len(data["z"]):
        raise ValueError("없는 층입니다")
    return pack(select(data, data["layer"] == number))
