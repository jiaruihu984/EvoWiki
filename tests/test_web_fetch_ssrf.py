"""Offline transport and registration regressions for T-04."""

import gzip
import io
import socket
import ssl
import urllib.error
import urllib.request
import zlib
from email.message import Message
from unittest.mock import Mock

import pytest

from evowiki.assistant.tools import build_tools
from evowiki.assistant.tools import web_search as ws
from evowiki.sources import fetch_url as fetch

PUBLIC = "93.184.216.34"
URL = "https://site.test/"


@pytest.mark.parametrize("ip", [
    "::ffff:0:127.0.0.1", "::ffff:0:169.254.169.254", "::ffff:127.0.0.1",
    "::ffff:10.0.0.1", "64:ff9b::127.0.0.1", "2002:7f00:0001::1",
    "::127.0.0.1", "fe80::1%eth0", "2001:0:808:808::80ff:fffe",
])
def test_embedded_private_ip(ip):
    assert not fetch.ip_allowed(ip)
    assert not fetch._peer_allowed(ip)
    with pytest.raises(fetch.UrlBlocked):
        fetch.check_url(f"https://[{ip}]/")


@pytest.mark.parametrize("ip", [PUBLIC, "2606:2800:220:1:248:1893:25c8:1946"])
def test_public_ip(ip):
    assert fetch.ip_allowed(ip) and fetch._peer_allowed(ip)
    host = f"[{ip}]" if ":" in ip else ip
    assert fetch.check_url(f"https://{host}:8443/") == f"https://{host}:8443/"


@pytest.fixture
def dial(monkeypatch):
    create = Mock()
    monkeypatch.setattr(socket, "create_connection", create)
    return create


@pytest.mark.parametrize("literal", [True, False])
def test_no_private_dial(dial, monkeypatch, literal):
    dns = Mock(return_value=[(None,) * 4 + ((ip, 443),) for ip in [PUBLIC, "169.254.169.254"]])
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    client = fetch.UrlFetcher(resolve=lambda h: [PUBLIC], proxies={},
                              connect_host=(lambda h: "127.0.0.1") if literal else None)
    with pytest.raises(fetch.UrlBlocked):
        client.fetch(URL)
    dial.assert_not_called()
    assert dns.call_count == int(not literal)


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_proxy_rechecks_origin_before_dial(dial, monkeypatch, scheme):
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    resolve = Mock(side_effect=[[PUBLIC], [PUBLIC, "127.0.0.1"]])
    client = fetch.UrlFetcher(resolve=resolve, proxies={scheme: "HTTP://PROXY.LOCAL:7897"})
    with pytest.raises(fetch.UrlBlocked):
        client.fetch(f"{scheme}://site.test/")
    assert [call.args[0] for call in resolve.call_args_list] == ["site.test"] * 2
    dial.assert_not_called()


def test_pinned_retry_and_peer_check(dial, monkeypatch):
    ips = [PUBLIC, "8.8.8.8"]
    dns = Mock(return_value=[(None,) * 4 + ((ip, 80),) for ip in ips])
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    sock = Mock()
    sock.getpeername.return_value = ("127.0.0.1", 80)
    dial.side_effect = [OSError(), sock]
    http, _ = fetch._guarded_connections(None, frozenset())
    with pytest.raises(fetch.UrlBlocked):
        http("site.test").connect()
    assert [c.args[0] for c in dial.call_args_list] == [(ip, 80) for ip in ips]
    sock.close.assert_called_once()


def test_tls_failure_closes_socket(dial):
    sock = dial.return_value
    sock.getpeername.return_value = (PUBLIC, 443)
    _, https = fetch._guarded_connections(None, frozenset())
    context = Mock()
    context.wrap_socket.side_effect = ssl.SSLError()
    conn = https(PUBLIC, context=context)
    with pytest.raises(ssl.SSLError):
        conn.connect()
    sock.close.assert_called_once()
    assert conn.sock is None


def test_idna():
    url = fetch.check_url("https://例子.测试/路径", resolve=lambda h: [PUBLIC])
    assert url == "https://xn--fsqu00a.xn--0zwm56d/%E8%B7%AF%E5%BE%84"


def compressed_response(data, encoding, limit):
    response = io.BytesIO(data)
    response.headers = Message()
    response.headers["Content-Type"] = "text/html"
    response.headers["content-encoding"] = encoding
    client = fetch.UrlFetcher(resolve=lambda h: [PUBLIC], proxies={}, max_bytes=limit)
    client._open = Mock(return_value=response)
    return client.fetch(URL)


@pytest.mark.parametrize(("encoding", "bits"), [
    ("GZip", 31), ("x-gzip", 31), ("deflate", 15), ("deflate", -15),
])
def test_decompression(encoding, bits):
    html = "<p>测试页面</p>".encode()
    compressor = zlib.compressobj(wbits=bits)
    data = compressor.compress(html) + compressor.flush()
    result = compressed_response(data, encoding, len(html))
    assert result.body == html and not result.truncated


def test_gzip_limit_and_corruption():
    result = compressed_response(gzip.compress(b"a" * 2_000_000), "gzip", 64)
    assert result.body == b"a" * 64 and result.truncated
    with pytest.raises(fetch.FetchError, match="页面解压失败"):
        compressed_response(gzip.compress(b"bad")[:-2], "gzip", 64)


def test_optional_search(monkeypatch):
    args = {"pages": Mock(), "kview": Mock(), "fetcher": Mock()}
    monkeypatch.delenv(ws.TAVILY_ENV, raising=False)
    assert "web_search" not in build_tools(**args)
    assert "web_search" in build_tools(**args, search=Mock())
    monkeypatch.setenv(ws.TAVILY_ENV, "  ")
    assert "web_search" not in build_tools(**args)
    monkeypatch.setenv(ws.TAVILY_ENV, "tvly-test")
    assert "web_search" in build_tools(**args)


def test_clean_url():
    hit = ws.clean_hit(ws.SearchHit(title="a", url=URL + "a\r\nb"))
    assert hit.url == URL + "ab"
    assert ws.clean_hit(ws.SearchHit(title="a", url=URL + "a\tb")) is None


def test_search_http_error_closed(monkeypatch):
    stream = io.BytesIO()
    opener = Mock()
    opener.open.side_effect = urllib.error.HTTPError(URL, 503, "error", {}, stream)
    monkeypatch.setattr(ws, "_build_opener", lambda: opener)
    with pytest.raises(ws.SearchError, match="搜索服务返回 HTTP 503"):
        ws._urllib_post(URL, {}, {}, 1)
    assert stream.closed


def test_search_read_limits(monkeypatch):
    opener = Mock()
    monkeypatch.setattr(ws, "_build_opener", lambda: opener)
    opener.open.return_value = io.BytesIO(b"x" * (ws._MAX_RESPONSE_BYTES + 1))
    with pytest.raises(ws.SearchError, match="响应过大"):
        ws._urllib_post(URL, {}, {}, 1)
    opener.open.return_value = io.BytesIO(b" " * 65536 + b"{}")
    monkeypatch.setattr(ws, "time", Mock(monotonic=Mock(side_effect=[0, 2, 4])))
    with pytest.raises(ws.SearchError, match="搜索服务响应超时"):
        ws._urllib_post(URL, {}, {}, 1)
