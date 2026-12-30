import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support  # noqa: F401  가장 먼저: 실제 설정을 쓰지 않게 한다

import monitor
from machines import MACHINES


class FakeLink:
    """상태를 차례로 바꾸다가 다 쓰면 연결이 끊긴 것처럼 동작한다."""

    def __init__(self, states):
        self.states, self.error = list(states), None
        self.status = {"gcode_state": self.states.pop(0)}
        self.client = mock.Mock()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def wait(self, *_):
        if self.states:
            self.status["gcode_state"] = self.states.pop(0)
        else:
            self.error = "끊김"


class Stop(Exception):
    pass


class MonitorTest(unittest.TestCase):
    def run_watch(self, folder, *sessions):
        with mock.patch.object(type(MACHINES["P1S"]), "state_file", Path(folder) / "state"), mock.patch.object(monitor, "announce") as push, \
                mock.patch.object(monitor.printer, "Printer", side_effect=[s if isinstance(s, Exception) else FakeLink(s) for s in sessions]), \
                mock.patch.object(monitor.time, "sleep", side_effect=[None] * (len(sessions) - 1) + [Stop]):
            with self.assertRaises(Stop):
                monitor.watch(MACHINES["P1S"])
            return [call.args[0][0] for call in push.call_args_list]

    def test_transitions(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(self.run_watch(folder, ["FINISH", "FINISH"]), [])  # 켤 때 이미 끝나 있던 출력
            self.assertEqual(self.run_watch(folder, ["RUNNING", "RUNNING", "PAUSE", "RUNNING", "FINISH", "FINISH", "IDLE"]),
                             ["P1S 일시정지", "P1S 출력 완료"])
            self.assertEqual(self.run_watch(folder, ["PREPARE", "RUNNING", "FAILED"]), ["P1S 출력 중단"])

    def test_survives_disconnect_and_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(self.run_watch(folder, ["RUNNING"], TimeoutError("꺼짐"), ["FINISH"]), ["P1S 출력 완료"])
            self.assertEqual(self.run_watch(folder, ["RUNNING"]), [])
            self.assertEqual(self.run_watch(folder, ["FINISH"]), ["P1S 출력 완료"])  # 서버가 꺼진 사이 완료


if __name__ == "__main__":
    unittest.main()
