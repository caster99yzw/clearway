"""sing-box 内核：生成配置、启停、校验。

只做「外壳」：协议层全部交给 sing-box，本模块负责把你的节点参数
翻译成 sing-box 1.12 的配置，并管理进程生命周期。
"""

from __future__ import annotations

import json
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
TEST_TIMEOUT_MS = 8000


class CoreError(RuntimeError):
    pass


class Core:
    def __init__(
        self,
        cfg: dict[str, Any] | None = None,
        nodes: list[dict[str, Any]] | None = None,
        probe: bool = False,
    ) -> None:
        self.cfg = cfg or load_config()
        self._nodes = nodes
        self._force_global = False
        # probe：只用来测速的临时内核，文件和正式内核分开存放
        self.probe = probe
        self.core_path = resolve_path(self.cfg["core"]["path"])
        self.config_path = RUNTIME_DIR / ("probe.json" if probe else "singbox.json")
        self.log_path = RUNTIME_DIR / ("probe.log" if probe else "singbox.log")
        self.pid_path = RUNTIME_DIR / ("probe.pid" if probe else "core.pid")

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
        if not self.nodes:
            raise CoreError("nodes.json 里没有可用节点")

        node_tags: list[str] = []
        outbounds: list[dict[str, Any]] = []
        for index, node in enumerate(self.nodes, start=1):
            tag = f"node-{index}"
            outbounds.append(self._node_outbound(node, tag))
            node_tags.append(tag)
        pinned = self.proxy_tag() != "proxy"
        if not pinned:
            # 自动模式用可手动切换的分组：节点由 Clearway 按多次测速的稳定性来选，
            # 而不是内核一次测速取最快；启动时先用上次选中的节点
            last = self._tag_for(self.cfg["route"].get("auto_node")) or node_tags[0]
            outbounds.insert(
                0,
                {
                    "type": "selector",
                    "tag": "proxy",
                    "outbounds": node_tags,
                    "default": last,
                },
            )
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
                        "stack": "system",
                    }
                )

        dns: dict[str, Any] = {
            "servers": [
                {"tag": "dns-remote", "type": "tls", "server": "1.1.1.1", "detour": self.proxy_tag()},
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
            "final": self.proxy_tag(),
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
                    "download_detour": self.proxy_tag(),
                }
                for tag, url in RULE_SETS.items()
            ]
            dns["rules"] = [{"rule_set": "geosite-cn", "server": "dns-local"}]

        api = self.cfg["clash_api"]
        return {
            "log": {"level": "info", "timestamp": True},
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

    def write_config(self) -> Path:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(
            json.dumps(self.build_config(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return self.config_path

    def check(self) -> tuple[bool, str]:
        """用 sing-box check 校验生成的配置，返回 (是否通过, 输出)。"""
        path = self.write_config()
        proc = subprocess.run(
            [str(self.core_path), "check", "-c", str(path)],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return proc.returncode == 0, (proc.stdout + proc.stderr).strip()

    def api_get(self, path: str, timeout: float = 2.0) -> dict[str, Any] | None:
        """调用内核的 Clash API；内核没响应时返回 None。"""
        base = f"http://{self.cfg['clash_api']['address']}"
        headers = {}
        secret = self.cfg["clash_api"].get("secret", "")
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
        try:
            with urllib.request.urlopen(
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
            with urllib.request.urlopen(request, timeout=5):
                pass
        except Exception:
            return False
        return True

    def describe(self, tag: str) -> str:
        """把内核里的节点标签（node-4）换成 nodes.json 里的名字，便于辨认。"""
        index = int(tag.removeprefix("node-")) - 1 if tag.startswith("node-") else -1
        if 0 <= index < len(self.nodes) and self.nodes[index].get("name"):
            return str(self.nodes[index]["name"])
        return tag

    def proxy_tag(self) -> str:
        """流量最终交给哪个出站：手动指定节点时是那个节点本身，否则是自动测速分组。"""
        return self._tag_for(self.cfg["route"].get("node")) or "proxy"

    def _tag_for(self, name: Any) -> str:
        """按节点名找内核里的标签；找不到返回空字符串。"""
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

    def running_pid(self) -> int | None:
        if not self.pid_path.exists():
            return None
        try:
            pid = int(self.pid_path.read_text(encoding="utf-8").strip())
        except ValueError:
            return None
        return pid if pid in winapi.processes() else None

    def _launch(self) -> subprocess.Popen[bytes]:
        path = self.write_config()
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "a", encoding="utf-8") as log:
            # sing-box 是控制台程序，从 pythonw 启动会自己弹黑窗口；CREATE_NO_WINDOW 让它静默运行
            return subprocess.Popen(
                [str(self.core_path), "run", "-c", str(path)],
                stdout=log,
                stderr=log,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

    def start(self) -> int:
        if not self.core_path.exists():
            raise CoreError(f"找不到 sing-box：{self.core_path}")
        if self.running_pid():
            raise CoreError("内核已在运行")
        if self.cfg["inbounds"].get("tun", True) and not winapi.is_admin():
            raise CoreError("TUN 模式需要管理员权限：请以管理员身份运行终端，或在 config.json 里把 tun 设为 false")

        proc = self._launch()
        if self.probe:
            # 测速内核的接口一有响应就可以用，不必固定等待
            for _ in range(30):
                if proc.poll() is not None or self.api_get("/version", timeout=0.5):
                    break
                time.sleep(0.1)
        else:
            time.sleep(1.5)
        if proc.poll() is not None and self.cfg["route"].get("mode", "split") == "split":
            # 分流规则集（GitHub 上的 geosite/geoip）拉不下来时退回全局代理，先保证能连上
            self._force_global = True
            with open(self.log_path, "a", encoding="utf-8") as log:
                log.write("clearway: 分流规则集不可用，已退回全局代理模式重启\n")
            proc = self._launch()
            time.sleep(1.5)

        if proc.poll() is not None:
            raise CoreError(f"内核启动失败，日志见 {self.log_path}")
        self.pid_path.write_text(str(proc.pid), encoding="utf-8")
        return proc.pid

    def stop(self) -> bool:
        pid = self.running_pid()
        if not pid:
            self.pid_path.unlink(missing_ok=True)
            return False
        subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"], capture_output=True)
        self.pid_path.unlink(missing_ok=True)
        return True
