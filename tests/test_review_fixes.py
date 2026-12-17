"""Regression tests for the December 2026 review fixes.

Every test runs against BOTH implementations (the HA component's
``HomieProxyView`` and the standalone ``HomieProxyServer``) via the ``impl``
fixture, so the two code paths cannot drift apart again.

Covers:
  * skip_tls_checks=cert_authority / self_signed / expired_cert no longer
    crash with ValueError (was a 500 on every request)
  * X-Forwarded-For can no longer spoof past restrict_in_cidrs
  * the caller's Authorization / Cookie never reach the upstream
  * Host header keeps the target's non-default port
  * large / ranged / media responses are streamed, byte-exact
  * gzip'd upstream replies arrive intact (Content-Length used to be stale)
  * allowed_hosts blocks other hosts, including via redirects
  * percent-encoded target URLs work on the standalone server
"""
from __future__ import annotations

import gzip
import json
import ssl

import pytest
from aiohttp import web

from conftest import load_standalone

from homie_proxy import proxy as ha
from homie_proxy.proxy import HomieProxyView, ProxyInstance

sa = load_standalone()

BIG = bytes(range(256)) * (3 * 4096 + 7)          # ~3 MB, above the threshold


# ─── Upstream with the extra routes these tests need ─────────────────────────

def make_upstream() -> web.Application:
    app = web.Application()

    async def echo(req):
        return web.json_response({
            "headers": dict(req.headers),
            "path": req.path,
            "query": dict(req.query),
        })

    async def big(req):
        rng = req.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start_s, _, end_s = rng[6:].partition("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(BIG) - 1
            part = BIG[start:end + 1]
            return web.Response(status=206, body=part, headers={
                "Content-Type": "video/quicktime",
                "Accept-Ranges": "bytes",
                "Content-Range": f"bytes {start}-{end}/{len(BIG)}",
            })
        return web.Response(body=BIG, headers={
            "Content-Type": "video/quicktime", "Accept-Ranges": "bytes",
        })

    async def gz(req):
        payload = json.dumps({"hello": "world", "pad": "x" * 5000}).encode()
        return web.Response(body=gzip.compress(payload), headers={
            "Content-Type": "application/json", "Content-Encoding": "gzip",
        })

    async def bounce(req):
        # Redirect to the same server under a different hostname.
        port = req.url.port
        raise web.HTTPFound(f"http://localhost:{port}/echo")

    app.router.add_route("*", "/echo", echo)
    app.router.add_get("/big.mov", big)
    app.router.add_get("/gz", gz)
    app.router.add_get("/bounce", bounce)
    return app


@pytest.fixture
async def up(aiohttp_server):
    return await aiohttp_server(make_upstream())


# ─── One fixture, two implementations ────────────────────────────────────────

class Impl:
    def __init__(self, kind, aiohttp_client):
        self.kind = kind
        self._client = aiohttp_client

    async def client(self, **cfg):
        cfg.setdefault("restrict_out", "any")
        cfg.setdefault("tokens", ["good-token"])
        cfg.setdefault("timeout", 10)
        if self.kind == "ha":
            inst = ProxyInstance(
                name="t", tokens=cfg["tokens"], restrict_out=cfg["restrict_out"],
                restrict_in_cidrs=cfg.get("restrict_in_cidrs"), timeout=cfg["timeout"],
                allowed_hosts=cfg.get("allowed_hosts"),
            )
            app = web.Application()
            view = HomieProxyView(inst, requires_auth=False)
            for m in ("GET", "POST", "HEAD"):
                app.router.add_route(m, "/t", getattr(view, m.lower()))
        else:
            srv = sa.HomieProxyServer()
            srv.instances = {}
            srv.add_instance("t", cfg)
            app = srv.create_app()
        return await self._client(app)


@pytest.fixture(params=["ha", "standalone"])
def impl(request, aiohttp_client):
    return Impl(request.param, aiohttp_client)


def q(url, **extra):
    return {"token": "good-token", "url": url, **extra}


# ─── TLS context ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("build", [ha._build_ssl_context, sa.create_ssl_context], ids=["ha", "standalone"])
@pytest.mark.parametrize("check", ["cert_authority", "self_signed", "expired_cert"])
def test_tls_skip_modes_build_without_error(build, check):
    ctx = build([check])
    assert ctx is not None
    assert ctx.verify_mode == ssl.CERT_NONE
    assert ctx.check_hostname is False


@pytest.mark.parametrize("build", [ha._build_ssl_context, sa.create_ssl_context], ids=["ha", "standalone"])
def test_hostname_mismatch_keeps_chain_verification(build):
    ctx = build(["hostname_mismatch"])
    assert ctx.check_hostname is False
    assert ctx.verify_mode == ssl.CERT_REQUIRED


# ─── Inbound IP spoofing ─────────────────────────────────────────────────────

async def test_xff_cannot_spoof_inbound_allowlist(impl, up):
    c = await impl.client(restrict_in_cidrs=["10.0.0.0/8"])
    r = await c.get("/t", params=q(str(up.make_url("/echo"))),
                    headers={"X-Forwarded-For": "10.1.2.3", "X-Real-IP": "10.1.2.3"})
    assert r.status == 403


async def test_standalone_trusted_proxy_xff_is_honoured(aiohttp_client, up):
    srv = sa.HomieProxyServer()
    srv.instances = {}
    srv.add_instance("t", {
        "restrict_out": "any", "tokens": ["good-token"], "timeout": 10,
        "restrict_in_cidrs": ["10.0.0.0/8"], "trusted_proxies": ["127.0.0.0/8"],
    })
    c = await aiohttp_client(srv.create_app())
    ok = await c.get("/t", params=q(str(up.make_url("/echo"))),
                     headers={"X-Forwarded-For": "8.8.8.8, 10.1.2.3"})
    assert ok.status == 200
    blocked = await c.get("/t", params=q(str(up.make_url("/echo"))),
                          headers={"X-Forwarded-For": "10.1.2.3, 8.8.8.8"})
    assert blocked.status == 403


# ─── Header hygiene ──────────────────────────────────────────────────────────

async def test_caller_credentials_not_forwarded(impl, up):
    c = await impl.client()
    r = await c.get("/t", params=q(str(up.make_url("/echo"))), headers={
        "Authorization": "Bearer HA-SECRET", "Cookie": "session=HA-SECRET",
        "X-Forwarded-For": "192.168.1.20",
    })
    assert r.status == 200
    sent = {k.lower(): v for k, v in (await r.json())["headers"].items()}
    assert "authorization" not in sent
    assert "cookie" not in sent
    assert "x-forwarded-for" not in sent


async def test_explicit_request_header_still_allowed(impl, up):
    c = await impl.client()
    r = await c.get("/t", params=q(str(up.make_url("/echo")),
                                   **{"request_header[Authorization]": "Basic dXA="}),
                    headers={"Authorization": "Bearer HA-SECRET"})
    sent = (await r.json())["headers"]
    assert sent.get("Authorization") == "Basic dXA="


async def test_host_header_keeps_port(impl, up):
    c = await impl.client()
    url = str(up.make_url("/echo")).replace("127.0.0.1", "localhost")
    r = await c.get("/t", params=q(url))
    assert r.status == 200
    assert (await r.json())["headers"]["Host"] == f"localhost:{up.port}"


# ─── Streaming / large bodies ────────────────────────────────────────────────

async def test_large_media_body_is_byte_exact(impl, up):
    c = await impl.client()
    r = await c.get("/t", params=q(str(up.make_url("/big.mov"))))
    assert r.status == 200
    assert r.headers["Content-Length"] == str(len(BIG))
    assert r.headers["Content-Type"] == "video/quicktime"
    assert await r.read() == BIG


async def test_range_request_returns_206(impl, up):
    c = await impl.client()
    r = await c.get("/t", params=q(str(up.make_url("/big.mov"))), headers={"Range": "bytes=1000-1999"})
    assert r.status == 206
    assert r.headers["Content-Range"] == f"bytes 1000-1999/{len(BIG)}"
    assert await r.read() == BIG[1000:2000]


async def test_head_request_has_no_body(impl, up):
    c = await impl.client()
    r = await c.head("/t", params=q(str(up.make_url("/big.mov"))))
    assert r.status == 200
    assert await r.read() == b""


async def test_gzip_upstream_body_intact(impl, up):
    c = await impl.client()
    r = await c.get("/t", params=q(str(up.make_url("/gz"))), headers={"Accept-Encoding": "gzip"})
    assert r.status == 200
    assert r.headers.get("Content-Encoding") == "gzip"
    data = await r.json()          # aiohttp's client decompresses for us
    assert data["hello"] == "world"


async def test_identity_requested_when_client_sends_no_accept_encoding(impl, up):
    c = await impl.client()
    r = await c.get("/t", params=q(str(up.make_url("/echo"))),
                    skip_auto_headers=["Accept-Encoding"])
    assert (await r.json())["headers"].get("Accept-Encoding") == "identity"


def test_should_auto_stream_rules():
    class R:
        def __init__(self, status=200, **h):
            self.status, self.headers = status, h
    for mod in (ha, sa):
        assert mod.should_auto_stream(R(206), "GET")
        assert mod.should_auto_stream(R(**{"Content-Type": "video/mp4"}), "GET")
        assert mod.should_auto_stream(R(**{"Content-Length": str(5 * 1024 * 1024)}), "GET")
        assert not mod.should_auto_stream(R(**{"Content-Length": "200", "Content-Type": "application/json"}), "GET")
        assert not mod.should_auto_stream(R(**{"Content-Type": "video/mp4"}), "HEAD")
        # No Content-Length: never buffer an unbounded body into memory.
        assert mod.should_auto_stream(R(**{"Content-Type": "text/plain"}), "GET")
        assert not mod.should_auto_stream(R(304), "GET")


# ─── allowed_hosts ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("fn", [ha.host_matches, sa.host_matches], ids=["ha", "standalone"])
def test_host_matches(fn):
    pats = ["sylvan.apple.com", "*.example.org"]
    assert fn("sylvan.apple.com", pats)
    assert fn("SYLVAN.apple.com.", pats)
    assert fn("a.example.org", pats)
    assert fn("a.b.example.org", pats)
    assert not fn("example.org", pats)
    assert not fn("evilexample.org", pats)
    assert not fn("sylvan.apple.com.evil.net", pats)
    assert not fn("apple.com", pats)


async def test_allowed_hosts_blocks_other_hosts(impl, up):
    c = await impl.client(allowed_hosts=["127.0.0.1"])
    ok = await c.get("/t", params=q(str(up.make_url("/echo"))))
    assert ok.status == 200
    other = str(up.make_url("/echo")).replace("127.0.0.1", "localhost")
    blocked = await c.get("/t", params=q(other))
    assert blocked.status == 403


async def test_allowed_hosts_applies_to_redirect_hops(impl, up):
    c = await impl.client(allowed_hosts=["127.0.0.1"])
    r = await c.get("/t", params=q(str(up.make_url("/bounce")), follow_redirects="true"))
    assert r.status == 403


# ─── Standalone log formatting ───────────────────────────────────────────────

async def test_percent_encoded_target_url_works(impl, up):
    c = await impl.client()
    r = await c.get("/t", params=q(str(up.make_url("/echo")) + "?name=a%20b%5Bc%5D"))
    assert r.status == 200
    assert (await r.json())["query"]["name"] == "a b[c]"


# ─── Client disconnects mid-stream ───────────────────────────────────────────

async def test_client_disconnect_mid_stream_is_quiet(impl, up, caplog):
    """A video player that seeks or closes drops the connection mid-body.
    That must not be logged as an ERROR (or crash the handler)."""
    import asyncio, logging
    caplog.set_level(logging.DEBUG)
    c = await impl.client()
    resp = await c.get("/t", params=q(str(up.make_url("/big.mov"))))
    assert resp.status == 200
    await resp.content.read(64 * 1024)
    resp.close()                           # hang up mid-body
    await asyncio.sleep(0.3)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors, [r.getMessage() for r in errors]
    # The proxy keeps serving afterwards.
    again = await c.get("/t", params=q(str(up.make_url("/echo"))))
    assert again.status == 200
