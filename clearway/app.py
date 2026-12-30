"""Clearway 应用：本地服务 + 桌面窗口 + 托盘常驻。

打开应用即启动服务并弹出独立窗口；关掉窗口不影响服务（等于最小化到托盘）；
只有托盘菜单里的"退出"才会同时关掉服务、窗口和内核。
"""

from __future__ import annotations

import ctypes
import threading
import traceback
from pathlib import Path
from typing import Any

from .config import RUNTIME_DIR, load_config
from .server import AUTO_SELECT_SECONDS, App, Server
from .tray import Tray
from .window import AppWindow


def _log(message: str) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with open(RUNTIME_DIR / "app.log", "a", encoding="utf-8") as fh:
        fh.write(message + "\n")


def run_app(cfg: dict[str, Any] | None = None) -> int:
    try:
        return _run_app(cfg)
    except Exception:
        _log("FATAL:\n" + traceback.format_exc())
        return 1


def _run_app(cfg: dict[str, Any] | None = None) -> int:
    cfg = cfg or load_config()
    app = App(cfg)
    web = cfg.get("web", {})

    try:
        server = Server(app, web.get("host", "127.0.0.1"), int(web.get("port", 8787)))
    except OSError:
        # 端口已被占用：通常说明 Clearway 已经在运行，不要再起第二个实例
        _log("port already in use: another instance is running, exiting")
        ctypes.windll.user32.MessageBoxW(
            None,
            "Clearway 已经在运行了。\n请在任务栏右下角的托盘图标上双击，打开面板。",
            "Clearway",
            0x40,
        )
        return 0
    server.start()
    _log(f"server started: {server.url}")

    stop_event = threading.Event()
    remind_cfg = app.reminder.settings
    if remind_cfg.get("enabled", True):
        interval = max(1, int(remind_cfg.get("check_interval_hours", 6))) * 3600

        def poll_reminder() -> None:
            # 启动时查一次，之后每隔一段时间重查到期配置、流量和节点订阅
            while True:
                app.reminder.refresh()
                app.traffic.refresh()
                _log(f"node sync: {app.sync_nodes()}")
                if stop_event.wait(interval):
                    return

        threading.Thread(target=poll_reminder, daemon=True).start()
        _log(f"reminder polling every {interval // 3600}h")

    def poll_auto_select() -> None:
        while not stop_event.wait(AUTO_SELECT_SECONDS):
            app.auto_select_tick()

    threading.Thread(target=poll_auto_select, daemon=True).start()

    window = AppWindow(
        url=server.url,
        profile_dir=RUNTIME_DIR / "window-profile",
        size=(int(web.get("width", 1180)), int(web.get("height", 780))),
    )

    def open_panel() -> None:
        window.open()

    def start_core() -> None:
        ok, message = app.start_core()
        _log(f"core start ok={ok}: {message}")

    def stop_core() -> None:
        _, message = app.stop_core()
        _log(f"core stop: {message}")

    web_dir = Path(__file__).parent / "web"
    tray = Tray(
        tooltip="Clearway",
        on_open=open_panel,
        state_provider=lambda: app.core.running_pid() is not None,
        icons={
            "on": str(web_dir / "favicon.ico"),
            "off": str(web_dir / "tray-off.ico"),
        },
        menu=[
            ("打开面板", open_panel),
            ("-", None),
            ("启动代理", start_core),
            ("停止代理", stop_core),
            ("-", None),
            ("退出（关闭窗口、服务与内核）", lambda: tray.request_quit()),
        ],
    )
    tray.create()
    app.on_quit = tray.request_quit
    _log(f"tray icon added: {tray.icon_added}")

    if web.get("open_browser", True):
        open_panel()

    tray.run()

    stop_event.set()
    tray.destroy()
    window.close()
    server.stop()
    app.core.stop()
    _log("app exited")
    return 0
