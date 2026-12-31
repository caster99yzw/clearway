"""Clearway 应用：本地服务 + 桌面窗口 + 托盘常驻。

打开应用即启动服务并弹出独立窗口；关掉窗口不影响服务（等于最小化到托盘）；
只有托盘菜单里的"退出"才会同时关掉服务、窗口和内核。
"""

from __future__ import annotations

import ctypes
import threading
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from .config import RUNTIME_DIR, load_config
from .server import App, Server
from .tray import Tray, WM_TRAY, WM_LBUTTONDBLCLK
from .window import AppWindow


def _log(message: str) -> None:
    logging.info(message)


def run_app(cfg: dict[str, Any] | None = None) -> int:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[RotatingFileHandler(RUNTIME_DIR / "app.log", maxBytes=1_000_000,
                                                      backupCount=2, encoding="utf-8")])
    try:
        return _run_app(cfg)
    except Exception as exc:
        _log("FATAL " + type(exc).__name__)
        return 1


def _run_app(cfg: dict[str, Any] | None = None) -> int:
    cfg = cfg or load_config()
    app = App(cfg)
    web = cfg.get("web", {})

    try:
        server = Server(app, web.get("host", "127.0.0.1"), int(web.get("port", 8787)))
    except OSError:
        user = ctypes.windll.user32
        user.FindWindowW.restype = ctypes.c_void_p
        existing = user.FindWindowW("ClearwayTrayWindow", "Clearway")
        if existing:
            user.PostMessageW(ctypes.c_void_p(existing), WM_TRAY, 0, WM_LBUTTONDBLCLK)
            return 0
        user.MessageBoxW(None, "面板监听失败，请检查端口。", "Clearway", 0x40)
        return 1
    server.start()
    _log(f"server started: {server.url}")

    stop_event = threading.Event()
    interval = app.interval_hours * 3600

    def periodic(job, seconds, immediate=False):
        def loop():
            if not immediate and stop_event.wait(seconds):
                return
            while not stop_event.is_set():
                try:
                    job()
                except Exception as exc:
                    logging.warning("后台任务 %s: %s", job.__name__, type(exc).__name__)
                if stop_event.wait(seconds):
                    return
        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        return thread

    previous_alert = ""
    previous_due = None

    def sample():
        nonlocal previous_alert, previous_due
        if not app._jms_lock.locked() and app.billing.login_finished():
            app.refresh_jms()
        due = app.reminder.state(app.billing.state())
        if due["enabled"] and due["warn"] and due["source"] == "JMS":
            key = (due["expiry"], due["days_left"])
            if key != previous_due:
                tray.notify("JMS 记录的下次到期日为 " + due["expiry"] + "，请到官网确认续费情况")
                previous_due = key
        if app.alert and app.alert != previous_alert:
            tray.notify(app.alert)
        previous_alert = app.alert
        if app.core.running_pid():
            app.sample()

    window = AppWindow(
        url=server.url,
        profile_dir=RUNTIME_DIR / "window-profile",
        size=(int(web.get("width", 1180)), int(web.get("height", 780))),
    )

    def open_panel() -> None:
        window.open()

    def start_core() -> None:
        ok, message = app.start_core()
        _log(f"core start ok={ok}")
        if not ok:
            tray.notify(message)

    def stop_core() -> None:
        ok, message = app.stop_core()
        if not ok:
            tray.notify(message)
        _log(f"core stop: {message}")

    web_dir = Path(__file__).parent / "web"
    def background(job, *args):
        threading.Thread(target=job, args=args, daemon=True).start()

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
            ("启动代理", lambda: background(start_core)),
            ("停止代理", lambda: background(stop_core)),
            ("自动选择", lambda: background(app.select_node, "")),
            ("-", None),
            ("退出（关闭窗口、服务与内核）", lambda: tray.request_quit()),
        ],
    )
    def choices():
        try:
            return [(str(n["name"]).replace("&", "&&"), lambda name=n["name"]: background(app.select_node, name))
                    for n in app.core.nodes if n.get("name")]
        except (ValueError, OSError):
            return []

    tray.choices = choices
    jobs = []
    try:
        tray.create()
        if not tray.icon_added:
            _log("托盘图标创建失败，将打开面板")
        app.on_quit = tray.request_quit
        jobs = [periodic(app.refresh_jms, interval, True),
                periodic(app.auto_select_tick, 30), periodic(sample, 5)]
        if not tray.icon_added or web.get("open_browser", True):
            open_panel()
        tray.run()
    finally:
        stop_event.set()
        app.closing = True
        try:
            server.stop()
        finally:
            try:
                app.shutdown()
            finally:
                for thread in jobs:
                    thread.join(timeout=1)
                tray.destroy()
                window.close()
                _log("app exited")
    return 0
