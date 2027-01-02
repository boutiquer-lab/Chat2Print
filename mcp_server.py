"""Claude, ChatGPT 대화창에서 모델을 만들고 Bambu Lab 프린터로 출력하는 MCP 서버.

인증은 auth.py 의 로그인(OAuth)이 맡는다. 이 PC 의 127.0.0.1 에서만 열리고, 인터넷 연결은 Tailscale Funnel 이 맡는다.
"""
import base64
import json
import logging
import re
import secrets
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from functools import partial
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated, Literal

import anyio
import trimesh
from mcp.server.apps import Apps
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

import arrange
import config
import importer
import languages
import printer
from auth import SCOPE, Login
from live import LiveCamera
from machines import MACHINES, MODELS as MODEL_TABLE, pick
import toolpath
from slice import NEEDED_ONLY, ROOT, SUPPORTS, TOWER_ZONE, add_pauses, layer_tops, process_changes, slice_model, slice_objects, support_top

MODELS = ROOT / "models_ai"
PUBLIC_HOST = config.load()["public_host"] or "localhost"
PORT = 8766
Supports = Annotated[bool | None, Field(description="비우면 필요한 곳에만 자동으로 생긴다. true 는 기울어진 곳까지 넉넉히, false 는 쓰지 않는다")]
PauseLayers = Annotated[list[Annotated[int, Field(ge=2)]], Field(max_length=10)]
PrinterName = Annotated[str, Field(description="printer_status 에 나온 프린터 이름")]
work_lock = threading.Lock()   # 슬라이서는 한 번에 하나
print_lock = threading.Lock()
bed_photos = {}                # 프린터 이름: AI 가 멈춰 있는 베드의 사진을 받은 시각
PHOTO_SECONDS = 300            # 이보다 오래된 사진으로는 베드가 비었다고 하지 않는다
LOW_CAMERAS = ("A2L", "A1", "A1 mini")  # 베드를 옆에서 비스듬히 봐서 얇은 물체가 안 보인다
VISIBLE_MM = 5

LIVE_URI = "ui://printer/live-2.html"  # 화면을 고치면 번호를 올린다 (대화 앱이 이전 화면을 기억할 수 있다)
MODEL_URI = "ui://printer/model-3.html"


class Cameras(dict):
    """프린터마다 하나씩, 처음 볼 때 만든다."""

    def __missing__(self, name):
        machine = pick(name)
        if machine.name in self:
            return self[machine.name]
        self[machine.name] = LiveCamera(machine)
        return self[machine.name]


cameras = Cameras()
apps = Apps()
for uri in (LIVE_URI, "ui://printer/live-1.html"):  # 앱은 플러그인을 새로고침할 때까지 예전 주소를 부르므로 지우지 않는다
    apps.add_html_resource(uri, languages.with_translations(ROOT / "live.html"), title="Live camera")


for uri in (MODEL_URI, "ui://printer/model-1.html", "ui://printer/model-2.html"):  # 앱은 플러그인을 새로고침할 때까지 예전 주소를 부르므로 지우지 않는다
    apps.add_html_resource(uri, languages.with_translations(ROOT / "viewer.html"), title="3D preview")
HELP_LABELS = ("프린터 설정", "설정 열기", "주소 복사", "코드 복사", "승인 코드 복사", "연결 끊기", "카메라 보기", "출력 중지", "연결 시험 후 저장", "프린터 추가", "연결 시험 후 추가", "등록 삭제")
MAX_LISTED = 64  # AI 에게 알려주는 물체 수. 프린터가 구분할 수 있는 수이기도 하다.
PIECE = 90_000  # 한 번에 보내는 글자 수. 실시간 화면 사진과 비슷한 크기라 대화 앱이 받아 준다.


def model_folder(model_id):
    folder = MODELS / model_id
    if not re.fullmatch(r"[0-9a-f]{8}", model_id) or not (folder / "info.json").exists():
        raise ValueError("없는 model_id 입니다. create_model 을 먼저 실행하세요.")
    return folder


def view_data(model_id, piece, layer):
    folder = model_folder(model_id)
    if layer is not None:
        return {"data": base64.b64encode(toolpath.layer(folder, layer)).decode()}
    text = base64.b64encode(toolpath.load(folder)["outline"].tobytes()).decode()
    result = {"pieces": -(-len(text) // PIECE), "data": text[piece * PIECE:(piece + 1) * PIECE]}
    if piece == 0:
        info = json.loads((folder / "info.json").read_text(encoding="utf-8"))
        result.update(toolpath.describe(folder, pick(info["printer"]).bed))
    return result


def shown(model_id):
    folder = model_folder(model_id)
    name = json.loads((folder / "info.json").read_text(encoding="utf-8"))["name"]
    try:
        return {"model_id": model_id, "name": name, "objects": object_list(folder), "note": "3D 화면을 띄웠다."}
    except ValueError as error:  # 예전 모델은 보기만 된다
        return {"model_id": model_id, "name": name, "note": f"3D 화면을 띄웠다. {error}"}


def object_list(folder):
    """만들 때 적어 둔 물체 목록. 이 기능이 없던 때 만든 모델은 지금 찾는다."""
    info = json.loads((folder / "info.json").read_text(encoding="utf-8"))
    if "objects" in info:
        return info["objects"]
    info, meshes = arrange.load_parts(folder)
    return arrange.describe(info["ams_slots"], arrange.find_objects(meshes))[:MAX_LISTED]


@apps.tool(resource_uri=MODEL_URI, title="3D preview",
           annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def show_model(model_id: str) -> dict:
    """이미 만든 모델의 슬라이싱 결과를 대화창에 3D 로 다시 띄운다. 사용자가 돌려 보고 층별로 볼 수 있다.
    create_model 은 스스로 3D 화면을 띄우므로 그 직후에는 부르지 않는다. 출력 중인 모델은
    printer_status 의 job 이름 ai_<model_id> 에서 알 수 있다. 화면은 사용자만 본다.
    물체가 여럿이면 화면에 번호가 보인다. 결과의 objects 는 그 번호의 크기와 위치다(x 는 왼쪽에서 오른쪽, y 는 앞에서 뒤).
    arrange_bed 로 옮기거나 cancel_objects 로 취소할 때 이 번호를 쓴다."""
    return await run(shown, model_id)


@apps.tool(resource_uri=MODEL_URI, visibility=["app"], title="3D preview data",
           annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def model_view_data(model_id: str, piece: Annotated[int, Field(ge=0)] = 0, layer: Annotated[int, Field(ge=0)] | None = None) -> list:
    """3D 화면이 스스로 부르는 기능."""
    return [json.dumps(await run(view_data, model_id, piece, layer), ensure_ascii=False)]


@apps.tool(resource_uri=LIVE_URI, title="Live camera",
           annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def watch_printer(printer_name: PrinterName) -> dict:
    """대화창에 프린터 카메라의 실시간 화면을 띄운다. 사용자가 실시간, 영상, 지켜보기를 원할 때 쓴다.
    화면은 사용자만 보며 AI 에게는 사진이 오지 않는다. AI 가 직접 봐야 하면 camera_photo 를 쓴다."""
    return {"printer": printer_name, "note": "실시간 화면을 띄웠다. 사용자가 화면이 안 보인다고 하면 camera_photo 를 쓴다."}


@apps.tool(resource_uri=LIVE_URI, visibility=["app"], title="Live camera frame",
           annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def live_frame(printer_name: PrinterName, after: int = 0) -> list:
    """실시간 화면이 스스로 부르는 기능."""
    stamp, photo, status = await run(lambda: cameras[printer_name].next(after))
    summary = summarize_status(status)
    info = {"stamp": stamp, **{key: summary[key] for key in ("state", "percent", "layer", "minutes_left")}}
    return [json.dumps(info), Image(data=photo, format="jpeg")]


login = Login(f"https://{PUBLIC_HOST}")
mcp = MCPServer("Chat2Print", extensions=[apps], auth_server_provider=login, auth=AuthSettings(
    issuer_url=login.issuer, resource_server_url=login.resource, validate_token_resource=True, required_scopes=[SCOPE],
    client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
    revocation_options=RevocationOptions(enabled=True)), instructions="""사용자의 Bambu Lab 프린터로 물건을 만들어 출력한다. 사용자가 쓰는 언어로 답한다.
순서:
1. printer_status 로 등록된 프린터의 이름, 상태와 AMS 에 물린 스풀을 확인한다. 사용자가 프린터나 색을 정하지 않았으면
   지금 물린 스풀을 우리말 색 이름과 남은 양으로 보여주고 고르게 한다. AMS 에서는 PLA 와 PETG 를 쓸 수 있고,
   재질은 고른 슬롯의 스풀을 따라 자동으로 정해진다. 한 물건에 두 재질을 섞을 수 없다. PETG 는 열과 충격에 강해 생활용품에 좋다.
   AMS 를 거치지 않고 외부 스풀을 쓰려면 filament_source="external" 과 material 을 함께 넣는다. 한 색만 된다.
   고무처럼 휘는 물건은 material="TPU 95A" 이고, TPU 는 AMS 에 넣으면 걸리므로 외부 스풀로만 쓴다.
   외부 스풀과 TPU 는 새 기능이라 실제 출력으로 확인하지 못했다. 첫 출력 전에 그렇게 알리고 작은 물건으로 곁에서 지켜보라고 한다.
2. create_model 로 만든다. 여러 색이면 색마다 part 를 나눈다(최대 4색).
   tested_model 이 false 인 프린터는 아직 실제로 시험하지 않은 기종이다. 첫 출력 전에 그렇게 알리고, 작은 물건으로 시작해 곁에서 지켜보라고 한다.
3. 미리보기, 크기, 시간, 무게를 보여주고 "출력할까요?" 하나만 묻는다. 베드가 비었는지는 묻지 않고 4번처럼 사진으로 본다.
   사용자가 처음부터 "바로 출력해줘" 처럼 출력까지 시켰으면 그 말이 승인이다. 경고(warnings)가 없고 부탁한 대로 만들어졌으면 다시 묻지 말고 4번으로 간다.
   이미 들은 답과 같은 것을 두 번 묻지 않는다.
   사용자가 3D 파일(STL, 3MF, OBJ)을 갖고 있으면 OpenSCAD 로 다시 그리지 말고 원본을 쓴다:
   ChatGPT 에서 첨부했으면 receive_file, 그 밖에는 get_upload_link 로 링크를 준 다음 import_model.
   한 베드(플레이트)가 모델 하나(model_id)다. 물체를 새 베드로 빼기, 다른 베드에 추가하기, 베드에서 빼기, 개수 늘리기는 모두
   arrange_bed 로 원하는 구성의 베드를 새로 만드는 것이다. 바뀐 베드마다 한 번씩 부르고, 베드 1, 베드 2 처럼 번호를 붙여 구성을 보여준다.
   베드를 지워 달라면 번호 목록에서 빼면 된다. 지난 대화의 모델은 list_models 로 찾는다.
4. 출력을 승인받으면 camera_photo 로 베드를 직접 본다. 승인 없이 출력을 시작하지 않는다.
   비어 있으면 묻지 말고 start_print(bed_is_clear=true, bed_checked_by_photo=true) 로 시작하고 "베드가 빈 것을 보고 시작했어요" 라고 알린다.
   물체가 보이면 시작하지 말고 무엇이 어디에 있는지 말하고 치워 달라고 한다. 치웠다고 하면 사진으로 다시 본다.
   어둡거나 가려서 알기 어렵거나, 사진이 안 되거나, bed_check 에서 물어보라고 하면 그때만 사용자에게 묻는다.
   사용자가 이미 베드가 비었다고 말했으면 사진 없이 시작해도 된다. 이때 저장된 빈 베드 사진이 없으면 묻지 말고 save_empty_bed 로 저장해 둔다.
   외부 스풀이면 필라멘트를 노즐까지 넣어 두었는지도 묻는다. 방법은 help 에 있다.
   여러 개를 출력하다 일부만 실패했으면 전체를 중지하지 말고 cancel_objects 로 그 물체만 취소하자고 한다.
   한 프린터는 한 번에 베드 하나만 출력한다. 다음 베드는 앞 출력이 끝난 뒤 다시 승인받고, 베드가 빈 것을 확인하고 시작한다.
AMS 점검은 printer_status, 필라멘트 넣기와 빼기는 load_filament 와 unload_filament 로 한다. 넣기와 빼기는 P1S 에서 실제로 확인했고
다른 기종에서는 아직이다. 다른 기종에서 처음 쓸 때 그렇게 알리고 곁에서 지켜보라고 한다. 시작이 확인되지 않으면 되풀이하지 말고 프린터 화면을 보라고 한다.
설정하는 곳, 사용법, 할 수 있는 일, 연결 문제를 물으면 추측하지 말고 help 를 읽고 답한다.""")


inbox = importer.Inbox(lambda: MODELS / "uploads", login.issuer)


class AttachedFile(BaseModel):
    """ChatGPT 가 채워 주는 첨부파일 정보."""
    download_url: str
    file_id: str
    mime_type: str = ""
    file_name: str = ""


TYPES = {"PLA": "PLA", "PETG": "PETG", "TPU 95A": "TPU"}  # 사용자에게 보이는 재질 이름 -> 프린터와 슬라이서가 쓰는 이름
LABELS = {kind: label for label, kind in TYPES.items()}
UNKNOWN_COLOR = "#A0A0A0"  # 프린터가 외부 스풀의 색을 모를 때 미리보기에 쓰는 회색
Material = Annotated[Literal["PLA", "PETG", "TPU 95A"] | None, Field(description="필라멘트 재질. 외부 스풀이면 꼭 넣는다. 짐작하지 말고 사용자에게 묻는다. AMS 면 비워 둔다(스풀을 따른다). TPU 95A 는 외부 스풀로만 된다")]
Source = Annotated[Literal["ams", "external"], Field(description="ams: AMS 슬롯의 스풀. external: AMS 를 거치지 않는 외부 스풀 하나(한 색, ams_slot 은 비운다)")]


class Part(BaseModel):
    ams_slot: int | None = Field(None, ge=1, le=4, description="이 부품을 출력할 AMS 슬롯 번호 (printer_status 의 slot). 외부 스풀이면 비운다")
    openscad_code: str = Field(description="이 색에 해당하는 부분만 만드는 완전한 OpenSCAD 코드")


def spools(status):
    """슬롯 번호별 (재질, 색)."""
    unit = next((u for u in status["ams"].get("ams", []) if u["id"] == "0"), {"tray": []})
    return {int(t["id"]) + 1: (t.get("tray_type") or None, "#" + t.get("tray_color", "")[:6]) for t in unit["tray"]}


def openscad():
    found = next((ROOT / "tools").rglob("openscad.com"), None)
    if not found:
        raise RuntimeError("OpenSCAD 가 없습니다. install.bat 을 다시 실행하세요.")
    return found


def render_part(folder, number, scad):
    # OpenSCAD 는 코드를 실행하지 못하지만 파일은 읽을 수 있으므로 그 기능을 막는다.
    if re.search(r"\b(import|include|use|surface)\b", scad):
        raise ValueError("import, include, use, surface 는 쓸 수 없습니다. 외부 라이브러리 없이 작성하세요.")
    if len(scad) > 200_000:
        raise ValueError("설계 코드가 너무 깁니다")
    source, stl = folder / f"part{number}.scad", folder / f"part{number}.stl"
    source.write_text(scad, encoding="utf-8")
    try:
        run = subprocess.run([openscad(), "--backend", "Manifold", "--export-format", "binstl", "-o", str(stl), str(source)],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except subprocess.TimeoutExpired:
        raise ValueError("모델 생성이 60초를 넘었습니다. $fn 을 줄이거나 단순하게 만드세요.") from None
    log = (run.stdout + run.stderr).replace(str(folder), "").replace(folder.as_posix(), "")
    if run.returncode or not stl.exists():
        raise ValueError(f"{number}번째 부품 OpenSCAD 오류:\n" + log[-1500:])
    return trimesh.load(stl), [line.strip() for line in log.splitlines() if "WARNING" in line]


class BedItem(BaseModel):
    source_model_id: str = Field(description="가져올 모델의 model_id")
    objects: list[int] | None = Field(None, description="그 모델에서 가져올 물체 번호들. 비우면 전부")
    copies: int = Field(1, ge=1, le=50, description="개수")
    ams_slots: list[int] | None = Field(None, max_length=4, description="색을 바꿀 때만 쓴다. 원본 ams_slots 와 같은 순서의 새 슬롯들, 또는 전체를 한 색으로 할 슬롯 하나")


def pick_slots(source, slots):
    if source == "external":
        if len(slots) != 1:
            raise ValueError("외부 스풀은 하나뿐이라 한 색만 됩니다. 부품을 하나로 합치세요.")
        return [printer.EXTERNAL]
    if None in slots:
        raise ValueError("AMS 로 출력하려면 ams_slot 을 넣으세요. 외부 스풀이면 filament_source 를 external 로 하세요.")
    return slots


def slot_filaments(machine, slots, material=None):
    """슬롯들의 (재질, 색 목록, 알릴 말). 재질은 지원하는 것이고 모두 같아야 한다."""
    status, wanted = printer.read_status(machine), TYPES.get(material)
    if slots == [printer.EXTERNAL]:
        if not wanted:
            raise ValueError("외부 스풀에 걸린 재질을 프린터가 스스로 알지 못합니다. 사용자에게 물어 material 을 넣으세요.")
        if wanted not in machine.materials:
            raise ValueError(f"{machine.name}({machine.kind}) 에서는 {material} 를 아직 쓸 수 없습니다.")
        known, color = printer.external_spool(status)
        if known and known != wanted:
            return wanted, [UNKNOWN_COLOR], [f"프린터에는 외부 스풀이 {known} 로 정해져 있습니다. 이대로는 출력이 시작되지 않으니, {material} 를 건 다음 "
                                             f"프린터 화면에서 외부 스풀의 재질을 {wanted} 로 바꾸라고 안내하세요."]
        return wanted, [color or UNKNOWN_COLOR], []
    loaded = spools(status)
    kinds = [loaded.get(slot, (None,))[0] for slot in slots]
    if wanted == "TPU" or any((kind or "").startswith("TPU") for kind in kinds):
        raise ValueError("TPU 는 AMS 안에서 걸리기 쉬워 외부 스풀로만 출력합니다. filament_source 를 external, material 을 TPU 95A 로 하세요.")
    for slot, kind in zip(slots, kinds):
        if kind not in machine.materials:
            raise ValueError(f"{machine.name} {slot}번 슬롯은 {kind or '비어 있음'}입니다. AMS 에서는 PLA, PETG 만 쓸 수 있습니다.")
        if wanted and kind != wanted:
            raise ValueError(f"{machine.name} {slot}번 슬롯은 {kind} 인데 {material} 를 골랐습니다. 슬롯이나 재질을 다시 고르세요.")
    if len(set(kinds)) > 1:
        raise ValueError("PLA 와 PETG 는 서로 잘 붙지 않아 한 물건에 섞을 수 없습니다. 같은 재질의 슬롯만 고르세요.")
    return kinds[0], [loaded[slot][1] for slot in slots], []


def new_folder():
    folder = MODELS / secrets.token_hex(4)
    folder.mkdir(parents=True)
    return folder


def build(machine, name, parts, supports=None, source="ams", material=None, pauses=(), **quality):
    changes = process_changes(**quality)
    slots = pick_slots(source, [part.ams_slot for part in parts])
    if not 1 <= len(parts) <= 4 or len(set(slots)) != len(slots):
        raise ValueError("부품은 1~4개이고 슬롯이 서로 달라야 합니다. 같은 색은 한 부품으로 합치세요.")
    (kind, colors, notes), folder = slot_filaments(machine, slots, material), new_folder()
    with work_lock:
        meshes, warnings = zip(*(render_part(folder, i, p.openscad_code) for i, p in enumerate(parts, 1)))
        return slice_meshes(machine, name, folder, meshes, slots, kind, colors, changes, sum(warnings, notes), supports, pauses=pauses)


def build_file(machine, name, file_id, slot, scale, rotate, supports=None, source="ams", material=None, **quality):
    """받은 파일의 모양을 바꾸지 않고 한 색으로 슬라이싱한다."""
    changes, slots = process_changes(**quality), pick_slots(source, [slot])
    kind, colors, warnings = slot_filaments(machine, slots, material)
    mesh, source = inbox.get(file_id)
    mesh = importer.place(mesh, scale, rotate)
    if max(mesh.extents) < 5:
        warnings.append("모델이 5mm 보다 작습니다. 단위가 인치나 미터일 수 있으니 사용자에게 원하는 크기를 묻고 scale 을 쓰세요.")
    if not mesh.is_watertight:
        warnings.append("모델에 뚫린 곳이 있습니다. 슬라이싱은 되었지만 3D 화면에서 빠진 벽이 없는지 확인하세요.")
    with work_lock:
        return slice_meshes(machine, name, new_folder(), [mesh], slots, kind, colors, changes, warnings, supports,
                            source_file=source["file_name"], scale=scale, rotate=list(rotate))


def item_slots(machine, item, info, loaded, external):
    """이 베드에서 쓸 슬롯들. 색이 말없이 바뀌지 않도록, 원본과 달라졌으면 다시 고르게 한다."""
    old = info["ams_slots"]
    if external:
        return [printer.EXTERNAL] * len(old)
    if item.ams_slots:
        if len(item.ams_slots) not in (1, len(old)) or not all(1 <= s <= 4 for s in item.ams_slots):
            raise ValueError(f"'{info['name']}' 의 ams_slots 는 1개나 {len(old)}개이고 1~4 여야 합니다.")
        return item.ams_slots if len(item.ams_slots) == len(old) else item.ams_slots * len(old)
    if old == [printer.EXTERNAL]:
        raise ValueError(f"'{info['name']}' 은 외부 스풀용입니다. AMS 로 출력하려면 ams_slots 를, 모두 외부 스풀로 하려면 filament_source 를 external 로 넣으세요.")
    if info["printer"] != machine.name:
        raise ValueError(f"'{info['name']}' 은 {info['printer']} 용으로 만들었습니다. {machine.name} 에서 쓸 색을 정해 ams_slots 를 넣으세요.")
    if [loaded.get(s, (None, None))[1] for s in old] != info["colors"]:
        raise ValueError(f"'{info['name']}' 을 만든 뒤 AMS 스풀이 바뀌었습니다. printer_status 를 보고 ams_slots 를 넣으세요.")
    return old


def build_bed(machine, name, items, supports=None, layer_height=None, infill_percent=None, walls=None, source=None, material=None, pauses=None):
    """이미 만든 모델의 물체들을 골라 새 베드 하나로 슬라이싱한다. 원본은 그대로 둔다."""
    loaded, pieces, names = spools(printer.read_status(machine)), [], []
    infos = [json.loads((model_folder(item.source_model_id) / "info.json").read_text(encoding="utf-8")) for item in items]
    old = next((info for info in infos if "ams_slots" not in info), None)
    if old:
        raise ValueError(f"'{old['name']}' 은 예전 버전에서 만들어 옮길 수 없습니다. 다시 만드세요.")
    if source is None:  # 따로 정하지 않으면 원본을 따른다
        source = "external" if all(i["ams_slots"] == [printer.EXTERNAL] and not item.ams_slots for i, item in zip(infos, items)) else "ams"
    if source == "external" and not material:
        kinds = {i.get("material") for i in infos}
        if len(kinds) > 1:
            raise ValueError("원본들의 재질이 서로 다릅니다. 외부 스풀에 걸 재질을 사용자에게 물어 material 을 넣으세요.")
        material = kinds.pop()
    for item, info in zip(items, infos):
        folder = model_folder(item.source_model_id)
        chosen = arrange.take(folder, item.objects, item_slots(machine, item, info, loaded, source == "external"))
        pieces += chosen * item.copies
        names += [info["name"]] * (len(chosen) * item.copies)
        if len(pieces) > 200 or sum(len(m.faces) for p in pieces for m in p.values()) > importer.MAX_TRIANGLES:
            raise ValueError("한 베드에 놓기에는 물체가 너무 많거나 세밀합니다. 베드를 나누세요.")
    slots = sorted({slot for piece in pieces for slot in piece})
    kind, colors, warnings = slot_filaments(machine, slots, material)
    old = [(float(i.get("layer_height", 0.2)), int(str(i.get("infill", 15)).rstrip("%")), int(i.get("walls", 2)), i.get("support_mode", "on" if i.get("supports") else "auto")) for i in infos]
    if len(set(old)) > 1 and (None in (layer_height, infill_percent, walls) or supports is None and len({o[3] for o in old}) > 1):
        warnings.append("원본들의 출력 설정이 달라, 따로 정하지 않은 값은 가장 곱고 튼튼한 쪽으로 맞췄습니다. 시간이 늘 수 있습니다.")
    heights, infills, wall_counts, supported = zip(*old)
    changes = process_changes(min(heights) if layer_height is None else layer_height, max(infills) if infill_percent is None else infill_percent,
                              max(wall_counts) if walls is None else walls)
    if supports is None:
        supports = True if "on" in supported else False if set(supported) == {"off"} else None
    planned = [(i, [p["before_layer"] for p in i.get("pauses", [])]) for i in infos]
    if pauses is None:  # 층 높이가 그대로면 멈출 층도 그대로다
        pauses = sorted({layer for i, layers in planned for layer in layers if str(i.get("layer_height")) == changes["layer_height"]})
        if any(not set(layers) <= set(pauses) for _, layers in planned):
            warnings.append("층 높이가 바뀌어 원본의 층 지정 멈춤을 옮기지 않았습니다. 멈출 층을 다시 계산해 pause_before_layers 를 넣으세요.")
        elif pauses:
            warnings.append(f"원본의 층 지정 멈춤을 그대로 따릅니다: {pauses}. 베드 전체가 함께 멈춥니다.")
    placed = arrange.pack(pieces, usable_bed(machine, len(slots)))
    if placed is None:
        raise ValueError(f"물체 {len(pieces)}개가 {machine.name} 의 한 베드에 다 들어가지 않습니다. 일부를 다른 베드로 나누세요.")
    meshes = [trimesh.util.concatenate([p[slot] for p in placed if slot in p]) for slot in slots]
    with work_lock:
        return slice_meshes(machine, name, new_folder(), meshes, slots, kind, colors, changes, warnings, supports, pauses=pauses,
                            names=[(n, arrange.bounds_of(p)) for n, p in zip(names, placed)],
                            made_from=[{"from": i.source_model_id, "objects": i.objects or "all", "copies": i.copies} for i in items])


def recent_models(count):
    files = sorted(MODELS.glob("*/info.json"), key=lambda f: f.stat().st_mtime, reverse=True)[:count]
    infos = [json.loads(f.read_text(encoding="utf-8")) for f in files]
    keys = ("model_id", "name", "printer", "size_mm", "minutes", "grams", "material", "filament_source", "ams_slots", "colors")
    return [{"made": time.strftime("%Y-%m-%d %H:%M", time.localtime(f.stat().st_mtime)), **{k: i[k] for k in keys if k in i},
             "object_count": i.get("object_count")} for f, i in zip(files, infos)]


def usable_bed(machine, color_count):
    return machine.bed if color_count == 1 else (machine.bed[0] - TOWER_ZONE, *machine.bed[1:])


def slice_meshes(machine, name, folder, meshes, slots, material, colors, changes, warnings, supports=None, names=(), pauses=(), **extra):
    whole = trimesh.util.concatenate(meshes)
    size = [round(float(v), 1) for v in whole.extents]
    bed = usable_bed(machine, len(meshes))
    if any(s > limit for s, limit in zip(size, bed)):
        raise ValueError(f"{machine.name} 베드보다 큽니다: {size} mm (이 색 수에서 최대 {bed})")
    files = [folder / "model.stl"] if len(meshes) == 1 else [folder / f"part{i}.stl" for i in range(1, len(meshes) + 1)]
    for mesh, file in zip(meshes, files):  # 나중에 다른 베드로 옮길 때도 쓴다. 물체 번호가 늘 같도록 저장한 파일에서 센다.
        mesh.export(file)
    saved = [trimesh.load(file) for file in files]
    objects = arrange.find_objects(saved)

    def cut(changes):
        """슬라이싱하고 (물체들의 이동, 경고, 서포트가 생긴 높이)를 돌려준다."""
        notes, offset = [], None
        try:
            if len(meshes) > 1 or 1 < len(objects) <= MAX_LISTED:
                groups = arrange.split(saved, objects) if len(objects) <= MAX_LISTED else [list(enumerate(saved, 1))]
                offset = slice_objects(groups, machine, folder, colors, changes, material)
        except RuntimeError as error:
            if len(meshes) > 1:
                raise
            notes = [f"물체를 하나씩 구분하지 못해 한 덩어리로 준비했습니다. 출력 중에 하나만 취소할 수 없습니다. ({error})"]
        if offset is None:
            slice_model(folder / "model.stl", machine, folder, changes, colors, material)
        with zipfile.ZipFile(folder / "model.gcode.3mf") as z:
            return offset, notes, support_top(z.read("Metadata/plate_1.gcode"))
    # 슬라이서가 서포트를 만드는지 보고 필요한지 안다. 만들지 않았으면 서포트를 끈 것과 같은 결과다.
    offset, notes, top = cut({**changes, **(SUPPORTS if supports else NEEDED_ONLY)})
    if supports is False and top is not None:
        try:
            offset, notes, _ = cut(changes)
        except RuntimeError as error:
            raise ValueError(f"약 {top}mm 높이 아래에 공중에 뜬 부분이 있어 서포트 없이는 출력할 수 없습니다. supports 를 비우거나 모양을 고치세요. ({error})") from error
        notes.append(f"약 {top}mm 높이 아래에 공중에 뜬 부분이 있는데 서포트를 껐습니다. 처지거나 실패할 수 있습니다.")
        top = None
    elif supports is None and top is not None:
        extra["support_note"] = f"공중에 뜬 부분이 있어 서포트를 자동으로 켰다(약 {top}mm 높이까지). 출력한 뒤 떼어내야 한다."
    warnings = [*warnings, *notes]
    pauses = add_pauses(folder / "model.gcode.3mf", sorted(set(pauses))) if pauses else []
    with zipfile.ZipFile(folder / "model.gcode.3mf") as z:
        plate = ET.fromstring(z.read("Metadata/slice_info.config")).find("plate")
        skip_ids = {o.get("name"): int(o.get("identify_id")) for o in plate.findall("object")}
        preview = z.read("Metadata/plate_1.png")
        gcode = z.read("Metadata/plate_1.gcode")
        swaps, total_layers = len(re.findall(rb"^\s*T[0-3]\s*$", gcode, re.M)), len(layer_tops(gcode))
    values = {m.get("key"): m.get("value") for m in plate.findall("metadata")}
    info = {"model_id": folder.name, "printer": machine.name, "name": name, "size_mm": size,
            "minutes": round(float(values["prediction"]) / 60), "grams": float(values["weight"]),
            "ams_slots": slots, "colors": colors, "color_changes": max(swaps - 1, 0), "supports": bool(supports) or top is not None, "support_mode": {None: "auto", True: "on", False: "off"}[supports],
            "layer_height": changes["layer_height"], "total_layers": total_layers, "pauses": pauses, "infill": changes["sparse_infill_density"], "walls": changes["wall_loops"],
            "material": LABELS.get(material, material), "filament_source": "external" if slots == [printer.EXTERNAL] else "ams", "separate_pieces_per_part": [int(m.body_count) for m in meshes],
            "watertight": all(m.is_watertight for m in meshes), "warnings": warnings[:10], **extra}
    separate = offset is not None and len(objects) > 1 and values.get("label_object_enabled") == "true" \
        and set(skip_ids) == {str(n) for n in range(1, len(objects) + 1)}
    info.update(object_count=len(objects), can_cancel_one=separate, objects=arrange.describe(slots, objects, names)[:MAX_LISTED])
    private = {"offset": offset, "skip_ids": skip_ids if separate else {}}  # 화면과 취소 명령에만 쓴다
    (folder / "info.json").write_text(json.dumps({**info, **private}, ensure_ascii=False), encoding="utf-8")
    return info, preview


LOW_PERCENT = 20


def ams_health(status, unit):
    """AMS 점검 결과. 습도 단계는 5 가 가장 건조하고 1 이 가장 습하다."""
    active = job_info(status) if status["gcode_state"] in ("PREPARE", "RUNNING", "PAUSE") else None
    now = printer.EXTERNAL if active and active.get("ams_slots") == [printer.EXTERNAL] else printer.loaded_slot(status)
    level, percent = int(unit.get("humidity") or 0), int(unit.get("humidity_raw") or 0)
    return {"connected": bool(unit["tray"]), "humidity_percent": percent or None, "too_humid": level <= 2 if level else None,
            "low_slots": [int(t["id"]) + 1 for t in unit["tray"] if t.get("tray_type") and 0 <= t.get("remain", -1) <= LOW_PERCENT],
            "filament_in_nozzle": "external_spool" if now == printer.EXTERNAL else f"slot {now}" if now else None,
            "changing_filament_now": printer.ams_busy(status)}


def summarize_status(status):
    unit = next((u for u in status["ams"].get("ams", []) if u["id"] == "0"), {"tray": []})
    kind, color = printer.external_spool(status)
    return {"state": status["gcode_state"], "error": status.get("print_error") or None,
            "paused_by": printer.pause_reason(status), "job": status.get("subtask_name"), "percent": status.get("mc_percent"),
            "minutes_left": status.get("mc_remaining_time"),
            "layer": f"{status.get('layer_num')}/{status.get('total_layer_num')}",
            "nozzle_c": status.get("nozzle_temper"), "bed_c": status.get("bed_temper"),
            "printer_alerts": printer.alerts(status), "ams": ams_health(status, unit),
            "external_spool": {"material_set_on_printer": LABELS.get(kind, kind), "color": color},
            "ams_slots": [{"slot": int(t["id"]) + 1, "material": t.get("tray_type") or None,
                           "brand": t.get("tray_sub_brands"), "color": "투명" if t.get("tray_color", "").endswith("00") and len(t["tray_color"]) == 8
                           else "#" + t.get("tray_color", "")[:6],
                           "percent_left": t["remain"] if t.get("remain", -1) >= 0 else None} for t in unit["tray"]]}


def all_status():
    result = {}
    for machine in list(MACHINES.values()):  # 한 대가 꺼져 있어도 다른 한 대는 보여준다
        try:
            result[machine.name] = {"model": machine.kind, "tested_model": MODEL_TABLE[machine.kind].tested, "max_size_mm": machine.bed, **summarize_status(status := printer.read_status(machine)),
                                    "cancelled_objects": cancelled_objects(status)}
        except Exception as error:
            result[machine.name] = {"unavailable": str(error) or type(error).__name__}
    if not result:
        raise ValueError("등록된 프린터가 없습니다. 프린터 PC 의 설정 화면에서 추가하라고 안내하세요. 방법은 help 에 있습니다.")
    return result


def move_filament(machine, slot, confirmed):
    if not confirmed:
        raise ValueError("노즐이 뜨거워지고 필라멘트가 조금 나옵니다. 사용자에게 어느 프린터의 무엇을 넣거나 뺄지 확인받으세요.")
    with print_lock:
        was = printer.loaded_slot(printer.read_status(machine))
        printer.change_filament(machine, slot)
    result = {"printer": machine.name, "started": "load" if slot else "unload", "slot": slot or was or "external_spool",
              "next": "몇 분 걸린다. 사용자가 물으면 printer_status 의 ams 로 끝났는지 확인한다. 아직 끝났다고 말하지 않는다."}
    if not slot and was == printer.EXTERNAL:
        result["by_hand"] = "외부 스풀은 스스로 되감지 못한다. 프린터가 멈추면 사용자가 필라멘트를 손으로 당겨 빼야 한다."
    return result


def empty_bed_file(machine):
    return config.DATA / f"empty-bed-{machine.serial}.jpg"


def printing(status):
    return status.get("gcode_state") in ("RUNNING", "PAUSE", "PREPARE", "SLICING")


def take_photo(name):
    """(지금 사진, 상태, 비교할 빈 베드 사진). 출력 중이거나 저장해 둔 것이 없으면 빈 베드 사진은 None."""
    photo, status = cameras[name].snapshot()
    machine, empty = pick(name), None
    bed_photos.pop(machine.name, None)
    summary = summarize_status(status)
    if not printing(status):
        file = empty_bed_file(machine)
        empty = file.read_bytes() if file.exists() else None
        summary["empty_bed_photo"] = ("두 번째 사진은 전에 저장한 빈 베드다. 첫 사진(지금)과 비교해 새로 생긴 것을 찾는다. 밝기, 그림자, 노즐과 베드의 위치 차이는 물체가 아니다."
                                      if empty else "비교할 빈 베드 사진이 없다. 사용자가 베드가 비었다고 직접 말하면 save_empty_bed 로 저장한다.")
        bed_photos[machine.name] = time.monotonic()
        problem = photo_problem(machine, status)
        summary["bed_check"] = problem or "베드 전체를 살펴본다. 비어 보이면 묻지 말고 bed_checked_by_photo=true 로 출력해도 된다."
        if last := job_info(status):
            summary["last_print"] = {key: last.get(key) for key in ("name", "size_mm", "colors")}
    return photo, summary, empty


def save_bed(name, confirmed):
    if not confirmed:
        raise ValueError("사용자가 베드가 비었다고 직접 말한 경우에만 저장합니다. 물체가 있는 사진을 저장하면 다음부터 잘못 판단합니다.")
    machine = pick(name)
    photo, status = cameras[name].snapshot()
    if printing(status):
        raise ValueError("출력 중에는 저장할 수 없습니다. 끝나고 출력물을 치운 뒤에 하세요.")
    config.DATA.mkdir(exist_ok=True)
    empty_bed_file(machine).write_bytes(photo)
    return photo


def photo_problem(machine, status):
    """사진만으로 빈 베드를 판단할 수 없는 이유. 판단해도 되면 None."""
    if time.monotonic() - bed_photos.get(machine.name, float("-inf")) > PHOTO_SECONDS:
        return "최근에 찍은 베드 사진이 없습니다. camera_photo 로 다시 찍어 보고 판단하세요."
    if machine.kind in LOW_CAMERAS:
        last = job_info(status) if status.get("gcode_state") == "FINISH" else None
        heights = [o["size_mm"][2] for o in (last or {}).get("objects") or [last] if o]
        if not heights or min(heights) < VISIBLE_MM:
            return "이 프린터의 카메라는 베드를 옆에서 봐서 얇은 물체가 안 보일 수 있습니다. 이번에는 사용자에게 베드가 비었는지 물어보세요."
    return None


def launch(model_id, bed_is_clear, external_loaded=False, by_photo=False):
    folder = model_folder(model_id)
    if not bed_is_clear:
        raise ValueError("베드가 비어 있는지 먼저 확인하세요. camera_photo 로 보고, 알기 어려우면 사용자에게 물어보세요.")
    info = json.loads((folder / "info.json").read_text(encoding="utf-8"))
    if "ams_slots" not in info:
        raise ValueError("예전 버전에서 만든 모델입니다. create_model 로 다시 만드세요.")
    machine, external = pick(info["printer"]), info["ams_slots"] == [printer.EXTERNAL]
    if external and not external_loaded:
        raise ValueError(f"외부 스풀로 출력하는 모델입니다. 사용자에게 {info['material']} 를 외부 스풀에 걸고 노즐까지 넣었는지 확인하세요. 방법은 help 에 있습니다.")
    package, name = folder / "model.gcode.3mf", f"ai_{model_id}.gcode.3mf"
    with print_lock:
        status, slots = printer.read_status(machine), info["ams_slots"]
        if by_photo and (problem := photo_problem(machine, status)):
            raise ValueError(problem)
        printer.print_command(machine, package, name, slots, status)  # 업로드 전에 거부
        if not external and [spools(status)[slot][1] for slot in slots] != info["colors"]:
            raise ValueError("모델을 만든 뒤 AMS 스풀이 바뀌었습니다. printer_status 를 다시 보고 새로 만드세요.")
        printer.upload(machine, package, name)
        bed_photos.pop(machine.name, None)  # 사진 한 장으로 두 번 출력하지 않는다
        state = printer.start_print(machine, package, name, slots)
    return {"state": state, **{k: v for k, v in info.items() if k not in ("offset", "skip_ids")}}


def job_info(status):
    """지금 출력 중인 우리 모델의 정보. 우리 모델이 아니면 None."""
    found = re.fullmatch(r"ai_([0-9a-f]{8})", status.get("subtask_name") or "")
    file = MODELS / found[1] / "info.json" if found else None
    return json.loads(file.read_text(encoding="utf-8")) if file and file.exists() else None


def cancelled_objects(status):
    ids, info = {int(i) for i in status.get("s_obj") or []}, job_info(status)
    return [int(n) for n, i in (info or {}).get("skip_ids", {}).items() if i in ids]


def cancel(machine, model_id, numbers, confirmed):
    if not confirmed:
        raise ValueError("취소하면 되살릴 수 없습니다. 3D 화면의 번호를 사용자에게 보여주고 확인받으세요.")
    with print_lock:
        status = printer.read_status(machine)
        info = job_info(status)
        if not info or info["model_id"] != model_id or status["gcode_state"] not in ("RUNNING", "PAUSE"):
            raise ValueError(f"{machine.name} 은 지금 그 모델을 출력하는 중이 아닙니다. printer_status 의 job 을 확인하세요.")
        ids = info.get("skip_ids")
        if not ids:
            raise ValueError("이 출력은 물체를 하나씩 구분하지 않고 보낸 것이라 하나만 취소할 수 없습니다. 일시정지하고 치우거나 stop_print 로 전체를 중지하세요.")
        wrong = [n for n in numbers if str(n) not in ids]
        if wrong:
            raise ValueError(f"{wrong[0]}번 물체가 없습니다. 번호는 1~{len(ids)} 입니다.")
        already = cancelled_objects(status)
        if len(set(numbers) | set(already)) == len(ids):
            raise ValueError("남는 물체가 없습니다. 전체를 멈추려면 stop_print 를 쓰세요.")
        printer.skip_objects(machine, f"ai_{model_id}", [ids[str(n)] for n in dict.fromkeys(numbers)])
    gone = sorted(set(numbers) | set(already))
    return {"cancelled": gone, "still_printing": [int(n) for n in ids if int(n) not in gone], "note": "프린터가 취소를 반영했다고 확인했다."}


async def run(function, *args):
    """느린 작업을 스레드에서 돌리고, 실패 이유가 AI 에게 전달되게 한다."""
    try:
        return await anyio.to_thread.run_sync(function, *args)
    except Exception as error:
        raise ToolError(str(error) or type(error).__name__) from error


@mcp.tool(title="Create a 3D model", meta={"ui": {"resourceUri": MODEL_URI}}, annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
async def create_model(printer_name: PrinterName, name: str, parts: list[Part], supports: Supports = None,
                       layer_height: Annotated[float, Field(ge=0.08, le=0.28)] = 0.2,
                       infill_percent: Annotated[int, Field(ge=0, le=100)] = 15,
                       walls: Annotated[int, Field(ge=1, le=10)] = 2,
                       filament_source: Source = "ams", material: Material = None, pause_before_layers: PauseLayers = []) -> list:
    """OpenSCAD 로 3D 모델을 만들고 그 프린터(0.4mm 노즐)와 고른 슬롯이나 외부 스풀의 재질(PLA, PETG, TPU 95A)에 맞춰 슬라이싱한다. 출력은 하지 않는다.
    parts 는 색마다 하나씩이다. 한 색이면 1개, 최대 4색이며 각 부품에 AMS 슬롯을 지정한다.
    모든 부품은 같은 좌표계를 쓰고 조립된 위치 그대로 만든다. 색이 맞닿는 곳은 difference() 로 파내어 겹치지 않게 한다.
    한 층에 색이 여럿이면 층마다 필라멘트를 바꾸느라 시간과 버리는 양이 크게 는다. 글자나 무늬는 윗면에
    0.6~1mm 깊이로만 넣거나 색을 높이별로 쌓아 color_changes 를 줄인다. 색 부분의 폭은 0.8mm 이상으로 한다.
    외부 스풀(filament_source="external")은 한 색이라 part 가 하나고 material 을 꼭 넣는다. AMS 는 material 을 비워 둔다.
    TPU 95A 는 고무처럼 휜다. 말랑하게 하려면 벽과 인필을 줄이고(walls 2, 인필 10~15), 단단하게 하려면 늘린다. 가는 기둥과 서포트는 피한다.
    layer_height(mm): 0.2 기본, 곱게 0.12 나 0.08, 빠르게 0.28. infill_percent: 15 기본, 튼튼하게 30~50.
    walls: 벽 겹 수, 2 기본(한 겹 약 0.42mm). 힘을 받는 물건은 인필보다 walls 를 3~4 로 늘리는 것이 효과적이다.
    pause_before_layers: 그 층이 시작되기 직전에 스스로 멈춘다. [26] 이면 25층까지 쌓고 멈춘다. 자석이나 너트를 넣고 덮을 때,
    AMS 없이 색을 바꿀 때 쓴다. 1층은 안 된다. 자석은 구멍을 덮는 첫 층을 적는다. 층을 짐작하지 말고 먼저 만들어 total_layers 를 보고,
    결과 pauses 의 height_mm(멈출 때까지 쌓인 높이)가 구멍 윗면의 높이와 같은지 확인한다. 다르면 고쳐서 다시 만든다.
    넣은 물건이 쌓인 높이보다 튀어나오면 노즐이 부딪히므로 구멍을 물건보다 0.2mm 이상 깊게 한다. 멈추면 사람이 다시 시작해야 한다.
    사용자가 말하지 않으면 기본값을 쓰고, 바꾸면 시간과 무게가 어떻게 달라지는지 알려준다.
    단위는 mm, Z 가 위쪽이다. 바닥이 평평하고 서포트가 필요 없는 방향으로 눕혀 설계한다.
    벽은 1.2mm 이상, 끼워지는 부분은 0.2~0.4mm 여유를 둔다. supports 는 비워 둔다. 공중에 뜬 부분이 있으면 자동으로 켜지고
    support_note 에 나오니 사용자에게 알린다. 양쪽이 받쳐진 30mm 넘는 긴 다리는 자동으로 켜지지 않으니 그때는 supports=true. 사용자가 서포트 없이 하라고 하면 false.
    최대 크기는 printer_status 의 max_size_mm 이고, 여러 색이면 가로가 65mm 줄어든다.
    몸통과 뚜껑처럼 따로 쓰는 물체는 각각 create_model 로 만들고 arrange_bed 로 한 베드에 모은다. 그래야 나중에 옮기기 쉽다.
    사용자에게는 돌려 볼 수 있는 3D 화면이 자동으로 뜬다.
    결과의 미리보기가 의도와 맞는지 확인하고 틀리면 고쳐서 다시 만든다.
    그다음 사용자에게 크기, 시간, 무게, 재질, 색을 알려주고 출력할지 묻는다."""
    info, preview = await run(partial(build, layer_height=layer_height, infill_percent=infill_percent, walls=walls, source=filament_source, material=material,
                                      pauses=pause_before_layers),
                              await run(pick, printer_name), name, parts, supports)
    return [json.dumps(info, ensure_ascii=False), Image(data=preview, format="png")]


@mcp.tool(title="Get an upload link", annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
async def get_upload_link() -> dict:
    """사용자가 가진 3D 파일(STL, 3MF, OBJ)을 원본 그대로 받을 일회용 링크를 만든다. 사용자에게 url 을 누를 수 있는 링크로 주고,
    파일을 올린 뒤 알려달라고 한다. 올렸다고 하면 file_id 로 import_model 을 부른다.
    채팅에 첨부된 파일은 이 서버가 볼 수 없으므로, 첨부했더라도 receive_file 이 안 되면 이 링크를 쓴다."""
    return inbox.new_link()


@mcp.tool(title="Receive an attached file", meta={"openai/fileParams": ["file"]},
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
async def receive_file(file: AttachedFile) -> dict:
    """ChatGPT 전용: 사용자가 대화에 첨부한 3D 파일(STL, 3MF, OBJ)을 원본 그대로 받는다. download_url 을 지어내지 않는다.
    실패하거나 다른 앱이면 get_upload_link 를 쓴다. 받은 뒤 결과의 file_id 로 import_model 을 부른다."""
    return await run(inbox.download, file.download_url, file.file_name)


@mcp.tool(title="Prepare a file for printing", meta={"ui": {"resourceUri": MODEL_URI}},
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
async def import_model(printer_name: PrinterName, name: str, file_id: str, ams_slot: Annotated[int, Field(ge=1, le=4)] | None = None,
                       scale: Annotated[float, Field(gt=0, le=1000)] = 1,
                       rotate_x: float = 0, rotate_y: float = 0, rotate_z: float = 0, supports: Supports = None,
                       layer_height: Annotated[float, Field(ge=0.08, le=0.28)] = 0.2,
                       infill_percent: Annotated[int, Field(ge=0, le=100)] = 15,
                       walls: Annotated[int, Field(ge=1, le=10)] = 2,
                       filament_source: Source = "ams", material: Material = None) -> list:
    """받아 둔 사용자의 3D 파일을 모양 그대로 한 색(PLA, PETG, TPU 95A)으로 슬라이싱한다. 출력은 하지 않는다. 다음은 create_model 과 같다.
    AMS 면 ams_slot 을, 외부 스풀이면 filament_source="external" 과 material 을 넣는다.
    파일 안의 색과 슬라이서 설정은 쓰지 않는다. 3MF 에 여러 물체가 있으면 놓인 위치 그대로 모두 출력된다.
    미리보기에서 떠 있거나 넘어질 자세면 rotate_x/y/z(도)로 넓고 평평한 면이 바닥에 오게 하고 다시 부른다.
    supports 는 비워 두면 필요할 때 자동으로 켜지고 support_note 에 나온다. scale 은 사용자가 크기를 바꾸라고 했거나 단위가 틀린 것이 확인됐을 때만 바꾼다(인치면 25.4).
    크기, 시간, 무게, 색, warnings 를 알려주고 출력할지 묻는다."""
    info, preview = await run(partial(build_file, supports=supports, layer_height=layer_height, infill_percent=infill_percent, walls=walls,
                                      source=filament_source, material=material),
                              await run(pick, printer_name), name, file_id, ams_slot, scale, (rotate_x, rotate_y, rotate_z))
    return [json.dumps(info, ensure_ascii=False), Image(data=preview, format="png")]


@mcp.tool(title="Arrange objects on a bed", meta={"ui": {"resourceUri": MODEL_URI}},
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
async def arrange_bed(printer_name: PrinterName, name: str, items: Annotated[list[BedItem], Field(min_length=1, max_length=20)],
                      supports: Supports = None, layer_height: Annotated[float, Field(ge=0.08, le=0.28)] | None = None,
                      infill_percent: Annotated[int, Field(ge=0, le=100)] | None = None,
                      walls: Annotated[int, Field(ge=1, le=10)] | None = None,
                      filament_source: Source | None = None, material: Material = None, pause_before_layers: PauseLayers | None = None) -> list:
    """이미 만든 모델의 물체들을 골라 새 베드(플레이트) 하나를 만들고 슬라이싱한다. 서로 겹치지 않게 자동으로 놓는다. 출력은 하지 않는다.
    items 에는 그 베드에 놓을 것을 전부 적는다. 원본은 바뀌지 않고, 결과는 새 model_id 다.
    - 물체를 새 베드로 빼기: 뺄 물체만으로 한 번, 남은 물체만으로 한 번, 두 번 부른다. 물체 번호는 결과나 show_model 의 objects 에 있다.
    - 베드에 추가: 그 베드의 model_id 와 추가할 모델을 함께 적는다. 빼기: 남길 물체 번호만 적는다. 개수: copies.
    - 다른 프린터로 옮기거나 색을 바꾸려면 ams_slots 를 적는다. 외부 스풀로 바꾸려면 filament_source="external" 과 material 을 넣는다. 비우면 원본을 따른다.
    pause_before_layers 는 create_model 과 같고 베드 전체가 함께 멈춘다. 비우면 원본을 따르고, 빈 목록이면 멈춤을 없앤다.
    층 높이, 속 채움, 벽, 서포트는 비워 두면 원본을 따른다. 한 베드에는 한 재질, 최대 4색이다.
    색이 다른 물체는 베드를 나누면 색 교체로 버리는 필라멘트가 준다.
    위에서 볼 때 겹치거나 맞닿은 조각은 한 물체로 본다. 나눠지지 않으면 create_model 로 따로 만든다.
    결과를 확인하고 베드의 구성, 시간, 무게, warnings 를 알려준 다음 출력할지 묻는다."""
    info, preview = await run(build_bed, await run(pick, printer_name), name, items, supports, layer_height, infill_percent, walls,
                              filament_source, material, pause_before_layers)
    return [json.dumps(info, ensure_ascii=False), Image(data=preview, format="png")]


@mcp.tool(title="Recent models", annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def list_models(count: Annotated[int, Field(ge=1, le=50)] = 15) -> dict:
    """전에 만든 모델과 베드를 최근 것부터 보여준다. 다른 대화에서 만든 것도 나온다. 사용자가 예전에 만든 것을 다시 출력하거나
    베드에 추가하려는데 model_id 를 모를 때 쓴다. 보기는 show_model, 출력은 start_print 다."""
    return {"models": await run(recent_models, count)}


@mcp.tool(title="User guide", annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def help() -> str:
    """이 프린터 플러그인의 사용 설명서. 처음 설치와 설정, 프린터 개발자 모드 켜기, 설정은 어디서 하는지, 무엇을 할 수 있는지, 새 AI 앱 연결, 파일 올리기, 카메라,
    오류 해결처럼 사용법이나 문제를 물으면 답하기 전에 읽는다. 프린터가 지금 되는지는 printer_status 로 함께 확인한다."""
    names = "\n".join(f"- {ko} / {' / '.join(languages.TABLE[ko])}" for ko in HELP_LABELS)
    return (ROOT / "help.md").read_text(encoding="utf-8") + "\n## 버튼 이름 (한국어 / 영어 / 일본어)\n" + names + "\n"


@mcp.tool(title="Printer status", annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def printer_status() -> dict:
    """등록된 모든 프린터의 이름, 기종, 현재 상태, 진행률, AMS 슬롯별 재질과 색을 읽는다.
    external_spool 은 프린터 화면에서 정해 둔 값일 뿐이라, 비어 있거나 실제로 걸린 것과 다를 수 있다.
    "AMS 점검해줘" 도 이 도구로 한다. ams 와 printer_alerts 를 보고 남은 양, 습도, 부족한 슬롯(low_slots), 노즐에 든 필라멘트, 알림을 쉬운 말로 알려준다.
    too_humid 면 건조제를 바꾸라고 한다. percent_left 는 대략적인 값이고 정품 스풀만 나온다. 알림은 번호만 알 수 있으니 뜻을 짐작하지 말고 프린터 화면을 보라고 한다."""
    return await run(all_status)


@mcp.tool(title="Load filament", annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
async def load_filament(printer_name: PrinterName, ams_slot: Annotated[int, Field(ge=1, le=4)], user_confirmed: bool) -> dict:
    """AMS 슬롯의 필라멘트를 노즐까지 넣는다(로드). 다른 AMS 필라멘트가 들어 있으면 빼고 넣는다. 출력 중에는 안 된다.
    출력할 때는 프린터가 알아서 넣으므로 점검하거나 막힘을 확인할 때만 쓴다. 외부 스풀은 사람이 직접 넣어야 해서 안 된다.
    사용자가 프린터와 슬롯을 말하며 시켰으면 그것이 확인이니 다시 묻지 말고 user_confirmed=true 로 한다. 빠진 것이 있을 때만 묻는다."""
    return await run(move_filament, await run(pick, printer_name), ams_slot, user_confirmed)


@mcp.tool(title="Unload filament", annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
async def unload_filament(printer_name: PrinterName, user_confirmed: bool) -> dict:
    """노즐에 들어 있는 필라멘트를 뺀다(언로드). AMS 필라멘트는 AMS 로 되감긴다. 출력 중에는 안 된다. 외부 스풀로 바꾸기 전에 쓴다.
    사용자가 프린터를 말하며 시켰으면 그것이 확인이니 다시 묻지 말고 user_confirmed=true 로 한다. 어느 프린터인지 모를 때만 묻는다."""
    return await run(move_filament, await run(pick, printer_name), None, user_confirmed)


@mcp.tool(title="Camera photo", annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def camera_photo(printer_name: PrinterName) -> list:
    """프린터 내장 카메라로 지금 모습을 한 장 찍는다. 조명이 꺼져 있으면 찍는 동안만 켠다.
    사용자가 사진이나 출력 모습을 보고 싶어 할 때, 그리고 출력 직전에 베드가 비었는지 볼 때 쓴다.
    베드를 볼 때는 구석까지 살피고 last_print(앞 출력물)가 남아 있는지 본다. 베드 밖의 찌꺼기와 판의 얼룩은 물체가 아니다.
    조금이라도 확실하지 않으면 비었다고 하지 말고 사용자에게 묻는다. 결과의 bed_check 를 따른다."""
    photo, summary, empty = await run(take_photo, printer_name)
    return [json.dumps(summary, ensure_ascii=False), *(Image(data=p, format="jpeg") for p in (photo, empty) if p)]


@mcp.tool(title="Save an empty bed photo", annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
async def save_empty_bed(printer_name: PrinterName, user_says_empty: bool) -> list:
    """지금 베드를 "빈 베드" 기준 사진으로 이 PC 에 저장한다. 다음부터 camera_photo 가 함께 보여줘 더 정확히 비교할 수 있다. 프린터마다 한 장이고 새로 저장하면 바뀐다.
    사용자가 베드가 비었다고 직접 말했을 때만 user_says_empty=true 로 부른다. AI 가 사진만 보고 저장하지 않는다.
    돌려받은 사진에 물체가 보이면 사용자에게 알리고, 치운 뒤 다시 저장하자고 한다."""
    photo = await run(save_bed, printer_name, user_says_empty)
    return [json.dumps({"saved": True}), Image(data=photo, format="jpeg")]


@mcp.tool(title="Start printing", annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False))
async def start_print(model_id: str, bed_is_clear: bool, external_spool_loaded: bool = False, bed_checked_by_photo: bool = False) -> dict:
    """create_model 로 만든 모델의 실제 출력을, 만들 때 고른 프린터와 AMS 슬롯(또는 외부 스풀)으로 시작한다. 되돌릴 수 없다.
    사용자가 이 모델의 출력을 승인한 경우에만 호출한다. 처음부터 바로 출력하라고 한 것도 승인이다.
    bed_is_clear 는 사용자가 비었다고 말했거나, 방금 camera_photo 에서 베드가 빈 것을 직접 본 경우에만 true 다.
    사진으로 판단했으면 반드시 bed_checked_by_photo=true 로 한다. 5분 안에 찍은 사진이어야 한다.
    filament_source 가 external 인 모델은 사용자가 그 재질을 외부 스풀에 걸고 노즐까지 넣었다고 직접 말한 경우에만 external_spool_loaded=true 로 한다."""
    return await run(launch, model_id, bed_is_clear, external_spool_loaded, bed_checked_by_photo)


@mcp.tool(title="Cancel some objects", annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False))
async def cancel_objects(printer_name: PrinterName, model_id: str, object_numbers: Annotated[list[int], Field(min_length=1, max_length=64)],
                         user_confirmed: bool) -> dict:
    """출력 중인 베드에서 실패한 물체만 취소하고 나머지는 계속 출력한다. 되돌릴 수 없다.
    순서: printer_status 의 job(ai_<model_id>)으로 모델을 찾고, show_model 로 번호가 붙은 3D 화면을 보여준다. 필요하면 camera_photo 로 살펴보고,
    사용자에게 몇 번을 취소할지 묻는다. 사진만 보고 번호를 단정하지 않는다. 사용자가 번호를 직접 확인한 경우에만 user_confirmed=true 로 부른다.
    엉킨 필라멘트가 남아 있으면 다른 물체도 망칠 수 있으니, pause_print 로 멈추고 사용자가 치운 뒤 resume_print 로 이어서 하자고 알려준다."""
    return await run(cancel, await run(pick, printer_name), model_id, object_numbers, user_confirmed)


def resume(machine, problem_fixed):
    if not problem_fixed and printer.pause_reason(printer.read_status(machine)) == "problem":
        raise ValueError("프린터가 문제를 발견해 스스로 멈췄습니다. 사용자에게 프린터 화면의 안내를 읽고 해결했는지 물어보세요.")
    return {"state": printer.resume_print(machine), "note": "프린터가 다시 시작했다고 확인했다."}


@mcp.tool(title="Pause printing", annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
async def pause_print(printer_name: PrinterName) -> dict:
    """진행 중인 출력을 잠시 멈춘다. resume_print 로 이어서 출력할 수 있다. 사용자가 멈추라고 하면 다시 묻지 않고 부른다.
    오래 멈춰 두면 출력물이 식어 떨어지거나 멈춘 자리에 줄이 남을 수 있다. 노즐과 베드가 뜨거우니 손을 넣을 때 조심하라고 알린다."""
    return {"state": await run(printer.pause_print, await run(pick, printer_name)), "note": "프린터가 멈췄다고 확인했다."}


@mcp.tool(title="Resume printing", annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
async def resume_print(printer_name: PrinterName, problem_fixed: bool = False) -> dict:
    """멈춰 있는 출력을 이어서 한다. 프린터가 바로 움직이므로 사용자가 다시 시작하라고 했을 때만 부르고, 스스로 판단해 부르지 않는다.
    멈춘 이유는 printer_status 의 paused_by 에 있다. planned_layer 는 층 지정 멈춤, user 는 사람이 멈춘 것이다.
    problem 이면 사용자가 프린터 화면의 문제를 해결했다고 말한 경우에만 problem_fixed=true 로 한다."""
    return await run(resume, await run(pick, printer_name), problem_fixed)


@mcp.tool(title="Stop printing", annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False))
async def stop_print(printer_name: PrinterName) -> dict:
    """진행 중인 출력을 취소한다. 이어서 출력할 수 없다. 잠시 멈추는 것은 pause_print 다. 사용자가 전체 중지를 요청했을 때만 호출한다.
    일부 물체만 실패했으면 cancel_objects 를 쓴다."""
    return {"state": await run(printer.stop_print, await run(pick, printer_name))}


mcp.custom_route("/approve", methods=["GET", "POST"])(login.approve_page)
mcp.custom_route("/upload", methods=["GET", "POST"])(inbox.page)


def make_app():
    return mcp.streamable_http_app(
        json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[PUBLIC_HOST, "127.0.0.1:*", "localhost:*"],
            allowed_origins=["https://claude.ai", "https://chatgpt.com"]))


KNOWN_PATHS = ("/mcp", "/authorize", "/approve", "/token", "/register", "/revoke", "/upload")


class RequestLog:
    """연결 문제를 찾기 위한 접속 기록(data/requests.log). 요청 내용은 남기지 않는다."""

    def __init__(self, app):
        self.app = app
        handler = RotatingFileHandler(config.DATA / "requests.log", maxBytes=500_000, backupCount=1, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        self.log = logging.getLogger("requests")
        self.log.propagate = False
        self.log.setLevel(logging.INFO)
        self.log.addHandler(handler)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        body, status = b"", 0

        async def read():
            nonlocal body
            message = await receive()
            body = (body + message.get("body", b""))[:4000]
            return message

        async def write(message):
            nonlocal status
            status = message.get("status", status)
            await send(message)
        try:
            await self.app(scope, read, write)
        finally:
            called = re.findall(rb'"(?:method|protocolVersion)"\s*:\s*"([\w/.-]+)"', body)
            path = scope["path"]
            self.log.info("%s %s %s %s ua=%r origin=%r", scope["method"], path if path in KNOWN_PATHS or ".well-known" in path
                          else "<other>", status, b" ".join(called).decode(), headers.get("user-agent", "")[:60], headers.get("origin"))
