"""本地 Web 服务：静态页面 + JSON API（纯标准库）。"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .attribution import Attribution
from .config import load_config, save_route_node
from .core import TEST_TIMEOUT_MS, TEST_URL, Core, CoreError
from .remind import Reminder
from .traffic import Traffic

WEB_DIR = Path(__file__).resolve().parent / "web"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
}


class App:
    """把内核、归属分析包装成给前端调用的接口。"""

    def __init__(self, cfg: dict[str, Any] | None = None) -> None:
        self.cfg = cfg or load_config()
        self.core = Core(self.cfg)
        self.attr = Attribution(self.cfg)
        self.reminder = Reminder(self.cfg)
        self.traffic = Traffic(self.cfg)
        self.on_quit: Callable[[], None] | None = None

    def quit_app(self) -> tuple[bool, str]:
        if self.on_quit is None:
            return False, "当前运行方式不支持退出（命令行模式请直接关闭终端）"
        self.on_quit()
        return True, "Clearway 正在关闭"

    def refresh_proxy(self) -> tuple[bool, str]:
        """让内核立刻重新测速，并自动切换到延迟最低的节点。"""
        if not self.core.running_pid():
            return False, "代理未运行，请先启动代理"
        tag = self.core.proxy_tag()
        if tag != "proxy":
            result = self.core.api_get(
                f"/proxies/{tag}/delay?timeout={TEST_TIMEOUT_MS}&url={TEST_URL}", timeout=60
            )
            node = self.core.current_node()
            delay = f"（{node['delay']} ms）" if node.get("delay") else ""
            if result is None or not node.get("name"):
                return False, "测速失败，内核接口没有响应"
            return True, f"当前为手动指定的节点：{node['name']}{delay}。选择“自动选择”可恢复自动测速"
        result = self.core.api_get(
            f"/group/proxy/delay?timeout={TEST_TIMEOUT_MS}&url={TEST_URL}", timeout=60
        )
        if result is None:
            return False, "测速失败，内核接口没有响应"
        node = self.core.current_node()
        if not node.get("name"):
            return False, "测速已完成，但读取当前节点失败"
        delay = f"（{node['delay']} ms）" if node.get("delay") else ""
        return True, f"已重新测速，切换到最快的节点：{node['name']}{delay}"

    def node_list(self) -> dict[str, Any]:
        """可选节点及其最近一次测得的延迟。"""
        nodes = []
        for index, node in enumerate(self.core.nodes, start=1):
            tag = f"node-{index}"
            info = self.core.api_get(f"/proxies/{tag}") or {}
            nodes.append(
                {
                    "tag": tag,
                    "name": str(node.get("name") or tag),
                    "delay": self.core._last_delay(info),
                }
            )
        # 固定节点后内核不再定期测速，没有延迟记录的节点现测一次，否则列表里全是「—」
        pending = [n for n in nodes if n["delay"] is None]
        if pending and self.core.running_pid():
            with ThreadPoolExecutor(len(pending)) as pool:
                delays = list(pool.map(self._test_node, [n["tag"] for n in pending]))
            for node, delay in zip(pending, delays):
                node["delay"] = delay
        return {
            "selected": str(self.cfg["route"].get("node") or ""),
            "running": self.core.running_pid() is not None,
            "nodes": [{"name": n["name"], "delay": n["delay"]} for n in nodes],
        }

    def _test_node(self, tag: str) -> int | None:
        result = self.core.api_get(
            f"/proxies/{tag}/delay?timeout={TEST_TIMEOUT_MS}&url={TEST_URL}",
            timeout=TEST_TIMEOUT_MS / 1000 + 3,
        ) or {}
        return result.get("delay") or None

    def select_node(self, name: str) -> tuple[bool, str]:
        """指定节点（空字符串 = 自动选择）；代理在运行时自动重启以生效。"""
        valid = {str(node.get("name") or "") for node in self.core.nodes}
        if name and name not in valid:
            return False, "没有这个节点"
        if name == str(self.cfg["route"].get("node") or ""):
            return True, f"当前已是{'节点 ' + name if name else '自动选择'}，无需切换"
        self.cfg["route"]["node"] = name
        save_route_node(name)
        if not self.core.running_pid():
            return True, f"已选择{('节点 ' + name) if name else '自动选择'}，下次启动代理时生效"
        self.core.stop()
        try:
            self.core.start()
        except (CoreError, FileNotFoundError) as exc:
            return False, f"已选择节点，但代理重启失败：{exc}"
        target = f"节点 {name}" if name else "自动选择"
        return True, f"已切换到{target}，代理已重启"

    def state(self) -> dict[str, Any]:
        pid = self.core.running_pid()
        snap = self.attr.snapshot(core_running=pid is not None)
        return {
            "core": {"running": pid is not None, "pid": pid},
            "api_ok": snap.api_ok,
            "node": self.core.current_node(),
            "selected_node": str(self.cfg["route"].get("node") or ""),
            "remind": self.reminder.state(),
            "traffic": self.traffic.state(),
            "totals": {
                "proxied": snap.total_proxied,
                "direct": snap.total_direct,
                "up_rate": snap.total_up_rate,
                "down_rate": snap.total_down_rate,
            },
            "watchlist": self.attr.watchlist,
            "procs": [
                {
                    "name": st.name,
                    "pids": len(st.pids),
                    "proxied": st.proxied,
                    "direct": st.direct,
                    "running": st.running,
                    "up_rate": st.up_rate,
                    "down_rate": st.down_rate,
                }
                for st in snap.procs
            ],
            "conns": [
                {
                    "proc": c.proc,
                    "pid": c.pid,
                    "local": c.local,
                    "remote": c.remote,
                    "host": c.host,
                    "via": "proxy" if c.via_proxy else "direct",
                    "up": c.up,
                    "down": c.down,
                    "metered": c.metered,
                    "up_rate": c.up_rate,
                    "down_rate": c.down_rate,
                    "chain": c.chain,
                    "rule": c.rule,
                }
                for c in snap.conns
            ],
        }

    def start_core(self) -> tuple[bool, str]:
        try:
            pid = self.core.start()
        except (CoreError, FileNotFoundError) as exc:
            return False, str(exc)
        return True, f"代理已启动 (pid {pid})"

    def stop_core(self) -> tuple[bool, str]:
        return True, "代理已停止" if self.core.stop() else "代理本来就没在运行"


def _make_handler(app: App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def _send(self, body: bytes, ctype: str, status: int = 200) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                # 客户端中途断开（关标签页、请求被取消）属于正常情况，忽略即可
                pass

        def _json(self, payload: dict[str, Any], status: int = 200) -> None:
            self._send(
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
                status,
            )

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send((WEB_DIR / "index.html").read_bytes(), CONTENT_TYPES[".html"])
                return
            if path == "/api/state":
                self._json(app.state())
                return
            if path == "/api/nodes":
                self._json(app.node_list())
                return
            if path.startswith("/static/"):
                target = (WEB_DIR / path.removeprefix("/static/")).resolve()
                if WEB_DIR in target.parents and target.is_file():
                    self._send(
                        target.read_bytes(),
                        CONTENT_TYPES.get(target.suffix, "application/octet-stream"),
                    )
                    return
            self._json({"ok": False, "message": "not found"}, 404)

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/node/select":
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                except ValueError:
                    body = {}
                ok, message = app.select_node(str(body.get("name") or ""))
                self._json({"ok": ok, "message": message})
                return
            if path == "/api/core/start":
                ok, message = app.start_core()
                self._json({"ok": ok, "message": message}, 200 if ok else 400)
                return
            if path == "/api/core/stop":
                ok, message = app.stop_core()
                self._json({"ok": ok, "message": message})
                return
            if path == "/api/proxy/refresh":
                ok, message = app.refresh_proxy()
                self._json({"ok": ok, "message": message})
                return
            if path == "/api/app/quit":
                ok, message = app.quit_app()
                self._json({"ok": ok, "message": message})
                return
            if path == "/api/remind/refresh":
                app.reminder.refresh()
                app.traffic.refresh()
                self._json({"ok": True, "message": "已重新查询到期时间与流量"})
                return
            self._json({"ok": False, "message": "not found"}, 404)

    return Handler


class _HttpServer(ThreadingHTTPServer):
    # Windows 上默认的 SO_REUSEADDR 允许两个进程绑定同一端口并互相抢请求，
    # 结果是重复启动后新实例收不到任何请求；关掉它，让第二个实例直接启动失败。
    allow_reuse_address = False


class Server:
    def __init__(self, app: App, host: str = "127.0.0.1", port: int = 8787) -> None:
        self.host = host
        self.port = port
        self.httpd = _HttpServer((host, port), _make_handler(app))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
