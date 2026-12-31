"""把连接归属到进程，并判断它走的是代理还是直连。

判断依据（按优先级）：
1. 远端是本机代理端口（127.0.0.1:mixed_port）→ 显式走代理
2. Clash API /connections 里能按目标 IP:端口 或源端口匹配到这条连接 → 用内核的链路判断
3. 匹配不到 → 视为直连（保守，避免误亮绿灯）
"""

from __future__ import annotations

import json
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import winapi
from .config import LOCAL_HTTP, load_config

MAX_CONNS = 400
# 两次采样间隔超出这个范围就不计算速度（间隔太长说明不是连续轮询，差值没有意义）
MAX_RATE_INTERVAL = 15.0


@dataclass
class ProcStatus:
    name: str
    pids: set[int] = field(default_factory=set)
    proxied: int = 0
    direct: int = 0
    running: bool = True
    up_rate: float = 0.0
    down_rate: float = 0.0

    @property
    def via_proxy(self) -> bool:
        return self.proxied > 0


@dataclass
class ConnStatus:
    proc: str
    pid: int
    local: str
    remote: str
    host: str
    via_proxy: bool
    up: int
    down: int
    chain: str
    rule: str
    metered: bool = False
    up_rate: float = 0.0
    down_rate: float = 0.0


@dataclass
class Snapshot:
    core_running: bool
    api_ok: bool
    procs: list[ProcStatus]
    conns: list[ConnStatus]
    total_proxied: int
    total_direct: int
    total_up_rate: float = 0.0
    total_down_rate: float = 0.0


def _to_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _is_proxied(conn: dict[str, Any]) -> bool:
    """内核上报的链路里只要不是纯 direct，就算走了代理。"""
    chains = [tag for tag in (conn.get("chains") or []) if tag]
    if not chains:
        return False
    return any(tag != "direct" for tag in chains)


class Attribution:
    def __init__(self, cfg: dict[str, Any] | None = None) -> None:
        self.cfg = cfg or load_config()
        api = self.cfg["clash_api"]
        self.api_url = f"http://{api['address']}/connections"
        self._names = {}
        self._names_at = 0.0
        self.mixed_port = int(self.cfg["inbounds"]["mixed_port"])
        self.core_exe = Path(self.cfg["core"]["path"]).name.lower()
        self.watchlist = [w.lower() for w in self.cfg["panel"].get("watchlist", [])]
        self._last_bytes: dict[tuple[int, str, str], tuple[int, int]] = {}
        self._last_time: float | None = None

    def _fetch_api(self) -> list[dict[str, Any]] | None:
        req = urllib.request.Request(self.api_url)
        secret = self.cfg["clash_api"].get("secret", "")
        if secret:
            req.add_header("Authorization", f"Bearer {secret}")
        try:
            with LOCAL_HTTP.open(req, timeout=1.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None
        conns = data.get("connections")
        return conns if isinstance(conns, list) else None

    def _api_index(
        self, api_conns: list[dict[str, Any]] | None
    ) -> tuple[dict[tuple[str, int], dict[str, Any]], dict[int, dict[str, Any]]]:
        by_dst: dict[tuple[str, int], dict[str, Any]] = {}
        by_src: dict[int, dict[str, Any]] = {}
        ambiguous = set()
        duplicate_sources = set()
        for item in api_conns or []:
            meta = item.get("metadata") or {}
            if str(meta.get("network", "tcp")).lower() != "tcp":
                continue
            info = {
                "proxied": _is_proxied(item),
                "host": meta.get("host") or "",
                "up": _to_int(item.get("upload")),
                "down": _to_int(item.get("download")),
                "chain": " › ".join(tag for tag in (item.get("chains") or []) if tag),
                "rule": item.get("rule") or "",
            }
            dst_ip = meta.get("destinationIP") or ""
            dst_port = _to_int(meta.get("destinationPort"))
            info["metered"] = True
            if dst_ip and dst_port:
                key = (dst_ip, dst_port)
                if key in by_dst:
                    ambiguous.add(key)
                by_dst[key] = info
            src_port = _to_int(meta.get("sourcePort"))
            if src_port:
                if src_port in by_src:
                    duplicate_sources.add(src_port)
                by_src[src_port] = info
        for port in duplicate_sources:
            by_src.pop(port, None)
        for key in ambiguous:
            by_dst.pop(key, None)
        return by_dst, by_src

    def _lookup(
        self,
        conn: winapi.TcpConn,
        by_dst: dict[tuple[str, int], dict[str, Any]],
        by_src: dict[int, dict[str, Any]],
    ) -> dict[str, Any]:
        if conn.local_port in by_src:
            return by_src[conn.local_port]
        if conn.remote_ip in ("127.0.0.1", "::1") and conn.remote_port == self.mixed_port:
            return {
                "proxied": True,
                "host": "",
                "up": 0,
                "down": 0,
                "chain": "mixed-in",
                "rule": "显式代理",
            }
        key = (conn.remote_ip, conn.remote_port)
        if key in by_dst:
            return by_dst.pop(key)
        return {"proxied": False, "host": "", "up": 0, "down": 0, "chain": "", "rule": ""}

    def snapshot(self, core_running: bool = False) -> Snapshot:
        conns = winapi.tcp_connections()
        if time.monotonic() - self._names_at >= 2 or not self._names:
            self._names = winapi.processes()
            self._names_at = time.monotonic()
        names = self._names
        api_conns = self._fetch_api() if core_running else None
        seen = set()
        by_dst, by_src = self._api_index(api_conns)

        agg: dict[str, ProcStatus] = {}
        details: list[ConnStatus] = []
        total_proxied = total_direct = 0

        for conn in conns:
            name = names.get(conn.pid)
            if not name:
                continue
            # 跳过代理内核自身连接（避免把内核转发出的连接重复算作直连）
            if name.lower() == self.core_exe:
                continue
            # 跳过本机回环 IPC 连接（连向 mixed_port 的显式代理除外）
            if conn.remote_ip in ("127.0.0.1", "::1") and conn.remote_port != self.mixed_port:
                continue
            info = self._lookup(conn, by_dst, by_src)
            if info.get("metered"):
                if id(info) in seen:
                    info = dict(info, metered=False, up=0, down=0)
                else:
                    seen.add(id(info))
            via = bool(info["proxied"])

            status = agg.setdefault(name.lower(), ProcStatus(name=name))
            status.pids.add(conn.pid)
            if via:
                status.proxied += 1
                total_proxied += 1
            else:
                status.direct += 1
                total_direct += 1

            if len(details) < MAX_CONNS or info.get("metered"):
                details.append(
                    ConnStatus(
                        proc=name,
                        pid=conn.pid,
                        local=f"{conn.local_ip}:{conn.local_port}",
                        remote=f"{conn.remote_ip}:{conn.remote_port}",
                        host=info["host"],
                        via_proxy=via,
                        up=info["up"],
                        down=info["down"],
                        metered=bool(info.get("metered")),
                        chain=info["chain"],
                        rule=info["rule"],
                    )
                )

        for watched in self.watchlist:
            if watched not in agg:
                pids = {pid for pid, name in names.items() if name.lower() == watched}
                agg[watched] = ProcStatus(name=watched, running=bool(pids), pids=pids)

        # 速度 = 本次与上次采样的字节差 / 时间差；只有内核记录了字节数的连接才算得出来
        now = time.monotonic()
        elapsed = now - self._last_time if self._last_time is not None else None
        fresh = elapsed is not None and 0 < elapsed <= MAX_RATE_INTERVAL
        current: dict[tuple[int, str, str], tuple[int, int]] = {}
        total_up_rate = total_down_rate = 0.0
        self.deltas = {}
        for item in details:
            key = (item.pid, item.local, item.remote)
            if not item.metered:
                continue
            current[key] = (item.up, item.down)
            previous = self._last_bytes.get(key)
            if fresh and previous:
                item.up_rate = max(0.0, item.up - previous[0]) / elapsed
                item.down_rate = max(0.0, item.down - previous[1]) / elapsed
                delta = self.deltas.setdefault(item.proc, [0, 0])
                delta[0] += max(0, item.up - previous[0])
                delta[1] += max(0, item.down - previous[1])
                total_up_rate += item.up_rate
                total_down_rate += item.down_rate
                owner = agg.get(item.proc.lower())
                if owner:
                    owner.up_rate += item.up_rate
                    owner.down_rate += item.down_rate
        self._last_bytes = current
        self._last_time = now

        def sort_key(status: ProcStatus) -> tuple[int, int, int, str]:
            in_watch = 0 if status.name.lower() in self.watchlist else 1
            return (in_watch, -status.proxied, -status.direct, status.name.lower())

        return Snapshot(
            core_running=core_running,
            api_ok=api_conns is not None,
            procs=sorted(agg.values(), key=sort_key),
            conns=details[:MAX_CONNS],
            total_proxied=total_proxied,
            total_direct=total_direct,
            total_up_rate=total_up_rate,
            total_down_rate=total_down_rate,
        )
