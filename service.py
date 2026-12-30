"""윈도우 서비스. install.bat 이 등록한다. 직접 실행하지 않는다."""
import logging
import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
for name in ("stdout", "stderr"):  # 서비스에는 화면이 없다
    if getattr(sys, name) is None:
        setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))

import servicemanager
import win32event
import win32service
import win32serviceutil


class Chat2Print(win32serviceutil.ServiceFramework):
    _svc_name_ = "Chat2Print"

    def __init__(self, args):
        super().__init__(args)
        self.stopping = win32event.CreateEvent(None, 0, 0, None)
        self.app = None

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING, waitHint=15000)
        win32event.SetEvent(self.stopping)

    def SvcDoRun(self):
        try:
            from app import App
            self.app = App()
            thread = threading.Thread(target=self.app.run, daemon=True)
            thread.start()
            while thread.is_alive():
                if win32event.WaitForSingleObject(self.stopping, 1000) == win32event.WAIT_OBJECT_0:
                    self.app.stop()
                    thread.join(10)
                    return
            raise RuntimeError("서버가 멈췄습니다")
        except Exception:
            logging.getLogger("chat2print").exception("서비스 오류")
            os._exit(1)  # 비정상 종료로 보고해야 윈도우가 다시 켜 준다


if __name__ == "__main__":
    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(Chat2Print)
    servicemanager.StartServiceCtrlDispatcher()
