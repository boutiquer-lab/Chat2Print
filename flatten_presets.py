"""Bambu Studio 프리셋의 inherits/include 를 합쳐 CLI 에 넘길 수 있는 단일 JSON 으로 만든다."""
import json
from pathlib import Path

import config
from machines import MODELS

BBL = Path(r"C:\Program Files\Bambu Studio\resources\profiles\BBL")
TEMPLATE_META = {"name", "instantiation", "type", "from", "setting_id", "inherits", "include"}


def index(kind):
    result = {}
    for path in (BBL / kind).rglob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        result[data.get("name", path.stem)] = data
    return result


def resolve(name, presets):
    own = presets[name]  # 없으면 KeyError: 불완전한 설정으로 출력하지 않기 위해 중단
    merged = resolve(own["inherits"], presets) if own.get("inherits") else {}
    for template in own.get("include", []):
        merged.update({k: v for k, v in resolve(template, presets).items() if k not in TEMPLATE_META})
    merged.update({k: v for k, v in own.items() if k not in ("inherits", "include")})
    return merged


def prepare(kind):
    """이 기종의 설정을 PC 에 설치된 Bambu Studio 에서 만든다. 프리셋은 저장소에 넣지 않는다."""
    folder, model = config.DATA / "presets" / kind.lower(), MODELS[kind]
    wanted = ("machine", "process", "filament")
    if all((folder / f"{part}.json").exists() for part in wanted):
        return
    if not BBL.exists():
        raise RuntimeError("Bambu Studio 를 찾지 못했습니다. 설치한 뒤 다시 하세요.")
    ready = {part: resolve(getattr(model, f"{part}_preset"), index(part)) for part in wanted}
    for part, flat in ready.items():
        config.write_json(folder / f"{part}.json", flat)
