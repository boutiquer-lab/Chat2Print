"""실시간 화면과 사진 찍기: 필요한 동안만 카메라에 한 번 연결해 최신 사진을 나눠 준다.

프린터 카메라는 동시 접속을 여러 개 받지 못하므로 모든 기능이 이 연결 하나를 함께 쓴다.
"""
import io
import threading
import time

from PIL import Image

import printer

IDLE_SECONDS = 15  # 이 시간 동안 아무도 보지 않으면 카메라 연결을 끊는다


class LiveCamera:
    def __init__(self, machine):
        self.machine = machine
        self.changed = threading.Condition()
        self.frame, self.original, self.stamp, self.status, self.error = None, None, 0, {}, None
        self.thread, self.waiting, self.asked = None, 0, 0.0

    def next(self, after, timeout=20):
        """after 보다 새로운 사진이 올 때까지 기다려 (번호, JPEG, 상태)를 돌려준다."""
        with self.changed:
            if self.thread is None:
                self.frame = self.error = None
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()
            self.waiting += 1
            try:
                ready = self.changed.wait_for(lambda: self.error or (self.frame and self.stamp > after), timeout)
            finally:
                self.waiting -= 1
                self.asked = time.monotonic()
            if self.error:
                raise ConnectionError(self.error)
            if not ready:
                raise TimeoutError("카메라에서 새 사진이 오지 않습니다")
            return self.stamp, self.frame, dict(self.status)

    def snapshot(self):
        """지금부터 새로 찍힌 원본 크기 사진과 상태."""
        _, _, status = self.next(time.time_ns() // 1_000_000)
        return self.original, status

    def _run(self):
        error = "카메라 연결이 끝났습니다"
        try:
            with printer.connect(self.machine) as link, printer.lit(link) as dark:
                skip = time.monotonic() + (4 if dark else 2)  # 조명을 켰으면 밝기가 맞을 때까지.  첫 사진은 예전 장면일 수 있다
                for photo in printer.camera_frames(self.machine):
                    now = time.monotonic()
                    if not self.waiting and now - self.asked > IDLE_SECONDS:
                        break
                    if now < skip:
                        continue
                    small = io.BytesIO()
                    image = Image.open(io.BytesIO(photo))
                    image.thumbnail((960, 960))
                    image.save(small, "JPEG", quality=70)
                    with self.changed:
                        self.frame, self.original, self.stamp = small.getvalue(), photo, time.time_ns() // 1_000_000
                        self.status = link.status
                        self.changed.notify_all()
        except Exception as problem:
            error = str(problem) or type(problem).__name__
        finally:
            with self.changed:
                self.thread, self.error = None, error
                self.changed.notify_all()
