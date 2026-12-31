"""sing-box 内核：生成配置、启停、校验。

只做「外壳」：协议层全部交给 sing-box，本模块负责把你的节点参数
翻译成 sing-box 1.12 的配置，并管理进程生命周期。
"""

from __future__ import annotations

import json
import hashlib
import secrets
import tempfile
import threading
import msvcrt
from contextlib import contextmanager
from . import process
from .config import ROOT, atomic, LOCAL_HTTP
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

from . import winapi
from .config import RUNTIME_DIR, load_config, load_nodes, resolve_path

RULE_SETS = {
    "geosite-cn": "https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-cn.srs",
    "geoip-cn": "https://raw.githubusercontent.com/SagerNet/sing-geoip/rule-set/geoip-cn.srs",
}
TEST_URL = "https://www.gstatic.com/generate_204"
TEST_TIMEOUT_MS = 5000
BUNDLED_HASH = "6d35e8635c7956f69cdd63abfcdaee1ce6937f176a34458f05c7b0ae0ce6d926"
_management = threading.RLock()


class CoreError(RuntimeError):
    pass


@contextmanager
def lifecycle():
    """Serialize launches and stops across the tray, CLI and test core."""
    with _management:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with (RUNTIME_DIR / "lifecycle.lock").open("a+b") as lock:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise CoreError("另一个进程正在启停内核，请稍后重试") from exc
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


class Core:
    def __init__(
        self,
        cfg: dict[str, Any] | None = None,
        nodes: list[dict[str, Any]] | None = None,
        probe: bool = False,
    ) -> None:
        self.cfg = cfg or load_config()
        self._child = None
        self._nodes = nodes
        self._fixed = nodes is not None
        api = self.cfg["clash_api"]
        if api["address"].split(":")[0] not in ("127.0.0.1", "localhost"):
            raise CoreError("内核控制接口必须绑定本机")
        self._configured_secret = api.get("secret", "")
        self._force_global = False
        # probe：只用来测速的临时内核，文件和正式内核分开存放
        self.probe = probe
        self.core_path = resolve_path(self.cfg["core"]["path"])
        self.config_path = RUNTIME_DIR / ("probe.json" if probe else "singbox.json")
        self.log_path = RUNTIME_DIR / ("probe.log" if probe else "singbox.log")
        self.pid_path = RUNTIME_DIR / ("probe.pid" if probe else "core.pid")

        if not self._fixed and self.pid_path.exists() and self.config_path.exists() and self.running_pid():
            try:
                active = json.loads(self.config_path.read_text("utf-8"))
                api["secret"] = active["experimental"]["clash_api"]["secret"]
                self._force_global = (self.cfg["route"].get("mode") == "split"
                                      and not active["route"].get("rule_set"))
            except (OSError, ValueError, KeyError, TypeError):
                pass

    @property
    def nodes(self) -> list[dict[str, Any]]:
        if self._nodes is None:
            self._nodes = load_nodes()
        return self._nodes

    def reload_nodes(self) -> None:
        """订阅更新了节点文件后，下次用到时重新读取。"""
        self._nodes = None

    @staticmethod
    def _node_outbound(node: dict[str, Any], tag: str) -> dict[str, Any]:
        ntype = node.get("type", "vless")
        out: dict[str, Any] = {
            "type": ntype,
            "tag": tag,
            "server": node["server"],
            "server_port": int(node["server_port"]),
        }
        if ntype == "shadowsocks":
            out["method"] = node.get("method", "aes-256-gcm")
            out["password"] = node.get("password", "")
            return out

        tls = node.get("tls") or {}
        out["uuid"] = node.get("uuid", "")
        if node.get("flow"):
            out["flow"] = node["flow"]
        out["tls"] = {
            "enabled": True,
            "server_name": tls.get("server_name", ""),
            "utls": {"enabled": True, "fingerprint": tls.get("fingerprint", "chrome")},
        }
        reality = tls.get("reality")
        if reality:
            out["tls"]["reality"] = {
                "enabled": True,
                "public_key": reality.get("public_key", ""),
                "short_id": reality.get("short_id", ""),
            }
        return out

    def build_config(self) -> dict[str, Any]:
        if self.cfg["route"].get("mode", "split") not in ("global", "split"):
            raise CoreError("未知的路由模式")
        if not self.nodes:
            raise CoreError("nodes.json 里没有可用节点")
        if self.cfg["route"].get("node") and self.proxy_tag() == "proxy":
            raise CoreError("指定节点已不在订阅中，请重新选择节点或改用自动模式")

        node_tags: list[str] = []
        outbounds: list[dict[str, Any]] = []
        for index, node in enumerate(self.nodes, start=1):
            tag = f"node-{index}"
            outbounds.append(self._node_outbound(node, tag))
            node_tags.append(tag)
        last = self._tag_for(self.cfg["route"].get("node")) or self._tag_for(
            self.cfg["route"].get("auto_node")
        )
        outbounds.insert(0, {
            "type": "selector", "tag": "proxy", "outbounds": node_tags,
            "default": last or node_tags[0],
        })
        outbounds.append({"type": "direct", "tag": "direct"})

        inb = self.cfg["inbounds"]
        inbounds: list[dict[str, Any]] = []
        # 测速内核不需要任何入口，只留一个测速接口
        if not self.probe:
            inbounds.append(
                {
                    "type": "mixed",
                    "tag": "mixed-in",
                    "listen": "127.0.0.1",
                    "listen_port": int(inb["mixed_port"]),
                }
            )
            if inb.get("tun", True):
                inbounds.append(
                    {
                        "type": "tun",
                        "tag": "tun-in",
                        "address": [inb.get("tun_address", "172.19.0.1/30")],
                        "auto_route": True,
                        "strict_route": bool(inb.get("strict_route", True)),
                        "stack": inb.get("stack", "system"),
                    }
                )

        dns: dict[str, Any] = {
            "servers": [
                {"tag": "dns-remote", "type": "tls", "server": "1.1.1.1", "detour": "proxy"},
                {"tag": "dns-local", "type": "udp", "server": "223.5.5.5"},
            ],
            "final": "dns-remote",
        }
        # 按进程分流：排在规则集之前，优先于 geosite/geoip 判断；split 和 global 模式下都生效
        process_rules = [
            {
                "process_name": list(rule["process"]),
                "action": "route",
                "outbound": rule.get("outbound", "direct"),
            }
            for rule in self.cfg["route"].get("process_rules", [])
            if rule.get("process")
        ]
        route: dict[str, Any] = {
            "rules": [
                {"action": "sniff"},
                {"protocol": "dns", "action": "hijack-dns"},
                {"ip_is_private": True, "action": "route", "outbound": "direct"},
                *process_rules,
            ],
            "final": "proxy",
            "auto_detect_interface": True,
            "default_domain_resolver": "dns-local",
        }
        mode = "global" if self._force_global else self.cfg["route"].get("mode", "split")
        if mode == "split":
            route["rules"].append(
                {"rule_set": ["geosite-cn", "geoip-cn"], "action": "route", "outbound": "direct"}
            )
            route["rule_set"] = [
                {
                    "tag": tag,
                    "type": "remote",
                    "format": "binary",
                    "url": url,
                    "download_detour": "proxy",
                }
                for tag, url in RULE_SETS.items()
            ]
            dns["rules"] = [{"rule_set": "geosite-cn", "server": "dns-local"}]

        api = self.cfg["clash_api"]
        return {
            "log": {"level": "warn", "timestamp": True},
            "dns": dns,
            "inbounds": inbounds,
            "outbounds": outbounds,
            "route": route,
            "experimental": {
                "clash_api": {
                    "external_controller": api["address"],
                    "secret": api.get("secret", ""),
                },
                "cache_file": {
                    "enabled": True,
                    "path": str(RUNTIME_DIR / ("probe.db" if self.probe else "cache.db")),
                },
            },
        }

    def verify_binary(self):
        if not self.core_path.is_file():
            raise CoreError("找不到 sing-box")
        digest = hashlib.sha256(self.core_path.read_bytes()).hexdigest()
        expected = self.cfg["core"].get("sha256")
        if not expected and self.core_path.resolve() == (ROOT / "bin/sing-box.exe").resolve():
            expected = BUNDLED_HASH
        if not expected or digest != expected.lower():
            raise CoreError("内核摘要不符合预期，请核对 core.sha256")
        return digest

    def check(self) -> tuple[bool, str]:
        self.verify_binary()
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=RUNTIME_DIR) as folder:
            path = Path(folder) / "check.json"
            atomic(path, json.dumps(self.build_config()))
            proc = subprocess.run(
                [str(self.core_path), "check", "-c", str(path)], timeout=15,
                capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        return proc.returncode == 0, "" if not proc.returncode else "内核配置校验失败"

    def api_get(self, path: str, timeout: float = 2.0) -> dict[str, Any] | None:
        """调用内核的 Clash API；内核没响应时返回 None。"""
        base = f"http://{self.cfg['clash_api']['address']}"
        headers = {}
        secret = self.cfg["clash_api"].get("secret", "")
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
        try:
            with LOCAL_HTTP.open(
                urllib.request.Request(base + path, headers=headers), timeout=timeout
            ) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None
        return data if isinstance(data, dict) else {}

    def api_select(self, tag: str) -> bool:
        """在自动分组里选用某个节点；内核没响应时返回 False。"""
        base = f"http://{self.cfg['clash_api']['address']}"
        headers = {"Content-Type": "application/json"}
        secret = self.cfg["clash_api"].get("secret", "")
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
        request = urllib.request.Request(
            base + "/proxies/proxy",
            data=json.dumps({"name": tag}).encode("utf-8"),
            headers=headers,
            method="PUT",
        )
        try:
            with LOCAL_HTTP.open(request, timeout=5):
                pass
        except Exception:
            return False
        return True

    def describe(self, tag: str) -> str:
        """把内核里的节点标签（node-4）换成 nodes.json 里的名字，便于辨认。"""
        index = int(tag[5:]) - 1 if tag.startswith("node-") and tag[5:].isdecimal() else -1
        if 0 <= index < len(self.nodes) and self.nodes[index].get("name"):
            return str(self.nodes[index]["name"])
        return tag

    def proxy_tag(self) -> str:
        """手动模式返回目标标签，自动模式返回选择器。"""
        return self._tag_for(self.cfg["route"].get("node")) or "proxy"

    def _tag_for(self, name: Any) -> str:
        """按节点名找内核里的标签；找不到返回空字符串。"""
        if not name:
            return ""
        for index, node in enumerate(self.nodes, start=1):
            if node.get("name") == name:
                return f"node-{index}"
        return ""

    def current_node(self) -> dict[str, Any]:
        """当前使用的节点：{"tag", "name", "delay", "pinned"}；内核未运行时为空。"""
        if not self.running_pid():
            return {}
        tag = self.proxy_tag()
        if tag != "proxy":
            info = self.api_get(f"/proxies/{tag}") or {}
            return {
                "tag": tag,
                "name": self.describe(tag),
                "delay": self._last_delay(info),
                "pinned": True,
            }
        group = self.api_get("/proxies/proxy") or {}
        tag = str(group.get("now") or "")
        info = self.api_get(f"/proxies/{tag}") or {} if tag else {}
        return {
            "tag": tag,
            "name": self.describe(tag) if tag else "",
            "delay": self._last_delay(info),
            "pinned": False,
        }

    @staticmethod
    def _last_delay(info: dict[str, Any]) -> int | None:
        return next(
            (h.get("delay") for h in reversed(info.get("history") or []) if h.get("delay")),
            None,
        )

    def _record(self):
        try:
            fields = self.pid_path.read_text("utf-8").split()
            if len(fields) in (1, 2):
                pid = int(fields[0])
                stamp = int(fields[1]) if len(fields) == 2 else 0
                if 0 < pid <= 0xFFFFFFFF and stamp >= 0:
                    return pid, stamp
        except (FileNotFoundError, ValueError):
            pass
        return 0, 0

    def running_pid(self) -> int | None:
        child = self._child
        if child is not None:
            child.poll()
        pid, stamp = self._record()
        return pid if pid and process.inspect(pid, self.core_path, stamp) else None

    def _launch(self):
        ok, message = self.check()
        if not ok:
            raise CoreError(message)
        atomic(self.config_path, json.dumps(self.build_config(), ensure_ascii=False))
        if self.log_path.exists() and self.log_path.stat().st_size > 2_000_000:
            self.log_path.replace(self.log_path.with_suffix(".log.old"))
        with self.log_path.open("ab") as log:
            offset = log.tell()
            proc = subprocess.Popen(
                [str(self.core_path), "run", "-c", str(self.config_path)],
                stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        try:
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    with self.log_path.open("rb") as log:
                        log.seek(offset)
                        error = log.read().lower()
                    if any(term in error for term in (b"rule-set", b"rule set", b"rule_set")):
                        raise RuleFailure("分流规则加载失败")
                    raise CoreError("内核启动失败，请检查端口、权限和内核日志")
                if self.api_get("/version", timeout=0.4):
                    target = self._tag_for(self.cfg["route"].get("node"))
                    if target and not self.api_select(target):
                        raise CoreError("指定节点未生效")
                    actual, stamp = process.identity(int(proc._handle))
                    if actual != self.core_path.resolve() or proc.poll() is not None:
                        raise CoreError("无法核实内核身份")
                    atomic(self.pid_path, f"{proc.pid} {stamp}")
                    self._child = proc
                    return proc.pid
                time.sleep(0.15)
            raise CoreError("等待内核就绪超时")
        except BaseException:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
            raise

    def start(self) -> int:
        with lifecycle():
            if self.running_pid():
                raise CoreError("内核已在运行")
            self.pid_path.unlink(missing_ok=True)
            if self.cfg["inbounds"].get("tun", True) and not winapi.is_admin():
                raise CoreError("TUN 模式需要管理员权限")
            if not self._fixed:
                self.reload_nodes()
            self._force_global = False
            self.cfg["clash_api"]["secret"] = self._configured_secret or secrets.token_urlsafe(32)
            try:
                try:
                    return self._launch()
                except RuleFailure:
                    if self.cfg["route"].get("mode", "split") != "split":
                        raise
                    self._force_global = True
                    return self._launch()
            except BaseException:
                if not self.pid_path.exists():
                    self.config_path.unlink(missing_ok=True)
                raise

    def stop(self) -> bool:
        with lifecycle():
            pid, stamp = self._record()
            try:
                stopped = bool(pid and process.inspect(pid, self.core_path, stamp, True))
            except (RuntimeError, OSError) as exc:
                raise CoreError("未能确认内核退出，已保留进程记录") from exc
            if self._child is not None:
                self._child.poll()
                self._child = None
            self.pid_path.unlink(missing_ok=True)
            self.config_path.unlink(missing_ok=True)
            if not self._fixed:
                self.reload_nodes()
            return stopped


class RuleFailure(CoreError):
    pass
