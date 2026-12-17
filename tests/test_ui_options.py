"""Every option in HomieProxy's Home Assistant UI, end to end.

For each field of the setup form and of every options page this checks:
  1. bad input is refused with the right error, and the bad entry is named;
  2. good input is saved in the shape the integration reads back;
  3. after HA's update listener + reload, the RUNNING endpoint behaves
     accordingly - checked with real HTTP requests through the proxy.
Plus: every form field has a label and a help line in strings.json, every
{placeholder} used in a description is supplied, and strings.json matches
translations/en.json.

The HA side is tests/fake_ha.py (see its docstring for what it models).
"""
from __future__ import annotations

import json
import os
import re

import pytest
from aiohttp import web

from fake_ha import HA_LOGIN, FakeEntry, start_ha

from homie_proxy import config_flow as cf

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STRINGS = json.load(open(os.path.join(ROOT, "custom_components", "homie_proxy", "strings.json"), encoding="utf-8"))
BIG = bytes(range(256)) * 8192            # 2 MB, streamed


# ─── fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture
async def upstream(aiohttp_server):
    app = web.Application()

    async def echo(req):
        return web.json_response({"ok": True, "path": req.path})

    async def big(req):
        return web.Response(body=BIG, headers={"Content-Type": "video/mp4"})

    app.router.add_get("/echo", echo)
    app.router.add_get("/big.mp4", big)
    return await aiohttp_server(app)


@pytest.fixture
async def ha(tmp_path, aiohttp_client):
    hass = await start_ha(tmp_path)
    hass.client = await aiohttp_client(hass.app)
    yield hass
    await hass.drain()
    for entry_id in list(hass.config_entries.entries):
        await hass.config_entries.async_unload(entry_id)


SETUP = {
    "name": "cams", "restrict_out": "internal", "allowed_hosts": "", "restrict_out_cidrs": "",
    "restrict_in_cidrs": "", "requires_auth": False, "timeout": 60,
}


async def call(ha, name, token, url, login=False, **extra):
    params = {"token": token, "url": url, **extra}
    return await ha.client.get(f"/api/homie_proxy/{name}", params=params,
                               headers=HA_LOGIN if login else None)


async def submit(ha, entry, step, user_input):
    """Open Configure, pick a page, submit it the way HA's frontend does."""
    flow = ha.options_flow(entry)
    assert (await flow.async_step_init())["type"] == "menu"
    result = await ha.submit_form(getattr(flow, f"async_step_{step}"), user_input)
    await ha.drain()
    return result


def shown(form, key):
    m = next(m for m in form["data_schema"]._schema if m.key == key)
    return m.description["suggested_value"] if m.description else m.default


def token_of(entry):
    return entry.data["tokens"][0]


# ─── Setup form ──────────────────────────────────────────────────────────────

async def test_setup_creates_working_endpoint_and_shows_token(ha, upstream):
    entry, result = await ha.add_endpoint(**SETUP)
    token = token_of(entry)
    assert result["title"] == "HomieProxy — cams"
    assert result["description_placeholders"] == {"endpoint": "/api/homie_proxy/cams", "token": token}
    assert "{token}" in STRINGS["config"]["create_entry"]["default"]
    r = await call(ha, "cams", token, str(upstream.make_url("/echo")))
    assert r.status == 200 and (await r.json())["ok"]


async def test_setup_defaults_are_safe(ha):
    form = await ha.config_flow().async_step_user()
    defaults = {m.key: m.default for m in form["data_schema"]._schema}
    assert defaults["restrict_out"] == "external"
    assert defaults["requires_auth"] is True


@pytest.mark.parametrize("patch, field, error, hint", [
    ({"name": "x"}, "name", "invalid_name", None),
    ({"name": "has space"}, "name", "invalid_name_chars", None),
    ({"name": "a/b"}, "name", "invalid_name_chars", None),
    ({"restrict_out_cidrs": "10.0.0.0/8\nnot-a-cidr"}, "restrict_out_cidrs", "invalid_cidr", "not-a-cidr"),
    ({"restrict_in_cidrs": "300.1.1.1"}, "restrict_in_cidrs", "invalid_cidr", "300.1.1.1"),
    ({"allowed_hosts": "good.com\nbad host"}, "allowed_hosts", "invalid_host", "bad host"),
    ({"allowed_hosts": "http://x.com"}, "allowed_hosts", "invalid_host", "http://x.com"),
    ({"restrict_out": "custom"}, "restrict_out_cidrs", "custom_requires_cidrs", None),
])
async def test_setup_rejects_bad_input(ha, patch, field, error, hint):
    result = await ha.submit_form(ha.config_flow().async_step_user, {**SETUP, **patch})
    assert result["type"] == "form"
    assert result["errors"] == {field: error}
    if hint:
        assert hint in result["description_placeholders"]["bad_hint"]
    # what the user typed stays in the form
    for key in patch:
        if key != "name":
            assert shown(result, key) == patch[key]


async def test_setup_rejects_duplicate_name(ha):
    await ha.add_endpoint(**SETUP)
    result = await ha.submit_form(ha.config_flow().async_step_user, SETUP)
    assert result["errors"] == {"name": "already_configured"}


async def test_setup_hosts_and_cidrs_normalised(ha):
    entry, _ = await ha.add_endpoint(**{**SETUP, "name": "n2", "restrict_out": "custom",
                                        "restrict_out_cidrs": "10.0.0.0/8, 192.168.1.0/24",
                                        "allowed_hosts": "Example.COM.\n*.Cams.local\n\n"})
    assert entry.data["restrict_out_cidrs"] == ["10.0.0.0/8", "192.168.1.0/24"]
    assert entry.data["allowed_hosts"] == ["example.com", "*.cams.local"]


# ─── Options: outbound networks / CIDRs / hosts / inbound ────────────────────

@pytest.mark.parametrize("mode, cidrs, expected", [
    ("any", "", 200),
    ("internal", "", 200),             # 127.0.0.1 is internal
    ("external", "", 403),
    ("custom", "127.0.0.0/8", 200),
    ("custom", "10.0.0.0/8", 403),
])
async def test_outbound_mode_applies(ha, upstream, mode, cidrs, expected):
    entry, _ = await ha.add_endpoint(**SETUP)
    res = await submit(ha, entry, "restrictions", {"restrict_out": mode, "restrict_out_cidrs": cidrs})
    assert res["type"] == "menu"
    r = await call(ha, "cams", token_of(entry), str(upstream.make_url("/echo")))
    assert r.status == expected


async def test_custom_cidrs_cleared_when_mode_changes(ha):
    entry, _ = await ha.add_endpoint(**SETUP)
    await submit(ha, entry, "restrictions", {"restrict_out": "custom", "restrict_out_cidrs": "10.0.0.0/8"})
    assert entry.data["restrict_out_cidrs"] == ["10.0.0.0/8"]
    await submit(ha, entry, "restrictions", {"restrict_out": "internal", "restrict_out_cidrs": "10.0.0.0/8"})
    assert entry.data["restrict_out_cidrs"] == []


async def test_allowed_hosts_applies(ha, upstream):
    entry, _ = await ha.add_endpoint(**SETUP)
    via_name = f"http://localhost:{upstream.port}/echo"
    via_ip = f"http://127.0.0.1:{upstream.port}/echo"
    await submit(ha, entry, "restrictions", {"restrict_out": "internal", "allowed_hosts": "localhost"})
    assert (await call(ha, "cams", token_of(entry), via_name)).status == 200
    assert (await call(ha, "cams", token_of(entry), via_ip)).status == 403
    await submit(ha, entry, "restrictions", {"restrict_out": "internal"})       # field emptied
    assert entry.data["allowed_hosts"] == []
    assert (await call(ha, "cams", token_of(entry), via_ip)).status == 200


async def test_inbound_allow_list_applies(ha, upstream):
    entry, _ = await ha.add_endpoint(**SETUP)
    url = str(upstream.make_url("/echo"))
    await submit(ha, entry, "restrictions", {"restrict_out": "internal", "restrict_in_cidrs": "10.0.0.0/8"})
    assert (await call(ha, "cams", token_of(entry), url)).status == 403
    await submit(ha, entry, "restrictions", {"restrict_out": "internal", "restrict_in_cidrs": "127.0.0.1/32"})
    assert (await call(ha, "cams", token_of(entry), url)).status == 200


@pytest.mark.parametrize("patch, field, error, hint", [
    ({"restrict_out_cidrs": "nope"}, "restrict_out_cidrs", "invalid_cidr", "nope"),
    ({"restrict_in_cidrs": "1.2.3.4/99"}, "restrict_in_cidrs", "invalid_cidr", "1.2.3.4/99"),
    ({"allowed_hosts": "-bad.com"}, "allowed_hosts", "invalid_host", "-bad.com"),
    ({"restrict_out": "custom"}, "restrict_out_cidrs", "custom_requires_cidrs", None),
])
async def test_restrictions_reject_bad_input_and_keep_old_settings(ha, upstream, patch, field, error, hint):
    entry, _ = await ha.add_endpoint(**SETUP)
    before = dict(entry.data)
    res = await submit(ha, entry, "restrictions", {"restrict_out": "internal", **patch})
    assert res["type"] == "form" and res["errors"] == {field: error}
    if hint:
        assert hint in res["description_placeholders"]["bad_hint"]
    assert entry.data == before
    assert (await call(ha, "cams", token_of(entry), str(upstream.make_url("/echo")))).status == 200


# ─── Options: tokens ─────────────────────────────────────────────────────────

async def test_tokens_edit_add_revoke(ha, upstream):
    entry, _ = await ha.add_endpoint(**SETUP)
    url = str(upstream.make_url("/echo"))
    old = token_of(entry)
    new = "my-own-long-token-123456"
    await submit(ha, entry, "tokens", {"tokens_text": f"{old}\n{new}\n{new}", "action": "save"})
    assert entry.data["tokens"] == [old, new]                              # duplicate dropped
    assert (await call(ha, "cams", new, url)).status == 200
    await submit(ha, entry, "tokens", {"tokens_text": new, "action": "save"})   # revoke old
    assert (await call(ha, "cams", old, url)).status == 401
    assert (await call(ha, "cams", new, url)).status == 200


async def test_tokens_generate_new_previews_then_saves(ha, upstream):
    entry, _ = await ha.add_endpoint(**SETUP)
    old = token_of(entry)
    res = await submit(ha, entry, "tokens", {"tokens_text": old, "action": "generate_new"})
    assert res["type"] == "form"                                           # shown before saving
    listed = shown(res, "tokens_text").splitlines()
    assert entry.data["tokens"] == [old]                                   # not applied yet
    assert listed[0] == old and len(listed) == 2 and len(listed[1]) >= cf.MIN_TOKEN_LEN
    res = await submit(ha, entry, "tokens", {"tokens_text": "\n".join(listed), "action": "save"})
    assert res["type"] == "menu"
    assert (await call(ha, "cams", listed[1], str(upstream.make_url("/echo")))).status == 200


async def test_tokens_replace_all(ha, upstream):
    entry, _ = await ha.add_endpoint(**SETUP)
    old = token_of(entry)
    url = str(upstream.make_url("/echo"))
    res = await submit(ha, entry, "tokens", {"tokens_text": old, "action": "regenerate_all"})
    listed = shown(res, "tokens_text").splitlines()
    assert len(listed) == 1 and listed[0] != old
    assert "Not saved yet" in res["description_placeholders"]["bad_hint"]
    # Closing the dialog here must not lock anyone out.
    assert entry.data["tokens"] == [old]
    assert (await call(ha, "cams", old, url)).status == 200
    assert (await call(ha, "cams", listed[0], url)).status == 401
    await submit(ha, entry, "tokens", {"tokens_text": listed[0], "action": "save"})
    assert (await call(ha, "cams", old, url)).status == 401
    assert (await call(ha, "cams", listed[0], url)).status == 200


@pytest.mark.parametrize("text, field, error", [
    ("", "base", "tokens_empty"),
    ("\n , \n", "base", "tokens_empty"),
    ("short", "tokens_text", "token_too_short"),
    ("a-perfectly-fine-long-token\nabc", "tokens_text", "token_too_short"),
])
async def test_tokens_reject_bad_input(ha, upstream, text, field, error):
    entry, _ = await ha.add_endpoint(**SETUP)
    old = token_of(entry)
    res = await submit(ha, entry, "tokens", {"tokens_text": text, "action": "save"})
    assert res["errors"] == {field: error}
    if error == "token_too_short":
        hint = res["description_placeholders"]["bad_hint"]
        assert "Too short" in hint and "abc" not in hint.replace("abc…", "")   # masked, not printed
    assert entry.data["tokens"] == [old]
    assert (await call(ha, "cams", old, str(upstream.make_url("/echo")))).status == 200


# ─── Options: authentication, timeout & streaming ────────────────────────────

SETTINGS = {"requires_auth": False, "debug_requires_auth": True, "timeout": 60, "stream_chunk_size": 0}


async def test_requires_auth_applies(ha, upstream):
    entry, _ = await ha.add_endpoint(**SETUP)
    url = str(upstream.make_url("/echo"))
    assert (await call(ha, "cams", token_of(entry), url)).status == 200
    await submit(ha, entry, "settings", {**SETTINGS, "requires_auth": True})
    assert (await call(ha, "cams", token_of(entry), url)).status == 401              # no HA login
    assert (await call(ha, "cams", token_of(entry), url, login=True)).status == 200  # HA login
    await submit(ha, entry, "settings", SETTINGS)
    assert (await call(ha, "cams", token_of(entry), url)).status == 200


async def test_ha_auth_401_keeps_cors_headers(ha, upstream):
    """A browser on another origin must be able to read why it was refused.
    HA's own 401 had no CORS headers, so fetch() reported a CORS error instead."""
    entry, _ = await ha.add_endpoint(**{**SETUP, "requires_auth": True})
    url = str(upstream.make_url("/echo"))
    cors = {"response_header[Access-Control-Allow-Origin]": "*"}
    r = await call(ha, "cams", token_of(entry), url, **cors)
    assert r.status == 401
    assert r.headers.get("Access-Control-Allow-Origin") == "*"
    assert "Home Assistant authentication required" in (await r.json())["error"]
    # Checked before the token, like HA's own check, so a bad token isn't confirmed.
    assert (await call(ha, "cams", "wrong-token-0000000000", url, **cors)).status == 401
    assert "Home Assistant" in (await (await call(ha, "cams", "wrong-token-0000000000", url)).json())["error"]
    # Logged in: proxied normally.
    assert (await call(ha, "cams", token_of(entry), url, login=True, **cors)).status == 200
    # A removed endpoint doesn't reveal itself to callers without a login.
    await ha.config_entries.async_remove(entry.entry_id)
    assert (await call(ha, "cams", token_of(entry), url)).status in (401, 404)


async def test_debug_page_auth_applies(ha):
    entry, _ = await ha.add_endpoint(**SETUP)
    assert (await ha.client.get("/api/homie_proxy/debug")).status == 401
    await submit(ha, entry, "settings", {**SETTINGS, "debug_requires_auth": False})
    r = await ha.client.get("/api/homie_proxy/debug")
    assert r.status == 200
    assert "cams" in json.dumps(await r.json())
    await submit(ha, entry, "settings", SETTINGS)
    assert (await ha.client.get("/api/homie_proxy/debug")).status == 401


async def test_timeout_and_chunk_size_applied_to_live_endpoint(ha, upstream):
    entry, _ = await ha.add_endpoint(**SETUP)
    await submit(ha, entry, "settings", {**SETTINGS, "timeout": 1234.0, "stream_chunk_size": 65536.0})
    assert entry.data["timeout"] == 1234 and entry.data["stream_chunk_size"] == 65536
    live = ha.data["homie_proxy"]["views"]["/api/homie_proxy/cams"].proxy_instance
    assert live.timeout == 1234 and live.stream_chunk_size == 65536
    r = await call(ha, "cams", token_of(entry), str(upstream.make_url("/big.mp4")))
    assert r.status == 200 and await r.read() == BIG                    # streams with the new size


def test_number_fields_have_sane_bounds():
    assert (cf.TIMEOUT_SELECTOR.config.kwargs["min"], cf.TIMEOUT_SELECTOR.config.kwargs["max"]) == (30, 3600)
    assert cf.STREAM_CHUNK_SIZE_SELECTOR.config.kwargs["min"] == 0
    assert cf.CACHE_TTL_SELECTOR.config.kwargs["min"] == 1
    assert cf.CACHE_MB_SELECTOR.config.kwargs["min"] == 1


# ─── Options: rename ─────────────────────────────────────────────────────────

async def test_rename_moves_url_and_retires_old_one(ha, upstream):
    entry, _ = await ha.add_endpoint(**SETUP)
    url = str(upstream.make_url("/echo"))
    res = await submit(ha, entry, "rename", {"name": "cameras"})
    assert res["type"] == "menu"
    assert entry.title == "HomieProxy — cameras"
    assert (await call(ha, "cameras", token_of(entry), url)).status == 200
    assert (await call(ha, "cams", token_of(entry), url)).status == 404


@pytest.mark.parametrize("name, error", [("x", "invalid_name"), ("bad name", "invalid_name_chars"),
                                         ("other", "already_configured")])
async def test_rename_rejects_bad_names(ha, name, error):
    entry, _ = await ha.add_endpoint(**SETUP)
    await ha.add_endpoint(**{**SETUP, "name": "other"})
    res = await submit(ha, entry, "rename", {"name": name})
    assert res["errors"] == {"name": error}
    assert entry.data["name"] == "cams"


# ─── Options: disk cache ─────────────────────────────────────────────────────

CACHE = {"enabled": True, "ttl": 3600, "max_size_mb": 100, "max_file_mb": 50, "clear_now": False}


async def test_cache_on_off_and_clear(ha, upstream, tmp_path):
    entry, _ = await ha.add_endpoint(**SETUP)
    url = str(upstream.make_url("/echo"))
    r = await call(ha, "cams", token_of(entry), url)
    assert "X-HomieProxy-Cache" not in r.headers                         # off by default

    res = await submit(ha, entry, "cache", {**CACHE, "directory": str(tmp_path / "c")})
    assert res["type"] == "menu"
    assert (await call(ha, "cams", token_of(entry), url)).headers["X-HomieProxy-Cache"] == "MISS"
    assert (await call(ha, "cams", token_of(entry), url)).headers["X-HomieProxy-Cache"] == "HIT"
    assert len(list((tmp_path / "c").glob("*.bin"))) == 1

    form = await ha.options_flow(entry).async_step_cache()
    assert "1 file(s)" in form["description_placeholders"]["status"]

    (tmp_path / "c" / "keep-me.txt").write_text("not the cache's")
    await submit(ha, entry, "cache", {**CACHE, "directory": str(tmp_path / "c"), "clear_now": True})
    assert list((tmp_path / "c").glob("*.bin")) == []
    assert (tmp_path / "c" / "keep-me.txt").exists()
    assert (await call(ha, "cams", token_of(entry), url)).headers["X-HomieProxy-Cache"] == "MISS"

    await submit(ha, entry, "cache", {**CACHE, "enabled": False, "directory": str(tmp_path / "c")})
    assert "X-HomieProxy-Cache" not in (await call(ha, "cams", token_of(entry), url)).headers


async def test_cache_ttl_applies(ha, upstream, tmp_path):
    entry, _ = await ha.add_endpoint(**SETUP)
    await submit(ha, entry, "cache", {**CACHE, "ttl": 1})
    live = ha.data["homie_proxy"]["views"]["/api/homie_proxy/cams"].proxy_instance
    assert live.cache.config.ttl == 1
    assert live.cache.config.directory == os.path.join(str(tmp_path), "homie_proxy_cache", "cams")


@pytest.mark.parametrize("patch, field, error", [
    ({"directory": "relative/dir"}, "directory", "cache_dir_invalid"),
    ({"max_size_mb": 10, "max_file_mb": 20}, "max_file_mb", "cache_file_too_big"),
    ({"ttl": 0}, "ttl", "cache_invalid"),
])
async def test_cache_rejects_bad_input(ha, patch, field, error):
    entry, _ = await ha.add_endpoint(**SETUP)
    res = await submit(ha, entry, "cache", {**CACHE, **patch})
    assert res["errors"] == {field: error}
    assert res["description_placeholders"]["error_detail"]
    assert "cache" not in entry.data or not entry.data["cache"]


# ─── Options: info page and endpoint removal ─────────────────────────────────

async def test_info_page_reflects_settings(ha, tmp_path):
    entry, _ = await ha.add_endpoint(**{**SETUP, "allowed_hosts": "cams.local"})
    await submit(ha, entry, "cache", {**CACHE, "directory": str(tmp_path / "c")})
    res = await ha.options_flow(entry).async_step_info()
    ph = res["description_placeholders"]
    assert ph["endpoint"].endswith("/api/homie_proxy/cams")
    assert ph["allowed_hosts"] == "cams.local"
    assert ph["cache"].startswith("on - ")


async def test_removed_endpoint_stops_answering(ha, upstream):
    entry, _ = await ha.add_endpoint(**SETUP)
    url = str(upstream.make_url("/echo"))
    assert (await call(ha, "cams", token_of(entry), url)).status == 200
    await ha.config_entries.async_remove(entry.entry_id)
    assert (await call(ha, "cams", token_of(entry), url)).status == 404
    entry2, _ = await ha.add_endpoint(**SETUP)                             # re-add: same URL works again
    assert (await call(ha, "cams", token_of(entry), url)).status == 401  # old token is gone
    assert (await call(ha, "cams", token_of(entry2), url)).status == 200


# ─── Strings: every field labelled and explained, placeholders supplied ──────

def _placeholders(text):
    return set(re.findall(r"\{(\w+)\}", text))


async def _all_forms(ha, tmp_path):
    flow = ha.config_flow()
    forms = {("config", "user"): await flow.async_step_user()}
    entry, _ = await ha.add_endpoint(**SETUP)
    opts = ha.options_flow(entry)
    for step in ("rename", "tokens", "restrictions", "settings", "cache", "info"):
        forms[("options", step)] = await getattr(opts, f"async_step_{step}")()
    return forms


async def test_every_field_has_label_and_help(ha, tmp_path):
    for (section, step), form in (await _all_forms(ha, tmp_path)).items():
        texts = STRINGS[section]["step"][step]
        for m in form["data_schema"]._schema:
            assert m.key in texts.get("data", {}), f"{section}.{step}: no label for {m.key}"
            assert texts.get("data_description", {}).get(m.key), f"{section}.{step}: no help for {m.key}"


async def test_every_placeholder_is_supplied(ha, tmp_path):
    for (section, step), form in (await _all_forms(ha, tmp_path)).items():
        texts = STRINGS[section]["step"][step]
        used = _placeholders(texts.get("description", ""))
        for help_text in texts.get("data_description", {}).values():
            used |= _placeholders(help_text)
        missing = used - set(form["description_placeholders"])
        assert not missing, f"{section}.{step} uses {missing} but the form doesn't supply them"


def test_menu_lists_every_page():
    assert set(STRINGS["options"]["step"]["init"]["menu_options"]) == {
        "rename", "tokens", "restrictions", "settings", "cache", "info"}


def test_every_error_key_has_text():
    src = open(os.path.join(ROOT, "custom_components", "homie_proxy", "config_flow.py"), encoding="utf-8").read()
    keys = set(re.findall(r'errors\[[^\]]+\] = "(\w+)"', src)) | set(re.findall(r'"(cache_\w+)"', src))
    known = set(STRINGS["config"]["error"]) | set(STRINGS["options"]["error"])
    assert keys - known == set()


def test_translation_file_matches_strings():
    en = json.load(open(os.path.join(ROOT, "custom_components", "homie_proxy", "translations", "en.json"), encoding="utf-8"))
    assert en == STRINGS


# ─── Regression tests for the independent review's findings ──────────────────

async def test_emptied_token_box_is_an_error_not_a_silent_restore(ha):
    entry, _ = await ha.add_endpoint(**SETUP)
    res = await submit(ha, entry, "tokens", {"tokens_text": "", "action": "save"})   # field omitted
    assert res["errors"] == {"base": "tokens_empty"}


async def test_setup_drops_custom_cidrs_for_other_modes(ha):
    entry, _ = await ha.add_endpoint(**{**SETUP, "restrict_out_cidrs": "10.0.0.0/8"})
    assert entry.data["restrict_out_cidrs"] == []


async def test_options_saves_use_reload_only(ha):
    entry, _ = await ha.add_endpoint(**SETUP)
    assert entry.update_listeners == []        # no listener racing the reload


@pytest.fixture
async def slow_upstream(aiohttp_server):
    import asyncio as _a
    app = web.Application()

    async def slow(req):
        await _a.sleep(0.4)
        return web.json_response({"slow": True})
    app.router.add_get("/slow", slow)
    return await aiohttp_server(app)


@pytest.mark.parametrize("action", ["reload", "remove"])
async def test_request_in_flight_survives_reload_and_removal(ha, slow_upstream, action):
    import asyncio as _a
    entry, _ = await ha.add_endpoint(**SETUP)
    url = str(slow_upstream.make_url("/slow"))
    pending = _a.ensure_future(call(ha, "cams", token_of(entry), url))
    await _a.sleep(0.1)
    if action == "reload":
        await ha.config_entries.async_reload(entry.entry_id)
    else:
        await ha.config_entries.async_remove(entry.entry_id)
    r = await pending
    assert r.status == 200 and (await r.json())["slow"] is True


async def test_stalled_client_is_dropped_and_upstream_closed(ha, aiohttp_server):
    """A client that stops reading (a paused <video>) mustn't hold the handler
    and the upstream connection forever: that piles up in long sessions."""
    import asyncio as _a
    closed = _a.Event()
    app = web.Application()

    async def endless(req):
        resp = web.StreamResponse(headers={"Content-Type": "video/mp4"})
        await resp.prepare(req)
        try:
            while True:
                await resp.write(b"x" * 65536)
        except BaseException:
            closed.set()
            raise
    app.router.add_get("/endless.mp4", endless)
    up = await aiohttp_server(app)

    entry, _ = await ha.add_endpoint(**SETUP)
    view = ha.data["homie_proxy"]["views"]["/api/homie_proxy/cams"]
    view.proxy_instance.timeout = 1        # stall limit for this test

    from urllib.parse import urlencode
    q = urlencode({"token": token_of(entry), "url": str(up.make_url("/endless.mp4"))})
    reader, writer = await _a.open_connection(ha.client.server.host, ha.client.server.port)
    writer.write(f"GET /api/homie_proxy/cams?{q} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await writer.drain()
    assert b"200" in await reader.readline()
    await reader.read(65536)               # read a little, then stop reading
    await _a.wait_for(closed.wait(), 20)   # proxy gave up and closed the upstream connection
    # The proxy also closed our connection: draining the rest ends in EOF.
    async def drain():
        while await reader.read(1 << 20):
            pass
    await _a.wait_for(drain(), 20)
    writer.close()


async def test_cache_can_be_turned_off_even_with_a_bad_folder(ha):
    entry, _ = await ha.add_endpoint(**SETUP)
    res = await submit(ha, entry, "cache", {**CACHE, "enabled": False, "directory": "not/absolute"})
    assert res["type"] == "menu" and entry.data["cache"]["enabled"] is False


async def test_clear_now_clears_old_folder_when_folder_changes(ha, upstream, tmp_path):
    entry, _ = await ha.add_endpoint(**SETUP)
    await submit(ha, entry, "cache", {**CACHE, "directory": str(tmp_path / "old")})
    await call(ha, "cams", token_of(entry), str(upstream.make_url("/echo")))
    assert len(list((tmp_path / "old").glob("*.bin"))) == 1
    await submit(ha, entry, "cache", {**CACHE, "directory": str(tmp_path / "new"), "clear_now": True})
    assert list((tmp_path / "old").glob("*.bin")) == []


async def test_rename_carries_default_cache_folder(ha, upstream, tmp_path):
    entry, _ = await ha.add_endpoint(**SETUP)
    await submit(ha, entry, "cache", CACHE)
    url = str(upstream.make_url("/echo"))
    await call(ha, "cams", token_of(entry), url)
    await submit(ha, entry, "rename", {"name": "cameras"})
    assert not (tmp_path / "homie_proxy_cache" / "cams").exists()
    assert len(list((tmp_path / "homie_proxy_cache" / "cameras").glob("*.bin"))) == 1
    r = await call(ha, "cameras", token_of(entry), url)
    assert r.headers["X-HomieProxy-Cache"] == "HIT"


async def test_removing_endpoint_deletes_its_default_cache(ha, upstream, tmp_path):
    import homie_proxy as integration
    entry, _ = await ha.add_endpoint(**SETUP)
    await submit(ha, entry, "cache", CACHE)
    await call(ha, "cams", token_of(entry), str(upstream.make_url("/echo")))
    await ha.config_entries.async_remove(entry.entry_id)
    await integration.async_remove_entry(ha, entry)
    assert not (tmp_path / "homie_proxy_cache" / "cams").exists()


def _all_strings(node):
    if isinstance(node, dict):
        for v in node.values():
            yield from _all_strings(v)
    elif isinstance(node, str):
        yield node


def test_strings_are_valid_icu_messages():
    """HA's frontend parses every string with intl-messageformat: `<word`
    starts a tag, and braces must be simple {placeholder}s."""
    for text in _all_strings(STRINGS):
        assert not re.search(r"<[A-Za-z/]", text), f"tag-like text: {text[:80]}"
        stripped = re.sub(r"\{\w+\}", "", text)
        assert "{" not in stripped and "}" not in stripped, f"stray brace: {text[:80]}"


def test_options_flow_needs_no_constructor_args_and_hacs_floor_matches():
    cf.OptionsFlow()                                   # HA 2024.11+ supplies config_entry
    hacs = json.load(open(os.path.join(ROOT, "hacs.json"), encoding="utf-8"))
    year, month = (int(x) for x in hacs["homeassistant"].split(".")[:2])
    assert (year, month) >= (2024, 11)


async def test_upstream_pool_survives_unload_and_closes_on_ha_stop(ha, upstream):
    from homie_proxy import proxy
    entry, _ = await ha.add_endpoint(**SETUP)
    await call(ha, "cams", token_of(entry), str(upstream.make_url("/echo")))
    session = await proxy.get_shared_session()
    await ha.config_entries.async_unload(entry.entry_id)
    assert not session.closed
    await ha.bus.fire("homeassistant_stop")
    assert session.closed
