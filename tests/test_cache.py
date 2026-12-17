"""Disk cache: config validation, the DiskCache store itself, and end-to-end
behaviour through BOTH proxies (HA view and standalone server)."""
from __future__ import annotations

import asyncio
import filecmp
import json
import os
import sys

import pytest
from aiohttp import web

from conftest import load_standalone

from homie_proxy import cache as hc
from homie_proxy.proxy import HomieProxyView, ProxyInstance

sa = load_standalone()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIG = bytes(range(256)) * (3 * 4096 + 7)          # ~3 MB → streamed path
SMALL = b"small-body-" * 50


def test_standalone_copy_is_identical():
    """The standalone server ships a verbatim copy of cache.py."""
    assert filecmp.cmp(
        os.path.join(ROOT, "custom_components", "homie_proxy", "cache.py"),
        os.path.join(ROOT, "standalone_homie-proxy", "homie_proxy_cache.py"),
        shallow=False,
    ), "run: cp custom_components/homie_proxy/cache.py standalone_homie-proxy/homie_proxy_cache.py"


# ─── Config validation ───────────────────────────────────────────────────────

def test_defaults(tmp_path):
    cfg = hc.parse_cache_config(None, default_directory=str(tmp_path / "c"))
    assert cfg.enabled is False
    assert cfg.ttl == hc.DEFAULT_TTL
    assert cfg.directory == str(tmp_path / "c")
    assert cfg.max_file_mb <= cfg.max_size_mb


def test_valid_full_config(tmp_path):
    cfg = hc.parse_cache_config(
        {"enabled": True, "directory": str(tmp_path), "ttl": 3600, "max_size_mb": 500, "max_file_mb": 300},
        default_directory="/unused",
    )
    assert (cfg.enabled, cfg.ttl, cfg.max_size_mb, cfg.max_file_mb) == (True, 3600, 500, 300)
    assert cfg.ttl == 3600 and isinstance(cfg.ttl, int)


def test_float_whole_numbers_accepted(tmp_path):
    # HA's NumberSelector submits floats (3600.0).
    cfg = hc.parse_cache_config({"ttl": 3600.0, "max_size_mb": 10.0, "max_file_mb": 5.0},
                                default_directory=str(tmp_path))
    assert cfg.ttl == 3600 and isinstance(cfg.ttl, int)


@pytest.mark.parametrize("raw, field", [
    ({"ttl": 0}, "ttl"),
    ({"ttl": -5}, "ttl"),
    ({"ttl": hc.MAX_TTL + 1}, "ttl"),
    ({"ttl": "1h"}, "ttl"),
    ({"ttl": 1.5}, "ttl"),
    ({"ttl": True}, "ttl"),
    ({"max_size_mb": 0}, "max_size_mb"),
    ({"max_file_mb": 0}, "max_file_mb"),
    ({"max_size_mb": 100, "max_file_mb": 200}, "max_file_mb"),
    ({"enabled": "yes"}, "enabled"),
    ({"directory": "relative/path"}, "directory"),
    ({"directory": 42}, "directory"),
    ({"tll": 60}, "tll"),                         # typo → unknown option
])
def test_invalid_values_rejected(tmp_path, raw, field):
    with pytest.raises(hc.CacheConfigError) as exc:
        hc.parse_cache_config(raw, default_directory=str(tmp_path))
    assert exc.value.field == field
    assert isinstance(exc.value, ValueError)


def test_root_directory_rejected():
    root = os.path.abspath(os.sep)
    with pytest.raises(hc.CacheConfigError) as exc:
        hc.parse_cache_config({"directory": root}, default_directory="/x")
    assert exc.value.field == "directory"


def test_not_a_mapping_rejected(tmp_path):
    with pytest.raises(hc.CacheConfigError):
        hc.parse_cache_config(["enabled"], default_directory=str(tmp_path))


def test_directory_created_and_writable(tmp_path):
    target = tmp_path / "a" / "b"
    hc.check_directory_writable(str(target))
    assert target.is_dir()
    assert list(target.iterdir()) == []          # probe file cleaned up


def test_unwritable_directory_rejected(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(hc.CacheConfigError) as exc:
        hc.check_directory_writable(str(blocker / "sub"))   # parent is a file
    assert exc.value.field == "directory"


def test_cache_key_ignores_token_but_not_request_headers():
    a = hc.cache_key("https://x/y", {"token": ["one"], "url": ["https://x/y"]})
    b = hc.cache_key("https://x/y", {"token": ["two"], "url": ["https://x/y"]})
    c = hc.cache_key("https://x/y", {"request_header[Accept-Language]": ["de"]})
    assert a == b != c


@pytest.mark.parametrize("status, headers, size, ok", [
    (200, {}, 10, True),
    (206, {}, 10, False),
    (404, {}, 10, False),
    (200, {"Cache-Control": "no-store"}, 10, False),
    (200, {"Cache-Control": "private, max-age=60"}, 10, False),
    (200, {"Set-Cookie": "a=b"}, 10, False),
    (200, {"Content-Encoding": "gzip"}, 10, False),
    (200, {}, 2 * 1024 * 1024, False),            # over max_file
    (200, {}, None, True),                        # unknown length: decided while filling
])
def test_is_cacheable(status, headers, size, ok):
    assert hc.is_cacheable(status, headers, size, 1024 * 1024) is ok


@pytest.mark.parametrize("status, headers, ok", [
    (200, {"Content-Length": "100"}, True),
    (206, {"Content-Range": "bytes 0-9/100"}, True),
    (206, {"Content-Range": "bytes 0-9/999999999"}, False),     # whole file too big
    (206, {"Content-Range": "bytes 0-9/*"}, True),              # unknown: checked while filling
    (200, {"Cache-Control": "no-store"}, False),
    (304, {}, False),
])
def test_worth_filling(status, headers, ok):
    assert hc.worth_filling(status, headers, 1024 * 1024) is ok


# ─── DiskCache store ─────────────────────────────────────────────────────────

class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def make_cache(tmp_path, clock=None, **over):
    raw = {"enabled": True, "directory": str(tmp_path / "cache"), "ttl": 60,
           "max_size_mb": 10, "max_file_mb": 5, **over}
    return hc.DiskCache(hc.parse_cache_config(raw, default_directory="/x"), now=clock or Clock())


async def test_store_lookup_and_ttl_expiry(tmp_path):
    clock = Clock()
    c = make_cache(tmp_path, clock)
    await c.ensure_loaded()
    assert await c.store_bytes("a" * 64, "u", 200, {"Content-Type": "text/plain", "X-Other": "1"}, b"hello")
    meta = c.lookup("a" * 64)
    assert meta and meta["size"] == 5
    assert c.response_headers(meta) == {"Content-Type": "text/plain"}   # only safe headers kept
    with open(c.body_path("a" * 64), "rb") as fh:
        assert fh.read() == b"hello"
    clock.t += 61
    assert c.lookup("a" * 64) is None
    await asyncio.sleep(0.05)                     # background delete
    assert not os.path.exists(c.body_path("a" * 64))


async def test_entries_survive_restart_until_ttl(tmp_path):
    clock = Clock()
    c = make_cache(tmp_path, clock)
    await c.ensure_loaded()
    await c.store_bytes("b" * 64, "u", 200, {}, b"persist")
    c2 = make_cache(tmp_path, clock)
    await c2.ensure_loaded()
    assert c2.lookup("b" * 64) is not None
    clock.t += 120
    c3 = make_cache(tmp_path, clock)
    await c3.ensure_loaded()                      # expired files removed on load
    assert c3.stats()["entries"] == 0
    assert not os.path.exists(c3.body_path("b" * 64))


async def test_lru_eviction_by_total_size(tmp_path):
    clock = Clock()
    c = make_cache(tmp_path, clock, max_size_mb=2, max_file_mb=1)
    await c.ensure_loaded()
    mb = b"x" * (900 * 1024)
    for i, k in enumerate("cde"):
        clock.t += 1
        await c.store_bytes(k * 64, f"u{i}", 200, {}, mb)
        if k == "d":
            clock.t += 1
            c.lookup("c" * 64)                    # touch c → d is now oldest
    assert c.lookup("d" * 64) is None
    assert c.lookup("c" * 64) is not None and c.lookup("e" * 64) is not None
    assert c.stats()["evictions"] == 1
    assert not os.path.exists(c.body_path("d" * 64))


async def test_oversize_and_uncacheable_not_stored(tmp_path):
    c = make_cache(tmp_path, max_size_mb=2, max_file_mb=1)
    await c.ensure_loaded()
    assert not await c.store_bytes("f" * 64, "u", 200, {}, b"x" * (2 * 1024 * 1024))
    assert not await c.store_bytes("f" * 64, "u", 200, {"Cache-Control": "no-store"}, b"x")
    assert not await c.store_bytes("f" * 64, "u", 500, {}, b"x")
    assert c.stats()["entries"] == 0


async def test_never_touches_foreign_files(tmp_path):
    d = tmp_path / "cache"
    d.mkdir()
    (d / "notes.txt").write_text("mine")
    (d / ("0" * 64 + ".txt")).write_text("mine too")
    c = make_cache(tmp_path)
    await c.ensure_loaded()
    await c.store_bytes("1" * 64, "u", 200, {}, b"x")
    await c.clear()
    assert (d / "notes.txt").read_text() == "mine"
    assert (d / ("0" * 64 + ".txt")).exists()


async def test_corrupt_entry_dropped_on_load(tmp_path):
    c = make_cache(tmp_path)
    await c.ensure_loaded()
    await c.store_bytes("2" * 64, "u", 200, {}, b"abcdef")
    with open(c.body_path("2" * 64), "ab") as fh:  # size no longer matches meta
        fh.write(b"!")
    c2 = make_cache(tmp_path)
    await c2.ensure_loaded()
    assert c2.lookup("2" * 64) is None
    assert not os.path.exists(c2.body_path("2" * 64))


# ─── End-to-end through both proxies ─────────────────────────────────────────

def make_upstream(counter):
    app = web.Application()

    async def small(req):
        counter["small"] += 1
        return web.Response(body=SMALL, headers={"Content-Type": "text/plain", "ETag": '"v1"'})

    async def big(req):
        counter["big"] += 1
        rng = req.headers.get("Range")
        if rng:
            counter["big_range"] += 1
            start_s, _, end_s = rng[6:].partition("-")
            s, e = int(start_s), int(end_s) if end_s else len(BIG) - 1
            return web.Response(status=206, body=BIG[s:e + 1], headers={
                "Content-Type": "video/quicktime", "Content-Range": f"bytes {s}-{e}/{len(BIG)}",
                "Accept-Ranges": "bytes"})
        return web.Response(body=BIG, headers={"Content-Type": "video/quicktime", "Accept-Ranges": "bytes"})

    async def nostore(req):
        counter["nostore"] += 1
        return web.Response(body=b"secret", headers={"Cache-Control": "no-store"})

    app.router.add_get("/small", small)
    app.router.add_get("/big.mov", big)
    app.router.add_get("/nostore", nostore)
    return app


@pytest.fixture
async def up(aiohttp_server):
    counter = {"small": 0, "big": 0, "big_range": 0, "nostore": 0}
    server = await aiohttp_server(make_upstream(counter))
    server.counter = counter
    return server


@pytest.fixture(params=["ha", "standalone"])
async def proxy(request, aiohttp_client, tmp_path):
    cache_cfg = {"enabled": True, "directory": str(tmp_path / "cache"), "ttl": 3600,
                 "max_size_mb": 50, "max_file_mb": 20}
    if request.param == "ha":
        inst = ProxyInstance(name="t", tokens=["tok"], restrict_out="any", timeout=10)
        inst.cache = hc.DiskCache(hc.parse_cache_config(cache_cfg, default_directory="/x"))
        app = web.Application()
        view = HomieProxyView(inst, requires_auth=False)
        for m in ("GET", "HEAD"):
            app.router.add_route(m, "/t", getattr(view, m.lower()))
        cache = inst.cache
    else:
        srv = sa.HomieProxyServer()
        srv.instances = {}
        srv.add_instance("t", {"tokens": ["tok"], "restrict_out": "any", "timeout": 10, "cache": cache_cfg})
        app = srv.create_app()
        cache = srv.instances["t"].cache
    client = await aiohttp_client(app)
    client.cache = cache
    yield client
    await cache.close()


async def wait_for(pred, timeout=5.0):
    for _ in range(int(timeout / 0.02)):
        if pred():
            return True
        await asyncio.sleep(0.02)
    return False


async def test_small_reply_served_from_cache(proxy, up):
    url = str(up.make_url("/small"))
    r1 = await proxy.get("/t", params={"token": "tok", "url": url})
    assert r1.headers["X-HomieProxy-Cache"] == "MISS" and await r1.read() == SMALL
    r2 = await proxy.get("/t", params={"token": "tok", "url": url})
    assert r2.status == 200 and r2.headers["X-HomieProxy-Cache"] == "HIT"
    assert await r2.read() == SMALL
    assert r2.headers["Content-Type"].startswith("text/plain")
    assert r2.headers.get("ETag")                 # file-based validator for If-None-Match
    assert up.counter["small"] == 1


async def test_cache_bypass_param(proxy, up):
    url = str(up.make_url("/small"))
    await proxy.get("/t", params={"token": "tok", "url": url})
    r = await proxy.get("/t", params={"token": "tok", "url": url, "cache": "0"})
    assert r.headers["X-HomieProxy-Cache"] == "BYPASS"
    assert up.counter["small"] == 2


async def test_hit_still_requires_token(proxy, up):
    url = str(up.make_url("/small"))
    await proxy.get("/t", params={"token": "tok", "url": url})
    r = await proxy.get("/t", params={"token": "wrong", "url": url})
    assert r.status == 401


async def test_no_store_never_cached(proxy, up):
    url = str(up.make_url("/nostore"))
    for _ in range(2):
        r = await proxy.get("/t", params={"token": "tok", "url": url})
        assert r.headers["X-HomieProxy-Cache"] == "MISS"
    assert up.counter["nostore"] == 2


async def test_video_filled_in_background_then_ranges_from_disk(proxy, up):
    url = str(up.make_url("/big.mov"))
    # Browser-style first request: a Range request (206) is streamed through.
    r1 = await proxy.get("/t", params={"token": "tok", "url": url}, headers={"Range": "bytes=0-1023"})
    assert r1.status == 206 and await r1.read() == BIG[:1024]
    assert r1.headers["X-HomieProxy-Cache"] == "MISS"
    # The full file is fetched once in the background (no Range header).
    assert await wait_for(lambda: proxy.cache.stats()["entries"] == 1), proxy.cache.stats()
    assert up.counter["big"] == 2 and up.counter["big_range"] == 1

    # Seeks are now served from disk with correct 206 semantics.
    r2 = await proxy.get("/t", params={"token": "tok", "url": url}, headers={"Range": "bytes=1000000-1000099"})
    assert r2.status == 206 and r2.headers["X-HomieProxy-Cache"] == "HIT"
    assert r2.headers["Content-Range"] == f"bytes 1000000-1000099/{len(BIG)}"
    assert await r2.read() == BIG[1000000:1000100]
    assert r2.headers["Content-Type"] == "video/quicktime"
    r3 = await proxy.get("/t", params={"token": "tok", "url": url})
    assert r3.status == 200 and await r3.read() == BIG
    r4 = await proxy.head("/t", params={"token": "tok", "url": url})
    assert r4.status == 200 and int(r4.headers["Content-Length"]) == len(BIG)
    assert up.counter["big"] == 2                 # nothing else went upstream


async def test_concurrent_misses_fill_once(proxy, up):
    url = str(up.make_url("/big.mov"))
    rs = await asyncio.gather(*[
        proxy.get("/t", params={"token": "tok", "url": url}, headers={"Range": f"bytes={i}-{i + 9}"})
        for i in range(4)
    ])
    for r in rs:
        await r.read()
    assert await wait_for(lambda: proxy.cache.stats()["entries"] == 1)
    assert up.counter["big"] - up.counter["big_range"] == 1   # one full download


async def test_response_header_override_applies_to_hits(proxy, up):
    url = str(up.make_url("/big.mov"))
    params = {"token": "tok", "url": url, "response_header[Content-Type]": "video/mp4"}
    await (await proxy.get("/t", params=params)).read()
    assert await wait_for(lambda: proxy.cache.stats()["entries"] == 1)
    r = await proxy.get("/t", params=params, headers={"Range": "bytes=0-9"})
    assert r.headers["X-HomieProxy-Cache"] == "HIT"
    assert r.headers["Content-Type"] == "video/mp4"


# ─── Standalone config wiring ────────────────────────────────────────────────

def test_standalone_cache_off_by_default():
    inst = sa.ProxyInstance("x", {"tokens": ["t"]})
    assert inst.cache is None and inst.cache_config.enabled is False


def test_standalone_relative_directory_resolved(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    inst = sa.ProxyInstance("x", {"tokens": ["t"], "cache": {"enabled": True, "directory": "cache-dir"}})
    assert inst.cache_config.directory == str(tmp_path / "cache-dir")
    assert (tmp_path / "cache-dir").is_dir()


@pytest.mark.parametrize("bad", [{"ttl": 0}, {"max_file_mb": 999999, "max_size_mb": 1}, {"bogus": 1}])
def test_standalone_bad_cache_config_raises(bad):
    with pytest.raises(sa.CacheConfigError):
        sa.ProxyInstance("x", {"tokens": ["t"], "cache": {"enabled": True, **bad}})


def test_standalone_load_config_exits_on_bad_cache(tmp_path, capsys):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"instances": {"x": {"tokens": ["t"], "cache": {"ttl": -1}}}}))
    srv = sa.HomieProxyServer.__new__(sa.HomieProxyServer)
    srv.config_file = str(cfg)
    with pytest.raises(SystemExit):
        srv.load_config()
    assert "cache.ttl" in capsys.readouterr().out


# ─── HA options flow: Disk cache step ────────────────────────────────────────

class _FakeEntries:
    def __init__(self, entry):
        self.entry = entry
        self.reloaded = 0

    def async_update_entry(self, entry, data):
        entry.data = data

    async def async_reload(self, entry_id):
        self.reloaded += 1


class _FakeHass:
    def __init__(self, base, entry):
        self.config = type("C", (), {"path": staticmethod(lambda *p: os.path.join(base, *p))})()
        self.config_entries = _FakeEntries(entry)
        self.data = {}

    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


def _options_flow(tmp_path, data=None):
    from homeassistant.config_entries import ConfigEntry
    from homie_proxy import config_flow as cf
    entry = ConfigEntry(entry_id="e1", data={"name": "apple-tv", "tokens": ["t"], **(data or {})})
    flow = cf.OptionsFlow.__new__(cf.OptionsFlow)
    flow.config_entry = entry
    flow.hass = _FakeHass(str(tmp_path), entry)
    flow.async_show_form = lambda **kw: {"type": "form", **kw}
    flow.async_show_menu = lambda **kw: {"type": "menu", **kw}
    return flow, entry


async def test_options_cache_form_shows_defaults(tmp_path):
    flow, _ = _options_flow(tmp_path)
    res = await flow.async_step_cache()
    assert res["type"] == "form" and res["step_id"] == "cache"
    assert res["description_placeholders"]["default_directory"] == os.path.join(str(tmp_path), "homie_proxy_cache", "apple-tv")


async def test_options_cache_saves_valid_settings(tmp_path):
    flow, entry = _options_flow(tmp_path)
    target = tmp_path / "videos"
    res = await flow.async_step_cache({"enabled": True, "directory": str(target), "ttl": 7200.0,
                                       "max_size_mb": 4096.0, "max_file_mb": 512.0})
    assert res["type"] == "menu"
    assert entry.data["cache"] == {"enabled": True, "directory": str(target), "ttl": 7200,
                                   "max_size_mb": 4096, "max_file_mb": 512}
    assert target.is_dir()
    assert flow.hass.config_entries.reloaded == 1


async def test_options_cache_empty_directory_uses_default(tmp_path):
    flow, entry = _options_flow(tmp_path)
    await flow.async_step_cache({"enabled": True, "ttl": 60, "max_size_mb": 10, "max_file_mb": 5})
    assert "directory" not in entry.data["cache"]
    assert (tmp_path / "homie_proxy_cache" / "apple-tv").is_dir()


@pytest.mark.parametrize("patch, field, err", [
    ({"directory": "relative"}, "directory", "cache_dir_invalid"),
    ({"max_size_mb": 10, "max_file_mb": 20}, "max_file_mb", "cache_file_too_big"),
    ({"ttl": 0}, "ttl", "cache_invalid"),
])
async def test_options_cache_rejects_bad_input(tmp_path, patch, field, err):
    flow, entry = _options_flow(tmp_path)
    res = await flow.async_step_cache({"enabled": True, "ttl": 60, "max_size_mb": 10, "max_file_mb": 5, **patch})
    assert res["type"] == "form"
    assert res["errors"] == {field: err}
    assert "cache" not in entry.data
    assert res["description_placeholders"]["error_detail"].startswith("cache.")


async def test_options_cache_rejects_unwritable_dir(tmp_path):
    flow, entry = _options_flow(tmp_path)
    blocker = tmp_path / "f"
    blocker.write_text("x")
    res = await flow.async_step_cache({"enabled": True, "directory": str(blocker / "sub"),
                                       "ttl": 60, "max_size_mb": 10, "max_file_mb": 5})
    assert res["errors"] == {"directory": "cache_dir_invalid"}
    assert "not writable" in res["description_placeholders"]["error_detail"]


async def test_options_cache_disabled_skips_dir_check(tmp_path):
    flow, entry = _options_flow(tmp_path)
    blocker = tmp_path / "f"
    blocker.write_text("x")
    res = await flow.async_step_cache({"enabled": False, "directory": str(blocker / "sub"),
                                       "ttl": 60, "max_size_mb": 10, "max_file_mb": 5})
    assert res["type"] == "menu" and entry.data["cache"]["enabled"] is False


async def test_service_applies_and_drops_cache(tmp_path):
    from homie_proxy.proxy import HomieProxyService
    svc = HomieProxyService.__new__(HomieProxyService)
    svc.hass = _FakeHass(str(tmp_path), None)
    svc.name = "apple-tv"
    svc.proxy_instance = ProxyInstance(name="apple-tv", tokens=["t"], restrict_out="any")
    await svc._apply_cache_config({"enabled": True, "ttl": 60})
    assert svc.proxy_instance.cache is not None
    assert svc.proxy_instance.cache.config.directory == os.path.join(str(tmp_path), "homie_proxy_cache", "apple-tv")
    await svc._apply_cache_config({"enabled": True, "ttl": -1})    # invalid → off, no crash
    assert svc.proxy_instance.cache is None
    await svc._apply_cache_config({"enabled": False})
    assert svc.proxy_instance.cache is None
