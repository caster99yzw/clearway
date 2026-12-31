"""本地 Web 服务：静态页面 + JSON API（纯标准库）。"""

from __future__ import annotations

import copy
import time
import secrets
import logging
from datetime import date
from functools import wraps
from .config import atomic, read_local
from . import maintenance
from .private import protect
import json
import threading
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .attribution import Attribution
from .billing import Billing, stamp
from .config import RUNTIME_DIR, load_config, save_route
from .core import TEST_TIMEOUT_MS, TEST_URL, Core, CoreError
from .remind import Reminder
from .subscription import fetch_nodes, save_nodes
from .traffic import Traffic

AUTO_SELECT_SECONDS = 180  # 自动模式下多久复测一次
AUTO_SAMPLES = 3  # 每个节点连续测几次
AUTO_SWITCH_GAIN = 0.25  # 新节点要比当前节点快这么多（且至少 50 ms）才切换，避免来回跳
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
    atomic(DELAY_CACHE, json.dumps(delays, ensure_ascii=False))


def managed(fn):
    @wraps(fn)
    def call(self, *args, **kwargs):
        with self._manage:
            if self.closing:
                return False, "服务正在退出"
            try:
                return fn(self, *args, **kwargs)
            except Exception as exc:
                logging.warning("%s: %s", fn.__name__, type(exc).__name__)
                return False, str(exc) if isinstance(exc, CoreError) else "操作失败，请检查配置和权限"
    return call


class App:
    """把内核、归属分析包装成给前端调用的接口。"""

    def __init__(self, cfg: dict[str, Any] | None = None) -> None:
        self.cfg = cfg or load_config()
        self.core = Core(self.cfg)
        self.attr = Attribution(self.cfg)
        self.reminder = Reminder(self.cfg)
        self.traffic = Traffic(self.cfg)
        self.billing = Billing(self.cfg)
        self._jms_lock = threading.Lock()
        self.node_result = "待同步"
        self.node_checked = ""
        self.traffic_checked = ""
        self.interval_hours = max(1, int(self.reminder.settings.get("check_interval_hours", 6)))
        self.on_quit: Callable[[], None] | None = None
        self._manage = threading.RLock()
        self._sample_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self.closing = False
        self.wanted = bool(self.core.running_pid())
        self.failures = self.retries = 0
        self.last_health = 0
        self.network = None
        self.last_switch = self.last_test = self.last_retry = 0
        self.events = []
        self.history = {}
        self.alert = ""
        self._sample_time = self._flush_time = 0
        self._node_time = 0
        self._node_info = {}
        self._daily = RUNTIME_DIR / "daily.json"
        try:
            self.daily = json.loads(self._daily.read_text("utf-8"))
            if not isinstance(self.daily, dict) or any(
                not isinstance(apps, dict) or any(
                    not isinstance(values, list) or len(values) != 2 or
                    not all(isinstance(v, int) and v >= 0 for v in values)
                    for values in apps.values()
                ) for apps in self.daily.values()
            ):
                self.daily = {}
        except (ValueError, OSError):
            self.daily = {}
        self._auto_lock = threading.Lock()
        self.probe = Core(self._probe_cfg(), probe=True)
        self._delays: dict[str, int] = _load_delays()
        self._refreshing = False
        self._refresh_lock = threading.Lock()
        self._diagnosis = {"nodes": [], "error": "", "current": ""}

    def _probe_cfg(self) -> dict[str, Any]:
        """测速内核的配置：不开 TUN、没有入口、不分流，只留一个单独端口上的测速接口。"""
        cfg = copy.deepcopy(self.cfg)
        cfg["inbounds"]["tun"] = False
        cfg["route"]["node"] = ""
        cfg["route"]["mode"] = "global"
        cfg["clash_api"]["secret"] = ""
        reserved = {int(cfg["web"]["port"]), int(cfg["inbounds"]["mixed_port"]),
                    int(cfg["clash_api"]["address"].split(":")[-1])}
        probe_port = next(port for port in range(9091, 9095) if port not in reserved)
        cfg["clash_api"]["address"] = f"127.0.0.1:{probe_port}"
        return cfg

    def quit_app(self) -> tuple[bool, str]:
        if self.on_quit is None:
            return False, "当前运行方式不支持退出（命令行模式请直接关闭终端）"
        self.on_quit()
        return True, "Clearway 正在关闭"

    @managed
    def refresh_proxy(self) -> tuple[bool, str]:
        """重新测速：自动模式按稳定性重新选节点，手动模式只重测当前节点。"""
        if not self.core.running_pid():
            return False, "代理未运行，请先启动代理"
        tag = self.core.proxy_tag()
        if tag == "proxy":
            return self.auto_select()
        result = self.core.api_get(
            f"/proxies/{tag}/delay?timeout={TEST_TIMEOUT_MS}&url={TEST_URL}", timeout=8
        )
        node = self.core.current_node()
        if node.get("name"):
            self.record(node["name"], (result or {}).get("delay"))
        delay = f"（{node['delay']} ms）" if node.get("delay") else ""
        if result is None or not node.get("name"):
            return False, "测速失败，内核接口没有响应"
        return True, f"当前为手动指定的节点：{node['name']}{delay}。选择“自动选择”可恢复自动选择"

    def _measure(self, rounds: int) -> dict[str, list[int]]:
        """每个节点连续测 rounds 次，返回 {标签: [各次延迟]}；测不通的节点不再重复测。"""
        tags = [f"node-{index}" for index in range(1, len(self.core.nodes) + 1)]
        samples: dict[str, list[int]] = {tag: [] for tag in tags}
        for _ in range(rounds):
            if not tags or self.closing:
                break
            with ThreadPoolExecutor(min(8, len(tags))) as pool:
                results = list(zip(tags, pool.map(self._test_node, tags, [self.core] * len(tags))))
            tags = []
            for tag, delay in results:
                if delay is not None:
                    samples[tag].append(delay)
                    tags.append(tag)
        return samples

    def note(self, message):
        self.events = ([time.strftime("%H:%M:%S ") + message] + self.events)[:20]

    def record(self, name, delay):
        if delay is None:
            self._delays.pop(name, None)
        else:
            self._delays[name] = delay
        self.history[name] = (self.history.get(name, []) + [delay])[-30:]

    @managed
    def auto_select(self, failed="") -> tuple[bool, str]:
        """自动模式选节点：按几次测速的平均值选（偶发卡顿也会算进去），而不是只看一次。"""
        if not self._auto_lock.acquire(blocking=False):
            return False, "正在测速，请稍候"
        try:
            samples = self._measure(AUTO_SAMPLES)
            self.last_test = time.monotonic()
            for tag, values in samples.items():
                self.record(self.core.describe(tag), int(sum(values)/len(values)) if values else None)
            _save_delays(self._delays)
            scored = {tag: sum(v)/len(v) for tag, v in samples.items() if v}
            if failed in scored and len(scored) > 1:
                del scored[failed]
            if not scored:
                self.alert = "所有节点都测不通，稍后重试"
                return False, self.alert
            best = min(scored, key=lambda tag: (-len(samples[tag]), scored[tag]))
            current = str((self.core.api_get("/proxies/proxy") or {}).get("now") or "")
            if current in scored and len(samples[current]) == AUTO_SAMPLES:
                gain = max(50, scored[current] * AUTO_SWITCH_GAIN)
                if scored[current] - scored[best] <= gain or (self.last_switch and time.monotonic() - self.last_switch < 120):
                    best = current
            if best != current:
                if not self.core.api_select(best):
                    self.alert = "内核未接受节点切换"
                    return False, self.alert
                self._node_time = 0
                self.last_switch = time.monotonic()
                reason = "故障转移" if failed or current not in scored else "稳定性和延迟选优"
                self.note(reason + " → " + self.core.describe(best))
            self.alert = ""
            self.failures = 0
            name = self.core.describe(best)
            if self.cfg["route"].get("auto_node") != name:
                save_route("auto_node", name)
                self.cfg["route"]["auto_node"] = name
            failed = len(samples) - len(scored)
            extra = f"；{failed} 个节点测不通" if failed else ""
            return True, (
                f"按稳定性选择节点 {self.core.describe(best)}（平均 {scored[best]:.0f} ms）{extra}"
            )
        finally:
            self._auto_lock.release()

    @managed
    def auto_select_tick(self):
        now = time.monotonic()
        if not self.wanted:
            return
        if not self.core.running_pid():
            self.alert = "内核意外退出"
            if self.retries >= 3:
                self.alert += "，已停止重试，请手动启动"
            elif now - self.last_retry >= 30 * 2 ** self.retries:
                self.last_retry = now
                self.retries += 1
                self.note("尝试恢复内核 " + str(self.retries))
                self._start_checked()
                self.alert = ""
                self.last_test = 0
            return
        if now - self.last_retry > 300:
            self.retries = 0
        network = maintenance.network_signature()
        if (self.network is not None and network != self.network) or (
            self.last_health and time.time() - self.last_health > 90
        ):
            self.last_test = self.last_switch = 0
            self.failures = 0
            self.note("网络变化或恢复运行，重新检测节点")
        self.last_health = time.time()
        self.network = network
        info = self.core.api_get("/proxies/proxy") or {}
        tag = info.get("now")
        delay = self._test_node(tag, self.core) if tag else None
        self.failures = self.failures + 1 if delay is None else 0
        if tag:
            self.record(self.core.describe(tag), delay)
        if delay:
            self.alert = ""
        if self.failures >= 2:
            self.alert = "当前节点连续两次检测失败"
        due = not self.last_test or now - self.last_test >= AUTO_SELECT_SECONDS
        if self.core.proxy_tag() == "proxy" and (self.failures >= 2 or (delay and due)):
            return self.auto_select(tag if self.failures >= 2 else "")

    def jms_state(self):
        billing = self.billing.state()
        return {"busy": self._jms_lock.locked(),
                "billing": {key: billing.get(key) for key in ("reading", "enabled", "message", "checked")},
                "nodes": self.node_result, "node_checked": self.node_checked}

    def refresh_jms(self):
        if self.closing or not self._jms_lock.acquire(False):
            return False, "同步中，请稍候"

        def work():
            try:
                for job in (self.sync_nodes, self.refresh_traffic, self.reminder.refresh, self.billing.refresh):
                    if self.closing:
                        break
                    try:
                        job()
                    except Exception as exc:
                        logging.warning("JMS %s: %s", getattr(job, "__name__", "task"), type(exc).__name__)
            finally:
                self._jms_lock.release()

        threading.Thread(target=work, daemon=True).start()
        return True, "已启动同步"

    def refresh_traffic(self):
        self.traffic.refresh()
        if not self.traffic.state()["error"]:
            self.traffic_checked = stamp()

    def sync_nodes(self) -> str:
        result = self._sync_nodes()
        if result != "订阅更新中":
            self.node_result = result
            if result in ("节点无变化", "订阅已更新"):
                self.node_checked = stamp()
        return result

    def _sync_nodes(self) -> str:
        if not self._sync_lock.acquire(False):
            return "订阅更新中"
        try:
            nodes = fetch_nodes(self.cfg)
            names = [n.get("name") for n in nodes]
            if not nodes or not all(names) or len(set(names)) != len(names):
                return "节点名称缺失或重复，已保留旧订阅"
            if any(not n.get("server") or not 0 < int(n["server_port"]) <= 65535
                   or not (n.get("password") if n.get("type") == "shadowsocks" else n.get("uuid"))
                   for n in nodes):
                return "节点数据不完整，已保留旧订阅"
            with self._manage:
                candidate = copy.deepcopy(self.cfg)
                candidate["route"]["node"] = ""
                if self.closing or not Core(candidate, nodes=nodes).check()[0]:
                    return "未应用订阅"
                if self.core.running_pid():
                    _ = self.core.nodes  # 保留与运行中标签一致的快照
                if not save_nodes(nodes):
                    return "节点无变化"
                if not self.core.running_pid():
                    self.core.reload_nodes()
                self.probe.reload_nodes()
                self.note("订阅已更新，下次启动代理时应用")
                return "订阅已更新"
        except Exception as exc:
            return "订阅更新失败：" + type(exc).__name__
        finally:
            self._sync_lock.release()

    def open_renew(self) -> tuple[bool, str]:
        """用系统默认浏览器打开续费页面（网址在 config.json 的 remind.url）。"""
        url = str(self.reminder.settings.get("url") or "").strip()
        if not url.startswith(("https://", "http://")):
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
            history = self.history.get(name, [])
            score = round(100 * sum(max(0, 1 - d/1500) if d else 0 for d in history)/len(history)) if history else None
            nodes.append({"name": name, "delay": self._delays.get(name), "history": history, "score": score})
        return {
            "selected": str(self.cfg["route"].get("node") or ""),
            "running": running,
            "refreshing": self._refreshing,
            "nodes": nodes,
        }

    def diagnosis(self):
        with self._refresh_lock:
            return {**copy.deepcopy(self._diagnosis), "refreshing": self._refreshing}

    def start_refresh(self) -> dict[str, Any]:
        """The picker and diagnostics share one run, but never reuse old samples."""
        with self._refresh_lock:
            if self.closing:
                return {"ok": False, "refreshing": False}
            if self._refreshing:
                return {"ok": True, "refreshing": True}
            self._diagnosis = {"nodes": [], "error": "", "current": ""}
            self._refreshing = True
        threading.Thread(target=self._refresh_worker, daemon=True).start()
        return {"ok": True, "refreshing": True}

    def _refresh_worker(self):
        error = ""
        try:
            with self._manage:
                if self.closing:
                    return
                if self.core.running_pid():
                    self._measure_into(self.core)
                else:
                    if self.probe.running_pid():
                        self.probe.stop()
                    self.probe.start()
                    try:
                        self._measure_into(self.probe)
                    finally:
                        self.probe.stop()
                _save_delays(self._delays)
        except CoreError as exc:
            error = str(exc)
        except (FileNotFoundError, ValueError, KeyError):
            error = "请检查节点文件和内核配置"
        except Exception as exc:
            logging.warning("diagnostics: %s", type(exc).__name__)
            error = "诊断未完成，请重试"
        finally:
            with self._refresh_lock:
                self._diagnosis["error"] = error
                self._refreshing = False

    def _measure_into(self, core: Core) -> None:
        rows = [{"tag": f"node-{i}", "name": str(n.get("name") or f"node-{i}"),
                 "delay": None, "status": "pending"} for i, n in enumerate(core.nodes, 1)]
        if not rows:
            raise CoreError("没有可用节点")
        with self._refresh_lock:
            self._diagnosis["nodes"] = rows
        group = core.api_get("/proxies/proxy")
        if not group:
            raise CoreError("内核控制接口未响应，无法检测节点")
        if core is self.core:
            with self._refresh_lock:
                self._diagnosis["current"] = group.get("now", "")
        with ThreadPoolExecutor(min(8, len(rows))) as pool:
            jobs = {pool.submit(self._test_node, row["tag"], core): row for row in rows}
            for job in as_completed(jobs):
                row = jobs[job]
                try:
                    delay = job.result()
                except Exception:
                    delay = None
                self.record(row["name"], delay)
                with self._refresh_lock:
                    row.update(delay=delay, status="ok" if delay else "failed")
        if not any(row["delay"] for row in rows) and not core.api_get("/version"):
            raise CoreError("内核连接中断，请重新检测")

    def _test_node(self, tag: str, core: Core) -> int | None:
        result = core.api_get(
            f"/proxies/{tag}/delay?timeout={TEST_TIMEOUT_MS}&url={TEST_URL}",
            timeout=TEST_TIMEOUT_MS / 1000 + 3,
        ) or {}
        delay = result.get("delay")
        return delay if isinstance(delay, int) and delay > 0 else None

    @managed
    def select_node(self, name: str) -> tuple[bool, str]:
        tag = self.core._tag_for(name) if name else ""
        if name and not tag:
            return False, "没有这个节点"
        running = self.core.running_pid()
        old = (self.core.api_get("/proxies/proxy") or {}).get("now") if running else ""
        if running and tag and not self.core.api_select(tag):
            return False, "切换失败，已保留原节点"
        try:
            save_route("node", name)
        except Exception:
            if old and tag:
                self.core.api_select(old)
            raise
        self.cfg["route"]["node"] = name
        self.failures = 0
        self._node_time = 0
        self.alert = ""
        self.note("手动选择 → " + (name or "自动"))
        if running and not name:
            return self.auto_select()
        return True, "已选择 " + (name or "自动")

    def _format_chain(self, chain: str) -> str:
        if not chain:
            return ""
        parts = [p.strip() for p in chain.split("›") if p.strip()]
        if len(parts) > 1 and "proxy" in parts:
            parts = [p for p in parts if p != "proxy"]
        return " › ".join(self.core.describe(p) for p in parts)

    def state(self) -> dict[str, Any]:
        pid = self.core.running_pid()
        snap = self.sample()
        with self._sample_lock:
            if not self._node_time or time.monotonic() - self._node_time > 2:
                self._node_info = self.core.current_node()
                self._node_time = time.monotonic()
        return {
            "core": {"running": pid is not None, "pid": pid},
            "api_ok": snap.api_ok,
            "alert": self.alert,
            "fallback": self.core._force_global and bool(pid),
            "event": self.events[:1],
            "node": self._node_info if pid else {},
            "selected_node": str(self.cfg["route"].get("node") or ""),
            "remind": self.reminder.state(self.billing.state()),
            "jms": self.jms_state(),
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

    def sample(self):
        with self._sample_lock:
            now = time.monotonic()
            if self._sample_time and now - self._sample_time < 0.85:
                return self._snapshot
            self._snapshot = self.attr.snapshot(core_running=bool(self.core.running_pid()))
            self._sample_time = now
            today = self.daily.setdefault(date.today().isoformat(), {})
            for proc, delta in self.attr.deltas.items():
                values = today.setdefault(proc, [0, 0])
                values[0] += delta[0]
                values[1] += delta[1]
            if now - self._flush_time >= 60:
                self.flush()
            return self._snapshot

    def flush(self):
        self.daily = dict(sorted(self.daily.items())[-31:])
        atomic(self._daily, json.dumps(self.daily))
        self._flush_time = time.monotonic()

    @managed
    def start_core(self) -> tuple[bool, str]:
        if self.core.running_pid():
            return False, "内核已在运行"
        pid = self._start_checked()
        self.wanted = True
        self.retries = self.failures = 0
        self.last_retry = self.last_switch = self.last_test = 0
        self.alert = ""
        message = f"代理已启动 (pid {pid})"
        if self.core._force_global:
            message += "，规则集不可用，暂时使用全局模式"
        if self.core.proxy_tag() == "proxy":
            threading.Thread(target=self.initial_test, daemon=True).start()
        threading.Thread(target=self.sync_nodes, daemon=True).start()
        return True, message

    def _start_checked(self):
        good = RUNTIME_DIR / "last-good-nodes.json"
        try:
            pid = self.core.start()
        except (CoreError, ValueError, KeyError, OSError):
            if not good.exists() or self.core.running_pid():
                raise
            nodes = read_local(good)
            try:
                unchanged = nodes == self.core.nodes
            except (OSError, ValueError, TypeError):
                unchanged = False
            if unchanged:
                raise
            self.core._nodes = nodes
            self.core._fixed = True
            try:
                pid = self.core.start()
                self.note("已回滚到上次可启动的节点列表")
            finally:
                self.core._fixed = False
        self._node_time = 0
        try:
            atomic(good, protect(json.dumps(self.core.nodes)))
        except OSError:
            self.note("未能更新节点备份")
        return pid

    def initial_test(self):
        with self._manage:
            if self.wanted and self.core.proxy_tag() == "proxy":
                self.auto_select()

    @managed
    def stop_core(self) -> tuple[bool, str]:
        self.wanted = False
        self.alert = ""
        self._node_time = 0
        stopped = self.core.stop()
        if maintenance.residual_tun(self.cfg):
            self.alert = "停止后测试路由仍经过 TUN，请检查其他代理及系统网络设置"
            return False, self.alert
        return True, "代理已停止" if stopped else "代理本来就没在运行"

    @managed
    def recover(self):
        restart = self.wanted or self.core.running_pid()
        self.wanted = False
        self.probe.stop()
        self.core.stop()
        if restart:
            return self.start_core()
        if maintenance.residual_tun(self.cfg):
            return False, "测试路由仍经过 TUN，请检查其他代理及系统网络设置"
        return True, "已清理 Clearway 进程记录，未更改系统网络设置"

    def shutdown(self):
        with self._manage:
            self.closing = True
            self.wanted = False
            for engine in (self.probe, self.core):
                try:
                    engine.stop()
                except (CoreError, OSError):
                    logging.error("内核未确认退出")
            if maintenance.residual_tun(self.cfg):
                logging.warning("退出时测试路由仍经过 TUN")
            with self._sample_lock:
                self.flush()


def _make_handler(app: App) -> type[BaseHTTPRequestHandler]:
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def allowed(self):
            host = self.headers.get("Host", "")
            port = self.server.server_port
            origin = self.headers.get("Origin")
            if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                return False
            if origin and origin != "http://" + host:
                return False
            if self.headers.get("Sec-Fetch-Site", "none") not in ("none", "same-origin"):
                return False
            if self.path.startswith("/api/"):
                return self.headers.get("X-Clearway") == token
            return True

        def dispatch(self, handler):
            if not self.allowed():
                self._json({"ok": False, "message": "请求未授权"}, 403)
                return
            try:
                handler()
            except Exception as exc:
                logging.warning("HTTP: %s", type(exc).__name__)
                self._json({"ok": False, "message": "操作失败，请检查配置或网络"}, 500)

        def do_GET(self):
            self.dispatch(self.get_request)

        def do_POST(self):
            self.dispatch(self.post_request)

        def log_message(self, *args: Any) -> None:
            pass

        def _send(self, body: bytes, ctype: str, status: int = 200) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'nonce-" + token + "'; frame-ancestors 'none'; base-uri 'none'")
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

        def get_request(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send((WEB_DIR / "index.html").read_bytes().replace(b"__TOKEN__", token.encode()), CONTENT_TYPES[".html"])
                return
            if path == "/api/diagnose":
                self._json(app.diagnosis())
                return
            if path == "/api/tools":
                with app._sample_lock:
                    daily = copy.deepcopy(app.daily)
                self._json({"daily": daily, "events": app.events, "nodes": app.node_list()["nodes"],
                            "startup": maintenance.startup()})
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

        def post_request(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/diagnose":
                self._json(app.start_refresh())
                return
            if path == "/api/version":
                self._json({"ok": True, "message": "当前 " + maintenance.version(app.core)
                            + " · 最新稳定版 " + maintenance.latest()})
                return
            if path in ("/api/startup/on", "/api/startup/off"):
                enabled = maintenance.startup(path.endswith("/on"))
                self._json({"ok": True, "message": "登录启动已" + ("开启" if enabled else "关闭")})
                return
            if path == "/api/recover":
                ok, message = app.recover()
                self._json({"ok": ok, "message": message})
                return
            if path == "/api/nodes/refresh":
                self._json(app.start_refresh())
                return
            if path == "/api/node/select":
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if not 0 < length <= 2048:
                        raise ValueError
                    body = json.loads(self.rfile.read(length))
                    if not isinstance(body, dict) or not isinstance(body.get("name"), str):
                        raise ValueError
                except ValueError:
                    self._json({"ok": False, "message": "节点参数无效"}, 400)
                    return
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
            actions = {"/api/remind/refresh": app.refresh_jms, "/api/jms/login": app.billing.login,
                       "/api/jms/chrome": lambda: app.billing.login(chrome=True),
                       "/api/jms/disable": app.billing.disable}
            if path in actions:
                ok, message = actions[path]()
                self._json({"ok": ok, "message": message})
                return
            self._json({"ok": False, "message": "not found"}, 404)

    return Handler


class _HttpServer(ThreadingHTTPServer):
    # Windows 上默认的 SO_REUSEADDR 允许两个进程绑定同一端口并互相抢请求，
    # 结果是重复启动后新实例收不到任何请求；关掉它，让第二个实例直接启动失败。
    allow_reuse_address = False


class Server:
    def __init__(self, app: App, host: str = "127.0.0.1", port: int = 8787) -> None:
        if host not in ("localhost", "127.0.0.1"):
            raise ValueError("面板必须绑定本机")
        self.host = host
        self.port = port
        self.httpd = _HttpServer((host, port), _make_handler(app))
        self.port = self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
