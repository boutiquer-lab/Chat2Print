"""Claude, ChatGPT 가 연결할 때의 로그인(OAuth). 승인하려면 설정 화면에 뜨는 6자리 코드를 입력해야 한다.

토큰은 해시만 data/auth.json 에 저장하므로 서비스를 다시 켜도 연결이 유지되고, 파일이 새어도 토큰은 알 수 없다.
"""
import hashlib
import hmac
import html
import secrets
import time
from functools import partial
from urllib.parse import urlparse

from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizeError, RefreshToken, RegistrationError,
                                      TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.responses import HTMLResponse, RedirectResponse

import config
import languages

SCOPE = "printers"
ACCESS_SECONDS, REFRESH_SECONDS = 3600, 180 * 86400
PENDING_SECONDS, CODE_SECONDS, MAX_TRIES, MAX_PENDING = 600, 120, 5, 10
MAX_FAILURES_PER_HOUR = 20
AI_HOSTS = ("claude.ai", "claude.com", "chatgpt.com")  # 승인 결과를 받을 수 있는 곳
LOCAL_HOSTS = ("localhost", "127.0.0.1")               # Claude Code 처럼 이 PC 에서 도는 앱


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def allowed_redirect(uri):
    parts = urlparse(str(uri))
    return (parts.scheme == "https" and parts.hostname in AI_HOSTS) or (parts.scheme == "http" and parts.hostname in LOCAL_HOSTS)


class Login:
    def __init__(self, issuer, path=None):
        self.issuer, self.resource = issuer.rstrip("/"), issuer.rstrip("/") + "/mcp"
        self.path = path or config.DATA / "auth.json"
        self.data = config.read_json(self.path, {"clients": {}, "grants": {}, "access": {}})
        self.pending, self.codes, self.failures = {}, {}, []

    def save(self):
        now = time.time()
        with config.lock:
            data = self.data
            data["grants"] = {k: g for k, g in data["grants"].items() if g["expires"] > now}
            data["access"] = {k: a for k, a in data["access"].items() if a["expires"] > now and a["grant"] in data["grants"]}
            used = {g["client_id"] for g in data["grants"].values()} | {p["client"].client_id for p in self.pending.values()}
            data["clients"] = {k: c for k, c in data["clients"].items() if k in used or c["client_id_issued_at"] > now - 7 * 86400}
            config.write_json(self.path, data)

    # --- 앱 등록 ---
    async def get_client(self, client_id):
        saved = self.data["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(saved) if saved else None

    async def register_client(self, client_info):
        if not client_info.redirect_uris or not all(allowed_redirect(u) for u in client_info.redirect_uris):
            raise RegistrationError("invalid_redirect_uri", "Claude 와 ChatGPT 만 연결할 수 있습니다")
        if len(self.data["clients"]) >= 200:
            raise RegistrationError("invalid_client_metadata", "등록 요청이 너무 많습니다")
        client_info.scope = SCOPE
        self.data["clients"][client_info.client_id] = client_info.model_dump(mode="json", exclude_none=True)
        self.save()

    # --- 승인 화면 ---
    def drop_expired(self):
        now = time.time()
        self.pending = {k: p for k, p in self.pending.items() if p["expires"] > now and p["tries"] < MAX_TRIES}
        self.failures = [t for t in self.failures if t > now - 3600]

    async def authorize(self, client, params):
        self.drop_expired()
        if not allowed_redirect(params.redirect_uri):
            raise AuthorizeError("invalid_request", "허용되지 않은 주소입니다")
        if params.resource and params.resource.rstrip("/") not in (self.resource, self.issuer):
            raise AuthorizeError("invalid_target", "이 서버의 주소가 아닙니다")
        if len(self.pending) >= MAX_PENDING:
            raise AuthorizeError("temporarily_unavailable", "승인 대기가 너무 많습니다. 10분 뒤 다시 하세요")
        ticket = secrets.token_urlsafe(24)
        self.pending[ticket] = {"client": client, "params": params, "code": f"{secrets.randbelow(1_000_000):06d}", "tries": 0,
                                "name": self.app_name(client, params), "expires": time.time() + PENDING_SECONDS}
        return f"{self.issuer}/approve?ticket={ticket}"

    @staticmethod
    def app_name(client, params):
        """앱이 스스로 밝힌 이름은 속일 수 있으므로 결과를 받을 주소를 기준으로 한다."""
        host = urlparse(str(params.redirect_uri)).hostname
        return {"claude.ai": "Claude", "claude.com": "Claude", "chatgpt.com": "ChatGPT"}.get(host, "이 PC 의 앱")

    async def approve_page(self, request):
        self.drop_expired()
        language = languages.wanted(request)
        show = partial(page, language=language)
        ticket = request.query_params.get("ticket", "")
        waiting = self.pending.get(ticket)
        if not waiting:
            return show("요청이 만료됐습니다", "Claude 나 ChatGPT 에서 연결을 다시 눌러 주세요.", status=400)
        message = ""
        if request.method == "POST":
            form = await request.form()
            if form.get("action") == "deny":
                del self.pending[ticket]
                return self.back(waiting, error="access_denied")
            if len(self.failures) >= MAX_FAILURES_PER_HOUR:
                return show("잠시 막혔습니다", "틀린 코드가 너무 많았습니다. 1시간 뒤 다시 하세요.", status=429)
            if hmac.compare_digest("".join(str(form.get("code", "")).split()).encode(), waiting["code"].encode()):
                del self.pending[ticket]
                return self.back(waiting, code=self.issue_code(waiting))
            waiting["tries"] += 1
            self.failures.append(time.time())
            if waiting["tries"] >= MAX_TRIES:
                del self.pending[ticket]
                return show("코드가 여러 번 틀렸습니다", "Claude 나 ChatGPT 에서 연결을 다시 눌러 주세요.", status=400)
            message = f"코드가 다릅니다. {MAX_TRIES - waiting['tries']}번 더 입력할 수 있습니다."
        return show(f"{waiting['name']} 연결", "연결하면 이 AI 가 프린터 상태와 카메라를 보고, 출력을 시작하고 멈출 수 있습니다.", FORM.replace(
            "MESSAGE", html.escape(languages.tr(message, language))))

    def issue_code(self, waiting):
        client, params, code = waiting["client"], waiting["params"], secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code, scopes=[SCOPE], expires_at=time.time() + CODE_SECONDS, client_id=client.client_id,
            code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, resource=self.resource, subject=waiting["name"])
        return code

    def back(self, waiting, **result):
        params = waiting["params"]
        url = construct_redirect_uri(str(params.redirect_uri), state=params.state, iss=self.issuer, **result)
        return RedirectResponse(url, 303, {"Cache-Control": "no-store"})

    # --- 토큰 ---
    async def load_authorization_code(self, client, authorization_code):
        code = self.codes.get(authorization_code)
        return code if code and code.client_id == client.client_id and code.expires_at > time.time() else None

    async def exchange_authorization_code(self, client, authorization_code):
        if not self.codes.pop(authorization_code.code, None):
            raise TokenError("invalid_grant", "이미 쓴 코드입니다")
        now, grant = time.time(), secrets.token_hex(8)
        self.data["grants"][grant] = {"client_id": client.client_id, "name": authorization_code.subject, "created": now, "used": now,
                                      "refresh": "", "old_refresh": "", "old_until": 0, "expires": now + REFRESH_SECONDS}
        return self.issue_tokens(grant)

    def issue_tokens(self, grant_id):
        grant, access, refresh, now = self.data["grants"][grant_id], secrets.token_urlsafe(32), secrets.token_urlsafe(32), time.time()
        # 응답이 중간에 사라져도 연결이 끊기지 않게 직전 갱신 토큰을 잠깐 더 받아준다
        grant.update(old_refresh=grant["refresh"], old_until=now + 60, refresh=digest(refresh), used=now, expires=now + REFRESH_SECONDS)
        self.data["access"][digest(access)] = {"grant": grant_id, "expires": now + ACCESS_SECONDS}
        self.save()
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_SECONDS, refresh_token=refresh, scope=SCOPE)

    def find_refresh(self, token):
        key, now = digest(token), time.time()
        return next((k for k, g in self.data["grants"].items() if g["expires"] > now
                     and (g["refresh"] == key or (g["old_refresh"] == key and g["old_until"] > now))), None)

    async def load_refresh_token(self, client, refresh_token):
        grant = self.find_refresh(refresh_token)
        if not grant or self.data["grants"][grant]["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=client.client_id, scopes=[SCOPE], resource=self.resource)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        grant = self.find_refresh(refresh_token.token)
        if not grant:
            raise TokenError("invalid_grant", "연결이 해제됐습니다")
        return self.issue_tokens(grant)

    async def load_access_token(self, token):
        saved = self.data["access"].get(digest(token))
        grant = self.data["grants"].get(saved["grant"]) if saved else None
        if not grant or saved["expires"] < time.time():
            return None
        if grant["used"] < time.time() - 300:
            grant["used"] = time.time()
            self.save()
        return AccessToken(token=token, client_id=grant["client_id"], scopes=[SCOPE], expires_at=int(saved["expires"]), resource=self.resource)

    async def revoke_token(self, token):
        saved = self.data["access"].get(digest(token.token))
        self.disconnect(saved["grant"] if saved else self.find_refresh(token.token))

    # --- 설정 화면용 ---
    def disconnect(self, grant):
        self.data["grants"].pop(grant, None)
        self.save()

    def connections(self):
        return [{"id": k, "name": g["name"], "created": g["created"], "used": g["used"]} for k, g in self.data["grants"].items()]

    def requests(self):
        self.drop_expired()
        return [{"name": p["name"], "code": p["code"], "expires": p["expires"]} for p in self.pending.values()]


FORM = """<form method="post"><label for="code">프린터 PC 의 설정 화면에 나온 6자리 코드</label>
<input id="code" name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="7" required autofocus>
<p class="error" role="alert">MESSAGE</p><button name="action" value="allow">연결</button>
<button name="action" value="deny" class="plain" formnovalidate>취소</button></form>"""


def page(title, text, form="", status=200, language="ko"):
    title, text, form = languages.tr(title, language), languages.tr(text, language), languages.translate_html(form, language)
    return HTMLResponse(f"""<!DOCTYPE html><html lang="{language}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title><style>
:root{{color-scheme:light dark}}body{{font:17px/1.6 system-ui,sans-serif;max-width:26rem;margin:12vh auto 0;padding:0 20px}}
h1{{font-size:1.5rem;margin:0 0 .5rem}}label{{display:block;margin:1.75rem 0 .5rem;font-weight:600}}
input{{width:100%;box-sizing:border-box;font:600 1.75rem/1 ui-monospace,monospace;letter-spacing:.25em;padding:14px;border:2px solid GrayText;border-radius:8px}}
button{{width:100%;min-height:50px;margin-top:10px;font:inherit;font-weight:600;border:0;border-radius:8px;background:#1f6f54;color:#fff}}
.plain{{background:none;color:inherit}}.error{{color:#d0342c;min-height:1.6em;margin:.5rem 0 0}}</style></head>
<body><h1>{html.escape(title)}</h1><p>{html.escape(text)}</p>{form}</body></html>""", status, {
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"})
