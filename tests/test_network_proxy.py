"""Proxy/diagnostic transport tests. Every socket and opener is isolated."""
from __future__ import annotations

import http.client
import io
import json
import socket
import ssl
import threading
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.request

from shiye.network import NetworkError, Transport, normalize_proxy, proxy_description


SECRET = "fake-secret-never-disclose"


class ProxyTransportTests(unittest.TestCase):
    def setUp(self):
        for target in ("urllib.request.OpenerDirector.open", "socket.create_connection", "socket.socket.connect"):
            guard = patch(target, side_effect=AssertionError("Tests must not use real networking"))
            guard.start()
            self.addCleanup(guard.stop)
        self.system = patch("urllib.request.getproxies", return_value={})
        self.getproxies = self.system.start()
        self.addCleanup(self.system.stop)

    @staticmethod
    def opener(raw=b'{"ok": true}', error=None, read_error=None):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        if error is not None:
            opener.open.side_effect = error
        elif read_error is not None:
            response.read.side_effect = read_error
        else:
            response.read.return_value = raw
        return opener

    def test_proxy_normalization_and_canonical_forms(self):
        values = [
            (None, ""), ("", ""), ("  ", ""), (" direct ", "direct"), ("DIRECT", "direct"),
            (" HTTP://LOCALHOST:7890/ ", "http://localhost:7890"),
            ("http://127.0.0.1:8080", "http://127.0.0.1:8080"),
            ("https://proxy.example", "https://proxy.example"),
            ("http://[::1]:7890/", "http://[::1]:7890"),
            ("http://代理.example:80", "http://xn--mnq481g.example:80"),
        ]
        for value, expected in values:
            with self.subTest(value=value):
                self.assertEqual(normalize_proxy(value), expected)

    def test_proxy_rejects_unsupported_unsafe_or_invalid_inputs_without_echoing(self):
        values = [
            "socks5://127.0.0.1:1080", "socks5h://localhost:1080", "file:///proxy.pac",
            "http://localhost/proxy.pac", "http://localhost/path", "http://localhost/?" + SECRET,
            "http://localhost/#" + SECRET, "http://localhost?", "http://localhost#",
            f"http://{SECRET}@localhost:80", f"http://user:{SECRET}@localhost:80", "http://@localhost",
            "http://", "http://:1234", "http://localhost:0", "http://localhost:65536",
            "http://localhost:-1", "http://localhost:abc", "http://localhost:", "http://[::1",
            "localhost:7890", "http://bad host:80", "http://bad_host:80", "http://bad%0ahost",
            "http://localhost\n:80", "http://local\\host:80", "http://-bad:80", "x" * 2049, 123,
        ]
        for value in values:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as caught:
                    normalize_proxy(value)
                self.assertNotIn(SECRET, str(caught.exception))
        with self.assertRaisesRegex(ValueError, "SOCKS.*PAC"):
            normalize_proxy("socks5://localhost:1080")

    def test_auto_keeps_environment_and_protocol_specific_proxy_handler(self):
        settings = {"https": "http://127.0.0.1:7890", "http": "http://proxy.example:8080", "no": "localhost,.example"}
        self.getproxies.return_value = settings
        transport = Transport()
        opener = self.opener()
        with patch("urllib.request.build_opener", return_value=opener) as build:
            transport.request("GET", "https://api.github.com/meta")
        redirect, handler = build.call_args.args
        self.assertIsInstance(redirect, urllib.request.HTTPRedirectHandler)
        self.assertIsInstance(handler, urllib.request.ProxyHandler)
        self.assertEqual(handler.proxies, settings)
        self.getproxies.assert_called()
        self.assertEqual(transport.describe_proxy(), {"mode": "auto", "scheme": "http", "hostname": "127.0.0.1", "port": 7890})

    def test_auto_windows_bare_proxy_and_https_only_reporting(self):
        self.getproxies.return_value = {"https": "127.0.0.1:7890", "http": "different.example:80"}
        self.assertEqual(proxy_description(), {"mode": "auto", "scheme": "http", "hostname": "127.0.0.1", "port": 7890})
        self.getproxies.return_value = {"http": "http://proxy.example:8080"}
        description = proxy_description()
        self.assertEqual(description["mode"], "auto")
        self.assertNotIn("hostname", description)
        self.assertIn("HTTPS", description["warning"])
        self.assertIn("PAC", description["warning"])
        self.assertNotIn("proxy.example", str(description))

    def test_explicit_proxy_uses_localhost_for_both_protocols_and_ignores_environment(self):
        transport = Transport("http://localhost:7890/")
        with patch("urllib.request.build_opener", return_value=self.opener()) as build:
            transport.request("GET", "https://api.github.com/meta")
        self.assertEqual(build.call_args.args[1].proxies, {"http": "http://localhost:7890", "https": "http://localhost:7890"})
        self.getproxies.assert_not_called()
        self.assertEqual(transport.describe_proxy(), {"mode": "explicit", "scheme": "http", "hostname": "localhost", "port": 7890})
        self.assertEqual(proxy_description("https://proxy.example"), {"mode": "explicit", "scheme": "https", "hostname": "proxy.example", "port": 443})

    def test_direct_disables_every_environment_proxy(self):
        self.getproxies.return_value = {"https": "socks5://localhost:1080"}
        with patch("urllib.request.build_opener", return_value=self.opener()) as build:
            Transport("direct").request("GET", "https://api.github.com/meta")
        self.assertEqual(build.call_args.args[1].proxies, {})
        self.getproxies.assert_not_called()
        self.assertEqual(proxy_description("direct"), {"mode": "direct"})

    def test_no_redirect_and_default_tls_verification(self):
        opener = Transport("direct")._opener()
        redirects = [handler for handler in opener.handlers if isinstance(handler, urllib.request.HTTPRedirectHandler)]
        self.assertEqual(len(redirects), 1)
        request = urllib.request.Request("https://api.github.com", headers={"Authorization": SECRET})
        self.assertIsNone(redirects[0].redirect_request(request, None, 302, "", {}, "https://attacker.example"))
        https = [handler for handler in opener.handlers if isinstance(handler, urllib.request.HTTPSHandler)]
        self.assertEqual(len(https), 1)
        # Python versions either defer creation to HTTPSConnection (None) or
        # construct the standard verifying context in the default HTTPSHandler.
        context = https[0]._context or ssl.create_default_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_opener_reused_per_thread_but_invalidated_on_proxy_changes(self):
        transport = Transport("direct")
        with patch("urllib.request.build_opener", side_effect=lambda *args: self.opener()) as build:
            first = transport._opener()
            self.assertIs(transport._opener(), first)
            transport.proxy_url = "http://127.0.0.1:7890"
            second = transport._opener()
            self.assertIsNot(second, first)
            transport.proxy_url = "direct"
            self.assertIsNot(transport._opener(), first)
            self.assertEqual(build.call_count, 3)
            other = []
            worker = threading.Thread(target=lambda: other.append(transport._opener()))
            worker.start()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            self.assertIsNot(other[0], transport._opener())
            self.assertEqual(build.call_count, 4)
        with self.assertRaises(ValueError):
            transport.proxy_url = "socks5://localhost:1080"
        self.assertEqual(transport.proxy_url, "direct")

    def test_auto_opener_invalidated_when_system_settings_change(self):
        transport = Transport()
        with patch("urllib.request.build_opener", side_effect=lambda *args: self.opener()) as build:
            first = transport._opener()
            self.assertIs(first, transport._opener())
            self.getproxies.return_value = {"https": "http://127.0.0.1:7890"}
            self.assertIsNot(first, transport._opener())
            self.assertEqual(build.call_count, 2)

    def test_unsupported_auto_settings_warn_and_fail_instead_of_silent_direct(self):
        for settings in ({"https": "socks5://localhost:1080"}, {"all": "socks5h://localhost:1080"},
                         {"pac": "http://proxy.example/proxy.pac"}, {"https": "http://proxy.example/proxy.pac"},
                         {"https": f"http://user:{SECRET}@proxy.example:80"}):
            with self.subTest(settings=settings):
                self.getproxies.return_value = settings
                description = proxy_description()
                self.assertIn("warning", description)
                self.assertNotIn(SECRET, str(description))
                with patch("urllib.request.build_opener") as build:
                    with self.assertRaises(NetworkError) as caught:
                        Transport().request("GET", "https://api.github.com/meta")
                    self.assertEqual(caught.exception.category, "proxy")
                    self.assertNotIn(SECRET, str(caught.exception))
                    build.assert_not_called()
        self.assertIn("SOCKS", proxy_description("socks5://localhost:1080")["warning"])
        self.assertNotIn(SECRET, str(proxy_description(f"http://{SECRET}@localhost")))

    def test_headers_accept_payload_and_timeout_remain_compatible(self):
        opener = self.opener()
        with patch("urllib.request.build_opener", return_value=opener):
            transport = Transport("direct")
            self.assertEqual(transport.request("POST", "https://api.github.com/test", {
                "Authorization": "Bearer " + SECRET, "Accept": "application/vnd.github.raw+json", "X-GitHub-Api-Version": "2022-11-28"}, {"note": "中文"}), {"ok": True})
            request = opener.open.call_args.args[0]
            self.assertEqual(request.get_header("Accept"), "application/vnd.github.raw+json")
            self.assertEqual(request.get_header("Authorization"), "Bearer " + SECRET)
            self.assertEqual(request.get_header("X-github-api-version"), "2022-11-28")
            self.assertEqual(json.loads(request.data), {"note": "中文"})
            self.assertEqual(opener.open.call_args.kwargs, {"timeout": 60})
            transport.request("GET", "https://api.github.com/meta", {"accept": "custom/type"}, timeout=7)
            self.assertEqual(opener.open.call_args.args[0].get_header("Accept"), "custom/type")
            self.assertEqual(opener.open.call_args.kwargs, {"timeout": 7})

    def test_network_error_status_positional_compatibility(self):
        error = NetworkError("conflict", 409)
        self.assertEqual(error.status, 409)
        self.assertEqual(error.category, "network")
        self.assertEqual(NetworkError("timeout", category="timeout").status, 0)

    def test_http_status_mapping_and_no_exception_details_leak(self):
        meanings = {401: "授权无效或已过期", 403: "权限不足或访问频率受限", 404: "地址、模型或资源不存在",
                    409: "远端已发生变化，请重新同步", 422: "请求不被服务接受（检查权限或资源状态）",
                    429: "请求过于频繁，请稍后重试", 500: "服务返回错误，请检查配置后重试",
                    302: "服务返回错误，请检查配置后重试"}
        for status, meaning in meanings.items():
            with self.subTest(status=status):
                error = urllib.error.HTTPError("https://api.github.com/?key=" + SECRET, status, SECRET, {"Authorization": SECRET}, io.BytesIO(SECRET.encode()))
                with patch("urllib.request.build_opener", return_value=self.opener(error=error)):
                    with self.assertRaises(NetworkError) as caught:
                        Transport("direct").request("GET", "https://api.github.com/meta", {"Authorization": SECRET})
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(caught.exception.category, "http")
                self.assertEqual(str(caught.exception), f"HTTP {status}：{meaning}。")
                self.assertNotIn(SECRET, str(caught.exception))
                self.assertTrue(caught.exception.__suppress_context__)

    def test_error_categories_cover_connect_read_tls_dns_and_generic_failures(self):
        errors = [
            (TimeoutError(SECRET), "timeout", "浏览器代理可能不同"),
            (urllib.error.URLError(socket.timeout(SECRET)), "timeout", "GitHub API/服务连接超时"),
            (ConnectionRefusedError(SECRET), "connection_refused", "代理/目标端口拒绝连接"),
            (urllib.error.URLError(ConnectionRefusedError(10061, SECRET)), "connection_refused", "拒绝连接"),
            (ssl.SSLError(SECRET), "certificate", "不建议关闭证书验证"),
            (urllib.error.URLError(ssl.SSLCertVerificationError(SECRET)), "certificate", "证书"),
            (urllib.error.URLError(socket.gaierror(SECRET)), "dns", "解析"),
            (urllib.error.URLError(SECRET), "network", "网络连接失败"),
            (OSError(SECRET), "network", "网络连接失败"),
            (http.client.RemoteDisconnected(SECRET), "network", "网络连接失败"),
        ]
        for error, category, message in errors:
            with self.subTest(error=type(error).__name__):
                with patch("urllib.request.build_opener", return_value=self.opener(error=error)):
                    with self.assertRaises(NetworkError) as caught:
                        Transport("direct").request("GET", "https://api.github.com/?key=" + SECRET, {"Authorization": SECRET})
                self.assertEqual(caught.exception.status, 0)
                self.assertEqual(caught.exception.category, category)
                self.assertIn(message, str(caught.exception))
                self.assertNotIn(SECRET, str(caught.exception))
        with patch("urllib.request.build_opener", return_value=self.opener(read_error=socket.timeout(SECRET))):
            with self.assertRaises(NetworkError) as caught:
                Transport("direct").request("GET", "https://api.github.com/meta")
        self.assertEqual(caught.exception.category, "timeout")

    def test_invalid_response_or_request_does_not_leak_content(self):
        for raw in (SECRET.encode(), b"\xff"):
            with patch("urllib.request.build_opener", return_value=self.opener(raw)):
                with self.assertRaises(NetworkError) as caught:
                    Transport("direct").request("GET", "https://api.github.com/meta")
            self.assertEqual(caught.exception.category, "response")
            self.assertNotIn(SECRET, str(caught.exception))
        with self.assertRaises(NetworkError) as caught:
            Transport("direct").request("GET", SECRET)
        self.assertEqual(caught.exception.category, "configuration")
        self.assertNotIn(SECRET, str(caught.exception))

    def test_diagnostic_is_opt_in_public_anonymous_and_sanitized(self):
        opener = self.opener(json.dumps({"sensitive_body": SECRET}).encode())
        with patch("urllib.request.build_opener", return_value=opener) as build:
            transport = Transport("http://127.0.0.1:7890")
            build.assert_not_called()
            with patch("shiye.network.time.perf_counter", side_effect=[10.0, 10.125]):
                result = transport.test_connection()
            request = opener.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.github.com/meta")
            self.assertEqual(request.method, "GET")
            self.assertIsNone(request.data)
            self.assertIsNone(request.get_header("Authorization"))
            self.assertEqual(request.get_header("Accept"), "application/vnd.github+json")
            self.assertEqual(opener.open.call_args.kwargs["timeout"], 20)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["path"], "/meta")
        self.assertEqual(result["host"], "api.github.com")
        self.assertEqual(result["elapsed_ms"], 125.0)
        self.assertEqual(result["proxy"], {"mode": "explicit", "scheme": "http", "hostname": "127.0.0.1", "port": 7890})
        self.assertIn("不上传笔记", result["message"])
        self.assertNotIn(SECRET, str(result))

    def test_diagnostic_reports_rate_limit_and_timeout_without_token(self):
        for code in (403, 429):
            with self.subTest(code=code):
                error = urllib.error.HTTPError("https://api.github.com/meta", code, SECRET, {}, None)
                with patch("urllib.request.build_opener", return_value=self.opener(error=error)):
                    result = Transport("direct").test_connection("https://api.github.com/rate_limit")
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], code)
                self.assertEqual(result["path"], "/rate_limit")
                self.assertIn("已收到 HTTP 响应", result["message"])
                self.assertIn("不使用 Token", result["message"])
                self.assertNotIn(SECRET, str(result))
        with patch("urllib.request.build_opener", return_value=self.opener(error=TimeoutError(SECRET))):
            result = Transport("direct").test_connection()
        self.assertEqual(result["category"], "timeout")
        self.assertFalse(result["ok"])
        self.assertIn("浏览器代理可能不同", result["message"])
        self.assertNotIn(SECRET, str(result))

    def test_diagnostic_rejects_custom_targets_credentials_and_secret_urls_offline(self):
        for url in ("https://attacker.example/meta", "http://api.github.com/meta", "https://api.github.com/user",
                    f"https://api.github.com/meta?key={SECRET}", f"https://{SECRET}@api.github.com/meta",
                    "https://api.github.com/meta#" + SECRET, "https://api.github.com:8443/meta", None):
            with self.subTest(url=url):
                with patch("urllib.request.build_opener") as build:
                    result = Transport("direct").test_connection(url)
                build.assert_not_called()
                self.assertFalse(result["ok"])
                self.assertEqual(result["category"], "configuration")
                self.assertNotIn(SECRET, str(result))


if __name__ == "__main__":
    unittest.main()
