from contextlib import redirect_stderr, redirect_stdout
import copy
from datetime import datetime, timedelta, timezone
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError
from urllib.parse import quote


ROOT = Path(__file__).resolve().parents[1]
LOADER = SourceFileLoader("mihomo_sub", str(ROOT / "bin/mihomo-sub"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("无法加载 bin/mihomo-sub")
sub = importlib.util.module_from_spec(SPEC)
with mock.patch.object(sys, "path", [str(ROOT / "bin"), *sys.path]):
    SPEC.loader.exec_module(sub)


TZ = timezone(timedelta(hours=8))
FIXED_NOW = datetime(2026, 12, 1, 22, 0, 0, tzinfo=TZ)


def provider_fixture():
    brea_id = sub.subscription_id("Brea")
    vmiss_id = sub.subscription_id("VMISS")
    return {
        "红杏云": {"vehicleType": "Compatible", "proxies": [{"name": "Node1"}]},
        brea_id: {
            "vehicleType": "HTTP",
            "updatedAt": "2026-12-01T21:59:40.123456789+08:00",
            "proxies": [
                {"name": "[Brea] US-1", "alive": True, "history": [{"delay": 300}]},
                {"name": "[Brea] US-2", "alive": True, "history": [{"delay": 500}]},
            ],
            "subscriptionInfo": {
                "Upload": 1024 ** 3,
                "Download": 2 * (1024 ** 3),
                "Total": 100 * (1024 ** 3),
                "Expire": int(datetime(2027, 3, 1, 0, 0, tzinfo=timezone.utc).timestamp()),
            },
        },
        vmiss_id: {
            "vehicleType": "HTTP",
            "updatedAt": "2026-11-06T12:26:18.769145422+08:00",
            "proxies": [
                {"name": "[VMISS] TKY-1", "alive": False, "history": [{"delay": 0}]},
                {"name": "[VMISS] TKY-2", "alive": False, "history": [{"delay": 0}]},
            ],
            "subscriptionInfo": {
                "Upload": 0,
                "Download": 50 * (1024 ** 3),
                "Total": 500 * (1024 ** 3),
                "Expire": 0,
            },
        },
    }


class FakeSubClient(sub.SubClient):
    def __init__(self, groups=None, providers=None, update_errors=None, update_timeout=30.0):
        super().__init__("http://controller.invalid", "代理选择", "默认代理", update_timeout=update_timeout)
        self.groups = groups if groups is not None else {
            "代理选择": {
                "type": "Selector",
                "now": "Brea",
                "all": ["红杏云", "VMISS", "Brea"],
            },
        }
        self._providers = providers if providers is not None else provider_fixture()
        self.update_errors = update_errors or {}
        self.calls = []

    def request(self, method, path, payload=None, timeout=5):
        self.calls.append((method, path, timeout))
        if method == "GET" and path == "/providers/proxies":
            return {"providers": copy.deepcopy(self._providers)}
        if method == "GET" and path.startswith("/proxies/"):
            for name, group in self.groups.items():
                if path == "/proxies/" + quote(name, safe=""):
                    return copy.deepcopy(group)
            raise sub.mihomo_api.ControllerNotFound(path) if hasattr(sub, "mihomo_api") else \
                sys.modules["mihomo_api"].ControllerNotFound(path)
        if method == "PUT" and path.startswith("/providers/proxies/"):
            provider_id = path.rsplit("/", 1)[-1]
            if provider_id in self.update_errors:
                raise self.update_errors[provider_id]
            self._providers[provider_id]["updatedAt"] = FIXED_NOW.isoformat()
            return {}
        raise AssertionError((method, path, payload, timeout))


class SubFormattingTests(unittest.TestCase):
    def test_parse_rfc3339_handles_nanoseconds_z_and_zero_time(self):
        parsed = sub.parse_rfc3339("2026-11-27T10:24:43.528152974+08:00")
        self.assertEqual(parsed, datetime(2026, 11, 27, 10, 24, 43, 528152, tzinfo=TZ))
        self.assertEqual(
            sub.parse_rfc3339("2026-12-01T14:00:00Z"),
            datetime(2026, 12, 1, 14, 0, 0, tzinfo=timezone.utc),
        )
        self.assertIsNone(sub.parse_rfc3339("0001-01-01T00:00:00Z"))
        self.assertIsNone(sub.parse_rfc3339(""))

    def test_format_updated_at_marks_stale_entries(self):
        self.assertEqual(sub.format_updated_at("0001-01-01T00:00:00Z", FIXED_NOW), "尚未更新")
        self.assertEqual(
            sub.format_updated_at("2026-12-01T21:59:30+08:00", FIXED_NOW),
            "2026-12-01 21:59（刚刚）",
        )
        self.assertEqual(
            sub.format_updated_at("2026-12-01T19:00:00+08:00", FIXED_NOW),
            "2026-12-01 19:00（3 小时前）",
        )
        self.assertEqual(
            sub.format_updated_at("2026-11-28T22:00:00+08:00", FIXED_NOW),
            "2026-11-28 22:00（3 天前，长期未更新）",
        )

    def test_format_subscription_info_and_node_summary(self):
        expired = int(datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc).timestamp())
        text = sub.format_subscription_info(
            {"Upload": 512 * 1024 ** 2, "Download": 512 * 1024 ** 2, "Total": 10 * 1024 ** 3, "Expire": expired},
            now=FIXED_NOW,
        )
        self.assertIn("流量：1.0 GiB / 10.0 GiB", text)
        self.assertIn("2026-11-01（已到期）", text)
        self.assertEqual(sub.format_subscription_info({"Total": 0, "Expire": 0}, now=FIXED_NOW), "")

        self.assertEqual(sub.format_node_summary({"proxies": []}), "节点 0")
        self.assertEqual(sub.format_node_summary({"proxies": [{"name": "n1", "alive": True}]}), "节点 1（未测活）")
        self.assertEqual(
            sub.format_node_summary({"proxies": [{"name": "n1", "alive": True, "history": [{"delay": 100}]}]}),
            "节点 1，可用 1",
        )


class SubClientTests(unittest.TestCase):
    def test_list_displays_status_stale_warning_traffic_and_extra_http_provider(self):
        providers = provider_fixture()
        providers["external_http"] = {
            "vehicleType": "HTTP",
            "updatedAt": "2026-12-01T20:00:00+08:00",
            "proxies": [{"name": "ext-1"}],
        }
        client = FakeSubClient(providers=providers)
        output = io.StringIO()
        with redirect_stdout(output):
            client.list_subscriptions(now=FIXED_NOW)
        text = output.getvalue()
        self.assertIn("订阅总入口：代理选择（当前：Brea）", text)
        self.assertIn("1. 红杏云（原有策略组）", text)
        self.assertIn("2. VMISS（HTTP 订阅，节点 2，可用 0）", text)
        self.assertIn("2026-11-06 12:26（25 天前，长期未更新）", text)
        self.assertIn("流量：50.0 GiB / 500.0 GiB", text)
        self.assertIn("3. Brea [当前]（HTTP 订阅，节点 2，可用 2）", text)
        self.assertIn("流量：3.0 GiB / 100.0 GiB  到期：2027-03-01", text)
        self.assertIn("其他 HTTP 订阅源：", text)
        self.assertIn("- external_http（节点 1（未测活））", text)

    def test_list_falls_back_to_base_group_and_handles_direct_only(self):
        client = FakeSubClient(
            groups={"默认代理": {"type": "Selector", "now": "DIRECT", "all": ["DIRECT"]}},
            providers={},
        )
        output = io.StringIO()
        with redirect_stdout(output):
            client.list_subscriptions(now=FIXED_NOW)
        text = output.getvalue()
        self.assertIn("订阅总入口：默认代理（当前：DIRECT）", text)
        self.assertIn("代理入口：无（使用 DIRECT）", text)

    def test_update_all_continues_after_single_failure_and_uses_update_timeout(self):
        vmiss_id = sub.subscription_id("VMISS")
        brea_id = sub.subscription_id("Brea")
        client = FakeSubClient(
            update_errors={vmiss_id: sub.ControllerError("Mihomo 控制接口返回 HTTP 500：Get \"<redacted-url>\": EOF")},
            update_timeout=45.0,
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = client.update_subscriptions(now=FIXED_NOW)
        self.assertEqual(code, 1)
        self.assertIn("[失败] VMISS：", stderr.getvalue())
        self.assertIn("[成功] Brea：节点 2，可用 2，上次更新：2026-12-01 22:00（刚刚）", stdout.getvalue())
        self.assertIn("刷新完成：成功 1 个，失败 1 个。", stdout.getvalue())
        put_calls = [call for call in client.calls if call[0] == "PUT"]
        self.assertEqual(
            put_calls,
            [
                ("PUT", f"/providers/proxies/{vmiss_id}", 45.0),
                ("PUT", f"/providers/proxies/{brea_id}", 45.0),
            ],
        )

    def test_update_named_target_supports_case_insensitive_and_rejects_static_or_unknown(self):
        brea_id = sub.subscription_id("Brea")
        client = FakeSubClient()
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = client.update_subscriptions(["brea"], now=FIXED_NOW)
        self.assertEqual(code, 0)
        self.assertEqual(
            [call for call in client.calls if call[0] == "PUT"],
            [("PUT", f"/providers/proxies/{brea_id}", 30.0)],
        )
        self.assertIn("[成功] Brea：", stdout.getvalue())

        with self.assertRaisesRegex(sub.ControllerError, "不是 HTTP 订阅"):
            client.update_subscriptions(["红杏云"], now=FIXED_NOW)
        with self.assertRaisesRegex(sub.ControllerError, "找不到订阅"):
            client.update_subscriptions(["不存在"], now=FIXED_NOW)

    def test_update_stops_immediately_on_auth_error(self):
        vmiss_id = sub.subscription_id("VMISS")
        client = FakeSubClient(update_errors={vmiss_id: sub.ControllerAuthError("HTTP 401")})
        with self.assertRaises(sub.ControllerAuthError):
            client.update_subscriptions(now=FIXED_NOW)
        self.assertEqual(len([call for call in client.calls if call[0] == "PUT"]), 1)

    def test_api_redacts_urls_in_http_error_body_and_handles_timeout(self):
        api_mod = sys.modules["mihomo_api"]
        client = api_mod.ControllerAPI("http://controller.invalid")
        body = json.dumps({"message": 'Get "https://sub.example:8443/api/v1?token=secret123": EOF'}).encode()
        http_err = HTTPError(
            "http://controller.invalid/providers/proxies/p1",
            500,
            "Internal Server Error",
            {},
            io.BytesIO(body),
        )
        with mock.patch.object(client.opener, "open", side_effect=http_err):
            with self.assertRaises(api_mod.ControllerError) as ctx:
                client.request("PUT", "/providers/proxies/p1", timeout=30)
        self.assertIn("<redacted-url>", str(ctx.exception))
        self.assertIn("EOF", str(ctx.exception))
        self.assertNotIn("secret123", str(ctx.exception))
        self.assertNotIn("sub.example", str(ctx.exception))

        no_fp_err = HTTPError("http://controller.invalid/providers/proxies/p1", 500, "err", {}, None)
        with mock.patch.object(client.opener, "open", side_effect=no_fp_err):
            with self.assertRaisesRegex(api_mod.ControllerError, "返回 HTTP 500。"):
                client.request("PUT", "/providers/proxies/p1", timeout=30)

        with mock.patch.object(client.opener, "open", side_effect=URLError(TimeoutError("timed out"))):
            with self.assertRaisesRegex(api_mod.ControllerError, "响应超时"):
                client.request("PUT", "/providers/proxies/p1", timeout=30)

    def test_parse_timeout_validates_env(self):
        with mock.patch.dict(os.environ, {"MIHOMO_UPDATE_TIMEOUT": "12.5"}):
            self.assertEqual(sub.parse_timeout(), 12.5)
        for bad in ("0", "-5", "abc"):
            with mock.patch.dict(os.environ, {"MIHOMO_UPDATE_TIMEOUT": bad}):
                with self.assertRaisesRegex(sub.ControllerError, "MIHOMO_UPDATE_TIMEOUT"):
                    sub.parse_timeout()


if __name__ == "__main__":
    unittest.main()
