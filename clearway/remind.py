"""续费提醒：到期时间来自 config.json 的 remind.expiry，轮询时重新读取配置。

JustMySocks 的 API 只能查流量、查不到到期时间（只有登录态页面有），所以到期日需要
手动维护；续费后改 config.json 即可，轮询会读到新值，无需重启。
流量轮询见 traffic.py。
"""

from __future__ import annotations

import threading
from datetime import date, datetime
from typing import Any

from .config import load_config


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[: len(fmt) + 2].strip(), fmt).date()
        except ValueError:
            continue
    return None


class Reminder:
    def __init__(self, cfg: dict[str, Any] | None = None) -> None:
        self._lock = threading.Lock()
        self.settings: dict[str, Any] = {}
        self._expiry: date | None = None
        self._source = "未配置"
        self._last_check = ""
        self._error = ""
        self.refresh(cfg)

    def refresh(self, cfg: dict[str, Any] | None = None) -> None:
        """重新读取配置里的到期日。"""
        settings = (cfg or load_config()).get("remind", {})
        raw = str(settings.get("expiry") or "").strip()
        expiry = _parse_date(raw)
        error = (
            ""
            if not raw or expiry
            else f"remind.expiry 格式应为 YYYY-MM-DD，当前为 {raw!r}"
        )
        with self._lock:
            self.settings = settings
            self._expiry = expiry
            self._source = "配置" if expiry else "未配置"
            self._error = error
            self._last_check = datetime.now().strftime("%Y-%m-%d %H:%M")

    def state(self) -> dict[str, Any]:
        with self._lock:
            settings = dict(self.settings)
            expiry = self._expiry
            source = self._source
            last_check = self._last_check
            error = self._error
        warn_days = settings.get("warn_days", [7, 3, 1])
        days_left = (expiry - date.today()).days if expiry else None
        warn = days_left is not None and days_left <= max(warn_days)
        return {
            "enabled": bool(settings.get("enabled", True)),
            "expiry": expiry.isoformat() if expiry else "",
            "days_left": days_left,
            "warn": warn,
            "source": source,
            "last_check": last_check,
            "error": error,
            "interval_hours": int(settings.get("check_interval_hours", 6)),
        }
