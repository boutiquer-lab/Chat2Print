"""시험 준비: 실제 설정(data/)과 프린터 대신 임시 폴더와 가짜 프린터 두 대를 쓴다. 다른 모듈보다 먼저 import 한다."""
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
folder = Path(tempfile.mkdtemp(prefix="chat2print-test-"))
os.environ["CHAT2PRINT_DATA"] = str(folder)
atexit.register(shutil.rmtree, folder, ignore_errors=True)

import config  # noqa: E402

config.save(printers={"A2L": {"model": "A2L", "ip": "192.0.2.1", "serial": "TEST000000A2L"},
                      "P1S": {"model": "P1S", "ip": "192.0.2.2", "serial": "TEST000000P1S"}})

import flatten_presets  # noqa: E402
from machines import MACHINES  # noqa: E402

(folder / "printers").mkdir()
cache = ROOT / "tests" / ".presets"          # 프리셋 만들기는 느려서 한 번만 한다
if cache.exists():
    shutil.copytree(cache, folder / "presets")


def presets():
    for kind in ("A2L", "P1S"):
        flatten_presets.prepare(kind)
    if not cache.exists():
        temporary = Path(tempfile.mkdtemp(dir=cache.parent))
        shutil.copytree(folder / "presets", temporary / "p")
        try:
            os.replace(temporary / "p", cache)
        except OSError:
            pass  # 동시에 도는 다른 시험이 먼저 만들었다
        shutil.rmtree(temporary, ignore_errors=True)


def token(login):
    """로그인을 마친 AI 앱의 토큰."""
    import time
    from auth import digest
    now = time.time()
    login.data["grants"]["test"] = {"client_id": "test", "name": "Claude", "created": now, "used": now, "refresh": "", "old_refresh": "", "old_until": 0, "expires": now + 9999}
    login.data["access"][digest("test-token")] = {"grant": "test", "expires": now + 9999}
    return "test-token"
