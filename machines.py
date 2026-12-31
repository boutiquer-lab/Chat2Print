"""등록된 프린터. 목록은 data/settings.json, 접속 코드와 인증서는 data/printers/ 에 있다."""
import re
import socket
import ssl
from dataclasses import dataclass

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import NameOID

import config


@dataclass(frozen=True)
class Model:
    """tested 는 실제 프린터로 출력까지 확인했다는 뜻이다. 프리셋 이름은 Bambu Studio 에 들어 있는 이름이다."""
    studio_name: str
    bed: tuple       # 가장자리 여유를 뺀 최대 크기 (mm)
    machine_preset: str
    process_preset: str
    filament_presets: dict  # AMS 가 알려주는 재질 이름 -> 프리셋. 어느 회사 제품에나 맞는 것을 고른다.
                            # P1P 에는 일반 TPU 프리셋이 없다(HF 용은 보통 95A 에 너무 빠르다)
    tested: bool = False
    camera: bool = True     # 6000 번 포트로 JPEG 를 보내는 기종. X1 계열은 RTSP 라서 아직 안 된다


MODELS = {
    "A2L": Model("Bambu Lab A2L", (320, 310, 320),
                 "Bambu Lab A2L 0.4 nozzle", "0.20mm Standard @BBL A2L",
                 {"PLA": "Bambu PLA Basic @BBL A2L 0.4 nozzle", "PETG": "Generic PETG @BBL A2L", "TPU": "Generic TPU @BBL A2L"}, tested=True),
    "P1S": Model("Bambu Lab P1S", (250, 250, 250),
                 "Bambu Lab P1S 0.4 nozzle", "0.20mm Standard @BBL X1C",
                 {"PLA": "Bambu PLA Basic @BBL P1S 0.4 nozzle", "PETG": "Generic PETG", "TPU": "Generic TPU"}, tested=True),
    "P1P": Model("Bambu Lab P1P", (250, 250, 250),
                 "Bambu Lab P1P 0.4 nozzle", "0.20mm Standard @BBL P1P",
                 {"PLA": "Bambu PLA Basic @BBL P1P", "PETG": "Generic PETG @BBL P1P"}),
    "X1C": Model("Bambu Lab X1 Carbon", (250, 250, 250),
                 "Bambu Lab X1 Carbon 0.4 nozzle", "0.20mm Standard @BBL X1C",
                 {"PLA": "Bambu PLA Basic @BBL X1C", "PETG": "Generic PETG", "TPU": "Generic TPU"}, camera=False),
    "A1": Model("Bambu Lab A1", (250, 250, 250),
                "Bambu Lab A1 0.4 nozzle", "0.20mm Standard @BBL A1",
                {"PLA": "Bambu PLA Basic @BBL A1", "PETG": "Generic PETG @BBL A1", "TPU": "Generic TPU @BBL A1"}),
    "A1 mini": Model("Bambu Lab A1 mini", (174, 174, 175),
                     "Bambu Lab A1 mini 0.4 nozzle", "0.20mm Standard @BBL A1M",
                     {"PLA": "Bambu PLA Basic @BBL A1M", "PETG": "Generic PETG @BBL A1M", "TPU": "Generic TPU @BBL A1M"}),
}


@dataclass(eq=False)
class Machine:
    name: str
    kind: str        # MODELS 의 이름
    ip: str
    serial: str

    @property
    def model(self):
        return MODELS[self.kind].studio_name

    @property
    def bed(self):
        return MODELS[self.kind].bed

    @property
    def materials(self):
        return tuple(MODELS[self.kind].filament_presets)

    @property
    def presets(self):
        return config.DATA / "presets" / self.kind.lower()

    @property
    def files(self):
        return config.DATA / "printers"

    @property
    def cert_file(self):
        return self.files / f"{self.serial}.pem"

    @property
    def code_file(self):
        return self.files / f"{self.serial}.code"

    @property
    def state_file(self):
        return self.files / f"{self.serial}.state"

    @property
    def code(self):
        if not self.code_file.exists():
            raise PermissionError(f"{self.name} 접속 코드가 아직 등록되지 않았습니다")
        return self.code_file.read_text(encoding="ascii").strip()


MACHINES = {name: Machine(name, p["model"], p["ip"], p["serial"])
            for name, p in config.load()["printers"].items() if p["model"] in MODELS}


def save():
    config.save(printers={m.name: {"model": m.kind, "ip": m.ip, "serial": m.serial} for m in MACHINES.values()})


def pick(name):
    """AI 가 말한 이름의 프린터."""
    if not MACHINES:
        raise ValueError("등록된 프린터가 없습니다. 프린터 PC 의 설정 화면에서 추가하라고 안내하세요.")
    found = next((m for m in MACHINES.values() if m.name.casefold() == name.strip().casefold()), None)
    if not found:
        raise ValueError(f"없는 프린터입니다: {name}. 등록된 프린터: {', '.join(MACHINES)}")
    return found


def discover(name, kind, ip):
    """프린터가 내미는 인증서에서 시리얼 번호를 읽어 새 Machine 을 만든다. 아직 저장하지 않는다.

    처음 등록할 때만 인증서를 그대로 믿는다. 그 뒤로는 같은 인증서일 때만 접속 코드를 보낸다.
    """
    if not re.fullmatch(r"[\w][\w .-]{0,19}", name):
        raise ValueError("이름은 글자, 숫자, 빈칸으로 20자까지 쓸 수 있습니다")
    if kind not in MODELS:
        raise ValueError("지원하지 않는 기종입니다")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    with socket.create_connection((ip, 8883), 6) as raw, context.wrap_socket(raw) as link:
        certificate = x509.load_der_x509_certificate(link.getpeercert(binary_form=True))
    names = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if not names or not re.fullmatch(r"[0-9A-Z]{10,20}", names[0].value) or "BBL" not in certificate.issuer.rfc4514_string():
        raise ValueError("이 주소에 있는 기기는 Bambu Lab 프린터가 아닌 것 같습니다")
    return Machine(name, kind, ip, names[0].value), certificate.public_bytes(Encoding.PEM)
