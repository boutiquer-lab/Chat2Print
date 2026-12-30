"""바꿀 수 있는 설정 (data/settings.json). 비밀 값도 data/ 에 두고 저장소에는 올리지 않는다."""
import json
import os
import threading
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
DATA = Path(os.environ.get("CHAT2PRINT_DATA") or ROOT / "data")  # 환경 변수는 시험용
DEFAULTS = {"public_host": "", "printers": {}, "ntfy": False}
lock = threading.RLock()


def write_json(path, value):
    """쓰다가 꺼져도 파일이 깨지지 않게 임시 파일을 바꿔치기한다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temporary, path)


def read_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def load():
    with lock:
        return {**DEFAULTS, **read_json(DATA / "settings.json", {})}


def save(**changes):
    with lock:
        write_json(DATA / "settings.json", {**load(), **changes})
