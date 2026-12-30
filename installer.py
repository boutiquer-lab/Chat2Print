"""서비스와 상태바 아이콘을 설치하거나 제거한다. install.bat, uninstall.bat 이 부른다."""
import json
import subprocess
import sys
import winreg
from pathlib import Path

import config
from flatten_presets import BBL
from languages import ROOT, system_language, tr

PYTHONW, TRAY = ROOT / "runtime/python/pythonw.exe", ROOT / "tray.py"
TAILSCALE = Path(r"C:\Program Files\Tailscale\tailscale.exe")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def say(text):
    print(" " + tr(text, system_language()), flush=True)


def powershell(command):
    return subprocess.run(["powershell", "-NoProfile", "-Command", command]).returncode


def service(option=""):
    """관리자 권한으로 install_service.ps1 을 실행한다. 거절하면 1."""
    script = str(ROOT / "install_service.ps1").replace("'", "''")
    return powershell(f"""try {{ $p = Start-Process powershell -Verb RunAs -PassThru -WindowStyle Hidden -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File "{script}" {option}'
        $p.WaitForExit(); exit $p.ExitCode }} catch {{ exit 1 }}""")


def stop_tray():
    path = str(TRAY).replace("'", "''")
    powershell(f"""Get-CimInstance Win32_Process | Where-Object {{ $_.Name -eq 'pythonw.exe' -and $_.CommandLine -and $_.CommandLine.Contains('{path}') }} |
        ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}""")


def find_host():
    """Tailscale 이 이 PC 에 준 이름. 준비가 안 됐으면 할 일을 알리고 None."""
    if not TAILSCALE.exists():
        say("Tailscale 이 없습니다. https://tailscale.com/download 에서 설치하고 로그인한 뒤 다시 실행하세요.")
        return None
    answer = subprocess.run([TAILSCALE, "status", "--json"], capture_output=True, text=True, encoding="utf-8")
    state = json.loads(answer.stdout) if answer.returncode == 0 else {}
    host = (state.get("Self") or {}).get("DNSName", "").rstrip(".")
    if state.get("BackendState") != "Running" or not host:
        say("Tailscale 에 로그인한 뒤 다시 실행하세요.")
        return None
    return host


def open_address():
    """Tailscale Funnel 로 바깥 주소를 연다. 8766 이 우리 서비스인 것이 확실할 때(서비스 설치 뒤)만 부른다."""
    say("AI 가 접속할 주소를 엽니다. 링크가 나오면 브라우저에서 열어 Funnel 을 허용하세요.")
    try:
        opened = subprocess.run([TAILSCALE, "funnel", "--bg", "8766"], timeout=300).returncode == 0
    except subprocess.TimeoutExpired:
        opened = False
    if not opened:
        say("Funnel 을 열지 못했습니다. 위 안내대로 허용한 뒤 다시 실행하세요.")
    return opened


def install():
    if not BBL.exists():
        say("Bambu Studio 를 찾지 못했습니다. 설치한 뒤 다시 하세요.")
        return 1
    host = find_host()
    if not host:
        return 1
    config.save(public_host=host)
    say('프린터 서비스를 설치합니다. 관리자 확인 창이 뜨면 "예"를 누르세요.')
    if service():
        say("설치하지 못했습니다. data\\install.log 를 확인하세요.")
        return 1
    if not open_address():
        return 1
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as run:
        winreg.SetValueEx(run, "Chat2Print", 0, winreg.REG_SZ, f'"{PYTHONW}" "{TRAY}"')
    stop_tray()  # 새 버전으로 다시 켠다
    subprocess.Popen([str(PYTHONW), str(TRAY)], cwd=ROOT, creationflags=subprocess.DETACHED_PROCESS)
    say("끝났습니다. 오른쪽 아래 아이콘을 누르면 설정 화면이 열립니다.")
    return 0


def uninstall():
    say("프린터 서비스를 제거합니다. 모델과 설정은 남습니다.")
    if service("-Remove"):
        say("제거하지 못했습니다. data\\install.log 를 확인하세요.")
        return 1
    stop_tray()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as run:
        try:
            winreg.DeleteValue(run, "Chat2Print")
        except FileNotFoundError:
            pass
    say("바깥 주소도 닫으려면 명령 창에서 tailscale funnel reset 을 실행하세요. 다른 용도로 쓰는 Funnel 도 함께 닫힙니다.")
    say("제거했습니다.")
    return 0


if __name__ == "__main__":
    result = uninstall() if "--remove" in sys.argv else install()
    if "--quiet" not in sys.argv:
        say("Enter 를 누르면 닫힙니다.")
        input()
    sys.exit(result)
