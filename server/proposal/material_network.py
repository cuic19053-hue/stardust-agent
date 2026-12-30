"""Worker BYOK transport: HTTPS, pinned public DNS answers, no redirects."""
import http.client
import ipaddress
import socket
import time
import urllib.request
import urllib.parse


class UpstreamConnectionNotEstablished(OSError):
    """No HTTP request was sent because DNS, TCP, or TLS setup failed."""


def safe_urlopen(request, timeout=60):
    url = request.full_url if hasattr(request, "full_url") else str(request)
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("模型和图片下载只允许 HTTPS 公网地址")
    try:
        answers = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UpstreamConnectionNotEstablished("模型域名暂时无法解析") from exc
    addresses = list(dict.fromkeys(item[4][0] for item in answers))
    if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
        raise ValueError("模型地址不能访问本机、私有网络或保留地址")

    class PinnedConnection(http.client.HTTPSConnection):
        def connect(self):
            deadline = time.monotonic() + self.timeout
            last_error = None
            for index, address in enumerate(addresses):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                connect_timeout = min(remaining, 4) if index < len(addresses) - 1 else remaining
                raw_socket = None
                try:
                    raw_socket = socket.create_connection((address, self.port), timeout=connect_timeout)
                    self.sock = self._context.wrap_socket(raw_socket, server_hostname=self.host)
                except OSError as exc:
                    last_error = exc
                    if raw_socket is not None:
                        raw_socket.close()
                    continue
                self.sock.settimeout(max(0.001, deadline - time.monotonic()))
                return
            raise UpstreamConnectionNotEstablished("无法与模型地址建立 HTTPS 连接") from last_error

    class PinnedHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(PinnedConnection, req)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            raise ValueError("模型请求不能重定向，防止凭据泄漏")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), PinnedHandler(), NoRedirect())
    return opener.open(request, timeout=timeout)
