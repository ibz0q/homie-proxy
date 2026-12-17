"""Shared pytest configuration and fixtures."""
import sys
import os
import asyncio
import json
import importlib.util

import pytest
import pytest_asyncio
from aiohttp import web

# ─── Path setup ───────────────────────────────────────────────────────────────
# The HA component lives at  custom_components/homie_proxy/  (a package).
# The standalone lives at    standalone_homie-proxy/homie_proxy.py  (a module).
# Both are named "homie_proxy", so only one can win the plain `import homie_proxy`
# race.  We put custom_components first so the HA *package* wins, and expose the
# standalone via a dedicated helper so integration tests can import it without
# ambiguity.

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_TESTS_DIR)               # homie-proxy/  (subrepo root)
_HA_COMPONENTS = os.path.join(_ROOT, "custom_components")
_STANDALONE = os.path.join(_ROOT, "standalone_homie-proxy")
_STUBS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stubs")

# Path priority (index 0 wins):
#   1. HA custom_components — so "homie_proxy" resolves to the HA *package*
#   2. standalone_homie-proxy — available for explicit importlib loads
#   3. stubs — provides homeassistant / voluptuous shims for tests without HA
# Insert in reverse order so the first entry ends up at index 0.
for _p in (_STUBS, _STANDALONE, _HA_COMPONENTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def load_standalone():
    """Import the standalone homie_proxy module by file path.

    Returns the module object.  Use this instead of a plain
    ``import homie_proxy`` in integration tests so the standalone module is
    never confused with the HA package.
    """
    # Cached: every caller must see the SAME module object, otherwise each
    # gets its own copy of the module-level session pool / DNS cache and the
    # per-test cleanup below can't reach them.
    cached = sys.modules.get("homie_proxy_standalone")
    if cached is not None:
        return cached
    _mod_path = os.path.join(_STANDALONE, "homie_proxy.py")
    spec = importlib.util.spec_from_file_location("homie_proxy_standalone", _mod_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["homie_proxy_standalone"] = mod
    spec.loader.exec_module(mod)
    return mod


# ─── Mock upstream app ────────────────────────────────────────────────────────

def make_upstream_app() -> web.Application:
    """Minimal aiohttp app that echoes request details back as JSON.

    Routes:
      ANY  /echo          — JSON echo of method, headers, body, query
      GET  /status/{N}    — Returns HTTP status N
      GET  /slow/{secs}   — Sleeps for {secs} seconds (for timeout tests)
      GET  /redirect      — 302 → /echo
    """
    app = web.Application()

    async def echo(req: web.Request) -> web.Response:
        body = await req.read()
        return web.Response(
            content_type="application/json",
            text=json.dumps({
                "method": req.method,
                "path": req.path,
                "headers": dict(req.headers),
                "body": body.decode("utf-8", errors="replace"),
                "query": dict(req.query),
            }),
        )

    async def status_n(req: web.Request) -> web.Response:
        code = int(req.match_info["code"])
        return web.Response(status=code, text=f"Status {code}")

    async def slow(req: web.Request) -> web.Response:
        secs = float(req.match_info["secs"])
        await asyncio.sleep(secs)
        return web.Response(text="ok")

    async def redirect(req: web.Request) -> web.Response:
        raise web.HTTPFound(location="/echo")

    app.router.add_route("*", "/echo", echo)
    app.router.add_route("*", r"/echo/{tail:.*}", echo)
    app.router.add_get(r"/status/{code:\d+}", status_n)
    app.router.add_get(r"/slow/{secs}", slow)
    app.router.add_get("/redirect", redirect)
    return app


@pytest_asyncio.fixture
async def upstream(aiohttp_server):
    """A running mock upstream server."""
    return await aiohttp_server(make_upstream_app())


# ─── DNS-cache hygiene ────────────────────────────────────────────────────────
#
# Both proxy modules cache DNS results process-wide for DNS_CACHE_TTL seconds
# (perf opt — see _resolve_cached). Tests that monkey-patch getaddrinfo (e.g.
# the multi-A-record test) would otherwise see stale entries from earlier
# tests. Auto-clear before every test.

@pytest.fixture(autouse=True)
def _clear_dns_caches():
    """Clear both modules' DNS caches before each test."""
    # HA component — may not be importable in standalone-only contexts.
    try:
        from homie_proxy.proxy import _dns_cache_clear as _clear_ha
        _clear_ha()
    except ImportError:
        pass
    # Standalone module — load lazily via conftest helper to avoid double-import.
    try:
        load_standalone()._dns_cache_clear()
    except Exception:
        pass
    yield


# ─── Session-pool hygiene ─────────────────────────────────────────────────────
#
# Both modules keep a process-wide aiohttp ClientSession pool. pytest-asyncio
# gives every test its own event loop, so a pool created in one test is bound
# to a loop that is closed by the next ("Event loop is closed"). Close both
# pools at the end of every test, inside that test's loop.

@pytest_asyncio.fixture(autouse=True)
async def _close_session_pools():
    yield
    try:
        from homie_proxy.proxy import close_shared_session as _close_ha
        await _close_ha()
    except ImportError:
        pass
    await load_standalone().close_shared_session()
