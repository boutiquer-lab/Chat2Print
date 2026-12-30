"""설정 화면. 이 PC 에서만 열리는 별도 포트이며, 인터넷에 공개되는 MCP 포트와 절대 합치지 않는다."""
import hmac
import ipaddress
import json
import secrets
import time
import urllib.request

import anyio
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

import config
import languages
import monitor
import machines
import printer
from flatten_presets import prepare
from machines import MACHINES

PORT = 8767
KEY_FILE = config.DATA / "settings-key.txt"
PAGE = config.ROOT / "settings.html"


def load_key():
    if not KEY_FILE.exists():
        KEY_FILE.parent.mkdir(exist_ok=True)
        KEY_FILE.write_text(secrets.token_urlsafe(32), encoding="ascii")
    return KEY_FILE.read_text(encoding="ascii").strip()


def make_settings(login, public_host, summarize, port=PORT, cameras=None):
    key, origin, public = load_key(), f"http://127.0.0.1:{port}", {"at": 0.0, "ok": None}

    def same(given):
        return hmac.compare_digest((given or "").encode(), key.encode())

    def guarded(handler):
        async def check(request):
            if request.headers.get("host") != f"127.0.0.1:{port}":  # DNS 를 이용한 우회 접속 차단
                return PlainTextResponse("not found", 404)
            if not same(request.cookies.get("key")) and not same(request.headers.get("x-key")):
                text = "오른쪽 아래 프린터 아이콘을 눌러 여세요."
                return PlainTextResponse(languages.tr(text, languages.wanted(request)), 401)
            if request.method == "POST" and (request.headers.get("origin", origin) != origin
                                             or request.headers.get("content-type") != "application/json"):
                return PlainTextResponse("forbidden", 403)
            try:
                return await handler(request)
            except (ValueError, KeyError, OSError, RuntimeError) as error:
                return JSONResponse({"error": str(error) or type(error).__name__}, 400)
        return check

    async def home(request):
        if request.headers.get("host") == f"127.0.0.1:{port}" and same(request.query_params.get("key")):
            answer = RedirectResponse("/", 303)
            answer.set_cookie("key", key, httponly=True, samesite="strict", max_age=30 * 86400)
            if request.query_params.get("lang") in languages.CODES:  # 트레이 아이콘이 알려준 윈도우 언어
                answer.set_cookie("lang", request.query_params["lang"], samesite="strict", max_age=30 * 86400)
            return answer
        return await guarded(show)(request)

    async def show(_):
        return HTMLResponse(languages.with_translations(PAGE), headers={
            "Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src blob:"})

    def check_public():
        """바깥 주소로 이 서버가 응답하는지. Tailscale 이 꺼졌거나 Funnel 이 닫혔으면 False."""
        try:
            url = f"https://{public_host}/.well-known/oauth-protected-resource/mcp"
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "chat2print-check"}), timeout=6) as r:
                return json.load(r).get("resource") == login.resource
        except (OSError, ValueError):
            return False

    async def state(_):
        if time.time() - public["at"] > 60:
            public["at"] = time.time()
            public["ok"] = await anyio.to_thread.run_sync(check_public)
        settings, printers = config.load(), []
        for machine in list(MACHINES.values()):
            status = monitor.statuses.get(machine.name)
            printers.append({"name": machine.name, "ip": machine.ip, "model": machine.kind, "has_code": machine.code_file.exists(),
                             "problem": monitor.problems.get(machine.name), **({"status": summarize(status)} if status else {})})
        return JSONResponse({"address": login.resource, "public_ok": public["ok"], "requests": login.requests(),
                             "connections": login.connections(), "printers": printers, "events": list(monitor.events),
                             "models": [{"name": name, "tested": model.tested} for name, model in machines.MODELS.items()], "ntfy": settings["ntfy"],
                             "ntfy_topic": monitor.topic() if settings["ntfy"] else None})

    async def disconnect(request):
        login.disconnect((await request.json())["id"])
        return JSONResponse({"ok": True})

    async def switch(request):
        body = await request.json()
        if body["name"] != "ntfy" or not isinstance(body["on"], bool):
            raise ValueError("없는 설정입니다")
        config.save(**{body["name"]: body["on"]})
        return JSONResponse({"ok": True})

    def read_form(body):
        try:
            ip = str(ipaddress.IPv4Address(body["ip"].strip()))
        except ValueError:
            raise ValueError("IP 주소를 다시 확인하세요 (예: 192.168.0.10)") from None
        code = "".join(body.get("code", "").split())
        if not ipaddress.ip_address(ip).is_private:
            raise ValueError("집 네트워크 주소를 입력하세요 (예: 192.168.0.10)")
        if code and not (code.isascii() and code.isalnum()):
            raise ValueError("접속 코드는 영문과 숫자입니다")
        return ip, code

    def why(error):
        """접속 실패 이유를 사용자가 할 일로 바꾼다."""
        silent = isinstance(error, (TimeoutError, ConnectionRefusedError)) and "[" in str(error) or str(error) in ("", "timed out")
        return "응답이 없습니다. 프린터 전원과 IP 주소를 확인하세요" if silent else error

    async def save_printer(request):
        """연결에 성공한 값만 저장한다. 접속 코드는 받기만 하고 다시 보여주지 않는다."""
        body = await request.json()
        machine, (ip, code) = MACHINES[body["name"]], read_form(body)
        old, machine.ip = machine.ip, ip
        try:
            await anyio.to_thread.run_sync(printer.read_status, machine, code or machine.code)
        except Exception as error:
            machine.ip = old
            raise ValueError(f"연결하지 못했습니다: {why(error)}") from error
        machines.save()
        if code:
            machine.code_file.write_text(code, encoding="ascii")
        return JSONResponse({"ok": True})

    def register(name, kind, ip, code):
        name = name.strip() or kind
        if any(name.casefold() == known.casefold() for known in MACHINES):
            raise ValueError("같은 이름의 프린터가 이미 있습니다")
        machine = certificate = None
        try:
            machine, certificate = machines.discover(name, kind, ip)
        except OSError as error:
            raise ValueError(f"연결하지 못했습니다: {why(error)}") from error
        if any(machine.serial == known.serial for known in MACHINES.values()):
            raise ValueError("이미 등록된 프린터입니다")
        machine.files.mkdir(parents=True, exist_ok=True)
        machine.cert_file.write_bytes(certificate)
        try:
            printer.read_status(machine, code)
            prepare(kind)
        except Exception as error:
            machine.cert_file.unlink()
            raise ValueError(f"연결하지 못했습니다: {why(error)}") from error
        machine.code_file.write_text(code, encoding="ascii")
        MACHINES[name] = machine
        machines.save()
        monitor.follow(machine)

    async def add_printer(request):
        body = await request.json()
        ip, code = read_form(body)
        if not code:
            raise ValueError("접속 코드를 입력하세요")
        await anyio.to_thread.run_sync(register, body["name"], body["model"], ip, code)
        return JSONResponse({"ok": True})

    async def remove_printer(request):
        """등록만 지운다. 프린터와 만든 모델은 그대로다."""
        machine = MACHINES.pop((await request.json())["name"])
        machines.save()
        if cameras is not None:
            cameras.pop(machine.name, None)
        for path in (machine.code_file, machine.cert_file, machine.state_file):
            path.unlink(missing_ok=True)
        return JSONResponse({"ok": True})

    async def frame(request):
        """카메라의 다음 사진. AI 앱의 실시간 화면과 같은 연결을 함께 쓴다."""
        camera, after = cameras[request.query_params["name"]], int(request.query_params.get("after", 0))
        stamp, photo, _ = await anyio.to_thread.run_sync(camera.next, after)
        return Response(photo, media_type="image/jpeg", headers={"X-Stamp": str(stamp), "Cache-Control": "no-store"})

    async def stop(request):
        machine = MACHINES[(await request.json())["name"]]
        return JSONResponse({"ok": True, "state": await anyio.to_thread.run_sync(printer.stop_print, machine)})

    return Starlette(routes=[
        Route("/api/frame", guarded(frame)), Route("/api/stop", guarded(stop), methods=["POST"]),
        Route("/", home), Route("/api/state", guarded(state)),
        Route("/api/disconnect", guarded(disconnect), methods=["POST"]), Route("/api/switch", guarded(switch), methods=["POST"]),
        Route("/api/printer", guarded(save_printer), methods=["POST"]), Route("/api/add", guarded(add_printer), methods=["POST"]),
        Route("/api/remove", guarded(remove_printer), methods=["POST"])])
