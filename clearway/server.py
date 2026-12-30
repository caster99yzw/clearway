"""本地 Web 服务：静态页面 + JSON API（纯标准库）。"""

from __future__ import annotations

import copy
import json
import threading
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .attribution import Attribution
from .config import RUNTIME_DIR, load_config, save_route
from .core import TEST_TIMEOUT_MS, TEST_URL, Core, CoreError
from .remind import Reminder
from .subscription import fetch_nodes, save_nodes
from .traffic import Traffic

AUTO_SELECT_SECONDS = 600  # 自动模式下多久复测一次
AUTO_SAMPLES = 3  # 每个节点连续测几次
AUTO_SWITCH_GAIN = 0.25  # 新节点要比当前节点快这么多（且至少 50 ms）才切换，避免来回跳
PROBE_API_ADDRESS = "127.0.0.1:9091"  # 测速内核的接口地址，与正式内核分开
DELAY_CACHE = RUNTIME_DIR / "node-delays.json"  # 上次测到的各节点延迟

WEB_DIR = Path(__file__).resolve().parent / "web"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
}


def _load_delays() -> dict[str, int]:
    try:
        data = json.loads(DELAY_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, int)}


def _save_delays(delays: dict[str, int]) -> None:
    """记住这次测到的延迟，代理没启动时也能直接显示上次的数字。"""
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    DELAY_CACHE.write_text(json.dumps(delays, ensure_ascii=False), encoding="utf-8")


class App:
    """把内核、归属分析包装成给前端调用的接口。"""

    def __init__(self, cfg: dict[str, Any] | None = None) -> None:
        self.cfg = cfg or load_config()
        self.core = Core(self.cfg)
        self.attr = Attribution(self.cfg)
        self.reminder = Reminder(self.cfg)
        self.traffic = Traffic(self.cfg)
        self.on_quit: Callable[[], None] | None = None
        self._auto_lock = threading.Lock()
        self.probe = Core(self._probe_cfg(), probe=True)
        self._delays: dict[str, int] = _load_delays()
        self._refreshing = False
        self._refresh_lock = threading.Lock()

    def _probe_cfg(self) -> dict[str, Any]:
        """测速内核的配置：不开 TUN、没有入口、不分流，只留一个单独端口上的测速接口。"""
        cfg = copy.deepcopy(self.cfg)
        cfg["inbounds"]["tun"] = False
        cfg["route"]["node"] = ""
        cfg["route"]["mode"] = "global"
        cfg["clash_api"]["address"] = PROBE_API_ADDRESS
        return cfg

    def quit_app(self) -> tuple[bool, str]:
        if self.on_quit is None:
            return False, "当前运行方式不支持退出（命令行模式请直接关闭终端）"
        self.on_quit()
        return True, "Clearway 正在关闭"

    def refresh_proxy(self) -> tuple[bool, str]:
        """重新测速：自动模式按稳定性重新选节点，手动模式只重测当前节点。"""
        if not self.core.running_pid():
            return False, "代理未运行，请先启动代理"
        tag = self.core.proxy_tag()
        if tag == "proxy":
            return self.auto_select()
        result = self.core.api_get(
            f"/proxies/{tag}/delay?timeout={TEST_TIMEOUT_MS}&url={TEST_URL}", timeout=60
        )
        node = self.core.current_node()
        delay = f"（{node['delay']} ms）" if node.get("delay") else ""
        if result is None or not node.get("name"):
            return False, "测速失败，内核接口没有响应"
        return True, f"当前为手动指定的节点：{node['name']}{delay}。选择“自动选择”可恢复自动选择"

    def _measure(self, rounds: int) -> dict[str, list[int]]:
        """每个节点连续测 rounds 次，返回 {标签: [各次延迟]}；测不通的节点不再重复测。"""
        tags = [f"node-{index}" for index in range(1, len(self.core.nodes) + 1)]
        samples: dict[str, list[int]] = {tag: [] for tag in tags}
        for _ in range(rounds):
            with ThreadPoolExecutor(len(tags)) as pool:
                delays = list(pool.map(self._test_node, tags, [self.core] * len(tags)))
            tags = [tag for tag, delay in zip(tags, delays) if delay is not None]
            for tag, delay in zip(tags, delays):
                samples[tag].append(delay)
            if not tags:
                break
        return samples

    def auto_select(self) -> tuple[bool, str]:
        """自动模式选节点：按几次测速的平均值选（偶发卡顿也会算进去），而不是只看一次。"""
        if not self._auto_lock.acquire(blocking=False):
            return False, "正在测速，请稍候"
        try:
            samples = self._measure(AUTO_SAMPLES)
            self._delays.update(
                {
                    self.core.describe(tag): int(sum(s) / len(s))
                    for tag, s in samples.items()
                    if s
                }
            )
            _save_delays(self._delays)
            scored = {tag: sum(s) / len(s) for tag, s in samples.items() if s}
            if not scored:
                return False, "所有节点都测不通"
            best = min(scored, key=lambda tag: (len(samples[tag]) < AUTO_SAMPLES, scored[tag]))
            current = str((self.core.api_get("/proxies/proxy") or {}).get("now") or "")
            stable = current in scored and len(samples[current]) == AUTO_SAMPLES
            gain = max(50, scored[current] * AUTO_SWITCH_GAIN)
            if stable and scored[current] - scored[best] <= gain:
                best = current
            if not self.core.api_select(best):
                return False, "测速完成，但内核没有接受节点切换"
            self.cfg["route"]["auto_node"] = self.core.describe(best)
            save_route("auto_node", self.cfg["route"]["auto_node"])
            failed = len(samples) - len(scored)
            extra = f"；{failed} 个节点测不通" if failed else ""
            return True, (
                f"按稳定性选择节点 {self.core.describe(best)}（平均 {scored[best]:.0f} ms）{extra}"
            )
        finally:
            self._auto_lock.release()

    def auto_select_tick(self) -> None:
        """定时复测并按稳定性换节点，仅在自动模式、内核运行时生效。"""
        if self.core.proxy_tag() == "proxy" and self.core.running_pid():
            self.auto_select()

    def sync_nodes(self) -> str:
        """从 Just My Socks 订阅接口拉取节点列表并写入 nodes.json；拉取失败时保留原有节点。"""
        try:
            nodes = fetch_nodes(self.cfg)
        except Exception as exc:
            return f"节点订阅更新失败：{exc}"
        if not save_nodes(nodes):
            return "节点无变化"
        self.core.reload_nodes()
        self.probe.reload_nodes()
        return "节点列表已更新，下次启动代理时生效"

    def open_renew(self) -> tuple[bool, str]:
        """用系统默认浏览器打开续费页面（网址在 config.json 的 remind.url）。"""
        url = str(self.reminder.settings.get("url") or "").strip()
        if not url:
            return False, "未配置续费网址，请在 config.json 的 remind.url 里填写"
        if not webbrowser.open(url):
            return False, f"打开失败，请手动访问：{url}"
        return True, "已打开续费页面"

    def node_list(self) -> dict[str, Any]:
        """立刻返回节点列表：运行中的节点用实时延迟，其余用上次记下的数字，不做测速。"""
        running = self.core.running_pid() is not None
        nodes = []
        for index, node in enumerate(self.core.nodes, start=1):
            tag = f"node-{index}"
            name = str(node.get("name") or tag)
            delay = None
            if running:
                delay = self.core._last_delay(self.core.api_get(f"/proxies/{tag}") or {})
            if delay is None:
                delay = self._delays.get(name)
            nodes.append({"name": name, "delay": delay})
        return {
            "selected": str(self.cfg["route"].get("node") or ""),
            "running": running,
            "refreshing": self._refreshing,
            "nodes": nodes,
        }

    def start_refresh(self) -> dict[str, Any]:
        """后台测速并逐个更新延迟，立即返回；前端轮询 node_list 拿最新数字。"""
        with self._refresh_lock:
            if self._refreshing:
                return {"ok": True, "refreshing": True}
            self._refreshing = True
        threading.Thread(target=self._refresh_worker, daemon=True).start()
        return {"ok": True, "refreshing": True}

    def _refresh_worker(self) -> None:
        try:
            if self.core.running_pid():
                self._measure_into(self.core)
            else:
                if self.probe.running_pid():
                    self.probe.stop()
                try:
                    self.probe.start()
                except (CoreError, FileNotFoundError):
                    return
                try:
                    self._measure_into(self.probe)
                finally:
                    self.probe.stop()
            _save_delays(self._delays)
        finally:
            self._refreshing = False

    def _measure_into(self, core: Core) -> None:
        """并发测各节点，谁先测完就先把谁的延迟写进 self._delays，供前端逐步显示。"""
        names = {
            f"node-{i}": str(n.get("name") or f"node-{i}")
            for i, n in enumerate(self.core.nodes, start=1)
        }
        with ThreadPoolExecutor(len(names)) as pool:
            futures = {pool.submit(self._test_node, tag, core): tag for tag in names}
            for future in as_completed(futures):
                delay = future.result()
                if delay is not None:
                    self._delays[names[futures[future]]] = delay

    def _test_node(self, tag: str, core: Core) -> int | None:
        result = core.api_get(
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
        save_route("node", name)
        if not self.core.running_pid():
            return True, f"已选择{('节点 ' + name) if name else '自动选择'}，下次启动代理时生效"
        self.core.stop()
        try:
            self.core.start()
        except (CoreError, FileNotFoundError) as exc:
            return False, f"已选择节点，但代理重启失败：{exc}"
        target = f"节点 {name}" if name else "自动选择"
        if not name:
            ok, note = self.auto_select()
            if ok:
                return True, f"已切换到{target}，代理已重启，{note}"
        return True, f"已切换到{target}，代理已重启"

    def _format_chain(self, chain: str) -> str:
        if not chain:
            return ""
        parts = [p.strip() for p in chain.split("›") if p.strip()]
        if len(parts) > 1 and "proxy" in parts:
            parts = [p for p in parts if p != "proxy"]
        return " › ".join(self.core.describe(p) for p in parts)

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
                    "chain": self._format_chain(c.chain),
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
        message = f"代理已启动 (pid {pid})"
        if self.core.proxy_tag() == "proxy":
            ok, note = self.auto_select()
            if ok:
                message += f"，{note}"
        # 代理已经连上，这时拉节点订阅才通；放到后台做，不拖慢启动
        threading.Thread(target=self.sync_nodes, daemon=True).start()
        return True, message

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
            if path == "/api/nodes/refresh":
                self._json(app.start_refresh())
                return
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
            if path == "/api/remind/open":
                ok, message = app.open_renew()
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
