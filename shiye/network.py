from __future__ import annotations

import errno
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


class NetworkError(RuntimeError):
    def __init__(self, message, status=0, category="network"):
        super().__init__(message)
        self.status = status
        self.category = category


def normalize_proxy(value: str | None) -> str:
    """Empty means system/environment settings; direct explicitly disables proxies.

    Only HTTP/HTTPS forward proxies are supported, not SOCKS or PAC scripts.
    Credentials are deliberately disallowed, including in automatically found URLs.
    """
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("代理地址必须是最多 2048 字符的文本。")
    value = value.strip()
    if not value or value.lower() == "direct":
        return value.lower()
    if any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
        raise ValueError("代理地址不能包含空白、控制字符或反斜杠。")
    try:
        parsed = urllib.parse.urlsplit(value)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        raise ValueError("代理地址或端口无效。") from None
    if parsed.scheme not in ("http", "https"):
        raise ValueError("仅支持 HTTP/HTTPS 代理，不支持 SOCKS 或 PAC；不能将它们当作 HTTP 代理。")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("代理地址不能包含用户名或密码。")
    if parsed.path not in ("", "/") or "?" in value or "#" in value:
        raise ValueError("代理地址不能包含路径、查询参数或片段；不支持 PAC 脚本。")
    if not host or port == 0 or parsed.netloc.endswith(":"):
        raise ValueError("代理地址必须包含主机，端口须为 1–65535。")
    try:
        if ":" in host:
            host = "[" + str(ipaddress.IPv6Address(host)) + "]"
        else:
            host = host.encode("idna").decode("ascii").lower()
            labels = host.rstrip(".").split(".")
            if len(host) > 253 or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
                raise ValueError
    except (ValueError, UnicodeError):
        raise ValueError("代理主机名无效。") from None
    return f"{parsed.scheme}://{host}" + (f":{port}" if port is not None else "")


def _proxy_settings(value):
    if value == "direct":
        return {}, {"mode": "direct"}
    if value:
        proxies = {"http": value, "https": value}
        mode = "explicit"
    else:
        # Keep no_proxy and the individual protocol settings; http_proxy alone
        # does not apply to HTTPS in urllib. Re-read to notice setting changes.
        proxies = dict(urllib.request.getproxies())
        mode = "auto"
        for protocol in ("http", "https"):
            candidate = proxies.get(protocol)
            if candidate:
                # urllib/Windows also accept a bare host:port for an HTTP proxy.
                if isinstance(candidate, str) and "://" not in candidate:
                    candidate = "http://" + candidate
                normalized = normalize_proxy(candidate)
                if not normalized or normalized == "direct":
                    raise ValueError("自动代理无效，请选择自动、显式直连或有效的 HTTP/HTTPS 代理。")
                proxies[protocol] = normalized
        if not any(proxies.get(protocol) for protocol in ("http", "https")) and any(
            proxies.get(key) for key in ("all", "socks", "pac", "autoconfigurl")
        ):
            raise ValueError("检测到无法用于 HTTPS 的自动代理；不支持 SOCKS/PAC，请填写 HTTP/HTTPS 代理地址。")
    description = {"mode": mode}
    https_proxy = proxies.get("https")
    if https_proxy:
        parsed = urllib.parse.urlsplit(https_proxy)
        description.update(scheme=parsed.scheme, hostname=parsed.hostname,
                           port=parsed.port or (443 if parsed.scheme == "https" else 80))
    elif mode == "auto":
        description["warning"] = "未检测到适用于 HTTPS 的系统/环境代理。浏览器代理可能不同，SOCKS/PAC 不会自动转换为 HTTP 代理。"
    return proxies, description


def proxy_description(value: str | None = None) -> dict:
    """Describe the HTTPS proxy without returning URLs, credentials or bypass lists."""
    mode = "auto" if value is None or value == "" else "explicit"
    try:
        normalized = normalize_proxy(value)
        mode = "direct" if normalized == "direct" else "explicit" if normalized else "auto"
        return _proxy_settings(normalized)[1]
    except ValueError as exc:
        return {"mode": mode, "warning": str(exc)}
    except OSError:
        return {"mode": mode, "warning": "无法读取系统代理设置，请手动填写 HTTP/HTTPS 代理或选择直连。"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward credentials to a redirect target.


def _connection_error(exc):
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, TimeoutError):
        return NetworkError("GitHub API/服务连接超时，检查程序代理设置（浏览器代理可能不同）。", category="timeout")
    if isinstance(reason, ConnectionRefusedError) or getattr(reason, "errno", None) == errno.ECONNREFUSED:
        return NetworkError("代理/目标端口拒绝连接，请确认代理程序已启动、HTTP/HTTPS 代理端口正确。", category="connection_refused")
    if isinstance(reason, ssl.SSLError):
        return NetworkError("TLS 证书验证或安全连接失败，请检查系统时间、代理及证书信任；不建议关闭证书验证。", category="certificate")
    if isinstance(reason, socket.gaierror):
        return NetworkError("无法解析服务或代理地址，请检查程序代理和服务地址。", category="dns")
    return NetworkError("网络连接失败，请检查程序代理、网络和服务地址后重试。")


class Transport:
    def __init__(self, proxy_url: str | None = None):
        self._local = threading.local()
        self._proxy_revision = 0
        self._proxy_url = normalize_proxy(proxy_url)

    @property
    def proxy_url(self):
        return self._proxy_url

    @proxy_url.setter
    def proxy_url(self, value):
        normalized = normalize_proxy(value)
        if normalized != self._proxy_url:
            self._proxy_url = normalized
            self._proxy_revision += 1

    def describe_proxy(self) -> dict:
        return proxy_description(self.proxy_url)

    def _opener(self):
        proxy_url, revision = self._proxy_url, self._proxy_revision
        try:
            proxies, _ = _proxy_settings(proxy_url)
        except ValueError as exc:
            raise NetworkError(str(exc), category="proxy") from None
        except OSError:
            raise NetworkError("无法读取系统代理设置，请检查程序代理设置。", category="proxy") from None
        key = (revision, proxy_url, tuple(sorted(proxies.items())))
        if getattr(self._local, "key", None) != key:
            # Default HTTPSHandler is intentional: system trust and certificate
            # verification stay enabled. Each worker owns its own reusable opener.
            self._local.opener = urllib.request.build_opener(_NoRedirect(), urllib.request.ProxyHandler(proxies))
            self._local.key = key
        return self._local.opener

    def request(self, method: str, url: str, headers=None, payload=None, timeout=60):
        try:
            data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
            request = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": "ShiyeNotes/1.0", "Accept": "application/json", **({"Content-Type": "application/json"} if data is not None else {}), **(headers or {})})
        except (ValueError, TypeError, UnicodeError):
            raise NetworkError("请求地址、请求头或数据无效，请检查配置。", category="configuration") from None
        try:
            with self._opener().open(request, timeout=timeout) as response:
                raw = response.read(70 * 1024 * 1024 + 1)
                if len(raw) > 70 * 1024 * 1024:
                    raise NetworkError("响应超过安全大小限制。", category="response")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            meanings = {401: "授权无效或已过期", 403: "权限不足或访问频率受限", 404: "地址、模型或资源不存在", 409: "远端已发生变化，请重新同步", 422: "请求不被服务接受（检查权限或资源状态）", 429: "请求过于频繁，请稍后重试"}
            raise NetworkError(f"HTTP {exc.code}：{meanings.get(exc.code, '服务返回错误，请检查配置后重试')}。", exc.code, category="http") from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            raise _connection_error(exc) from None
        except (ValueError, UnicodeDecodeError):
            raise NetworkError("服务返回的不是有效 JSON，请检查 API 地址。", category="response") from None

    def test_connection(self, url="https://api.github.com") -> dict:
        """Explicit, anonymous GitHub probe; never called automatically.

        Only GitHub's public /meta and /rate_limit endpoints are accepted. Results
        contain timing and safe metadata, never response bodies or request secrets.
        """
        started = time.perf_counter()
        path = "/meta"
        result = {"ok": False, "status": 0, "category": "configuration",
                  "host": "api.github.com", "path": path, "proxy": self.describe_proxy()}
        try:
            parsed = urllib.parse.urlsplit(url)
            if (parsed.scheme != "https" or parsed.hostname != "api.github.com"
                    or parsed.port not in (None, 443) or parsed.username is not None
                    or parsed.password is not None or "?" in url or "#" in url
                    or parsed.path not in ("", "/", "/meta", "/rate_limit")
                    or any(ord(char) <= 32 or ord(char) == 127 for char in url)):
                raise ValueError
            path = parsed.path if parsed.path not in ("", "/") else "/meta"
            result["path"] = path
        except (ValueError, TypeError, AttributeError):
            result["message"] = "连接测试仅支持 GitHub 公共 /meta 或 /rate_limit 接口，不允许账号、查询参数或其他路径。"
        else:
            try:
                self.request("GET", "https://api.github.com" + path,
                             {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}, timeout=20)
                result.update(ok=True, status=200, category="success", message="已成功连接 GitHub API；本测试不使用 Token，不上传笔记，也不验证私有仓库权限。")
            except NetworkError as exc:
                message = str(exc)
                if exc.status in (403, 429):
                    message = f"GitHub 公共接口返回 HTTP {exc.status}（权限或访问频率限制）；已收到 HTTP 响应，不是连接超时。本测试不使用 Token，不能据此判断 Token 是否有效。"
                result.update(status=exc.status, category=exc.category, message=message)
        result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return result


def normalize_base(value: str) -> str:
    value = value.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(value)
    if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.hostname:
        raise ValueError("Base URL 不能包含账号、查询参数或片段。")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")):
        raise ValueError("请使用 HTTPS 地址；仅本机服务允许 HTTP。")
    if parsed.path.endswith(("/chat/completions", "/models")):
        raise ValueError("请输入 API 根地址（通常以 /v1 结尾），不要填写 /chat/completions 或 /models。")
    return value
