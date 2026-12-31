"""Read-only JMS billing using a separate browser profile and normal customer pages."""
from __future__ import annotations

import ctypes
import json
import time
from pathlib import Path
import re
import subprocess
import threading
from datetime import date, datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

from .config import RUNTIME_DIR, atomic
from .private import protect, reveal
from .window import BROWSER_CANDIDATES, find_browser


class BillingError(Exception):
    """Fixed user-facing messages. Never include a page, address or browser output."""


def profile_busy(profile):
    # Chromium uses delete-on-close. Omit FILE_SHARE_DELETE so a live lock
    # returns ERROR_SHARING_VIOLATION, while a stale file can be opened.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.restype = ctypes.c_void_p
    handle = open_file(str(profile / "lockfile"), 0x80000000, 3, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if error in (2, 3):
            return False
        if error in (32, 33):
            return True
        raise BillingError(f"无法检查 JMS 浏览器目录，Windows 错误 {error}")
    kernel.CloseHandle(ctypes.c_void_p(handle))
    return False


def chrome_path():
    return next((p for p in BROWSER_CANDIDATES if Path(p).name.lower() == "chrome.exe"
                 and Path(p).is_file()), None)


def stamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


class Tables(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tables = []
        self.table = self.row = self.cell = None
        self.login = False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("type") == "password":
            self.login = True
        if tag == "table":
            self.table = []
            self.tables.append(self.table)
        if self.table is None:
            return
        if tag == "tr":
            self.row = ([], [])
            self.table.append(self.row)
        if self.row is None:
            return
        for key in ("href", "onclick", "data-href", "data-url"):
            if attrs.get(key):
                self.row[0].append(attrs[key])
        if tag in ("td", "th"):
            self.cell = []
            self.row[1].append(self.cell)
        if self.cell is not None and attrs.get("data-order"):
            self.cell.append(attrs["data-order"])

    def handle_data(self, text):
        if self.cell is not None:
            self.cell.append(text.strip())

    def handle_endtag(self, tag):
        if tag in ("td", "th", "tr", "table"):
            self.cell = None
        if tag in ("tr", "table"):
            self.row = None
        if tag == "table":
            self.table = None

    def rows(self):
        for table in self.tables:
            if not table:
                continue
            keys = [re.sub(r"[\s:：]+", "", "".join(c)).lower() for c in table[0][1]]
            for links, cells in table[1:]:
                yield " ".join(links), dict(zip(keys, [" ".join(c).strip() for c in cells]))


def field(row, *keys):
    return next((row[k] for k in keys if row.get(k)), "")


def iso_day(text):
    # Prefer the unambiguous ISO sorting date embedded by WHMCS.
    match = re.search(r"(?<!\d)(20\d\d)[年/.-](\d{1,2})[月/.-](\d{1,2})(?!\d)", text)
    if match:
        try:
            return date(*map(int, match.groups())).isoformat()
        except ValueError:
            return ""
    compact = re.search(r"\b(20\d{6})\b", text)
    if compact:
        try:
            return datetime.strptime(compact[1], "%Y%m%d").date().isoformat()
        except ValueError:
            return ""
    for pattern in ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(text.strip(), pattern).date().isoformat()
        except ValueError:
            pass
    return ""


def money(value):
    match = re.search(r"(?:US\$|[$¥€£]|USD|CNY|EUR|GBP)\s*[\d,.]+(?:\s*(?:USD|CNY|EUR|GBP))?|[\d,.]+\s*(?:USD|CNY|EUR|GBP|元)", value, re.I)
    return " ".join(match[0].split())[:40] if match else ""


def service(html, sid):
    page = Tables(html)
    if page.login:
        raise BillingError("请重新登录 JMS 并完成验证")
    for links, row in page.rows():
        if not any(re.search(r"[?&]action=productdetails\b", url) and
                   re.search(r"[?&]id=" + re.escape(sid) + r"(?!\d)", url)
                   for url in links.split()):
            continue
        due = iso_day(field(row, "nextduedate", "下次到期日", "下次到期日期", "下次付款日", "下个到期日", "到期日期", "到期日", "下次付款日期"))
        if not due:
            raise BillingError("找到服务，无法识别下次到期日，请在官网确认日期格式")
        return {"due": due, "price": money(field(row, "pricing", "price", "amount", "价格", "金额", "定价", "售价"))}
    raise BillingError("未匹配当前服务，请检查登录、服务 ID 或官网页面格式")


def invoices(html):
    page = Tables(html)
    if page.login:
        raise BillingError("请重新登录 JMS 并完成验证")
    items = {}
    for links, row in page.rows():
        match = re.search(r"viewinvoice\.php\?id=(\d+)", links)
        if not match:
            continue
        status = field(row, "status", "状态", "账单状态").lower().strip()
        names = {"paid": "已支付", "unpaid": "未支付", "cancelled": "已取消",
                 "refunded": "已退款", "payment pending": "支付处理中", "overdue": "逾期",
                 "已付款": "已支付", "未付款": "未支付", "已支付": "已支付", "未支付": "未支付",
                 "已取消": "已取消", "已退款": "已退款", "未缴费": "未支付", "已缴费": "已支付"}
        number = match[1]
        items[number] = {
            "id": number, "status": names.get(status, "请到官网确认"),
            "amount": money(field(row, "total", "amount", "总额", "合计", "总计", "金额")),
            "due": iso_day(field(row, "duedate", "到期日", "到期日期", "应付日期", "付款期限")),
            "issued": iso_day(field(row, "invoicedate", "账单日期", "发票日期", "开票日期", "创建日期", "生成日期")),
        }
    if not items:
        raise BillingError("未读取到账单记录，请到官网确认")
    return sorted(items.values(), key=lambda i: (i["issued"], int(i["id"])), reverse=True)[:10]


class Billing:
    def __init__(self, cfg):
        self.sid = str(cfg.get("jms", {}).get("service_id", "")).strip()
        host = urlsplit(cfg.get("remind", {}).get("url") or "").hostname
        if host not in ("justmysocks.net", "justmysocks6.net"):
            host = "justmysocks6.net"
        self.base = "https://" + host + "/members/clientarea.php?action="
        self.marker = RUNTIME_DIR / "billing.enabled"
        self.chrome = self.marker.exists() and self.marker.read_bytes().strip() == b"chrome"
        self.waiting = False
        self.has_chrome = bool(chrome_path())
        self.cache = RUNTIME_DIR / "billing.dat"
        self.enabled = self.marker.exists()
        self.lock = threading.Lock()
        self.window = None
        self.data = {}
        self.message = "待同步" if self.enabled else "请先登录 JMS 开启账单同步"
        if self.enabled:
            try:
                saved = json.loads(reveal(self.cache.read_text("utf-8")))
                if saved.get("sid") == self.sid:
                    self.data = saved
            except (OSError, ValueError, AttributeError):
                pass

    @property
    def profile(self):
        return RUNTIME_DIR / ("jms-chrome" if self.chrome else "jms-browser")

    def state(self):
        details = {key: value for key, value in self.data.items() if key != "sid"}
        return {**details, "enabled": self.enabled, "message": self.message,
                "reading": self.lock.locked(), "waiting": self.waiting,
                "chrome": self.chrome, "has_chrome": self.has_chrome}

    def args(self):
        browser = chrome_path() if self.chrome else find_browser()
        if not browser:
            raise BillingError("需要安装 Edge 或 Chrome")
        return [browser, "--user-data-dir=" + str(self.profile), "--no-first-run",
                "--no-default-browser-check", "--disable-extensions", "--disable-background-mode"]

    def login(self, chrome=None):
        if chrome is None:
            chrome = bool(chrome_path())
        if not self.sid.isascii() or not self.sid.isdecimal():
            return False, "请先配置 JMS 服务 ID"
        if not self.lock.acquire(False):
            return False, "正在读取账单，请稍后登录"
        try:
            if chrome and not chrome_path():
                return False, "没有检测到 Chrome"
            if self.chrome == chrome and self.window and self.window.poll() is None:
                return False, "登录窗口仍在运行，完成登录后请关闭该窗口"
            previous = self.chrome
            self.chrome = chrome
            try:
                self.profile.mkdir(parents=True, exist_ok=True)
                window = subprocess.Popen(
                    self.args() + ["--new-window", self.base + "services"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                atomic(self.marker, "chrome" if chrome else "1")
            except (BillingError, OSError):
                self.chrome = previous
                return False, "无法打开独立浏览器，请检查 Edge 或 Chrome"
            self.window = window
            self.waiting = False
            self.enabled = True
            self.message = "请在独立窗口登录并关闭窗口，随后自动同步"
            return True, self.message
        finally:
            self.lock.release()

    def disable(self):
        if not self.lock.acquire(False):
            return False, "同步中，请稍后关闭"
        try:
            self.marker.unlink(missing_ok=True)
            self.waiting = False
            self.cache.unlink(missing_ok=True)
            self.data = {}
            self.enabled = False
            self.message = "账单同步已关闭，浏览器登录状态保留"
            return True, self.message
        finally:
            self.lock.release()

    def _wait_for_release(self):
        self.waiting = True
        raise BillingError("JMS 独立浏览器目录仍被占用，释放后自动重试")

    def page(self, action):
        # The launcher may exit before the browser releases its profile.
        for _ in range(10):
            if not profile_busy(self.profile):
                break
            time.sleep(0.3)
        else:
            self._wait_for_release()
        result = subprocess.run(
            self.args() + ["--headless=new", "--dump-dom", self.base + action],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=35, creationflags=subprocess.CREATE_NO_WINDOW)
        if not result.stdout.strip() or result.returncode:
            # Browser output may contain private details. Never log the raw stream.
            error = result.stderr.lower()
            if profile_busy(self.profile):
                self._wait_for_release()
            if b"os_crypt" in error and b"failed to encrypt" in error:
                raise BillingError("浏览器无法使用 Windows 用户加密，请检查系统登录状态")
            if result.returncode:
                raise BillingError(f"浏览器读取异常退出，代码 {result.returncode}，请重新登录")
            raise BillingError("浏览器没有返回页面，请重新登录")
        html = result.stdout.decode("utf-8", "replace")
        if "chrome-error://chromewebdata" in html or 'id="main-frame-error"' in html:
            raise BillingError("官网页面加载失败，请检查网络和代理")
        return html

    def login_finished(self):
        if not self.lock.acquire(False):
            return False
        try:
            if not self.enabled:
                return False
            if self.window:
                code = self.window.poll()
                if code is None:
                    return False
                self.window = None
                if code:
                    self.message = f"登录窗口异常退出，代码 {code}，请重新登录"
                    return False
                self.waiting = True
            if not self.waiting:
                return False
            if profile_busy(self.profile):
                self.message = "独立浏览器仍在后台，释放后自动同步"
                return False
            self.waiting = False
            return True
        except BillingError as exc:
            self.waiting = False
            self.message = str(exc)
            return False
        finally:
            self.lock.release()

    def refresh(self, *, include_invoices=False):
        if not self.lock.acquire(False):
            return
        try:
            if not self.enabled:
                return
            if self.window and self.window.poll() is None:
                raise BillingError("请完成登录并关闭独立窗口，再同步")
            self.waiting = False
            self.message = "正在读取服务和账单"
            current = service(self.page("services"), self.sid)
            current.update(sid=self.sid, checked=stamp())
            self.message = ""
            if include_invoices:
                try:
                    current["invoices"] = invoices(self.page("invoices"))
                    current["invoice_checked"] = stamp()
                    self.message = "服务和账单已同步"
                except (BillingError, OSError, subprocess.TimeoutExpired) as exc:
                    current["invoices"] = self.data.get("invoices", [])
                    current["invoice_checked"] = self.data.get("invoice_checked", "")
                    reason = str(exc) if isinstance(exc, BillingError) else "浏览器超时或不可用"
                    self.message = "服务已同步，账单未更新，" + reason
            self.data = current
            try:
                atomic(self.cache, protect(json.dumps(current)))
            except OSError:
                self.message = (self.message + "，" if self.message else "") + "本次结果仅在内存中保留"
        except BillingError as exc:
            self.message = str(exc)
        except (OSError, subprocess.TimeoutExpired):
            self.message = "浏览器读取超时或不可用，保留上次结果"
        finally:
            self.lock.release()
