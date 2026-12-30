"""AI 로그인과 설정 화면 시험. 실제 연결 정보(data/)와 프린터는 건드리지 않는다."""
import base64
import hashlib
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

import support  # noqa: F401  가장 먼저: 실제 설정을 쓰지 않게 한다

import httpx2 as httpx
import uvicorn

import config
import machines
import mcp_server
import monitor
import settings_app
from auth import Login
from machines import MACHINES
from test_printer import READY

CLAUDE = "https://claude.ai/api/mcp/auth_callback"
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
HEADERS = {"Accept": "application/json, text/event-stream"}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(app, port):
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    return server


class LoginTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        config.save()
        cls.patches = [mock.patch.object(config, "DATA", Path(cls.folder.name)),
                       mock.patch.object(settings_app, "KEY_FILE", Path(cls.folder.name) / "key.txt")]
        for patch in cls.patches:
            patch.start()
        cls.login = mcp_server.login
        cls.login.path, cls.login.data = Path(cls.folder.name) / "auth.json", {"clients": {}, "grants": {}, "access": {}}
        port, cls.settings_port, cls.cameras = free_port(), free_port(), {"P1S": mock.Mock()}
        cls.servers = [serve(mcp_server.make_app(), port),
                       serve(settings_app.make_settings(cls.login, "localhost", mcp_server.summarize_status, cls.settings_port, cls.cameras), cls.settings_port)]
        cls.web = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20)
        cls.ui = f"http://127.0.0.1:{cls.settings_port}"

    @classmethod
    def tearDownClass(cls):
        cls.web.close()
        for server in cls.servers:
            server.should_exit = True
        for patch in cls.patches:
            patch.stop()
        cls.folder.cleanup()

    def setUp(self):
        self.login.pending, self.login.failures = {}, []

    def begin(self, redirect=CLAUDE, resource=None):
        client = self.web.post("/register", json={"client_name": "x", "redirect_uris": [redirect], "token_endpoint_auth_method": "none",
                                                  "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})
        self.assertEqual(client.status_code, 201, client.text)
        verifier = "v" * 60
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        client_id = client.json()["client_id"]
        answer = self.web.get("/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": redirect, "state": "s1",
                                                    "code_challenge": challenge, "code_challenge_method": "S256", "scope": "printers",
                                                    "resource": resource or self.login.resource})
        self.assertEqual(answer.status_code, 302, answer.text)
        return client_id, verifier, answer.headers["location"].replace(self.login.issuer, "")

    def token(self, **form):
        return self.web.post("/token", data=form)

    def connect(self):
        client_id, verifier, approve = self.begin()
        self.assertIn("Claude 연결", self.web.get(approve).text)
        done = self.web.post(approve, data={"code": self.login.requests()[0]["code"], "action": "allow"})
        self.assertEqual(done.status_code, 303)
        self.assertTrue(done.headers["location"].startswith(CLAUDE + "?"))
        query = parse_qs(urlparse(done.headers["location"]).query)
        self.assertEqual((query["state"], query["iss"]), (["s1"], [self.login.issuer]))
        form = {"grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": CLAUDE, "client_id": client_id}
        self.assertEqual(self.token(**form, code_verifier="w" * 60).status_code, 400)  # PKCE 가 틀리면 거부
        granted = self.token(**form, code_verifier=verifier)
        self.assertEqual(granted.status_code, 200, granted.text)
        self.assertEqual(self.token(**form, code_verifier=verifier).status_code, 400)  # 코드는 한 번만
        return client_id, granted.json()

    def ask(self, token=None, path="/mcp"):
        return self.web.post(path, json=LIST, headers={**HEADERS, **({"Authorization": f"Bearer {token}"} if token else {})})

    def test_full_login_restart_and_disconnect(self):
        refused = self.ask()
        self.assertEqual(refused.status_code, 401)
        self.assertIn("/.well-known/oauth-protected-resource/mcp", refused.headers["www-authenticate"])
        self.assertEqual(self.web.get("/.well-known/oauth-protected-resource/mcp").json()["resource"], self.login.resource)
        metadata = self.web.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual((metadata["issuer"], metadata["code_challenge_methods_supported"]), (self.login.issuer, ["S256"]))
        self.assertEqual(self.ask("wrong").status_code, 401)

        client_id, tokens = self.connect()
        self.assertEqual(self.ask(tokens["access_token"]).status_code, 200)
        self.assertNotIn(tokens["access_token"], self.login.path.read_text(encoding="utf-8"))
        self.assertNotIn(tokens["refresh_token"], self.login.path.read_text(encoding="utf-8"))

        self.login.data = Login("https://x", self.login.path).data  # 서비스를 다시 켠 것처럼 파일에서 읽는다
        self.assertEqual(self.ask(tokens["access_token"]).status_code, 200)
        renew = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id}
        renewed = self.token(**renew)
        self.assertEqual(renewed.status_code, 200, renewed.text)
        grant = next(iter(self.login.data["grants"].values()))
        grant["old_until"] = 0  # 유예 시간이 지나면 예전 갱신 토큰은 거부
        self.assertEqual(self.token(**renew).json()["error"], "invalid_grant")
        access = renewed.json()["access_token"]
        self.assertEqual(self.ask(access).status_code, 200)
        self.login.disconnect(self.login.connections()[0]["id"])
        self.assertEqual(self.ask(access).status_code, 401)
        self.assertEqual(self.token(**{**renew, "refresh_token": renewed.json()["refresh_token"]}).status_code, 400)

    def test_wrong_codes_and_bad_redirects(self):
        _, _, approve = self.begin()
        wrong = "000000" if self.login.requests()[0]["code"] != "000000" else "111111"
        replies = [self.web.post(approve, data={"code": wrong, "action": "allow"}).status_code for _ in range(5)]
        self.assertEqual(replies, [200, 200, 200, 200, 400])
        self.assertEqual(self.login.requests(), [])
        self.assertEqual(self.web.get(approve).status_code, 400)
        self.login.failures = [time.time()] * 20  # 요청을 새로 만들어 가며 맞히려는 시도도 막는다
        _, _, approve = self.begin()
        self.assertEqual(self.web.post(approve, data={"code": self.login.requests()[0]["code"], "action": "allow"}).status_code, 429)
        for bad in ("https://evil.example/cb", "http://claude.ai/cb", "https://claude.ai.evil.example/cb", "javascript:alert(1)"):
            reply = self.web.post("/register", json={"redirect_uris": [bad], "grant_types": ["authorization_code", "refresh_token"]})
            self.assertEqual(reply.status_code, 400, bad)
        self.login.failures = []
        _, _, approve = self.begin()
        denied = self.web.post(approve, data={"action": "deny"})
        self.assertIn("error=access_denied", denied.headers["location"])

    def test_camera_and_stop_buttons(self):
        for path in ("/api/frame?name=P1S", "/api/stop"):
            self.assertEqual(self.web.get(path).status_code, 404)  # 공개 포트에는 없다
        with httpx.Client(base_url=self.ui, timeout=20) as ui:
            self.assertEqual(ui.get("/api/frame?name=P1S").status_code, 401)
            self.assertEqual(ui.post("/api/stop", json={"name": "P1S"}).status_code, 401)
            ui.headers["X-Key"] = settings_app.load_key()
            self.cameras["P1S"].next.side_effect = [(77, b"jpeg", {}), ConnectionError("꺼져 있음")]
            photo = ui.get("/api/frame?name=P1S&after=5")
            self.assertEqual((photo.content, photo.headers["x-stamp"]), (b"jpeg", "77"))
            self.cameras["P1S"].next.assert_called_with(5)
            self.assertIn("꺼져 있음", ui.get("/api/frame?name=P1S").json()["error"])
            with mock.patch.object(settings_app.printer, "stop_print", side_effect=["FAILED", RuntimeError("진행 중인 출력이 없습니다")]) as stop:
                self.assertEqual(ui.post("/api/stop", json={"name": "P1S"}).status_code, 200)
                self.assertIs(stop.call_args.args[0], MACHINES["P1S"])
                self.assertIn("없습니다", ui.post("/api/stop", json={"name": "P1S"}).json()["error"])
                self.assertEqual(ui.post("/api/stop", json={"name": "P1S"}, headers={"Origin": "https://evil.example"}).status_code, 403)
                self.assertEqual(stop.call_count, 2)

    def test_settings_screen(self):
        self.assertEqual(self.web.get("/api/state").status_code, 404)  # 공개 포트에는 설정 화면이 없다
        key = settings_app.load_key()
        with httpx.Client(base_url=self.ui, timeout=20) as ui:
            self.assertEqual(ui.get("/").status_code, 401)
            self.assertEqual(ui.get("/api/state").status_code, 401)
            self.assertEqual(ui.get("/?key=wrong").status_code, 401)
            self.assertEqual(ui.get(f"/?key={key}").status_code, 303)
            self.assertIn("프린터 설정", ui.get("/").text)
            self.assertEqual(ui.get("/", headers={"Host": "evil.example"}).status_code, 404)
            self.begin()
            with mock.patch.dict(monitor.statuses, {"P1S": READY}):
                state = ui.get("/api/state").json()
            self.assertEqual((state["requests"][0]["name"], len(state["requests"][0]["code"])), ("Claude", 6))
            self.assertEqual(state["printers"][1]["status"]["state"], "IDLE")
            self.assertEqual(ui.post("/api/switch", json={"name": "ntfy", "on": True}, headers={"Origin": "https://evil.example"}).status_code, 403)
            self.assertEqual(ui.post("/api/switch", content="{}", headers={"Content-Type": "text/plain"}).status_code, 403)
            self.assertEqual(ui.post("/api/switch", json={"name": "public_host", "on": True}).status_code, 400)

            machine = MACHINES["P1S"]
            old_ip, code_file = machine.ip, Path(self.folder.name) / "code"
            code_file.write_text("old", encoding="ascii")
            with mock.patch.object(type(machine), "code_file", code_file):
                with mock.patch.object(settings_app.printer, "read_status", side_effect=TimeoutError("응답 없음")):
                    reply = ui.post("/api/printer", json={"name": "P1S", "ip": "192.168.0.9", "code": "abcd1234"})
                self.assertIn("응답 없음", reply.json()["error"])
                self.assertEqual((machine.ip, code_file.read_text()), (old_ip, "old"))
                for ip in ("8.8.8.8", "x"):
                    self.assertEqual(ui.post("/api/printer", json={"name": "P1S", "ip": ip}).status_code, 400)
                with mock.patch.object(settings_app.printer, "read_status", return_value=READY):
                    self.assertEqual(ui.post("/api/printer", json={"name": "P1S", "ip": "192.168.0.9", "code": "abcd1234"}).status_code, 200)
                self.assertEqual((machine.ip, code_file.read_text(), config.load()["printers"]["P1S"]["ip"]), ("192.168.0.9", "abcd1234", "192.168.0.9"))
                self.assertNotIn("abcd1234", json.dumps(ui.get("/api/state").json()))
            machine.ip = old_ip

    def test_add_and_remove_printer(self):
        serial, form = "TEST00000NEW", {"name": "", "model": "P1S", "ip": "192.168.0.50", "code": "abcd1234"}
        new = lambda name, kind, ip: (machines.Machine(name, kind, ip, serial), b"certificate")
        files = config.DATA / "printers"
        with httpx.Client(base_url=self.ui, timeout=20, headers={"X-Key": settings_app.load_key()}) as ui, \
                mock.patch.object(settings_app, "prepare"), mock.patch.object(monitor, "follow") as follow, \
                mock.patch.object(machines, "discover", side_effect=new), mock.patch.dict(MACHINES):
            add = lambda **changes: ui.post("/api/add", json={**form, **changes})
            self.assertIn("이미 있습니다", add().json()["error"])      # 이름을 비우면 기종 이름
            self.assertIn("접속 코드", add(name="둘째", code="").json()["error"])
            self.assertEqual(add(name="둘째", ip="8.8.8.8").status_code, 400)
            with mock.patch.object(settings_app.printer, "read_status", side_effect=PermissionError("프린터가 접속을 거부했습니다 (x)")):
                self.assertIn("거부", add(name="둘째").json()["error"])
            self.assertEqual(list(files.glob("*")) if files.exists() else [], [])  # 실패하면 아무것도 남기지 않는다
            self.assertNotIn("둘째", MACHINES)
            with mock.patch.object(settings_app.printer, "read_status", return_value=READY):
                self.assertEqual(add(name="둘째").status_code, 200)
                self.assertIn("이미 등록된", add(name="셋째").json()["error"])
            follow.assert_called_once()
            self.assertEqual(config.load()["printers"]["둘째"], {"model": "P1S", "ip": "192.168.0.50", "serial": serial})
            self.assertEqual((files / f"{serial}.code").read_text(), "abcd1234")
            self.assertNotIn("abcd1234", ui.get("/api/state").text)
            self.assertEqual(ui.post("/api/remove", json={"name": "둘째"}).status_code, 200)
            self.assertNotIn("둘째", config.load()["printers"])
            self.assertEqual(list(files.glob("*")), [])
        self.assertEqual(self.web.post("/api/add", json=form).status_code, 404)  # 공개 포트에는 없다

    def test_discover_rejects_other_devices(self):
        """Bambu 프린터가 아닌 기기에는 접속 코드를 보내기 전에 멈춘다."""
        for name, kind in (("../x", "P1S"), ("x" * 30, "P1S"), ("ok", "X9")):
            with self.assertRaises(ValueError):
                machines.discover(name, kind, "192.0.2.1")


if __name__ == "__main__":
    unittest.main()
