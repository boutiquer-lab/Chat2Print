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
