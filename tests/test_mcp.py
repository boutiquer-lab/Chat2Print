"""실제 OpenSCAD/슬라이서와 HTTP 를 쓰되, 프린터에는 아무것도 보내지 않는다."""
import base64
import copy
import hashlib
import http.client
import io
import json
import re
import shutil
import socket
import tempfile
import threading
import time
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

import support  # 가장 먼저: 실제 설정을 쓰지 않게 한다

import anyio
import httpx2
import trimesh
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from PIL import Image as PngImage

import arrange
import importer
import live
import machines
import mcp_server
import printer
from machines import MACHINES
from test_printer import READY

TOKEN = support.token(mcp_server.login)


def connect(url):
    """로그인한 AI 앱처럼 접속한다."""
    return Client(streamable_http_client(url, http_client=httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}, timeout=120)))


class McpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.port = s.getsockname()[1]
        support.presets()
        cls.real_models = mcp_server.MODELS
        mcp_server.MODELS = Path(tempfile.mkdtemp(prefix="chat2print-models-"))
        cls.srv = uvicorn.Server(uvicorn.Config(mcp_server.make_app(), port=cls.port, log_level="error"))
        cls.thread = threading.Thread(target=cls.srv.run, daemon=True)
        cls.thread.start()
        while not cls.srv.started:
            time.sleep(0.05)
        cls.url = f"http://127.0.0.1:{cls.port}/mcp"

    @classmethod
    def tearDownClass(cls):
        cls.srv.should_exit = True
        cls.thread.join(10)
        shutil.rmtree(mcp_server.MODELS)
        mcp_server.MODELS = cls.real_models

    def setUp(self):
        fakes = {"read_status": mock.Mock(return_value=READY), "upload": mock.Mock(),
                 "start_print": mock.Mock(return_value="RUNNING"), "stop_print": mock.Mock(return_value="FAILED")}
        patcher = mock.patch.multiple(mcp_server.printer, **fakes)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fakes = fakes

    def call(self, tool, **args):
        async def go():
            async with connect(self.url) as client:
                return await client.call_tool(tool, args)
        return anyio.run(go)

    def make(self, *parts, printer_name="A2L", **extra):
        return self.call("create_model", printer_name=printer_name, name="시험",
                         parts=[{"ams_slot": slot, "openscad_code": code} for slot, code in parts], **extra)

    def info(self, result):
        self.assertFalse(result.is_error, result.content)
        return json.loads(result.content[0].text)

    def test_create_then_print(self):
        made = self.make((1, "cube([20,10,5]);"))
        info = self.info(made)
        self.assertEqual((info["size_mm"], info["color_changes"]), ([20, 10, 5], 0))
        image = PngImage.open(io.BytesIO(base64.b64decode(made.content[1].data))).convert("RGBA")
        solid = [p for p in image.get_flattened_data() if p[3] == 255]
        r, g, b = (sum(p[i] for p in solid) / len(solid) for i in range(3))
        self.assertGreater(r, 2 * max(g, b))  # 1번 슬롯의 빨강이 미리보기에 나온다
        self.assertTrue(self.call("start_print", model_id=info["model_id"], bed_is_clear=False).is_error)
        changed = copy.deepcopy(READY)
        changed["ams"]["ams"][0]["tray"][0]["tray_color"] = "FFFFFFFF"
        self.fakes["read_status"].return_value = changed
        self.assertIn("바뀌었습니다", self.call("start_print", model_id=info["model_id"], bed_is_clear=True).content[0].text)
        self.fakes["upload"].assert_not_called()
        self.fakes["read_status"].return_value = READY
        self.assertFalse(self.call("start_print", model_id=info["model_id"], bed_is_clear=True).is_error)
        self.fakes["start_print"].assert_called_once()

    def test_ams_check_and_filament(self):
        status = copy.deepcopy(READY)
        status |= {"ams_status": 0, "hw_switch_state": 1, "hms": [{"attr": 50343424, "code": 196609}]}
        status["ams"]["tray_now"] = "0"
        status["ams"]["ams"][0] |= {"humidity": "2", "humidity_raw": "55"}
        for tray, left in zip(status["ams"]["ams"][0]["tray"], (10, 80, -1)):
            tray["remain"] = left
        self.fakes["read_status"].return_value = status
        found = json.loads(self.call("printer_status").content[0].text)["A2L"]
        self.assertEqual(found["ams"], {"connected": True, "humidity_percent": 55, "too_humid": True, "low_slots": [1],
                                        "filament_in_nozzle": "slot 1", "changing_filament_now": False})
        self.assertEqual(found["printer_alerts"][0]["level"], "common")
        with mock.patch.object(mcp_server.printer, "change_filament") as change:
            self.assertTrue(self.call("load_filament", printer_name="A2L", ams_slot=3, user_confirmed=False).is_error)
            self.assertTrue(self.call("load_filament", printer_name="A2L", ams_slot=5, user_confirmed=True).is_error)
            self.assertTrue(self.call("unload_filament", printer_name="A2L", user_confirmed=False).is_error)
            change.assert_not_called()
            self.assertEqual(self.info(self.call("load_filament", printer_name="A2L", ams_slot=3, user_confirmed=True))["slot"], 3)
            self.assertEqual(change.call_args.args, (MACHINES["A2L"], 3))
            done = self.info(self.call("unload_filament", printer_name="A2L", user_confirmed=True))
            self.assertEqual((done["started"], done["slot"], "by_hand" in done, change.call_args.args[1]), ("unload", 1, False, None))
            status["ams"]["tray_now"] = "254"
            self.assertIn("by_hand", self.info(self.call("unload_filament", printer_name="A2L", user_confirmed=True)))

    def lanes(self, code):
        """색 교체 탑과 물체가 실제로 압출된 X 좌표들."""
        feature, tower, model, x = "", [], [], 0.0
        for line in code.split("; EXECUTABLE_BLOCK_START")[-1].splitlines():
            if line.startswith("; FEATURE:"):
                feature = line
            if re.match(r"\s*G[0-3]\s", line):
                axis = dict(re.findall(r"([XYE])(-?[\d.]+)", line.split(";")[0]))
                x = float(axis.get("X", x))
                if float(axis.get("E", 0)) > 0 and len(axis) > 1 and feature and "Custom" not in feature:
                    (tower if "Prime tower" in feature else model).append(x)
        return tower, model

    def four_colors(self, printer_name):
        full = copy.deepcopy(READY)
        full["ams"]["ams"][0]["tray"] = [{"id": str(i), "tray_type": "PLA", "tray_color": c + "FF"}
                                         for i, c in enumerate(("E8DBB7", "AE96D4", "00AE42", "8E9089"))]
        self.fakes["read_status"].return_value = full
        size = 180 if printer_name == "P1S" else 250  # 색 교체 탑과 겹치지 않는지 큰 물체로 확인
        order = (3, 1, 4, 2)
        info = self.info(self.make((order[0], f"cube([{size},{size},1]);"), *(
            (slot, f"translate([{20 + i * 40},20,1]) cube([30,30,0.6]);") for i, slot in enumerate(order[1:])),
            printer_name=printer_name))
        self.assertEqual(info["colors"], ["#00AE42", "#E8DBB7", "#8E9089", "#AE96D4"])
        self.assertGreaterEqual(info["color_changes"], 3)
        package = mcp_server.MODELS / info["model_id"] / "model.gcode.3mf"
        command = printer.print_command(MACHINES[printer_name], package, "x", order, full)["print"]
        self.assertEqual(command["ams_mapping"], [2, 0, 3, 1])
        with zipfile.ZipFile(package) as z:
            code = z.read("Metadata/plate_1.gcode").decode()
            self.assertEqual(json.loads(z.read("Metadata/project_settings.config"))["enable_prime_tower"], "1")
        tower, model = self.lanes(code)
        self.assertTrue(tower)
        print(printer_name, "탑 X", min(tower), max(tower), "물체 X", min(model), max(model), info["minutes"], "분", info["grams"], "g")
        self.assertLess(max(tower), min(model))

    def test_four_colors_a2l(self):
        self.four_colors("A2L")

    def test_four_colors_p1s(self):
        self.four_colors("P1S")

    def test_p1s_goes_to_p1s(self):
        model = self.info(self.make((3, "cube(20);"), printer_name="P1S"))["model_id"]
        self.assertFalse(self.call("start_print", model_id=model, bed_is_clear=True).is_error)
        for name in ("read_status", "upload", "start_print"):
            self.assertEqual(self.fakes[name].call_args.args[0].name, "P1S")
        self.assertTrue(self.make((3, "cube([300,20,5]);"), printer_name="P1S").is_error)

    def test_one_printer_offline(self):
        self.fakes["read_status"].side_effect = [TimeoutError("응답 없음"), READY]
        status = json.loads(self.call("printer_status").content[0].text)
        self.assertIn("unavailable", status["A2L"])
        self.assertEqual(status["P1S"]["state"], "IDLE")

    def test_supports_change_result(self):
        code = "translate([0,0,20]) cube([30,30,2]); cube([4,4,20]);"
        grams = [self.info(self.make((1, code), supports=s))["grams"] for s in (False, True)]
        self.assertGreater(grams[1], grams[0])

    def settings(self, info):
        with zipfile.ZipFile(mcp_server.MODELS / info["model_id"] / "model.gcode.3mf") as z:
            code = z.read("Metadata/plate_1.gcode").decode()
            return json.loads(z.read("Metadata/project_settings.config")), len(re.findall(r"^; CHANGE_LAYER", code, re.M))

    def test_quality_options(self):
        cube = (1, "cube(20);")
        normal, fine = self.info(self.make(cube)), self.info(self.make(cube, layer_height=0.12, infill_percent=40, walls=4))
        solid = self.info(self.make(cube, layer_height=0.28, infill_percent=100))
        self.assertEqual((normal["layer_height"], normal["infill"], normal["walls"]), ("0.2", "15%", "2"))
        self.assertLess(normal["grams"], fine["grams"])
        self.assertLess(fine["grams"], solid["grams"])
        (a, layers_a), (b, layers_b), (c, layers_c) = map(self.settings, (normal, fine, solid))
        self.assertEqual([layers_a, layers_b, layers_c], [100, 166, 72])
        self.assertEqual((b["sparse_infill_density"], b["wall_loops"]), ("40%", "4"))
        self.assertTrue(self.make(cube, layer_height=0.4).is_error)
        self.assertTrue(self.make(cube, infill_percent=120).is_error)

    def test_quality_in_two_colors(self):
        full = copy.deepcopy(READY)
        full["ams"]["ams"][0]["tray"][1].update(tray_type="PLA")
        self.fakes["read_status"].return_value = full
        info = self.info(self.make((1, "cube([20,20,2.4]);"), (2, "translate([5,5,2.4]) cube([10,10,1.2]);"),
                                   printer_name="P1S", layer_height=0.12, infill_percent=30, walls=3))
        settings, layers = self.settings(info)
        self.assertEqual((settings["layer_height"], settings["sparse_infill_density"], settings["wall_loops"]), ("0.12", "30%", "3"))
        self.assertGreaterEqual(layers, 29)

    def petg(self, printer_name):
        """재질이 온도, 필라멘트 종류, 출력 명령까지 이어지고 PLA 설정은 그대로다."""
        two = copy.deepcopy(READY)
        two["ams"]["ams"][0]["tray"] = [{"id": str(i), "tray_type": t, "tray_color": c + "FF"} for i, (t, c) in
                                        enumerate((("PLA", "D02020"), ("PETG", "2040E0"), ("PETG", "FFFFFF")))]
        self.fakes["read_status"].return_value = two
        base, top = "cube([20,20,2]);", "translate([5,5,2]) cube([10,10,1]);"
        for parts, material, slots, nozzle, bed in (([(1, base)], "PLA", [1], 220, (55, 65)), ([(2, base)], "PETG", [2], 255, (70, 80)),
                                                   ([(3, base), (2, top)], "PETG", [3, 2], 255, (70, 80))):
            info = self.info(self.make(*parts, printer_name=printer_name))
            self.assertEqual(info["material"], material)
            package = mcp_server.MODELS / info["model_id"] / "model.gcode.3mf"
            with zipfile.ZipFile(package) as z:
                settings = json.loads(z.read("Metadata/project_settings.config"))
                code = z.read("Metadata/plate_1.gcode").decode()
            self.assertEqual(set(settings["filament_type"]), {material})
            body = code.split("; EXECUTABLE_BLOCK_START")[-1]
            heats = {int(t) for t in re.findall(r"^\s*M10[49] S(\d+)", body, re.M)}
            self.assertIn(nozzle, heats, heats)
            beds = [int(t) for t in re.findall(r"^\s*M1[49]0 S(\d+)", body, re.M) if int(t)]
            preset = json.loads((MACHINES[printer_name].presets / f"filament-{material}.json").read_text(encoding="utf-8"))  # Bambu Studio 의 값
            official = {int(preset[key][0]) for key in ("textured_plate_temp", "textured_plate_temp_initial_layer")}
            self.assertTrue(official <= set(beds), (beds, official))
            self.assertTrue(bed[0] <= max(beds) <= bed[1], beds)
            command = printer.print_command(MACHINES[printer_name], package, "x", slots, two)["print"]
            self.assertEqual(command["ams_mapping"], [slot - 1 for slot in slots])
            swapped = copy.deepcopy(two)  # 슬라이싱한 뒤 다른 재질로 바꾸면 거부한다
            swapped["ams"]["ams"][0]["tray"][slots[0] - 1]["tray_type"] = "PETG" if material == "PLA" else "PLA"
            with self.assertRaises(ValueError):
                printer.print_command(MACHINES[printer_name], package, "x", slots, swapped)
        self.assertIn("섞을 수 없습니다", self.make((1, base), (2, top), printer_name=printer_name).content[0].text)

    def experimental(self, kind):
        """시험 중인 기종: 실제 프린터 없이 확인할 수 있는 슬라이싱, 색 교체 탑 위치, 출력 명령까지 본다."""
        machine = machines.Machine(kind, kind, "192.0.2.9", "TEST0000000X")
        with mock.patch.dict(MACHINES, {kind: machine}):
            self.petg(kind)
            two = copy.deepcopy(READY)
            two["ams"]["ams"][0]["tray"][1]["tray_type"] = "PLA"
            self.fakes["read_status"].return_value = two
            wide, deep = machine.bed[0] - 65, machine.bed[1]
            info = self.info(self.make((1, f"cube([{wide},{deep},0.6]);"), (2, "translate([5,5,0.6]) cube([20,20,0.6]);"), printer_name=kind))
            with zipfile.ZipFile(mcp_server.MODELS / info["model_id"] / "model.gcode.3mf") as z:
                code = z.read("Metadata/plate_1.gcode").decode()
                settings = json.loads(z.read("Metadata/project_settings.config"))
            tower, model = self.lanes(code)
            self.assertLess(max(tower), min(model))
            width = float(settings["printable_area"][2].split("x")[0])
            self.assertTrue(0 <= min(tower) and max(model) <= width, (min(tower), max(model)))
            self.assertTrue(self.make((1, f"cube([{machine.bed[0] + 1},5,5]);"), printer_name=kind).is_error)

    def test_experimental_x1c(self):
        self.experimental("X1C")
        with self.assertRaisesRegex(ConnectionError, "지원하지 않습니다"):
            next(printer.camera_frames(machines.Machine("X1C", "X1C", "192.0.2.9", "T")))

    def test_experimental_p1p(self):
        self.experimental("P1P")

    def test_experimental_a1(self):
        self.experimental("A1")

    def test_experimental_a1_mini(self):
        self.experimental("A1 mini")

    def test_petg_a2l(self):
        self.petg("A2L")

    def test_petg_p1s(self):
        self.petg("P1S")

    def outside(self, *codes, printer_name="A2L", **extra):
        return self.call("create_model", printer_name=printer_name, name="시험", filament_source="external",
                         parts=[{"openscad_code": code} for code in codes], **extra)

    def tpu(self, kind):
        """TPU 95A: 외부 스풀로만, Bambu Studio 의 온도와 느린 속도 그대로, 출력 명령까지."""
        machine = MACHINES.get(kind) or machines.Machine(kind, kind, "192.0.2.9", "TEST0000000X")
        with mock.patch.dict(MACHINES, {kind: machine}):
            info = self.info(self.outside("cube([30,30,4]);", printer_name=kind, material="TPU 95A"))
            self.assertEqual((info["material"], info["filament_source"], info["ams_slots"], info["warnings"]), ("TPU 95A", "external", [0], []))
            package = mcp_server.MODELS / info["model_id"] / "model.gcode.3mf"
            with zipfile.ZipFile(package) as z:
                settings = json.loads(z.read("Metadata/project_settings.config"))
                code = z.read("Metadata/plate_1.gcode").decode().split("; EXECUTABLE_BLOCK_START")[-1]
            preset = json.loads((machine.presets / "filament-TPU.json").read_text(encoding="utf-8"))
            self.assertEqual((settings["filament_type"], preset["filament_type"]), (["TPU"], ["TPU"]))
            self.assertIn(f"{machine.model} 0.4 nozzle", preset["compatible_printers"])
            limit = float(settings["filament_max_volumetric_speed"][0])
            self.assertEqual(limit, float(preset["filament_max_volumetric_speed"][0]))
            self.assertLessEqual(limit, 4)
            self.assertIn(int(preset["nozzle_temperature"][0]), {int(t) for t in re.findall(r"^\s*M10[49] S(\d+)", code, re.M)})
            beds = {int(t) for t in re.findall(r"^\s*M1[49]0 S(\d+)", code, re.M) if int(t)}
            self.assertIn(int(preset["textured_plate_temp"][0]), beds)
            self.assertLessEqual(max(beds), 60)
            pla = self.info(self.make((1, "cube([30,30,4]);"), printer_name=kind))
            print(kind, "TPU", info["minutes"], "분, PLA", pla["minutes"], "분", limit, "mm3/s", sorted(beds))
            self.assertGreater(info["minutes"], pla["minutes"])
            command = printer.print_command(machine, package, "x", [0], READY)["print"]
            self.assertEqual((command["use_ams"], command["ams_mapping"]), (False, [-1]))
            self.assertFalse(self.call("show_model", model_id=info["model_id"]).is_error)

    def test_tpu_a2l(self):
        self.tpu("A2L")

    def test_tpu_p1s(self):
        self.tpu("P1S")

    def test_tpu_a1(self):
        self.tpu("A1")

    def test_tpu_a1_mini(self):
        self.tpu("A1 mini")

    def test_tpu_x1c(self):
        self.tpu("X1C")

    def test_external_rules(self):
        cube, tpu = "cube(10);", copy.deepcopy(READY)
        tpu["ams"]["ams"][0]["tray"][0]["tray_type"] = "TPU"
        p1p = machines.Machine("P1P", "P1P", "192.0.2.9", "TEST0000000X")
        with mock.patch.dict(MACHINES, {"P1P": p1p}):
            for result, reason in ((self.outside(cube), "material 을 넣으세요"), (self.outside(cube, cube, material="PLA"), "한 색만"),
                                   (self.outside(cube, printer_name="P1P", material="TPU 95A"), "아직 쓸 수 없습니다"),
                                   (self.make((1, cube), material="TPU 95A"), "외부 스풀로만"), (self.make((1, cube), material="PETG"), "PLA 인데 PETG"),
                                   (self.make((None, cube)), "ams_slot 을 넣으세요")):
                self.assertTrue(result.is_error)
                self.assertIn(reason, result.content[0].text)
        self.fakes["read_status"].return_value = tpu
        self.assertIn("외부 스풀로만", self.make((1, cube)).content[0].text)

    def test_external_start(self):
        """노즐까지 넣었다는 답 없이는 시작하지 않고, 프린터에 다른 재질로 정해져 있으면 거부한다."""
        wrong = {**copy.deepcopy(READY), "vir_slot": [{"id": "255", "tray_type": "PLA", "tray_color": "F7D959FF"}]}
        self.fakes["read_status"].return_value = wrong
        info = self.info(self.outside("cube([20,20,2]); translate([30,0,0]) cube([10,10,2]);", material="TPU 95A"))
        self.assertIn("외부 스풀이 PLA", info["warnings"][0])
        start = {"model_id": info["model_id"], "bed_is_clear": True}
        self.assertIn("노즐까지", self.call("start_print", **start).content[0].text)
        self.assertIn("외부 스풀이 PLA", self.call("start_print", **start, external_spool_loaded=True).content[0].text)
        self.fakes["upload"].assert_not_called()
        self.assertEqual(json.loads(self.call("printer_status").content[0].text)["A2L"]["external_spool"], {"material_set_on_printer": "PLA", "color": "#F7D959"})
        right = copy.deepcopy(wrong)
        right["vir_slot"][0].update(tray_type="TPU", tray_color="112233FF")
        self.fakes["read_status"].return_value = right
        self.assertFalse(self.call("start_print", **start, external_spool_loaded=True).is_error)
        self.assertEqual(self.fakes["start_print"].call_args.args[3], [0])
        # 베드를 다시 구성해도 외부 스풀과 재질을 따른다
        bed = self.info(self.bed((info["model_id"], [2], 3)))
        self.assertEqual((bed["material"], bed["filament_source"], bed["object_count"], bed["colors"]), ("TPU 95A", "external", 3, ["#112233"]))
        moved = self.info(self.bed((info["model_id"], [2], 1, [3])))
        self.assertEqual((moved["material"], moved["filament_source"], moved["ams_slots"]), ("PLA", "ams", [3]))
        pla = self.info(self.make((1, "cube(10);")))
        self.assertIn("외부 스풀용입니다", self.bed((info["model_id"],), (pla["model_id"],)).content[0].text)
        self.assertIn("서로 다릅니다", self.bed((info["model_id"],), (pla["model_id"],), filament_source="external").content[0].text)
        both = self.info(self.bed((info["model_id"],), (pla["model_id"],), filament_source="external", material="TPU 95A"))
        self.assertEqual((both["object_count"], both["material"]), (3, "TPU 95A"))

    def test_external_file(self):
        """받은 파일도 외부 스풀로 준비한다."""
        with mock.patch.object(mcp_server.inbox, "get", return_value=(trimesh.creation.box((20, 20, 5)), {"file_name": "x.stl"})):
            info = self.info(self.call("import_model", printer_name="P1S", name="파일", file_id="x", filament_source="external", material="PETG"))
            self.assertEqual((info["material"], info["filament_source"]), ("PETG", "external"))
            self.assertIn("ams_slot 을 넣으세요", self.call("import_model", printer_name="P1S", name="파일", file_id="x").content[0].text)

    def bed(self, *items, printer_name="A2L", **extra):
        return self.call("arrange_bed", printer_name=printer_name, name="베드", items=[dict(zip(("source_model_id", "objects", "copies", "ams_slots"), i)) for i in items], **extra)

    def volume(self, info):
        return sum(m.volume for m in arrange.load_parts(mcp_server.MODELS / info["model_id"])[1])

    def test_arrange_beds(self):
        """몸통과 뚜껑을 나누고, 다른 모델을 더하고, 개수를 늘린다."""
        pair = self.info(self.make((1, "cube([60,40,20]); translate([80,0,0]) cube([60,40,3]);"), walls=4, supports=True))
        self.assertEqual([o["size_mm"] for o in pair["objects"]], [[60, 40, 20], [60, 40, 3]])
        lid = self.info(self.bed((pair["model_id"], [2])))
        self.assertEqual((lid["size_mm"], lid["object_count"], lid["walls"], lid["supports"]), ([60, 40, 3], 1, "4", True))
        self.assertNotEqual(lid["model_id"], pair["model_id"])
        ring = self.info(self.make((1, "difference(){cylinder(h=5,r=10);translate([0,0,-1])cylinder(h=9,r=6);}")))
        full = self.info(self.bed((pair["model_id"], [1]), (ring["model_id"], None, 3)))
        self.assertEqual((full["object_count"], sorted(o["name"] for o in full["objects"])), (4, ["시험"] * 4))
        self.assertAlmostEqual(self.volume(full), 60 * 40 * 20 + 3 * self.volume(ring), delta=5)
        self.assertEqual((full["walls"], len(full["warnings"])), ("4", 1))
        again = self.info(self.bed((full["model_id"], [1, 2, 3]), infill_percent=30))  # 모은 베드에서 하나를 뺀다
        self.assertEqual((again["object_count"], again["infill"]), (3, "30%"))
        self.assertFalse(self.call("start_print", model_id=again["model_id"], bed_is_clear=True).is_error)
        listed = json.loads(self.call("list_models", count=2).content[0].text)["models"]
        self.assertEqual(listed[0]["model_id"], again["model_id"])
        self.assertEqual(len(self.call("show_model", model_id=pair["model_id"]).content[0].text.split('"number"')), 3)
        for item, reason in (((pair["model_id"], [3]), "3번 물체가 없습니다"), ((ring["model_id"], None, 50, [9]), "ams_slots"),
                             ((pair["model_id"], [1], 50), "다 들어가지 않습니다"), (("00000000",), "없는 model_id")):
            self.assertIn(reason, self.bed(item).content[0].text)
        self.assertIn("A2L 용으로", self.bed((ring["model_id"],), printer_name="P1S").content[0].text)
        self.assertEqual(self.info(self.bed((ring["model_id"], None, 1, [3]), printer_name="P1S"))["ams_slots"], [3])

    def test_cancel_one(self):
        """여러 개 중 하나만 취소한다. 번호, 화면의 자리, 프린터에 보내는 번호, 출력 파일의 표시가 모두 같은 물체를 가리킨다."""
        for printer_name in ("P1S", "A2L"):
            made = self.info(self.make((1, "for(i=[0:3]) translate([i*30,0,0]) cube([10+i*4,15,3]);"), printer_name=printer_name))
            model = made["model_id"]
            self.assertTrue(made["can_cancel_one"])
            self.assertNotIn("skip_ids", made)
            folder = mcp_server.MODELS / model
            ids = json.loads((folder / "info.json").read_text(encoding="utf-8"))["skip_ids"]
            labels = json.loads(self.call("model_view_data", model_id=model).content[0].text)["labels"]
            with zipfile.ZipFile(folder / "model.gcode.3mf") as z:
                code = z.read("Metadata/plate_1.gcode").decode()
            for number, x, y, _ in labels:
                block = re.findall(rf"start printing object, unique label id: {ids[str(number)]}\n(.*?); stop printing object", code, re.S)
                xs = [float(v) for b in block for v in re.findall(r"^G1 X([\d.]+) .*E[\d.]", b, re.M)]
                self.assertAlmostEqual((min(xs) + max(xs)) / 2, x, delta=1)
                self.assertAlmostEqual(max(xs) - min(xs), made["objects"][number - 1]["size_mm"][0], delta=1)
            self.assertEqual(len(re.findall(r"^M624 ", code, re.M)) > 4, True)
            want = dict(printer_name=printer_name, model_id=model, user_confirmed=True)
            self.assertIn("출력하는 중이 아닙니다", self.call("cancel_objects", **want, object_numbers=[2]).content[0].text)
            busy = {**copy.deepcopy(READY), "gcode_state": "RUNNING", "subtask_name": f"ai_{model}", "s_obj": [ids["4"]]}
            self.fakes["read_status"].return_value = busy
            with mock.patch.object(mcp_server.printer, "skip_objects") as skip:
                self.assertIn("확인받으세요", self.call("cancel_objects", **{**want, "user_confirmed": False}, object_numbers=[2]).content[0].text)
                self.assertIn("9번 물체가 없습니다", self.call("cancel_objects", **want, object_numbers=[9]).content[0].text)
                self.assertIn("stop_print", self.call("cancel_objects", **want, object_numbers=[1, 2, 3]).content[0].text)
                skip.assert_not_called()
                done = json.loads(self.call("cancel_objects", **want, object_numbers=[2, 2]).content[0].text)
                self.assertEqual((done["cancelled"], done["still_printing"]), ([2, 4], [1, 3]))
                self.assertEqual(skip.call_args.args[1:], (f"ai_{model}", [ids["2"]]))
            self.assertEqual(json.loads(self.call("printer_status").content[0].text)[printer_name]["cancelled_objects"], [4])
            self.fakes["read_status"].return_value = READY

    def test_full_bed_of_objects(self):
        """베드를 거의 채워도 만들어지고, P1S 가 못 쓰는 앞 왼쪽 모서리는 피한다. 더 채우면 쉬운 말로 거절한다."""
        full = self.make((1, "for(x=[0:4],y=[0:4]) translate([x*50,y*50,0]) cube([48,48,0.6]);"), printer_name="P1S")
        self.assertIn("가득 채워서", full.content[0].text)
        for kind, count, size in (("P1S", 5, 45), ("A2L", 6, 50)):
            made = self.info(self.make((1, f"for(x=[0:{count-1}],y=[0:{count-1}]) translate([x*{size},y*{size},0]) cube([{size-2},{size-2},0.6]);"), printer_name=kind))
            self.assertEqual(made["object_count"], count * count)
            self.assertEqual((made["can_cancel_one"], made["warnings"]), (True, []))
            if kind == "P1S":
                labels = json.loads(self.call("model_view_data", model_id=made["model_id"]).content[0].text)["labels"]
                self.assertFalse([l for l in labels if l[1] - 21.5 < 18 and l[2] - 21.5 < 28])

    def test_arrange_two_colors(self):
        """색이 다른 모델을 한 베드에 모아도 색이 유지되고 색 교체 탑과 겹치지 않는다."""
        full = copy.deepcopy(READY)
        full["ams"]["ams"][0]["tray"][1].update(tray_type="PLA")
        self.fakes["read_status"].return_value = full
        sign = self.info(self.make((2, "cube([60,30,2]);"), (1, "translate([5,5,2]) cube([5,20,0.6]); translate([15,5,2]) cube([5,20,0.6]);"), printer_name="P1S"))
        self.assertEqual((sign["object_count"], sign["objects"][0]["ams_slots"]), (1, [2, 1]))  # 글자는 판과 함께 움직인다
        box = self.info(self.make((1, "cube([80,80,2]);"), printer_name="P1S"))
        both = self.info(self.bed((sign["model_id"], None, 2), (box["model_id"], None, 3), printer_name="P1S"))
        self.assertEqual((both["ams_slots"], both["object_count"], both["colors"]), ([1, 2], 5, [sign["colors"][1], sign["colors"][0]]))
        self.assertAlmostEqual(self.volume(both), 2 * self.volume(sign) + 3 * self.volume(box), delta=5)
        with zipfile.ZipFile(mcp_server.MODELS / both["model_id"] / "model.gcode.3mf") as z:
            tower, model = self.lanes(z.read("Metadata/plate_1.gcode").decode())
        self.assertLess(max(tower), min(model))
        self.assertTrue(both["can_cancel_one"])
        one = self.info(self.bed((sign["model_id"], None, 1, [2]), printer_name="P1S"))
        self.assertEqual((one["ams_slots"], one["color_changes"]), ([2], 0))
        changed = copy.deepcopy(full)
        changed["ams"]["ams"][0]["tray"][0]["tray_color"] = "FFFFFFFF"
        self.fakes["read_status"].return_value = changed
        self.assertIn("바뀌었습니다", self.bed((box["model_id"],), printer_name="P1S").content[0].text)

    def test_bad_designs(self):
        for code, reason in (('import("C:/secret.stl");', "쓸 수 없습니다"), ("include <x.scad>", "쓸 수 없습니다"),
                             ("cube([1,2", "syntax error"), ("cube([400,10,10]);", "베드보다 큽니다"), ("x=1;", "OpenSCAD 오류")):
            with self.subTest(code):
                result = self.make((1, code))
                self.assertTrue(result.is_error)
                self.assertIn(reason, result.content[0].text)
        odd = copy.deepcopy(READY)
        odd["ams"]["ams"][0]["tray"][0]["tray_type"] = "PETG-CF"
        self.fakes["read_status"].return_value = odd
        self.assertIn("PETG-CF입니다. AMS 에서는 PLA, PETG 만", self.make((1, "cube(9);")).content[0].text)
        self.fakes["read_status"].return_value = READY
        self.assertIn("서로 달라야", self.make((1, "cube(9);"), (1, "cube(9);")).content[0].text)
        self.assertTrue(self.call("start_print", model_id="../../x", bed_is_clear=True).is_error)

    def test_status_and_stop(self):
        self.assertFalse(self.call("printer_status").is_error)
        self.assertFalse(self.call("stop_print", printer_name="P1S").is_error)

    def test_model_view(self):
        """만든 모델을 3D 화면이 받아 갈 수 있고, 조각을 합치면 원래 자료가 된다."""
        result = self.call("create_model", printer_name="P1S", name="x", parts=[{"ams_slot": 1, "openscad_code": "cylinder(h=4, r=10);"}])
        info = json.loads(result.content[0].text)
        self.assertEqual(result.content[1].type, "image")  # AI 는 여전히 그림으로 확인한다
        with mock.patch.object(mcp_server, "PIECE", 1000):
            first = json.loads(self.call("model_view_data", model_id=info["model_id"]).content[0].text)
            pieces = [json.loads(self.call("model_view_data", model_id=info["model_id"], piece=i).content[0].text)["data"] for i in range(first["pieces"])]
        self.assertGreater(len(pieces), 1)
        self.assertGreater(len(zlib.decompress(base64.b64decode("".join(pieces)))), 1000)
        self.assertEqual((first["z"][-1], len(first["z"]), first["bed"]), (4.0, 20, list(MACHINES["P1S"].bed[:2])))
        self.assertFalse(self.call("model_view_data", model_id=info["model_id"], layer=5).is_error)
        self.assertTrue(self.call("model_view_data", model_id=info["model_id"], layer=20).is_error)
        self.assertIn(info["model_id"], self.call("show_model", model_id=info["model_id"]).content[0].text)
        for bad in ("../../data", "00000000"):
            self.assertTrue(self.call("show_model", model_id=bad).is_error)
            self.assertTrue(self.call("model_view_data", model_id=bad).is_error)

        async def tools():
            async with connect(self.url) as client:
                return {t.name: t.meta for t in (await client.list_tools()).tools}
        for name in ("create_model", "show_model", "model_view_data"):
            self.assertEqual(anyio.run(tools)[name]["ui"]["resourceUri"], mcp_server.MODEL_URI)

    def web(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request(method, path, body)
        reply = c.getresponse()
        return reply.status, reply.read().decode()

    def test_print_uploaded_file(self):
        shape = trimesh.util.concatenate([trimesh.creation.box((30, 10, 4)), trimesh.creation.icosphere(radius=4).apply_translation((0, 0, 4))])
        shape.apply_translation((500, -300, 77))
        link = json.loads(self.call("get_upload_link").content[0].text)
        path = link["url"].split("/", 3)[3]
        want = dict(printer_name="P1S", name="x", file_id=link["file_id"], ams_slot=1)
        self.assertIn("아직", self.call("import_model", **want).content[0].text)
        self.assertIn("파일 고르기", self.web("GET", "/" + path)[1])
        self.assertEqual(self.web("POST", "/" + path + "&name=a.stl", b"not a model")[0], 400)  # 실패하면 다시 올릴 수 있다
        status, answer = self.web("POST", "/" + path + "&name=../<b>a.stl", shape.export(file_type="stl"))
        self.assertEqual((status, json.loads(answer)["file_name"]), (200, "..ba.stl"))
        self.assertEqual([self.web(m, "/" + path)[0] for m in ("GET", "POST")], [410, 410])  # 한 번 쓰면 닫힌다
        self.assertEqual(self.web("POST", "/upload?ticket=wrong", b"x")[0], 410)

        info = json.loads(self.call("import_model", **want).content[0].text)
        self.assertEqual(info["size_mm"], [30.0, 10.0, 10.0])
        turned = json.loads(self.call("import_model", **want, rotate_y=90, scale=2, supports=True).content[0].text)
        self.assertEqual((turned["size_mm"], turned["supports"]), ([20.0, 20.0, 60.0], True))
        made = trimesh.load(mcp_server.MODELS / info["model_id"] / "model.stl")
        self.assertAlmostEqual(made.volume, shape.volume, delta=shape.volume * 0.001)  # 모양이 그대로다
        self.assertIn("베드보다", self.call("import_model", **want, scale=50).content[0].text)
        self.assertEqual(json.loads(self.call("start_print", model_id=info["model_id"], bed_is_clear=True).content[0].text)["state"], "RUNNING")
        for bad in ("../../info", "0" * 16):
            self.assertTrue(self.call("import_model", **{**want, "file_id": bad}).is_error)

    def test_attached_file(self):
        async def tools():
            async with connect(self.url) as client:
                return {t.name: t for t in (await client.list_tools()).tools}
        tool = anyio.run(tools)["receive_file"]
        self.assertEqual(tool.meta["openai/fileParams"], ["file"])
        shape = tool.input_schema["$defs"]["AttachedFile"]
        self.assertEqual((set(shape["properties"]), shape["required"]), ({"download_url", "file_id", "mime_type", "file_name"}, ["download_url", "file_id"]))
        for url in ("http://example.com/a", "https://127.0.0.1/a", "https://192.168.0.1/a", "file:///c:/x", "https://localhost/a"):
            self.assertTrue(self.call("receive_file", file={"download_url": url, "file_id": "f"}).is_error, url)
        box = io.BytesIO(trimesh.creation.box((10, 20, 5)).export(file_type="3mf"))
        with mock.patch.object(importer, "check_public"), mock.patch.object(importer.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = box
            got = json.loads(self.call("receive_file", file={"download_url": "https://files.example/a", "file_id": "f", "file_name": "상자.3mf"}).content[0].text)
        self.assertEqual((got["file_name"], got["size_mm"]), ("상자.3mf", [10.0, 20.0, 5.0]))

    def test_help(self):
        """설명서가 전달되고, 설명서에 적은 버튼 이름이 실제 화면과 같다."""
        text = self.call("help").content[0].text
        self.assertIn("설정 화면 여는 법", text)
        screens = "".join((mcp_server.ROOT / f).read_text(encoding="utf-8") for f in ("settings.html", "tray.py", "live.html"))
        for label in ("설정 열기", "주소 복사", "연결 끊기", "카메라 보기", "출력 중지", "연결 시험 후 저장", "계속 보기", "프린터 추가"):
            self.assertIn(label, text)
            self.assertIn(label, screens)

    def test_camera_photo(self):
        camera = mcp_server.cameras["P1S"]
        with mock.patch.object(camera, "snapshot", return_value=(b"\xff\xd8x\xff\xd9", READY)):
            result = self.call("camera_photo", printer_name="P1S")
        self.assertEqual(result.content[1].mime_type, "image/jpeg")
        with mock.patch.object(camera, "snapshot", side_effect=ConnectionError("카메라 연결이 끊겼습니다")):
            self.assertIn("끊겼습니다", self.call("camera_photo", printer_name="P1S").content[0].text)

    def test_bed_photo(self):
        """사진으로 빈 베드를 확인하면 묻지 않고 출력하지만, 사진이 없거나 오래됐거나 얇은 물체를 못 볼 수 있으면 거부한다."""
        mcp_server.bed_photos.clear()
        self.addCleanup(mcp_server.bed_photos.clear)
        tall, thin = (self.info(self.make((1, f"cube([20,20,{h}]);")))["model_id"] for h in (8, 2))
        p1s = self.info(self.make((1, "cube([20,20,2]);"), printer_name="P1S"))["model_id"]

        def photo(name, **status):
            self.fakes["read_status"].return_value = now = {**READY, **status}
            with mock.patch.object(mcp_server.cameras[name], "snapshot", return_value=(b"\xff\xd8x\xff\xd9", now)):
                return json.loads(self.call("camera_photo", printer_name=name).content[0].text)

        def start(model):
            return self.call("start_print", model_id=model, bed_is_clear=True, bed_checked_by_photo=True)
        self.assertIn("사진이 없습니다", start(p1s).content[0].text)
        self.assertNotIn("bed_check", photo("P1S", gcode_state="RUNNING"))  # 출력 중에 찍은 사진은 쓰지 않는다
        self.fakes["read_status"].return_value = READY
        self.assertIn("사진이 없습니다", start(p1s).content[0].text)
        self.assertIn("묻지 말고", photo("P1S")["bed_check"])
        mcp_server.bed_photos["P1S"] -= mcp_server.PHOTO_SECONDS + 1
        self.assertIn("사진이 없습니다", start(p1s).content[0].text)
        photo("P1S")
        self.assertIn("사진이 없습니다", start(tall).content[0].text)  # 다른 프린터의 사진
        self.fakes["start_print"].assert_not_called()
        self.assertFalse(start(p1s).is_error)
        self.assertIn("사진이 없습니다", start(p1s).content[0].text)  # 사진 한 장으로 한 번만
        for status in ({}, {"gcode_state": "FINISH", "subtask_name": f"ai_{thin}"}, {"gcode_state": "FAILED", "subtask_name": f"ai_{tall}"},
                       {"gcode_state": "FINISH", "subtask_name": "other"}):
            self.assertIn("물어보세요", photo("A2L", **status)["bed_check"])
            self.assertIn("물어보세요", start(tall).content[0].text)
        seen = photo("A2L", gcode_state="FINISH", subtask_name=f"ai_{tall}")
        self.assertEqual((seen["last_print"]["size_mm"], "묻지 말고" in seen["bed_check"]), ([20, 20, 8], True))
        self.assertFalse(start(tall).is_error)
        self.assertEqual(self.fakes["start_print"].call_count, 2)

    def test_empty_bed_photo(self):
        """저장한 빈 베드 사진은 출력 중이 아닐 때만 함께 나오고, 사용자가 말하지 않으면 저장하지 않는다."""
        now, clean = b"\xff\xd8now\xff\xd9", b"\xff\xd8clean\xff\xd9"
        file = mcp_server.empty_bed_file(MACHINES["P1S"])
        self.addCleanup(file.unlink, missing_ok=True)

        def with_photo(photo, tool, state="IDLE", **args):
            with mock.patch.object(mcp_server.cameras["P1S"], "snapshot", return_value=(photo, {**READY, "gcode_state": state})):
                return self.call(tool, printer_name="P1S", **args)
        self.assertEqual(len(with_photo(now, "camera_photo").content), 2)
        self.assertTrue(with_photo(clean, "save_empty_bed", user_says_empty=False).is_error)
        self.assertIn("출력 중", with_photo(clean, "save_empty_bed", "RUNNING", user_says_empty=True).content[0].text)
        self.assertFalse(file.exists())
        self.assertFalse(with_photo(clean, "save_empty_bed", user_says_empty=True).is_error)
        both = with_photo(now, "camera_photo").content
        self.assertEqual([base64.b64decode(c.data) for c in both[1:]], [now, clean])
        self.assertIn("두 번째 사진", json.loads(both[0].text)["empty_bed_photo"])
        self.assertEqual(len(with_photo(now, "camera_photo", "RUNNING").content), 2)
        with mock.patch.object(mcp_server.cameras["A2L"], "snapshot", return_value=(now, READY)):
            self.assertEqual(len(self.call("camera_photo", printer_name="A2L").content), 2)

    def test_automatic_supports(self):
        """공중에 뜬 곳에만 서포트가 생기고, 끄라고 하면 끄고 경고한다."""
        table = "translate([20,20,0]) cube([10,10,15]); translate([0,0,15]) cube([50,50,3]);"
        for name in ("A2L", "P1S"):
            info = self.info(self.make((1, table), printer_name=name))
            self.assertEqual((info["supports"], info["support_mode"], info["warnings"]), (True, "auto", []))
            self.assertIn("자동으로 켰다", info["support_note"])
            self.assertIn("; FEATURE: Support", self.gcode(info))
        off = self.info(self.make((1, table), supports=False))
        self.assertEqual((off["supports"], off["support_mode"]), (False, "off"))
        self.assertIn("서포트를 껐습니다", off["warnings"][0])
        self.assertNotIn("; FEATURE: Support", self.gcode(off))
        self.assertIn("서포트를 껐습니다", self.info(self.bed((off["model_id"],)))["warnings"][0])  # 끈 것도 원본을 따른다

    def test_no_needless_supports(self):
        """다리, 가로 구멍, 자석 구멍에는 생기지 않고, 이때 결과는 서포트를 끈 것과 같다."""
        for code in ("difference(){cube([20,20,8]); translate([10,10,2]) cylinder(h=3,d=8.2);}",
                     "cube([5,10,10]); translate([20,0,0]) cube([5,10,10]); translate([0,0,10]) cube([25,10,3]);",
                     "difference(){cube([20,20,20]); translate([10,-1,10]) rotate([-90,0,0]) cylinder(h=22,d=8,$fn=60);}"):
            auto, off = self.info(self.make((1, code))), self.info(self.make((1, code), supports=False))
            self.assertEqual((auto["supports"], "support_note" in auto, off["warnings"]), (False, False, []))
        plain = self.info(self.make((1, "translate([0,0,12]) cube(10); cube([20,20,5]);")))
        self.assertTrue(plain["supports"])  # 떨어져 떠 있는 조각
        self.assertIn("서포트 없이는 출력할 수 없습니다", self.make((1, "translate([0,0,12]) cube(10); cube([20,20,5]);"), supports=False).content[0].text)

    def gcode(self, info):
        with zipfile.ZipFile(mcp_server.MODELS / info["model_id"] / "model.gcode.3mf") as z:
            data = z.read("Metadata/plate_1.gcode")
            self.assertEqual(hashlib.md5(data).hexdigest().upper(), z.read("Metadata/plate_1.gcode.md5").decode())
            self.assertIsNone(z.testzip())
        return data.decode("utf-8")

    def check_pauses(self, info, *layers):
        """멈춤이 정한 층에만 하나씩, 그 층의 첫 압출 전에 있다."""
        text = self.gcode(info)
        body = text[text.index("; EXECUTABLE_BLOCK_START"):]
        pieces = re.split(r"^; CHANGE_LAYER$", body, flags=re.M)
        self.assertEqual(len(pieces) - 1, info["total_layers"])
        self.assertEqual([n for n, piece in enumerate(pieces) if re.search(r"^M400 U1$", piece, re.M)], list(layers))
        for layer in layers:
            before = pieces[layer].split("M400 U1")[0]
            self.assertEqual(pieces[layer].count("M400 U1"), 1)
            self.assertNotRegex(before, r"(?m)^G[123] .*E\.?\d")  # 아직 새 층을 짜내지 않았다
            self.assertIn(f"M73 L{layer}\n", before)

    def test_pause_layers(self):
        """자석 구멍: 5mm 까지 쌓고 멈춘 뒤 덮는다."""
        hole = "difference(){cube([20,20,8]); translate([10,10,2]) cylinder(h=3,d=8.2);}"
        for name in ("A2L", "P1S"):
            info = self.info(self.make((1, hole), printer_name=name, pause_before_layers=[26, 11, 26]))
            self.assertEqual((info["total_layers"], info["pauses"]), (40, [{"before_layer": 11, "height_mm": 2.0}, {"before_layer": 26, "height_mm": 5.0}]))
            self.check_pauses(info, 11, 26)
            self.assertEqual(json.loads(self.call("show_model", model_id=info["model_id"]).content[0].text)["model_id"], info["model_id"])
        self.assertFalse(self.call("start_print", model_id=info["model_id"], bed_is_clear=True).is_error)
        self.assertIn("40층", self.make((1, "cube([20,20,8]);"), pause_before_layers=[41]).content[0].text)
        self.assertTrue(self.make((1, "cube([20,20,8]);"), pause_before_layers=[1]).is_error)
        self.check_pauses(self.info(self.make((1, "cube([20,20,2]);"))))

    def test_pause_on_bed(self):
        """베드를 다시 구성해도 멈춤이 따라가고, 층 높이가 바뀌면 말없이 잃지 않는다."""
        source = self.info(self.make((1, "cube([20,20,4]);"), pause_before_layers=[11]))
        pair = (source["model_id"], None, 2)
        kept = self.info(self.bed(pair))
        self.check_pauses(kept, 11)
        self.assertIn("[11]", kept["warnings"][0])
        finer = self.info(self.bed(pair, layer_height=0.12))
        self.check_pauses(finer)
        self.assertIn("옮기지 않았습니다", finer["warnings"][0])
        self.check_pauses(self.info(self.bed(pair, pause_before_layers=[])))
        self.check_pauses(self.info(self.bed(pair, pause_before_layers=[6])), 6)

    def test_pause_two_colors(self):
        info = self.info(self.make((1, "cube([20,20,2]);"), (3, "translate([0,0,2]) cube([20,20,2]);"), pause_before_layers=[11]))
        self.check_pauses(info, 11)

    def test_pause_and_resume(self):
        with mock.patch.object(printer, "pause_print", return_value="PAUSE") as pause, mock.patch.object(printer, "resume_print", return_value="RUNNING") as resume:
            self.assertFalse(self.call("pause_print", printer_name="P1S").is_error)
            self.assertEqual(pause.call_args.args[0].name, "P1S")
            self.fakes["read_status"].return_value = {**READY, "gcode_state": "PAUSE", "print_error": 0x07FF8030}
            self.assertEqual(json.loads(self.call("printer_status").content[0].text)["P1S"]["paused_by"], "problem")
            self.assertIn("해결했는지", self.call("resume_print", printer_name="P1S").content[0].text)
            resume.assert_not_called()
            self.assertFalse(self.call("resume_print", printer_name="P1S", problem_fixed=True).is_error)
            self.fakes["read_status"].return_value = {**READY, "gcode_state": "PAUSE", "print_error": 0x03008013}
            self.assertFalse(self.call("resume_print", printer_name="P1S").is_error)
            self.assertEqual(resume.call_count, 2)

    def test_live_view(self):
        async def go():
            async with connect(self.url) as client:
                tools = {t.name: t for t in (await client.list_tools()).tools}
                page = await client.read_resource(tools["watch_printer"].meta["ui"]["resourceUri"])
                return tools, page.contents[0]
        tools, page = anyio.run(go)
        self.assertEqual(page.mime_type, "text/html;profile=mcp-app")
        self.assertIn("live_frame", page.text)
        self.assertEqual(tools["live_frame"].meta["ui"]["visibility"], ["app"])
        jpeg = io.BytesIO()
        PngImage.new("RGB", (1280, 720), "red").save(jpeg, "JPEG")
        light = {"lights_report": [{"node": "chamber_light", "mode": "off"}]}
        link = mock.MagicMock(status={**READY, **light})
        link.__enter__.return_value = link

        def frames(_):
            while True:
                time.sleep(0.05)
                yield jpeg.getvalue()
        with mock.patch.object(printer, "Printer", return_value=link), mock.patch.object(printer, "camera_frames", side_effect=frames) as opened, \
                mock.patch.object(live, "IDLE_SECONDS", 1), mock.patch.object(printer, "set_light") as light_switch:
            first = self.call("live_frame", printer_name="P1S")
            self.assertEqual(first.content[1].mime_type, "image/jpeg")
            stamp = json.loads(first.content[0].text)["stamp"]
            second = json.loads(self.call("live_frame", printer_name="P1S", after=stamp).content[0].text)
            self.assertGreater(second["stamp"], stamp)
            self.assertEqual(second["state"], "IDLE")
            photo = self.call("camera_photo", printer_name="P1S").content[1]  # 실시간 화면과 연결 하나를 함께 쓴다
            self.assertEqual(base64.b64decode(photo.data), jpeg.getvalue())
            time.sleep(2)  # 아무도 안 보면 연결을 끊고 조명을 되돌린다
            self.assertIsNone(mcp_server.cameras["P1S"].thread)
            self.assertEqual(opened.call_count, 1)
            self.assertEqual([c.args[1] for c in light_switch.call_args_list], ["on", "off"])
        with mock.patch.object(printer, "Printer", side_effect=ConnectionError("꺼져 있음")):
            self.assertIn("꺼져 있음", self.call("live_frame", printer_name="A2L").content[0].text)

    def post(self, path, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", path, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                  {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **headers})
        status = c.getresponse().status
        c.close()
        return status

    def test_old_screen_addresses(self):
        """플러그인을 새로고침하지 않은 앱이 기억하는 예전 화면 주소도 열린다."""
        async def go():
            async with connect(self.url) as client:
                return [(await client.read_resource(f"ui://printer/{name}.html")).contents[0].text for name in ("live-1", "live-2", "model-1", "model-3")]
        live_1, live_2, model_1, model_3 = anyio.run(go)
        self.assertEqual((live_1, model_1), (live_2, model_3))
        self.assertIn("live_frame", live_1)

    def test_http_access(self):
        good = {"Authorization": f"Bearer {TOKEN}"}
        for path in ("/", "/wrong/mcp"):
            self.assertEqual(self.post(path, **good), 404)
        self.assertEqual(self.post("/mcp"), 401)
        self.assertEqual(self.post("/mcp", **good, Host="evil.example"), 421)
        self.assertEqual(self.post("/mcp", **good, Origin="https://evil.example"), 403)
        self.assertNotIn(self.post("/mcp", **good, Host=mcp_server.PUBLIC_HOST, Origin="https://claude.ai"), (401, 403, 404, 421))

    def test_printer_names(self):
        self.assertEqual(self.info(self.make((1, "cube(9);"), printer_name=" p1s "))["printer"], "P1S")
        self.assertIn("A2L, P1S", self.make((1, "cube(9);"), printer_name="X9").content[0].text)
        with mock.patch.dict(MACHINES, clear=True):
            self.assertIn("등록된 프린터가 없습니다", self.call("printer_status").content[0].text)


if __name__ == "__main__":
    unittest.main()
