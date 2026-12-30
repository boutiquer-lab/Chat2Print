"""서버 본체: 인터넷에 공개되는 MCP(8766), 이 PC 전용 설정 화면(8767), 프린터 감시를 함께 돌린다."""
import asyncio
import logging
import threading
from logging.handlers import RotatingFileHandler

import uvicorn

import config
import mcp_server
import monitor
import settings_app


class App:
    def __init__(self):
        config.DATA.mkdir(exist_ok=True)
        handler = RotatingFileHandler(config.DATA / "service.log", maxBytes=1_000_000, backupCount=1, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logging.getLogger().addHandler(handler)
        public = mcp_server.RequestLog(mcp_server.make_app())
        settings = settings_app.make_settings(mcp_server.login, mcp_server.PUBLIC_HOST, mcp_server.summarize_status,
                                              cameras=mcp_server.cameras)
        self.servers = [uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False, log_config=None,
                                                      timeout_graceful_shutdown=5))
                        for app, port in ((public, mcp_server.PORT), (settings, settings_app.PORT))]

    def run(self):
        """stop() 이 불릴 때까지 돈다. 서비스에서는 메인이 아닌 스레드에서 불린다."""
        monitor.start()

        async def serve():
            await asyncio.gather(*(server.serve() for server in self.servers))
        asyncio.run(serve())

    def stop(self):
        for server in self.servers:
            server.should_exit = True


if __name__ == "__main__":
    app = App()
    thread = threading.Thread(target=app.run)
    thread.start()
    print("프린터 서버가 켜졌습니다. 이 창을 닫으면 꺼집니다.", flush=True)
    try:
        while thread.is_alive():
            thread.join(1)
    except KeyboardInterrupt:
        app.stop()
