import copy
import json
import threading
import time
import unittest
import zipfile
from unittest import mock

import support  # 가장 먼저: 실제 설정을 쓰지 않게 한다

import printer
from machines import MACHINES

PACKAGE = support.folder / "a2l.gcode.3mf"
with zipfile.ZipFile(PACKAGE, "w") as z:
    z.writestr("Metadata/project_settings.config", json.dumps({"printer_model": "Bambu Lab A2L", "nozzle_diameter": ["0.4"]}))
    z.writestr("Metadata/slice_info.config", '<config><plate><filament id="1" type="PLA"/></plate></config>')
    z.writestr("Metadata/plate_1.gcode.md5", "0" * 32)
READY = {"gcode_state": "IDLE", "print_error": 0, "nozzle_diameter": "0.4", "ams": {"ams": [
    {"id": "0", "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "D02020FF"}, {"id": "1", "tray_type": "PETG", "tray_color": "00000000"},
    {"id": "2", "tray_type": "PLA", "tray_color": "00AE42FF"}]}]}}


class PrintCommandTest(unittest.TestCase):
    def build(self, slot=3, machine="A2L", **changes):
        return printer.print_command(MACHINES[machine], PACKAGE, "x.gcode.3mf", [slot], {**copy.deepcopy(READY), **changes})["print"]

    def test_slot_mapping(self):
        command = self.build()
        self.assertEqual(command["ams_mapping"], [2])
        self.assertEqual(command["ams_mapping2"], [{"ams_id": 0, "slot_id": 2}])

    def test_ams_command_is_unchanged(self):
        command = self.build()
        self.assertEqual((command["use_ams"], command["extrude_cali_flag"], command["flow_cali"]), (True, 2, False))

    def external(self, material, **changes):
        package = support.folder / f"{material}.gcode.3mf"
        with zipfile.ZipFile(PACKAGE) as old, zipfile.ZipFile(package, "w") as new:
            for item in old.namelist():
                new.writestr(item, old.read(item).replace(b'type="PLA"', f'type="{material}"'.encode()))
        return printer.print_command(MACHINES["A2L"], package, "x", [printer.EXTERNAL], {**copy.deepcopy(READY), **changes})["print"]

    def test_external_spool(self):
        """A2L 은 vir_slot 255 번, P1 시리즈는 vt_tray 254 번으로 알려주지만 명령은 둘 다 255 번이다."""
        blank = {"vt_tray": {"id": "254", "tray_type": "", "tray_color": "00000000"}}
        for changes in ({}, blank, {"vir_slot": []}, {"vir_slot": [{"id": "255", "tray_type": "TPU", "tray_color": "112233FF"}]}):
            with self.subTest(changes):
                command = self.external("TPU", **changes)
                self.assertEqual((command["use_ams"], command["ams_mapping"], command["ams_mapping2"], command["extrude_cali_flag"]),
                                 (False, [-1], [{"ams_id": 255, "slot_id": 0}], 0))
        self.assertEqual(self.external("PETG")["extrude_cali_flag"], 2)
        self.assertEqual(printer.external_spool({}), (None, None))
        self.assertEqual(printer.external_spool(blank), (None, None))
        for changes in ({"vir_slot": [{"id": "255", "tray_type": "PLA"}]}, {"vt_tray": {"id": "254", "tray_type": "PLA"}}):
            with self.assertRaisesRegex(ValueError, "외부 스풀이 PLA"):
                self.external("TPU", **changes)
        with self.assertRaises(ValueError):
            printer.print_command(MACHINES["A2L"], PACKAGE, "x", [printer.EXTERNAL, 1], copy.deepcopy(READY))

    def test_can_print_after_cancel(self):
        self.build(gcode_state="FAILED", print_error=printer.CANCELLED)

    def test_refusals(self):
        for case in ({"slot": 2}, {"slot": 4}, {"gcode_state": "RUNNING"}, {"gcode_state": "PAUSE"},
                     {"print_error": 5}, {"nozzle_diameter": "0.6"}, {"machine": "P1S"}, {"ams": {}}):
            with self.subTest(case), self.assertRaises((ValueError, RuntimeError)) as caught:
                self.build(**case)
            print("거부:", caught.exception)


class FilamentTest(unittest.TestCase):
    """넣기와 빼기. 프린터가 대기 중이고 비어 있으면 tray_now 255, 센서 0 이다 (실제 A2L 에서 확인)."""

    def status(self, now="255", sensor=0, **changes):
        status = {**copy.deepcopy(READY), "ams_status": 0, "hw_switch_state": sensor, **changes}
        status["ams"] |= {"tray_now": now, "tray_exist_bits": "7"}
        for tray, low, high in zip(status["ams"]["ams"][0]["tray"], (190, 230, 190), (230, 260, 230)):
            tray |= {"nozzle_temp_min": str(low), "nozzle_temp_max": str(high)}
        return status

    def command(self, slot, **status):
        command = printer.filament_command(self.status(**status), slot)["print"]
        self.assertEqual(command["command"], "ams_change_filament")
        return tuple(command[k] for k in ("ams_id", "slot_id", "target", "curr_temp", "tar_temp"))

    def test_load(self):
        self.assertEqual(self.command(3), (0, 2, 2, -1, -1))
        self.assertEqual(self.command(1), (0, 0, 0, -1, -1))
        self.assertEqual(self.command(2, now="0", sensor=1), (0, 1, 1, 210, 245))

    def test_unload(self):
        self.assertEqual(self.command(None, now="1", sensor=1), (0, 255, 255, 245, 245))
        self.assertEqual(self.command(None, now="254", sensor=1), (255, 255, 255, 210, 210))
        tpu = {"vir_slot": [{"id": "255", "tray_type": "TPU", "nozzle_temp_min": "200", "nozzle_temp_max": "250"}]}
        self.assertEqual(self.command(None, now="255", sensor=1, **tpu), (255, 255, 255, 225, 225))

    def test_refusals(self):
        for slot, status, words in ((4, {}, "비어"), (None, {}, "뺄 것이"), (1, {"now": "0", "sensor": 1}, "이미"), (1, {"now": "254", "sensor": 1}, "외부 스풀"),
                                    (1, {"gcode_state": "RUNNING"}, "사용 중"), (None, {"gcode_state": "PAUSE", "now": "0"}, "사용 중"),
                                    (1, {"ams_status": 0x0102}, "넣거나 빼는"), (1, {"print_error": 5}, "오류")):
            with self.subTest(words), self.assertRaisesRegex((ValueError, RuntimeError), words):
                self.command(slot, **status)
        status = self.status()
        status["ams"]["ams"][0]["tray"][0]["tray_type"] = "TPU"
        with self.assertRaisesRegex(ValueError, "TPU"):
            printer.filament_command(status, 1)
        with self.assertRaisesRegex(RuntimeError, "넣거나 빼는"):  # 넣는 중에는 출력도 시작하지 않는다
            printer.print_command(MACHINES["A2L"], PACKAGE, "x", [1], self.status(ams_status=0x0102))

    def change(self, slot, answer, **status):
        link = printer.Printer.__new__(printer.Printer)
        link.status, link.replies, link.error, link.changed, sent = self.status(**status), [], None, threading.Condition(), []

        def send(payload, qos=0):
            sent.append(payload["print"]["command"])
            answer(link)
            return mock.Mock()
        link.send, link.refresh = send, lambda: None
        link.wait = lambda condition, timeout: bool(condition())
        with mock.patch.object(printer, "connect") as connect:
            connect.return_value.__enter__.return_value = link
            connect.return_value.__exit__.return_value = False
            printer.change_filament(None, slot)
        return sent

    def test_start_is_confirmed(self):
        self.assertEqual(self.change(3, lambda link: link.status.update(ams_status=0x0102)), ["ams_change_filament"])
        self.change(None, lambda link: link.status.update(ams_status=0x0102), now="2", sensor=1)
        for answer in (lambda link: None, lambda link: link.replies.append({"result": "fail"}), lambda link: link.status.update(print_error=7)):
            with self.assertRaisesRegex(RuntimeError, "확인되지"):
                self.change(3, answer)

    def test_alerts(self):
        self.assertEqual(printer.alerts({"hms": [{"attr": 50343424, "code": 196609}]}), [{"hms_code": "0300-2E00-0003-0001", "level": "common"}])
        self.assertEqual(printer.alerts({}), [])


class SkipTest(unittest.TestCase):
    def link(self, **status):
        link = printer.Printer.__new__(printer.Printer)
        link.status, link.replies, link.error, link.changed = {"gcode_state": "RUNNING", "subtask_name": "ai_x", "s_obj": [8], **status}, [], None, threading.Condition()
        link.sent = []
        return link

    def skip(self, link, answer):
        def send(payload, qos=0):
            link.sent.append(payload)
            answer(link, payload)
            return mock.Mock()
        link.send = send
        with mock.patch.object(printer, "connect") as connect, mock.patch.object(link, "wait", lambda condition, _: condition()):
            connect.return_value.__enter__.return_value = link
            printer.skip_objects(MACHINES["P1S"], "ai_x", [12, 16])

    def test_confirmed(self):
        link = self.link()
        self.skip(link, lambda l, p: l.status.update(s_obj=[8, 12, 16]))
        self.assertEqual([p["print"]["obj_list"] for p in link.sent], [[12, 16]])
        self.skip(self.link(), lambda l, p: "pushing" in p and l.status.update(s_obj=[8, 12, 16]))  # 전체 상태를 물어야 알려주는 기종

    def test_not_confirmed(self):
        for link, answer in ((self.link(), lambda l, p: None), (self.link(), lambda l, p: l.replies.append({"result": "fail", "reason": "x"})),
                             (self.link(gcode_state="FINISH"), None), (self.link(subtask_name="other"), None)):
            with self.assertRaises(RuntimeError):
                self.skip(link, answer)


class PauseTest(unittest.TestCase):
    def go(self, action, state, answers):
        link = printer.Printer.__new__(printer.Printer)
        link.status, link.error, link.sent = {"gcode_state": state}, None, []

        def send(payload, qos=0):
            link.sent.append(payload.get("print", {}).get("command", "refresh"))
            link.status["gcode_state"] = answers.pop(0) if answers else link.status["gcode_state"]
            return mock.Mock()
        link.send, link.wait = send, lambda condition, _: condition()
        with mock.patch.object(printer, "connect") as connect:
            connect.return_value.__enter__.return_value = link
            connect.return_value.__exit__.return_value = False
            try:
                return action(MACHINES["P1S"]), link.sent
            except RuntimeError as error:
                return str(error), link.sent

    def test_pause_and_resume(self):
        self.assertEqual(self.go(printer.pause_print, "RUNNING", ["PAUSE"]), ("PAUSE", ["pause"]))
        self.assertEqual(self.go(printer.resume_print, "PAUSE", ["RUNNING"]), ("RUNNING", ["resume"]))
        self.assertEqual(self.go(printer.pause_print, "RUNNING", ["RUNNING", "PAUSE"]), ("PAUSE", ["pause", "refresh"]))
        for action, state in ((printer.pause_print, "RUNNING"), (printer.resume_print, "PAUSE")):  # 프린터가 반응하지 않음
            self.assertIn("확인되지 않았습니다", self.go(action, state, [])[0])
        for action, state in ((printer.pause_print, "PAUSE"), (printer.pause_print, "IDLE"), (printer.resume_print, "RUNNING"), (printer.resume_print, "FINISH")):
            message, sent = self.go(action, state, [])
            self.assertEqual((state in message, sent), (True, []))

    def test_reason(self):
        for code, reason in ((0x03008013, "planned_layer"), (0x03008001, "user"), (0, "user"), (None, "user"), (0x07FF8030, "problem")):
            self.assertEqual(printer.pause_reason({"gcode_state": "PAUSE", "print_error": code}), reason)
        self.assertIsNone(printer.pause_reason({"gcode_state": "RUNNING"}))


class PartialReportTest(unittest.TestCase):
    def test_spools_survive_partial_reports(self):
        """P1 시리즈가 출력 중에 ams 의 일부만 보내도 스풀 목록이 남는다."""
        link = printer.Printer.__new__(printer.Printer)
        link.status = {}
        link.merge(copy.deepcopy(READY))
        link.merge({"mc_percent": 5})
        link.merge({"ams": {"tray_now": "2"}})
        link.merge({"ams": {"ams": [{"id": "0", "humidity": "4"}]}})
        self.assertEqual(link.status["ams"]["ams"][0]["tray"], READY["ams"]["ams"][0]["tray"])
        self.assertEqual((link.status["ams"]["tray_now"], link.status["ams"]["ams"][0]["humidity"], link.status["mc_percent"]), ("2", "4", 5))
        link.merge({"ams": {"ams": [{"id": "0", "tray": [{"id": "0"}]}]}})  # 스풀을 빼면 새 목록을 따른다
        self.assertEqual(link.status["ams"]["ams"][0]["tray"], [{"id": "0"}])
        link.merge({"vt_tray": {"id": "254", "tray_type": "TPU", "tray_color": "112233FF"}})
        link.merge({"vt_tray": {"id": "254", "k": 0.02}})
        self.assertEqual(printer.external_spool(link.status), ("TPU", "#112233"))
        link.merge({"vt_tray": {"id": "254", "tray_type": ""}})  # 화면에서 재질을 지우면 잊는다
        self.assertEqual(printer.external_spool(link.status), (None, None))
        link.merge({"ams": {"ams": []}})
        self.assertEqual(link.status["ams"]["ams"], [])


class SharedConnectionTest(unittest.TestCase):
    def setUp(self):
        self.machine = MACHINES["P1S"]
        self.link = mock.Mock(error=None, machine=self.machine, status={**READY, "gcode_state": "FINISH"}, heard=time.monotonic(), replies=["old"])
        self.link.changed = threading.Condition()
        self.link.client.is_connected.return_value = True
        self.addCleanup(printer.shared.clear)
        printer.shared["P1S"] = self.link

    def test_reuses_healthy_link(self):
        with mock.patch.object(printer, "Printer", side_effect=AssertionError("새 연결을 열면 안 된다")):
            status = printer.read_status(self.machine)
        status["gcode_state"] = "changed"
        self.assertEqual(self.link.status["gcode_state"], "FINISH")

    def test_opens_new_when_unhealthy(self):
        for change in ({"error": "거부"}, {"heard": time.monotonic() - 60}):
            with self.subTest(change), mock.patch.multiple(self.link, **change), \
                    mock.patch.object(printer, "Printer", side_effect=ConnectionError("새 연결")):
                with self.assertRaisesRegex(ConnectionError, "새 연결"):
                    printer.read_status(self.machine)


if __name__ == "__main__":
    unittest.main()
