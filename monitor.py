"""등록된 프린터를 계속 지켜보며 최신 상태를 보관하고, 출력이 끝나거나 멈추면 알림을 만든다.

알림은 트레이 아이콘이 PC 화면에 띄운다. 설정에서 켜면 ntfy 앱(아이폰)으로도 보낸다.
ntfy.sh 는 외부 서비스이므로 프린터 이름과 상태만 보내고 모델 이름이나 사진은 보내지 않는다.
"""
import itertools
import json
import logging
import secrets
import threading
import time
import urllib.request
from collections import deque

import config
import printer
from machines import MACHINES

ACTIVE = ("PREPARE", "SLICING", "RUNNING", "PAUSE")
RETRY_SECONDS = 15
REFRESH_SECONDS = 600  # 전체 상태를 다시 받는 간격. P1 시리즈는 너무 자주 물으면 느려진다.
log = logging.getLogger("chat2print")
statuses, problems, events = {}, {}, deque(maxlen=20)
numbers = itertools.count(time.time_ns() // 1_000_000)  # 서비스를 다시 켜도 번호가 커지게 한다


def topic():
    path = config.DATA / "ntfy-topic.txt"
    if not path.exists():  # 주제 이름을 아는 사람은 알림을 볼 수 있으므로 추측할 수 없게 만든다
        path.write_text("chat2print-" + "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(12)), encoding="ascii")
    return path.read_text(encoding="ascii").strip()


def push(title, message, urgent=False):
    body = json.dumps({"topic": topic(), "title": title, "message": message, "priority": 4 if urgent else 3}).encode()
    for attempt in range(5):
        try:
            request = urllib.request.Request("https://ntfy.sh/", body, {"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=15):
                return True
        except OSError as error:
            log.warning("ntfy 실패: %s", error)
            time.sleep(5 * (attempt + 1))
    return False


def message_for(name, before, now):
    """상태가 before 에서 now 로 바뀌었을 때의 (제목, 내용, 긴급). 알릴 것이 없으면 None."""
    if before not in ACTIVE or before == now:
        return None
    return {"FINISH": (f"{name} 출력 완료", "베드가 식으면 떼어내세요.", False),
            "FAILED": (f"{name} 출력 중단", "취소됐거나 문제가 생겼습니다. 프린터를 확인하세요.", True),
            "PAUSE": (f"{name} 일시정지", "출력이 멈춰 있습니다. 프린터 화면을 확인하세요.", True)}.get(now)


def announce(note):
    events.append({"id": next(numbers), "title": note[0], "message": note[1]})
    if config.load()["ntfy"]:
        threading.Thread(target=push, args=note, daemon=True).start()


def watch(machine):
    """끊기면 다시 연결한다. 마지막 상태를 파일에 남겨, 꺼져 있던 사이에 끝난 출력도 알린다."""
    saved = machine.state_file
    before = saved.read_text(encoding="ascii") if saved.exists() else None
    while MACHINES.get(machine.name) is machine:  # 설정에서 지우면 끝난다
        address = machine.ip
        try:
            with printer.Printer(machine) as link:
                statuses[machine.name], problems[machine.name] = link.status, None
                printer.shared[machine.name] = link
                asked = time.monotonic()
                while not link.error and machine.ip == address and MACHINES.get(machine.name) is machine:
                    now = link.status["gcode_state"]
                    if now != before:
                        note = message_for(machine.name, before, now)
                        if note:
                            announce(note)
                        before = now
                        saved.write_text(now, encoding="ascii")
                    link.wait(lambda: link.status["gcode_state"] != before, 10)
                    if time.monotonic() - asked > REFRESH_SECONDS:
                        asked = time.monotonic()
                        link.refresh()
                    if not link.client.is_connected():
                        raise ConnectionError("프린터 연결이 끊겼습니다")
        except Exception as error:  # 프린터가 꺼져 있는 것은 흔한 일이므로 계속 기다린다
            problems[machine.name] = ("응답이 없습니다. 프린터 전원과 IP 주소를 확인하세요" if str(error) == "timed out"
                                      else str(error) or type(error).__name__)
        if MACHINES.get(machine.name) in (machine, None):  # 지우고 같은 이름으로 다시 등록했으면 새 연결의 값이다
            statuses.pop(machine.name, None)
            printer.shared.pop(machine.name, None)
        time.sleep(RETRY_SECONDS)
    if machine.name not in MACHINES:
        problems.pop(machine.name, None)


def follow(machine):
    threading.Thread(target=watch, args=(machine,), daemon=True).start()


def start():
    for machine in MACHINES.values():
        follow(machine)
