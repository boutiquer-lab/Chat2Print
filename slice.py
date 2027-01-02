"""STL -> 프린터용 .gcode.3mf. Bambu Studio 의 명령줄 기능을 쓴다."""
import hashlib
import json
import os
import re
import subprocess
import zipfile
from pathlib import Path

import numpy as np
import trimesh

from flatten_presets import BBL, prepare
from multicolor import write_project

ROOT = Path(__file__).parent.resolve()
STUDIO = r"C:\Program Files\Bambu Studio\bambu-studio.exe"


TOWER_ZONE = 65  # 다색 출력 때 왼쪽에 비워 두는 색 교체 탑 자리 (mm)

FULL = "베드를 거의 가득 채워서 놓을 수 없습니다. 앞 왼쪽 모서리를 쓰지 못하는 프린터가 있습니다. 개수나 크기를 줄이거나 베드를 나누세요."


def run_studio(source, package, out, options):
    result = out / "result.json"
    for old in (package, result):  # 이전 결과를 성공으로 오인하지 않도록
        old.unlink(missing_ok=True)
    data = out / ".studio"  # 동시에 도는 슬라이서끼리 충돌하지 않도록 작업마다 분리
    data.mkdir(exist_ok=True)
    subprocess.run([STUDIO, "--datadir", str(data), *options, "--slice", "0",
                    "--outputdir", str(out), "--export-3mf", package.name, str(source.resolve())],
                   timeout=300, env={**os.environ, "TEMP": str(data), "TMP": str(data)})
    if not result.exists():
        raise RuntimeError("슬라이서가 결과를 만들지 못했습니다")
    status = json.loads(result.read_text(encoding="utf-8"))
    if status["return_code"] != 0 or not package.exists():
        raise RuntimeError(FULL if "fully inside" in status["error_string"] else status["error_string"])


SUPPORTS = {"enable_support": "1", "support_type": "tree(auto)"}
NEEDED_ONLY = {**SUPPORTS, "support_critical_regions_only": "1"}  # 공중에 뜬 곳만. 짧은 다리, 가로 구멍, 덮이는 자석 구멍에는 생기지 않는다


def process_changes(layer_height=0.2, infill_percent=15, walls=2, supports=False):
    """기본 공정 설정에서 바꿀 값. 범위는 0.4mm 노즐 기준이다."""
    if not 0.08 <= layer_height <= 0.28 or not 0 <= infill_percent <= 100 or not 1 <= walls <= 10:
        raise ValueError("레이어 높이는 0.08~0.28mm, 인필은 0~100%, 벽은 1~10겹이어야 합니다")
    changes = {"layer_height": f"{layer_height:g}", "sparse_infill_density": f"{infill_percent}%", "wall_loops": str(walls)}
    if infill_percent == 100:  # 격자 무늬는 100% 를 지원하지 않는다
        changes["sparse_infill_pattern"] = "zig-zag"
    return {**changes, **(SUPPORTS if supports else {})}


def slice_model(stl, machine, out, changes=None, colors=(), material="PLA"):
    """changes 는 process_changes() 결과, colors 는 필라멘트 번호별 색(#RRGGBB)이다."""
    package = out / f"{stl.stem}.gcode.3mf"
    prepare(machine.kind)
    presets = machine.presets
    process = presets / "process.json"
    if changes:
        data = json.loads(process.read_text(encoding="utf-8"))
        data.update(changes)
        process = out / "process.json"
        process.write_text(json.dumps(data), encoding="utf-8")
    filament = presets / f"filament-{material}.json"
    filaments = [str(filament)]
    if colors:  # 실제 색은 출력할 때 연결하는 AMS 슬롯이 정한다.
        base, filaments = json.loads(filament.read_text(encoding="utf-8")), []
        for number, color in enumerate(colors, 1):
            path = out / f"filament{number}.json"
            path.write_text(json.dumps({**base, "filament_colour": [color], "default_filament_colour": [color]}),
                            encoding="utf-8")
            filaments.append(str(path))
    run_studio(stl, package, out, [
        "--load-settings", f"{presets / 'machine.json'};{process}", "--load-filaments", ";".join(filaments),
        "--curr-bed-type", "Textured PEI Plate", "--arrange", "1"])
    fill_model_id(package, machine)
    return package


def slice_objects(objects, machine, out, colors, changes=None, material="PLA"):
    """물체들을 놓인 배치 그대로, 물체마다 따로 취소할 수 있게 슬라이싱한다. objects 는 물체마다 [(필라멘트 번호, 메시)].
    돌려주는 값은 모델 좌표에서 베드 좌표로의 이동(x, y)이다."""
    sample = out / "settings.stl"  # 작은 상자를 먼저 슬라이싱해 색 수에 맞는 전체 설정을 얻는다
    trimesh.creation.box((20, 20, 1)).export(sample)
    with zipfile.ZipFile(slice_model(sample, machine, out, changes, colors, material)) as z:
        settings = json.loads(z.read("Metadata/project_settings.config"))
    width, depth = (float(v) for v in settings["printable_area"][2].split("x"))
    many = len(colors) > 1
    settings.update(enable_prime_tower=str(int(many)))
    if many:
        settings.update(wipe_tower_x=["15"], wipe_tower_y=[str(round(depth * 0.6))])
    boxes = [np.array([[m.bounds[0] for _, m in parts], [m.bounds[1] for _, m in parts]]) for parts in objects]
    lows, highs = np.array([b[0].min(axis=0) for b in boxes]), np.array([b[1].max(axis=0) for b in boxes])
    low, high = lows.min(axis=0), highs.max(axis=0)
    move = (((TOWER_ZONE if many else 0) + width) / 2 - (low[0] + high[0]) / 2, depth / 2 - (low[1] + high[1]) / 2, -low[2])
    blocked = [[float(v) for v in p.split("x")] for p in settings.get("bed_exclude_area") or [] if "x" in p]
    if len(blocked) >= 3:  # P1, X1 시리즈가 쓰지 못하는 앞 왼쪽 모서리
        corner = np.max(blocked, axis=0) + 1

        def clear(at):
            return (highs[:, :2] + at[:2] < (width, depth)).all() and not (lows[:, :2] + at[:2] < corner).all(axis=1).any()
        spots = [move, (corner[0] - low[0], *move[1:]), (move[0], corner[1] - low[1], move[2])]  # 가운데, 오른쪽, 뒤쪽
        move = next((at for at in spots if clear(at)), None)
        if move is None:
            raise RuntimeError(FULL)
    project, package = out / "project.3mf", out / "model.gcode.3mf"
    write_project(project, objects, move, settings)
    run_studio(project, package, out, [])
    fill_model_id(package, machine)
    return [round(float(v), 3) for v in move[:2]]


def fill_model_id(package, machine):
    """CLI 가 비워 두는 printer_model_id 를 프로필의 model_id 로 채운다."""
    model_id = json.loads((BBL / "machine" / f"{machine.model}.json").read_text(encoding="utf-8"))["model_id"]
    empty = 'key="printer_model_id" value=""'
    with zipfile.ZipFile(package) as z:
        data = z.read("Metadata/slice_info.config").decode("utf-8")
    rewrite(package, {"Metadata/slice_info.config": data.replace(empty, empty[:-1] + model_id + '"').encode("utf-8")})


def rewrite(package, changed):
    """패키지 안의 파일 몇 개만 바꾼다."""
    temp = package.with_suffix(".tmp")
    with zipfile.ZipFile(package) as src, zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            dst.writestr(item, changed.get(item.filename) or src.read(item))
    temp.replace(package)


def layer_tops(gcode):
    """층마다 윗면의 높이(mm). 첫 값이 1층이다."""
    return [float(z) for z in re.findall(rb"^; Z_HEIGHT: ([\d.]+)", gcode, re.M)]


def support_top(gcode):
    """서포트가 생긴 가장 높은 층의 높이(mm). 서포트가 없으면 None."""
    layers = gcode[gcode.index(b"; EXECUTABLE_BLOCK_START"):].split(b"\n; CHANGE_LAYER\n")[1:]
    tops = [float(re.search(rb"; Z_HEIGHT: ([\d.]+)", layer)[1]) for layer in layers if b"\n; FEATURE: Support" in layer]
    return max(tops, default=None)


def add_pauses(package, layers):
    """그 층이 시작되기 직전에 멈추게 한다. Bambu Studio 의 일시정지와 같은 명령(M400 U1)이다.
    앞층을 마치고 필라멘트를 살짝 당긴 다음, 새 층의 첫 이동 전에 넣는다. 돌려주는 값은 [{층, 멈출 때의 높이}]."""
    plate = "Metadata/plate_1.gcode"
    with zipfile.ZipFile(package) as z:
        gcode = z.read(plate)
    tops = layer_tops(gcode)
    for layer in layers:
        if not 2 <= layer <= len(tops):
            raise ValueError(f"{layer}층 앞에서는 멈출 수 없습니다. 이 모델은 {len(tops)}층이고 2~{len(tops)} 중에서 고를 수 있습니다.")
        gcode, count = re.subn(rb"^M73 L%d\n(?:M991 [^\n]*\n)?" % layer, lambda m: m[0] + b"; PAUSE_PRINTING\nM400 U1\n", gcode, flags=re.M)
        if count != 1:
            raise RuntimeError(f"출력 파일에서 {layer}층이 시작되는 곳을 찾지 못해 멈춤을 넣지 못했습니다")
    rewrite(package, {plate: gcode, plate + ".md5": hashlib.md5(gcode).hexdigest().upper().encode()})
    return [{"before_layer": layer, "height_mm": tops[layer - 2]} for layer in layers]
