"""오른쪽 아래 아이콘. 초록=정상, 노랑=출력 중, 빨강=확인 필요. 누르면 설정 화면이 열린다."""
import json
import threading
import time
import urllib.request
import webbrowser

import pystray
import win32api
import win32clipboard
import win32event
import winerror
from PIL import Image, ImageDraw

import config
from languages import system_language, tr

URL = "http://127.0.0.1:8767"
LANGUAGE = system_language()
COLORS = {"ok": "#2fa37a", "busy": "#e0a100", "bad": "#d0432c"}


def t(text):
    return tr(text, LANGUAGE)


def key():
    return (config.DATA / "settings-key.txt").read_text(encoding="ascii").strip()


def picture(color):
    """노즐에서 층이 쌓이는 모양."""
    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((2, 2, 62, 62), 14, fill=COLORS[color])
    draw.polygon(((20, 10), (44, 10), (44, 22), (35, 32), (29, 32), (20, 22)), fill="white")
    for y, inset in ((38, 20), (47, 14)):
        draw.rounded_rectangle((inset, y, 64 - inset, y + 6), 3, fill="white")
    return image


def fetch():
    with urllib.request.urlopen(urllib.request.Request(URL + "/api/state", headers={"X-Key": key()}), timeout=10) as reply:
        return json.load(reply)


def describe(state):
    """(색, 마우스를 올렸을 때 글)"""
    lines, color = [], "ok"
    for p in state["printers"]:
        status = p.get("status")
        if not status:
            lines.append(t(f"{p['name']}: 연결 안 됨"))
        elif status["state"] in ("RUNNING", "PREPARE"):
            lines.append(t(f"{p['name']}: {status['percent']}% ({status['minutes_left']}분 남음)"))
            color = "busy"
        else:
            lines.append(f"{p['name']}: " + t({"PAUSE": "일시정지", "FINISH": "출력 완료", "FAILED": "중단됨"}.get(status["state"], "대기 중")))
    if state["public_ok"] is False:
        lines.append(t("인터넷 연결 안 됨"))
    if state["public_ok"] is False or any(p.get("status", {}).get("state") == "PAUSE" for p in state["printers"]):
        color = "bad"
    return color, "\n".join(lines)[:120]


def open_settings(*_):
    try:
        webbrowser.open(f"{URL}/?key={key()}&lang={LANGUAGE}")
    except OSError:
        pass


def copy_text(text):
    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(text, win32clipboard.CF_UNICODETEXT)
    finally:
        win32clipboard.CloseClipboard()


def copy_code(icon):
    """가장 최근 연결 요청의 승인 코드를 복사한다."""
    try:
        asks = fetch()["requests"]
        if asks:
            copy_text(asks[-1]["code"])
        icon.notify(t("승인 화면에 붙여넣으세요" if asks else "AI 앱에서 연결을 누른 뒤 다시 하세요"),
                    t("코드를 복사했습니다" if asks else "기다리는 연결 요청이 없습니다"))
    except (OSError, ValueError, KeyError, win32clipboard.error):
        icon.notify(t("설정 화면에서 코드를 확인하세요"), t("복사하지 못했습니다"))


def follow(icon):
    icon.visible = True
    seen_events, seen_codes, shown = None, set(), None
    while True:
        try:
            state = fetch()
            color, text = describe(state)
            newest = max((e["id"] for e in state["events"]), default=0)
            for event in state["events"]:
                if seen_events is not None and event["id"] > seen_events:
                    icon.notify(t(event["message"]), t(event["title"]))
            seen_events = max(newest, seen_events or 0)
            for ask in state["requests"]:
                if ask["code"] not in seen_codes:
                    icon.notify(t(f"승인 코드: {ask['code']}"), t(f"{ask['name']} 가 연결을 요청했습니다"))
            seen_codes = {ask["code"] for ask in state["requests"]}
        except (OSError, ValueError, KeyError):
            color, text = "bad", t("프린터 서비스가 꺼져 있습니다")
        if (color, text) != shown:
            icon.icon, icon.title, shown = picture(color), text, (color, text)
        time.sleep(3)


if __name__ == "__main__":
    mutex = win32event.CreateMutex(None, False, "Chat2PrintTray")
    if win32api.GetLastError() != winerror.ERROR_ALREADY_EXISTS:
        pystray.Icon("Chat2Print", picture("ok"), t("프린터"), pystray.Menu(
            pystray.MenuItem(t("설정 열기"), open_settings, default=True),
            pystray.MenuItem(t("승인 코드 복사"), copy_code),
            pystray.MenuItem(t("아이콘 숨기기 (서비스는 계속 켜짐)"), lambda icon: icon.stop()))).run(
                lambda icon: threading.Thread(target=follow, args=(icon,), daemon=True).start())
