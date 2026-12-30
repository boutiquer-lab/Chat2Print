"""STL -> 프린터용 .gcode.3mf. Bambu Studio 의 명령줄 기능을 쓴다."""
import json
import os
import subprocess
import zipfile
from pathlib import Path

import trimesh

from flatten_presets import BBL, prepare
from multicolor import write_project

ROOT = Path(__file__).parent.resolve()
STUDIO = r"C:\Program Files\Bambu Studio\bambu-studio.exe"


TOWER_ZONE = 65  # 다색 출력 때 왼쪽에 비워 두는 색 교체 탑 자리 (mm)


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
        raise RuntimeError(status["error_string"])


def process_changes(layer_height=0.2, infill_percent=15, walls=2, supports=False):
    """기본 공정 설정에서 바꿀 값. 범위는 0.4mm 노즐 기준이다."""
    if not 0.08 <= layer_height <= 0.28 or not 0 <= infill_percent <= 100 or not 1 <= walls <= 10:
        raise ValueError("레이어 높이는 0.08~0.28mm, 인필은 0~100%, 벽은 1~10겹이어야 합니다")
    changes = {"layer_height": f"{layer_height:g}", "sparse_infill_density": f"{infill_percent}%", "wall_loops": str(walls)}
    if infill_percent == 100:  # 격자 무늬는 100% 를 지원하지 않는다
        changes["sparse_infill_pattern"] = "zig-zag"
    if supports:
        changes.update(enable_support="1", support_type="tree(auto)")
    return changes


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


def slice_multicolor(meshes, machine, out, colors, changes=None, material="PLA"):
    """색별 메시를 한 물체로 출력하는 파일을 만든다."""
    sample = out / "settings.stl"  # 작은 상자를 먼저 슬라이싱해 색 수에 맞는 전체 설정을 얻는다
    trimesh.creation.box((20, 20, 1)).export(sample)
    with zipfile.ZipFile(slice_model(sample, machine, out, changes, colors, material)) as z:
        settings = json.loads(z.read("Metadata/project_settings.config"))
    width, depth = (float(v) for v in settings["printable_area"][2].split("x"))
    settings.update(enable_prime_tower="1", wipe_tower_x=["15"], wipe_tower_y=[str(round(depth * 0.6))])
    project, package = out / "project.3mf", out / "model.gcode.3mf"
    write_project(project, meshes, ((TOWER_ZONE + width) / 2, depth / 2), settings)
    run_studio(project, package, out, [])
    fill_model_id(package, machine)
    return package


def fill_model_id(package, machine):
    """CLI 가 비워 두는 printer_model_id 를 프로필의 model_id 로 채운다."""
    model_id = json.loads((BBL / "machine" / f"{machine.model}.json").read_text(encoding="utf-8"))["model_id"]
    empty = 'key="printer_model_id" value=""'
    temp = package.with_suffix(".tmp")
    with zipfile.ZipFile(package) as src, zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            data = src.read(item)
            if item.filename == "Metadata/slice_info.config":
                data = data.decode("utf-8").replace(empty, empty[:-1] + model_id + '"').encode("utf-8")
            dst.writestr(item, data)
    temp.replace(package)
