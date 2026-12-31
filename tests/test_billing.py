import base64
import copy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from clearway import billing
from clearway.config import DEFAULT_CONFIG
from clearway.remind import Reminder
from clearway.subscription import parse_nodes
from clearway.traffic import Traffic


SERVICES = """
<table><thead><tr><th>Product/Service</th><th>Pricing</th><th>Next Due Date</th></tr></thead>
<tr onclick="location.href='clientarea.php?action=productdetails&amp;id=420'">
<td>Other plan</td><td>$9.99</td><td>2028-01-02</td></tr>
<tr><td><a href="clientarea.php?action=productdetails&amp;id=42">My plan</a></td>
<td>$5.88 USD<br>Monthly</td><td><span class="hidden">2027-06-07</span>07/06/2027</td></tr></table>"""
INVOICES = """
<table><tr><th>Invoice #</th><th>Invoice Date</th><th>Due Date</th><th>Total</th><th>Status</th></tr>
<tr onclick="clickableSafeRedirect(event, 'viewinvoice.php?id=57')">
<td>57</td><td>2027-05-10</td><td>2027-06-01</td><td>$5.88 USD</td><td><span>Unpaid</span></td></tr>
<tr><td><a href="viewinvoice.php?id=52">52</a></td><td>2027-04-10</td><td>2027-05-01</td>
<td>USD 5.88</td><td>Paid</td></tr></table>"""


class Account(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        runtime = patch.object(billing, "RUNTIME_DIR", Path(tmp.name))
        runtime.start()
        self.addCleanup(runtime.stop)
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["jms"].update(service_id="42", uuid="test")
        self.cfg["remind"]["expiry"] = "2026-02-01"
        self.b = billing.Billing(self.cfg)

    def test_service_exact_id(self):
        self.assertEqual(billing.service(SERVICES, "42"), {"due":"2027-06-07", "price":"$5.88 USD"})
        self.assertEqual(billing.service(SERVICES, "420")["due"], "2028-01-02")
        with self.assertRaises(billing.BillingError):
            billing.service(SERVICES, "4")

    def test_zh(self):
        page = SERVICES.replace("Next Due Date", "下次到期日").replace("Pricing", "价格")
        self.assertEqual(billing.service(page, "42")["due"], "2027-06-07")
        bills = INVOICES.replace("Status", "状态").replace("Unpaid", "未付款").replace("Total", "金额")
        self.assertEqual(billing.invoices(bills)[0]["status"], "未支付")

    def test_dates(self):
        self.assertEqual(billing.iso_day("07/06/2027"), "")
        self.assertEqual(billing.iso_day("2027年6月7日"), "2027-06-07")
        self.assertEqual(billing.iso_day("2027-02-30"), "")
        self.assertEqual(billing.iso_day("20270607"), "2027-06-07")

    def test_invoice_status(self):
        bills = billing.invoices(INVOICES)
        self.assertEqual([x["status"] for x in bills], ["未支付", "已支付"])
        self.assertEqual(bills[0]["due"], "2027-06-01")
        self.assertEqual(bills[0]["amount"], "$5.88 USD")

    def test_cache_on_expiry(self):
        b = self.b
        b.enabled = True
        b.page = Mock(side_effect=[SERVICES, INVOICES, '<input type="password">'])
        with patch.object(billing, "protect", side_effect=OSError()):
            b.refresh(include_invoices=True)
            b.refresh(include_invoices=True)
        self.assertIn("登录", b.message)
        self.assertEqual(len(b.state()["invoices"]), 2)
        self.assertNotIn("sid", b.state())
        reminder = Reminder(self.cfg)
        self.assertEqual(reminder.state(b.state())["expiry"], "2027-06-07")
        b.disable()
        self.assertEqual(reminder.state(b.state())["expiry"], "2026-02-01")

    def test_partial_failure(self):
        self.b.enabled = True
        self.b.page = Mock(side_effect=[SERVICES, INVOICES, SERVICES.replace("06-07","07-07"),
                                        subprocess.TimeoutExpired("browser", 1)])
        with patch.object(billing, "protect", return_value="test"):
            self.b.refresh(include_invoices=True)
            self.b.refresh(include_invoices=True)
        self.assertEqual(self.b.data["due"], "2027-07-07")
        self.assertEqual(len(self.b.data["invoices"]), 2)
        self.assertIn("账单未更新", self.b.message)

    def test_disabled_no_browser(self):
        self.b.page = Mock()
        self.b.refresh()
        self.b.page.assert_not_called()

    def test_login_then_close(self):
        with patch.object(billing, "find_browser", return_value="edge"), patch.object(subprocess, "Popen") as run:
            run.return_value.poll.side_effect = [None, 0]
            self.assertTrue(self.b.login()[0])
            self.assertFalse(self.b.login_finished())
            self.assertTrue(self.b.login_finished())
            self.assertFalse(self.b.login_finished())
            self.assertTrue(run.call_args.args[0][-1].startswith("https://justmysocks6.net/members/"))

    def test_wait_for_profile_after_launcher_exit(self):
        self.b.enabled = True
        self.b.window = Mock()
        self.b.window.poll.return_value = 0
        with patch.object(billing, "profile_busy", side_effect=[True, True, False]):
            self.assertFalse(self.b.login_finished())
            self.assertTrue(self.b.state()["waiting"])
            self.assertFalse(self.b.login_finished())
            self.assertTrue(self.b.login_finished())
            self.assertFalse(self.b.login_finished())

    def test_live_lock_defers_scheduled_read(self):
        self.b.enabled = True
        with patch.object(billing, "profile_busy", return_value=True), patch.object(
            billing.time, "sleep"
        ), patch.object(subprocess, "run") as run:
            self.b.refresh()
            run.assert_not_called()
        self.assertTrue(self.b.waiting)
        self.assertTrue(self.b.login_finished())
        self.assertFalse(self.b.waiting)

    def test_stale_lock_is_readable(self):
        self.b.profile.mkdir()
        (self.b.profile / "lockfile").touch()
        self.assertFalse(billing.profile_busy(self.b.profile))

    def test_chrome_uses_distinct_profile(self):
        initial = self.b.profile
        with patch.object(billing, "chrome_path", return_value="chrome.exe"), patch.object(subprocess, "Popen"):
            self.assertTrue(self.b.login(chrome=True)[0])
            self.assertNotEqual(initial, self.b.profile)
            other = billing.Billing(self.cfg)
            self.assertEqual(self.b.profile, other.profile)
            self.assertTrue(other.chrome)

    def test_browser_diagnostics_do_not_leak(self):
        self.b.enabled = True
        with patch.object(billing, "find_browser", return_value="edge"), patch.object(
            subprocess, "run", return_value=Mock(returncode=17, stdout=b"", stderr=b"private")
        ):
            self.b.refresh()
        self.assertIn("17", self.b.message)
        self.assertNotIn("private", self.b.message)

    def test_default_login_prefers_chrome(self):
        with patch.object(billing, "chrome_path", return_value="chrome.exe"), patch.object(subprocess, "Popen") as run:
            self.assertTrue(self.b.login()[0])
            self.assertEqual(run.call_args.args[0][0], "chrome.exe")
            self.assertTrue(self.b.chrome)

    def test_sync_only_service(self):
        self.b.enabled = True
        self.b.page = Mock(return_value=SERVICES)
        with patch.object(billing, "protect", return_value="test"):
            self.b.refresh()
        self.b.page.assert_called_once_with("services")
        self.assertEqual(self.b.state()["due"], "2027-06-07")
        self.assertNotIn("invoices", self.b.state())

    def test_counter_invalid(self):
        t = Traffic(self.cfg)
        with patch("urllib.request.urlopen") as req:
            req.return_value.__enter__.return_value.read.side_effect = [
                b'{"monthly_bw_limit_b":100,"bw_counter_b":10,"bw_reset_day_of_month":4}', b'{"error":1}']
            t.refresh()
            t.refresh()
        self.assertEqual(t.state()["used_b"], 10)
        self.assertTrue(t.state()["error"])

    def test_full_base64_subscription(self):
        value = base64.b64encode(b"aes-256-gcm:example@sample.test:443").decode()
        node = parse_nodes("ss://" + value)[0]
        self.assertEqual((node["server"], node["server_port"]), ("sample.test", 443))
