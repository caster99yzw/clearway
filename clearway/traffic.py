"""流量统计：轮询 JustMySocks 的带宽计数器接口。

接口形如 https://<host>/members/getbwcounter.php?service=<服务ID>&id=<服务UUID>
认证就是 query 里的服务 UUID —— 它同时也是 nodes.json 里 vless 节点的 uuid，
所以这里直接从节点文件里取，不额外落盘任何凭据。
"""

from __future__ import annotations

import json
import threading
import urllib.request
from typing import Any

from .config import NODES_PATH, load_config

DEFAULT_COUNTER_URL = "https://justmysocks6.net/members/getbwcounter.php"


class Traffic:
    def __init__(self, cfg: dict[str, Any] | None = None) -> None:
        self.cfg = cfg or load_config()
        self.settings = self.cfg.get("jms", {})
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {}
        self._error = ""

    @staticmethod
    def _service_uuid() -> str:
        if not NODES_PATH.exists():
            return ""
        try:
            data = json.loads(NODES_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ""
        nodes = data.get("nodes", []) if isinstance(data, dict) else data
        for node in nodes:
            if isinstance(node, dict) and node.get("type") == "vless" and node.get("uuid"):
                return str(node["uuid"])
        return ""

    def refresh(self) -> None:
        service_id = str(self.settings.get("service_id") or "").strip()
        uuid = self._service_uuid()
        if not service_id or not uuid:
            with self._lock:
                self._error = "缺少 jms.service_id 或节点里的 UUID，无法查询流量"
            return

        base = self.settings.get("counter_url") or DEFAULT_COUNTER_URL
        url = f"{base}?service={service_id}&id={uuid}"
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            with self._lock:
                self._error = f"查询流量失败：{exc}"
            return

        with self._lock:
            self._data = payload if isinstance(payload, dict) else {}
            self._error = ""

    def state(self) -> dict[str, Any]:
        with self._lock:
            data = dict(self._data)
            error = self._error
        limit = int(data.get("monthly_bw_limit_b") or 0)
        used = int(data.get("bw_counter_b") or 0)
        return {
            "used_b": used,
            "limit_b": limit,
            "used_pct": round(used / limit * 100, 1) if limit else 0.0,
            "reset_day": int(data.get("bw_reset_day_of_month") or 0),
            "error": error,
        }
