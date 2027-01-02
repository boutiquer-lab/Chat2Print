"""등록된 프린터(machines.py)와 같은 네트워크에서 직접 통신한다: 상태 읽기, 파일 업로드, 출력 시작."""
import copy
import ftplib
import json
import logging
import socket
import ssl
import struct
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from contextlib import contextmanager
from pathlib import Path

import paho.mqtt.client as mqtt

from machines import MODELS

log = logging.getLogger("printer")


def tls_context(machine):
    """처음 확인한 이 프린터의 인증서와 정확히 같을 때만 접속 코드를 보낸다."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(machine.cert_file)
    return context


class Printer:
    """with Printer(machine) as p: 로 쓰는 MQTT 연결. p.status 는 최신 보고를 합친 상태."""

    def __init__(self, machine, code=None):
        self.machine = machine
        self.status, self.replies, self.error, self.heard = {}, [], None, 0.0
        self.changed = threading.Condition()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"chat2print-{uuid.uuid4().hex[:8]}")
        self.client.username_pw_set("bblp", code or machine.code)
        self.client.tls_set_context(tls_context(machine))
        self.client.on_connect = self._on_connect
        self.client.on_subscribe = lambda *_: self.refresh()
        self.client.on_message = self._on_message

    def _on_connect(self, client, _, __, reason, ___):
        if reason.is_failure:
            with self.changed:
                self.error = f"프린터가 접속을 거부했습니다 ({reason})"
                self.changed.notify_all()
        else:
            client.subscribe(f"device/{self.machine.serial}/report")

    def _on_message(self, _, __, message):
        report = json.loads(message.payload).get("print", {})
        with self.changed:
            self.heard = time.monotonic()
            if report.get("command") in ("project_file", "skip_objects", "ams_change_filament"):
                self.replies.append(report)
            else:
                self.merge(report)
            self.changed.notify_all()

    def merge(self, report):
        """P1 시리즈는 바뀐 것만 보낸다. ams 의 일부만 왔을 때 이미 아는 스풀 목록을 잃지 않게 한다."""
        new, old = report.get("ams"), self.status.get("ams", {})
        spool = self.status.get("vt_tray")
        self.status.update(report)
        if isinstance(spool, dict) and isinstance(report.get("vt_tray"), dict) and report["vt_tray"].get("tray_type") != "":
            self.status["vt_tray"] = {**spool, **report["vt_tray"]}
        if isinstance(new, dict):
            known = {unit["id"]: unit for unit in old.get("ams", [])}
            units = [{**known.get(unit["id"], {}), **unit} for unit in new["ams"]] if "ams" in new else old.get("ams", [])
            self.status["ams"] = {**old, **new, "ams": units}

    def refresh(self):
        return self.send({"pushing": {"sequence_id": "1", "command": "pushall", "version": 1, "push_target": 1}})

    def send(self, payload, qos=0):
        return self.client.publish(f"device/{self.machine.serial}/request", json.dumps(payload), qos=qos)

    def wait(self, condition, timeout):
        with self.changed:
            return self.changed.wait_for(lambda: self.error or condition(), timeout)

    def __enter__(self):
        self.client.connect(self.machine.ip, 8883, 30)
        self.client.loop_start()
        try:
            if not self.wait(lambda: "gcode_state" in self.status and "ams" in self.status, 15):
                raise TimeoutError("프린터가 상태를 보내지 않습니다")
            if self.error:
                raise PermissionError(self.error)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        self.client.disconnect()
        self.client.loop_stop()


shared = {}  # 감시(monitor.py)가 늘 열어 두는 연결. 프린터는 동시 접속을 여러 개 받지 못한다.


@contextmanager
def connect(machine):
    """감시 중인 연결이 살아 있으면 함께 쓰고, 없으면 새로 연결한다."""
    link = shared.get(machine.name)
    if link and not link.error and link.machine.ip == machine.ip and link.client.is_connected() \
            and time.monotonic() - link.heard < 30:
        yield link
    else:
        with Printer(machine) as own:
            yield own


def read_status(machine, code=None):
    with Printer(machine, code) if code else connect(machine) as printer, printer.changed:
        return copy.deepcopy(printer.status)


class ImplicitFTPS(ftplib.FTP_TLS):
    """990 포트는 처음부터 TLS 이고, 데이터 연결은 제어 연결의 세션을 재사용해야 한다."""

    def connect(self, host, port=990, timeout=20):
        self.host, self.port, self.timeout = host, port, timeout
        raw = socket.create_connection((host, port), timeout)
        self.af = raw.family
        self.sock = self.context.wrap_socket(raw)
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(self, cmd, rest=None):
        connection, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        return self.context.wrap_socket(connection, session=self.sock.session), size


def upload(machine, package, name):
    code = machine.code
    ftp = ImplicitFTPS(context=tls_context(machine))
    ftp.connect(machine.ip)
    try:
        ftp.login("bblp", code, secure=False)  # 이미 TLS 안이다
        ftp.prot_p()
        with open(package, "rb") as source, ftp.transfercmd(f"STOR {name}") as connection:
            while chunk := source.read(65536):
                connection.sendall(chunk)
        try:
            ftp.voidresp()
        except (TimeoutError, OSError):
            pass  # 일부 A 시리즈는 완료 응답을 안 준다. 아래 크기 확인으로 판정한다.
    finally:
        ftp.close()
    check = ImplicitFTPS(context=tls_context(machine))
    check.connect(machine.ip)
    try:
        check.login("bblp", code, secure=False)
        check.voidcmd("TYPE I")
        size = check.size(name)
    finally:
        check.close()
    if size != Path(package).stat().st_size:
        raise OSError(f"업로드가 완전하지 않습니다 ({size} 바이트)")


EXTERNAL = 0  # AMS 슬롯(1~4) 대신 외부 스풀을 뜻하는 번호


def external_spool(status):
    """프린터 화면에서 정해 둔 외부 스풀의 (재질, 색). 정하지 않았으면 None. 프린터가 스풀을 직접 알아본 것은 아니다."""
    spools = status.get("vir_slot") or [status.get("vt_tray")]  # A2L 은 vir_slot, P1 시리즈는 vt_tray
    spool = next((s for s in spools if s and str(s.get("id")) == "255"), spools[0]) or {}
    kind = spool.get("tray_type") or None
    return kind, "#" + spool["tray_color"][:6] if kind and spool.get("tray_color") else None


CANCELLED = 0x0300400C  # 사용자가 이전 출력을 취소한 기록. 다음 출력을 막지 않는다.


def check_idle(status):
    """새 일을 시킬 수 있는 상태가 아니면 거부한다."""
    if status["gcode_state"] not in ("IDLE", "FINISH", "FAILED"):
        raise RuntimeError(f"프린터가 사용 중입니다 ({status['gcode_state']})")
    if ams_busy(status):
        raise RuntimeError("프린터가 사용 중입니다 (필라멘트를 넣거나 빼는 중). 끝난 뒤에 다시 하세요.")
    if status.get("print_error") not in (None, 0, CANCELLED):
        raise RuntimeError(f"프린터에 오류가 있습니다 ({status['print_error']:08X})")


def ams_busy(status):
    """ams_status 의 윗자리: 0 대기, 1 필라멘트 교체, 2 스풀 읽기, 3 출력 중 공급. 출력 중이 아닐 때 1 이면 넣거나 빼는 중이다."""
    return (status.get("ams_status") or 0) >> 8 == 1


def loaded_slot(status):
    """노즐 쪽에 들어 있는 필라멘트: AMS 슬롯(1~4), EXTERNAL, 비었으면 None.
    A2L 은 외부 스풀을 쓰는 동안에도 AMS 슬롯 번호를 보낼 수 있다."""
    now = str(status["ams"].get("tray_now", "255"))
    if now in ("0", "1", "2", "3"):
        return int(now) + 1
    return EXTERNAL if now == "254" or status.get("hw_switch_state") == 1 else None


def middle_temp(tray):
    """스풀에 적힌 노즐 온도의 가운데 값. 모르면 None."""
    low, high = int((tray or {}).get("nozzle_temp_min") or 0), int((tray or {}).get("nozzle_temp_max") or 0)
    return (low + high) // 2 if low > 0 and high > 0 else None


def filament_command(status, slot):
    """AMS 슬롯(1~4)을 노즐까지 넣는 명령. slot 이 None 이면 빼는 명령. Bambu Studio 의 Load, Unload 단추와 같은 형식이다."""
    check_idle(status)
    unit = next((u for u in status["ams"].get("ams", []) if u["id"] == "0"), None)
    trays = {int(t["id"]) + 1: t for t in unit["tray"]} if unit else {}
    now = loaded_slot(status)
    if slot is None:
        if now is None:
            raise ValueError("노즐에 들어 있는 필라멘트가 없습니다. 뺄 것이 없습니다.")
        spool = trays.get(now) if now else (status.get("vir_slot") or [status.get("vt_tray")])[0]
        temp = middle_temp(spool) or 210
        target = {"ams_id": 0 if now else 255, "slot_id": 255, "target": 255, "curr_temp": temp, "tar_temp": temp}
    else:
        tray = trays.get(slot)
        if not tray or not tray.get("tray_type") or not int(status["ams"].get("tray_exist_bits") or "f", 16) >> (slot - 1) & 1:
            raise ValueError(f"AMS {slot}번 슬롯이 비어 있거나 프린터가 스풀을 모릅니다. 프린터 화면의 AMS 메뉴를 확인하세요.")
        if tray["tray_type"].startswith("TPU"):
            raise ValueError("TPU 는 AMS 에서 걸리므로 넣지 않습니다. 외부 스풀로 쓰세요.")
        if now == EXTERNAL:
            raise ValueError("외부 스풀의 필라멘트가 노즐에 들어 있습니다. 먼저 빼고 AMS 튜브를 연결하세요.")
        if now == slot:
            raise ValueError(f"AMS {slot}번 필라멘트가 이미 노즐에 들어 있습니다.")
        old, new = (middle_temp(trays.get(now)) or -1, middle_temp(tray) or -1) if now else (-1, -1)  # -1: 프린터가 스풀을 보고 정한다
        target = {"ams_id": 0, "slot_id": slot - 1, "target": slot - 1, "curr_temp": old, "tar_temp": new}
    return {"print": {"sequence_id": "20003", "command": "ams_change_filament", **target}}


def change_filament(machine, slot):
    """넣기(slot 1~4)나 빼기(None)를 시작시키고, 프린터가 시작했으면 끝나기를 기다리지 않고 돌아온다. 몇 분 걸린다."""
    with connect(machine) as printer:
        command = filament_command(printer.status, slot)
        printer.replies = []

        def started():
            return ams_busy(printer.status) or loaded_slot(printer.status) == slot

        def refused():
            return printer.status.get("print_error") not in (None, 0, CANCELLED) \
                or any(str(r.get("result", "")).lower() == "fail" for r in printer.replies)
        printer.send(command, qos=1).wait_for_publish(10)
        if not printer.wait(lambda: started() or refused(), 20):
            printer.refresh()
            printer.wait(lambda: started() or refused(), 15)
        if refused() or not started():
            log.warning("필라멘트 교체가 확인되지 않음: %s, 오류 %s", printer.replies, printer.status.get("print_error"))
            raise RuntimeError("프린터가 필라멘트를 넣거나 빼기 시작했는지 확인되지 않았습니다. 다시 시키지 말고 프린터 화면을 먼저 확인하세요.")


def alerts(status):
    """프린터 화면에 떠 있는 알림(HMS)의 번호와 심각도."""
    levels = {1: "fatal", 2: "serious", 3: "common", 4: "info"}
    return [{"hms_code": f"{h['attr'] >> 16:04X}-{h['attr'] & 0xFFFF:04X}-{h['code'] >> 16:04X}-{h['code'] & 0xFFFF:04X}",
             "level": levels.get(h["code"] >> 16, "unknown")} for h in status.get("hms") or []]


def print_command(machine, package, name, slots, status):
    """검사를 통과한 경우에만 출력 명령을 만든다. slots 는 필라멘트 번호 순서의 AMS 슬롯(1~4), 외부 스풀이면 [EXTERNAL]."""
    check_idle(status)
    with zipfile.ZipFile(package) as z:
        settings = json.loads(z.read("Metadata/project_settings.config"))
        plate = ET.fromstring(z.read("Metadata/slice_info.config")).find("plate")
        md5 = z.read("Metadata/plate_1.gcode.md5").decode().strip()
    filaments = plate.findall("filament")
    if settings["printer_model"] != machine.model:
        raise ValueError(f"{machine.name}용 파일이 아닙니다")
    if len(set(slots)) != len(slots) or not {int(f.get("id")) for f in filaments} <= set(range(1, len(slots) + 1)):
        raise ValueError("파일의 색 수와 AMS 슬롯 지정이 맞지 않습니다")
    if float(settings["nozzle_diameter"][0]) != float(status["nozzle_diameter"]):
        raise ValueError(f"노즐 크기가 다릅니다 (프린터 {status['nozzle_diameter']}mm)")
    external = EXTERNAL in slots
    if external and len(slots) > 1:
        raise ValueError("외부 스풀은 AMS 슬롯과 함께 쓸 수 없습니다")
    unit = next((u for u in status["ams"].get("ams", []) if u["id"] == "0"), None)
    trays = {int(t["id"]) + 1: t.get("tray_type") for t in unit["tray"]} if unit else {}
    for filament in filaments:
        if external:
            known = external_spool(status)[0]
            if known and known != filament.get("type"):
                raise ValueError(f"프린터에 외부 스풀이 {known}(으)로 정해져 있는데 파일은 {filament.get('type')}입니다. "
                                 f"걸어 둔 필라멘트를 확인하고, 프린터 화면에서 외부 스풀의 재질을 {filament.get('type')}(으)로 바꾸세요.")
            continue
        slot = slots[int(filament.get("id")) - 1]
        if trays.get(slot) != filament.get("type"):
            raise ValueError(f"{slot}번 슬롯은 {trays.get(slot) or '비어 있음'}, 파일은 {filament.get('type')}입니다")
    # 외부 스풀은 Bambu Studio 와 같은 형식으로 보낸다: ams_mapping 은 -1, 스풀은 ams_mapping2 의 255 번이다.
    feed = {"use_ams": False, "ams_mapping": [-1], "ams_mapping2": [{"ams_id": 255, "slot_id": 0}]} if external else {
        "use_ams": True, "ams_mapping": [s - 1 for s in slots], "ams_mapping2": [{"ams_id": 0, "slot_id": s - 1} for s in slots]}
    soft = any(f.get("type") == "TPU" for f in filaments)  # TPU 는 자동 압출 보정이 되지 않는다
    job = str(int(time.time() * 1000) % 2_147_483_647 or 1)
    return {"print": {
        "sequence_id": "20000", "command": "project_file", "param": "Metadata/plate_1.gcode",
        "url": f"ftp://{name}", "file": name, "md5": md5, "subtask_name": name.removesuffix(".gcode.3mf"),
        "bed_type": "auto", "timelapse": False, "bed_leveling": True, "auto_bed_leveling": 1,
        "flow_cali": False, "extrude_cali_flag": 0 if soft else 2, "extrude_cali_manual_mode": 0, "nozzle_offset_cali": 0,
        "vibration_cali": True, "layer_inspect": False,
        **feed, "profile_id": "0", "project_id": job, "subtask_id": job, "task_id": job}}


def start_print(machine, package, name, slots):
    with connect(machine) as printer:
        printer.replies = []
        command = print_command(machine, package, name, slots, printer.status)
        printer.status["s_obj"] = []  # 앞 출력에서 취소한 물체 기록
        printer.send(command, qos=1).wait_for_publish(10)
        printer.wait(lambda: printer.status["gcode_state"] in ("PREPARE", "RUNNING", "SLICING")
                     or printer.status.get("print_error") not in (None, 0, CANCELLED)
                     or any(str(r.get("result", "")).lower() == "fail" for r in printer.replies), 45)
        state, error = printer.status["gcode_state"], printer.status.get("print_error")
        if state not in ("PREPARE", "RUNNING", "SLICING") or error not in (None, 0, CANCELLED):
            raise RuntimeError(f"출력이 시작되지 않았습니다: 상태 {state}, 오류 {error or 0:08X}, 응답 {printer.replies}")
        return state


def skip_objects(machine, job, ids):
    """출력 중인 job 에서 물체들만 취소한다. ids 는 출력 파일의 identify_id. 프린터가 반영했다고 알려야 성공이다."""
    with connect(machine) as printer:
        if printer.status["gcode_state"] not in ("RUNNING", "PAUSE") or printer.status.get("subtask_name") != job:
            raise RuntimeError("그 모델을 출력하는 중이 아닙니다")

        def done():
            return set(ids) <= {int(i) for i in printer.status.get("s_obj") or []}

        def refused():
            return any(str(r.get("result", "")).lower() == "fail" for r in printer.replies)
        if not done():
            printer.replies = []
            printer.send({"print": {"sequence_id": "20002", "command": "skip_objects", "obj_list": ids}}, qos=1).wait_for_publish(10)
            if not printer.wait(lambda: done() or refused(), 10):
                printer.refresh()  # 바뀐 것을 스스로 알리지 않는 기종도 있어 전체 상태를 다시 묻는다
                printer.wait(lambda: done() or refused(), 15)
        if not done():
            log.warning("물체 취소가 확인되지 않음: %s", printer.replies)
            raise RuntimeError("프린터가 물체 취소를 받아들였는지 확인되지 않았습니다. 카메라로 확인하고, 계속 출력되면 일시정지하거나 중지하세요.")


PAUSED_BY_FILE, PAUSED_BY_USER = 0x03008013, 0x03008001


def pause_reason(status):
    """멈춰 있는 이유: planned_layer(파일에 넣은 멈춤), user(사람이 멈춤), problem(프린터가 문제를 발견). 멈춘 것이 아니면 None."""
    if status["gcode_state"] != "PAUSE":
        return None
    return {PAUSED_BY_FILE: "planned_layer", PAUSED_BY_USER: "user", 0: "user"}.get(status.get("print_error") or 0, "problem")


def switch(machine, command, before, after, refuse, unsure):
    """출력 상태를 바꾸는 명령을 보내고, 프린터가 바뀐 상태를 알려야 성공으로 본다."""
    with connect(machine) as printer:
        if printer.status["gcode_state"] != before:
            raise RuntimeError(f"{refuse} ({printer.status['gcode_state']})")

        def done():
            return printer.status["gcode_state"] == after
        printer.send({"print": {"sequence_id": "20003", "command": command, "param": ""}}, qos=1).wait_for_publish(10)
        if not printer.wait(done, 30):
            printer.refresh()
            printer.wait(done, 15)
        if not done():
            raise RuntimeError(unsure)
        return after


def pause_print(machine):
    return switch(machine, "pause", "RUNNING", "PAUSE", "지금은 일시정지할 수 없습니다. 출력 중일 때만 됩니다",
                  "일시정지가 확인되지 않았습니다. 카메라로 확인하고, 계속 움직이면 프린터 화면에서 직접 멈추세요.")


def resume_print(machine):
    return switch(machine, "resume", "PAUSE", "RUNNING", "멈춰 있는 출력이 없습니다",
                  "다시 시작이 확인되지 않았습니다. 되풀이하지 말고 프린터 화면의 안내를 확인하세요.")


def stop_print(machine):
    with connect(machine) as printer:
        if printer.status["gcode_state"] not in ("PREPARE", "RUNNING", "PAUSE", "SLICING"):
            raise RuntimeError("진행 중인 출력이 없습니다")
        printer.send({"print": {"sequence_id": "20001", "command": "stop", "param": ""}}, qos=1).wait_for_publish(10)
        if not printer.wait(lambda: printer.status["gcode_state"] in ("FAILED", "IDLE", "FINISH"), 30):
            raise RuntimeError("중지가 확인되지 않았습니다. 프린터 화면에서 직접 정지하세요.")
        return printer.status["gcode_state"]


def read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise ConnectionError("카메라 연결이 끊겼습니다")
    return data


def camera_frames(machine):
    """내장 카메라가 보내는 JPEG 를 차례로 돌려준다 (P1S 약 1.2초, A2L 약 2.5초 간격)."""
    if not MODELS[machine.kind].camera:
        raise ConnectionError("이 기종의 카메라는 아직 지원하지 않습니다")
    login = struct.pack("<4I", 0x40, 0x3000, 0, 0) + b"bblp".ljust(32, b"\0") + machine.code.encode().ljust(32, b"\0")
    with socket.create_connection((machine.ip, 6000), 5) as raw, tls_context(machine).wrap_socket(raw) as link:
        link.settimeout(10)
        link.sendall(login)
        stream = link.makefile("rb")
        while True:
            size = struct.unpack("<I", read_exact(stream, 16)[:4])[0]
            if not 0 < size < 5_000_000:
                raise ConnectionError("카메라가 사진이 아닌 응답을 보냈습니다")
            frame = read_exact(stream, size)
            if not (frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9")):
                raise ConnectionError("카메라 사진이 깨졌습니다")
            yield frame


@contextmanager
def lit(printer):
    """조명이 꺼져 있으면 with 블록 동안만 켠다."""
    dark = any(light.get("node") == "chamber_light" and light.get("mode") == "off"
               for light in printer.status.get("lights_report", []))
    if dark:
        set_light(printer, "on")
    try:
        yield dark
    finally:
        if dark:
            set_light(printer, "off")


def set_light(printer, mode):
    printer.send({"system": {"sequence_id": "20002", "command": "ledctrl", "led_node": "chamber_light", "led_mode": mode,
                             "led_on_time": 500, "led_off_time": 500, "loop_times": 1, "interval_time": 1000}},
                 qos=1).wait_for_publish(5)
