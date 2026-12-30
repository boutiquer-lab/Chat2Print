"""사용자가 가진 3D 파일(STL, 3MF, OBJ)을 받아 원본 그대로 쓴다.

받는 길은 두 가지다: AI 가 만들어 준 일회용 링크로 올리기, ChatGPT 가 넘겨준 첨부파일 주소에서 내려받기.
링크는 로그인한 AI 만 만들 수 있고 15분 뒤나 한 번 쓴 뒤에는 닫힌다.
"""
import html
import io
import ipaddress
import json
import logging
import re
import secrets
import socket
import time
import urllib.parse
import urllib.request
import zipfile

import anyio
import numpy as np
import trimesh
from starlette.responses import HTMLResponse, JSONResponse

import languages

MAX_BYTES = 100_000_000
MAX_UNPACKED = 600_000_000
MAX_TRIANGLES = 2_000_000
LINK_SECONDS = 15 * 60
KEEP_DAYS = 7
log = logging.getLogger("importer")


def identify(data):
    """이름이 아니라 내용으로 형식을 알아낸다."""
    if data[:4] == b"PK\x03\x04":
        return "3mf"
    if len(data) >= 84 and len(data) == 84 + 50 * int.from_bytes(data[80:84], "little"):
        return "stl"
    head = data[:4000].decode("utf-8", "replace")
    if head.lstrip().startswith("solid") and "facet" in head:
        return "stl_ascii"
    if re.search(r"^v\s+-?[\d.]", head, re.M):
        return "obj"
    raise ValueError("STL, 3MF, OBJ 파일만 쓸 수 있습니다. STEP 같은 설계 파일은 STL 로 내보내서 올리세요.")


def read_mesh(data):
    kind = identify(data)
    if kind == "3mf":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
                raise ValueError("파일의 압축을 풀면 너무 큽니다")
    try:
        loaded = trimesh.load(io.BytesIO(data), file_type=kind)
        mesh = loaded.to_mesh() if isinstance(loaded, trimesh.Scene) else loaded
    except Exception as error:
        raise ValueError(f"파일을 읽지 못했습니다. 손상되지 않았는지 확인하세요 ({type(error).__name__})") from error
    if not isinstance(mesh, trimesh.Trimesh) or not len(mesh.faces) or not np.isfinite(mesh.vertices).all():
        raise ValueError("파일 안에 3D 모델이 없습니다. 슬라이싱만 된 파일이면 원본 STL 이나 3MF 를 올리세요.")
    if len(mesh.faces) > MAX_TRIANGLES:
        raise ValueError(f"모델이 너무 세밀합니다 (삼각형 {len(mesh.faces):,}개, 최대 {MAX_TRIANGLES:,}개)")
    return mesh


def place(mesh, scale, rotate):
    """배율과 회전(X, Y, Z 순서, 도)을 적용하고 바닥(Z=0)에 놓는다."""
    mesh = mesh.copy()
    mesh.apply_scale(scale)
    if any(rotate):
        mesh.apply_transform(trimesh.transformations.euler_matrix(*np.radians(rotate), "sxyz"))
    low, high = mesh.bounds
    mesh.apply_translation([-(low[0] + high[0]) / 2, -(low[1] + high[1]) / 2, -low[2]])
    return mesh


class Inbox:
    """받은 파일 보관함. folder 는 호출할 때마다 물어본다(시험에서 폴더가 바뀐다)."""

    def __init__(self, folder, public_url):
        self.folder, self.public_url, self.links = folder, public_url, {}

    def path(self, file_id):
        if not re.fullmatch(r"[0-9a-f]{16}", file_id):
            raise ValueError("없는 file_id 입니다")
        return self.folder() / f"{file_id}.bin"

    def store(self, file_id, data, name):
        mesh = read_mesh(data)  # 읽히는 파일만 보관한다
        folder = self.folder()
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.iterdir():
            if time.time() - old.stat().st_mtime > KEEP_DAYS * 86400:
                old.unlink(missing_ok=True)
        name = re.sub(r"[\x00-\x1f<>\"\\/]", "", name or "")[:120] or "이름 없는 파일"
        info = {"file_id": file_id, "file_name": name, "size_mm": [round(float(v), 2) for v in mesh.extents],
                "triangles": len(mesh.faces), "watertight": bool(mesh.is_watertight)}
        self.path(file_id).write_bytes(data)
        self.path(file_id).with_suffix(".json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
        return info

    def get(self, file_id):
        path = self.path(file_id)
        if not path.exists():
            if any(link["file_id"] == file_id for link in self.links.values()):
                raise ValueError("아직 파일이 올라오지 않았습니다. 사용자가 링크에서 올리기를 마쳤는지 확인하세요.")
            raise ValueError("없는 파일입니다. get_upload_link 로 새 링크를 만드세요.")
        return read_mesh(path.read_bytes()), json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))

    # --- 링크로 올리기 ---
    def new_link(self):
        now = time.time()
        self.links = {t: v for t, v in self.links.items() if v["expires"] > now}
        if len(self.links) >= 20:
            self.links.pop(next(iter(self.links)))
        ticket, file_id = secrets.token_urlsafe(24), secrets.token_hex(8)
        self.links[ticket] = {"file_id": file_id, "expires": now + LINK_SECONDS, "busy": False}
        return {"url": f"{self.public_url}/upload?ticket={ticket}", "file_id": file_id, "valid_minutes": LINK_SECONDS // 60}

    async def page(self, request):
        language = languages.wanted(request)

        def refuse(text, status):
            return JSONResponse({"error": languages.tr(text, language)}, status)
        link = self.links.get(request.query_params.get("ticket", ""))
        if not link or link["expires"] < time.time():
            text = "링크가 끝났습니다. 채팅에서 새 링크를 달라고 하세요."
            return refuse(text, 410) if request.method == "POST" else show(text, 410, language)
        if request.method == "GET":
            return show(language=language)
        if link["busy"]:
            return refuse("이미 올리는 중입니다", 409)
        link["busy"] = True
        try:
            data = bytearray()
            async for chunk in request.stream():
                data += chunk
                if len(data) > MAX_BYTES:
                    return refuse(f"파일이 너무 큽니다 (최대 {MAX_BYTES // 1_000_000}MB)", 413)
            info = await anyio.to_thread.run_sync(self.store, link["file_id"], bytes(data), request.query_params.get("name"))
            self.links.pop(request.query_params["ticket"], None)
            return JSONResponse(info)
        except ValueError as error:
            return refuse(str(error), 400)
        finally:
            link["busy"] = False

    # --- 첨부파일 내려받기 ---
    def download(self, url, name):
        check_public(url)
        log.info("첨부파일 주소: %s", urllib.parse.urlsplit(url).hostname)
        opener = urllib.request.build_opener(PublicOnly)
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "chat2print"}), timeout=60) as reply:
            data = reply.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError(f"파일이 너무 큽니다 (최대 {MAX_BYTES // 1_000_000}MB)")
        return self.store(secrets.token_hex(8), data, name)


def check_public(url):
    """집 안 네트워크나 이 PC 를 가리키는 주소는 거부한다."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("https 주소만 받을 수 있습니다")
    try:
        found = {item[4][0] for item in socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)}
    except OSError as error:
        raise ValueError("첨부파일 주소를 찾지 못했습니다") from error
    if not found or not all(ipaddress.ip_address(ip).is_global for ip in found):
        raise ValueError("허용되지 않는 주소입니다")


class PublicOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


FORM = """<label id="pick">파일 고르기<input id="file" type="file"></label><p id="say" role="status">STL, 3MF, OBJ 파일 (최대 100MB)</p><progress id="bar" max="1" hidden></progress>
<script>const $=i=>document.getElementById(i);$("file").onchange=()=>{const f=$("file").files[0];if(!f)return;
if(f.size>1e8){$("say").textContent="파일이 너무 큽니다 (최대 100MB)";return}
const x=new XMLHttpRequest();x.open("POST",location.pathname+location.search+"&name="+encodeURIComponent(f.name));$("pick").hidden=true;$("bar").hidden=false;$("say").textContent=f.name+" 올리는 중…";
x.upload.onprogress=e=>{$("bar").value=e.loaded/e.total;if(e.loaded===e.total)$("say").textContent="파일을 확인하는 중…"};
const fail=t=>{$("say").textContent=t;$("bar").hidden=true;$("pick").hidden=false;$("file").value=""};
x.onload=()=>{let r={};try{r=JSON.parse(x.responseText)}catch{}if(x.status!==200)return fail(r.error||"올리지 못했습니다. 다시 해보세요.");
$("bar").hidden=true;document.querySelector("h1").textContent="다 올렸습니다";$("say").textContent=r.file_name+" · "+r.size_mm.map(v=>Math.round(v*10)/10).join(" × ")+"mm. 채팅으로 돌아가 “올렸어요”라고 하세요."};
x.onerror=()=>fail("연결이 끊겼습니다. 다시 해보세요.");x.send(f)};</script>"""


def show(error="", status=200, language="ko"):
    body = languages.translate_html(f"<p>{html.escape(error)}</p>" if error else FORM, language)
    title = languages.tr("3D 파일 올리기", language)
    return HTMLResponse(f"""<!DOCTYPE html><html lang="{language}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title><style>
:root{{color-scheme:light dark}}body{{font:17px/1.6 system-ui,sans-serif;max-width:26rem;margin:12vh auto 0;padding:0 20px}}h1{{font-size:1.5rem;margin:0 0 1.25rem}}
label{{display:flex;align-items:center;justify-content:center;min-height:56px;border-radius:8px;background:#1f6f54;color:#fff;font-weight:600;cursor:pointer;position:relative}}
label:focus-within{{outline:3px solid #5aa9ff;outline-offset:2px}}input{{position:absolute;inset:0;opacity:0;width:100%;cursor:pointer}}
progress{{width:100%;height:12px;accent-color:#1f6f54}}[hidden]{{display:none!important}}p{{overflow-wrap:anywhere}}</style></head>
<body><h1>{title}</h1>{body}</body></html>""", status, {
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"})
