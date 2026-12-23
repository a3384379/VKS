from socketserver import StreamRequestHandler, TCPServer
from threading import Thread
from uuid import uuid4

import httpx
import pytest

from packages.collector.collector_http import PUBLIC_ORIGIN, collector_proxy, load_port, save_port
from packages.collector.pairing import redeem
from packages.collector.resident import ResidentClient


def test_proxy_scope_and_storage(tmp_path):
    assert load_port(tmp_path) is None
    assert collector_proxy(PUBLIC_ORIGIN, None) is None
    save_port(tmp_path, "7897")
    assert collector_proxy(PUBLIC_ORIGIN, load_port(tmp_path)) == "http://127.0.0.1:7897"
    for other in (PUBLIC_ORIGIN + ".example.org", "https://studio.example.org", PUBLIC_ORIGIN + ":444"):
        assert collector_proxy(other, "7897") is None
    for bad in ("", "0", "-1", "65536", "7897@other", "7897\n"):
        with pytest.raises(ValueError):
            save_port(tmp_path, bad)
    assert load_port(tmp_path) == "7897"
    (tmp_path / "proxy.port").write_bytes(b"bad")
    with pytest.raises(ValueError):
        load_port(tmp_path)
    save_port(tmp_path, None)
    assert load_port(tmp_path) is None


def test_pairing_and_resident_use_explicit_connect(tmp_path, monkeypatch):
    requests = []

    class Proxy(StreamRequestHandler):
        def handle(self):
            request = self.rfile.readline()
            while line := self.rfile.readline():
                if line == b"\r\n":
                    break
                request += line
            requests.append(request)
            self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "*")
    path = tmp_path / "book.html"
    path.write_bytes(b"private-content")
    sid = str(uuid4())
    code = f"VKS1|{PUBLIC_ORIGIN[8:]}|{sid}|" + "a" * 48
    with TCPServer(("127.0.0.1", 0), Proxy) as server:
        port = str(server.server_address[1])
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = ResidentClient(PUBLIC_ORIGIN, sid, "test-token")
        try:
            with pytest.raises(httpx.ProxyError):
                redeem(code, path, reader=lambda p, limit: p.read_bytes(), proxy_port=port)
            old = client.http
            client.lease = "test-lease"
            client.set_proxy_port(port)
            assert old.is_closed and client.lease == "test-lease"
            for call in (client.heartbeat, lambda: client.upload("digest", path.read_bytes())):
                with pytest.raises(httpx.ProxyError):
                    call()
            client.set_proxy_port(None)
        finally:
            client.close()
            server.shutdown()
            thread.join()
    assert len(requests) == 3
    for request in requests:
        assert request.startswith(f"CONNECT {PUBLIC_ORIGIN[8:]}:443 ".encode())
        assert b"authorization" not in request.lower() and b"private-content" not in request
