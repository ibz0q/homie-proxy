"""A small, faithful-enough Home Assistant for driving the HomieProxy UI
end to end in tests (and for rendering the forms, see tests/render_ui.py).

What it models, because the integration's behaviour depends on it:
  * ``hass.http.register_view`` adds routes to a live aiohttp router that
    can't remove them again (HA unfreezes the router; the first route for a
    URL keeps answering it). Auth is checked per request against
    ``view.requires_auth``, like HA's request_handler_factory.
  * Requests are "logged in to HA" when they carry
    ``Authorization: Bearer ha-user``.
  * ``config_entries.async_update_entry`` schedules the entry's update
    listeners as tasks; ``async_reload`` unloads then sets up the entry
    with the integration's real ``async_unload_entry`` / ``async_setup_entry``.
  * Config / options flows get HA's ``async_show_form`` /
    ``async_show_menu`` / ``async_create_entry`` result dicts.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any, Callable, Dict, List, Optional

from aiohttp import web

import homie_proxy as integration
from homie_proxy import config_flow as cf
from homie_proxy.const import DOMAIN

HA_LOGIN = {"Authorization": "Bearer ha-user"}


class FakeEntry:
    def __init__(self, data: Dict[str, Any], title: str = "") -> None:
        self.entry_id = uuid.uuid4().hex
        self.data = dict(data)
        self.options: Dict[str, Any] = {}
        self.title = title
        self.domain = DOMAIN
        self.update_listeners: List[Callable] = []
        self._on_unload: List[Callable] = []

    def add_update_listener(self, listener):
        self.update_listeners.append(listener)
        return lambda: self.update_listeners.remove(listener)

    def async_on_unload(self, func):
        self._on_unload.append(func)


class FakeEntries:
    def __init__(self, hass: "FakeHass") -> None:
        self.hass = hass
        self.entries: Dict[str, FakeEntry] = {}

    def async_entries(self, domain=None):
        return list(self.entries.values())

    def async_update_entry(self, entry: FakeEntry, data=None, title=None, **_):
        if data is not None:
            entry.data = dict(data)
        if title is not None:
            entry.title = title
        for listener in list(entry.update_listeners):
            self.hass.create_task(listener(self.hass, entry))
        return True

    async def async_setup(self, entry: FakeEntry) -> bool:
        self.entries[entry.entry_id] = entry
        return await integration.async_setup_entry(self.hass, entry)

    async def async_unload(self, entry_id: str) -> bool:
        entry = self.entries[entry_id]
        ok = await integration.async_unload_entry(self.hass, entry)
        for func in entry._on_unload:
            func()
        entry._on_unload.clear()
        return ok

    async def async_reload(self, entry_id: str) -> None:
        # Like HA: no waiting for other tasks (e.g. update listeners) first.
        await self.async_unload(entry_id)
        await integration.async_setup_entry(self.hass, self.entries[entry_id])

    async def async_remove(self, entry_id: str) -> None:
        await self.async_unload(entry_id)
        self.entries.pop(entry_id)


class FakeHttp:
    def __init__(self, app: web.Application) -> None:
        self.app = app
        self.views: List[Any] = []

    def register_view(self, view) -> None:
        self.views.append(view)

        def make(handler):
            async def wrapper(request):
                if view.requires_auth and not request["ha_authenticated"]:
                    return web.json_response({"message": "Unauthorized"}, status=401)
                return await handler(request)
            return wrapper

        for method in ("get", "post", "put", "patch", "delete", "head", "options"):
            handler = getattr(view, method, None)
            if handler is not None:
                self.app.router.add_route(method.upper(), view.url, make(handler))


class FakeBus:
    def __init__(self) -> None:
        self.once: Dict[str, List[Callable]] = {}

    def async_listen_once(self, event: str, cb: Callable) -> None:
        self.once.setdefault(event, []).append(cb)

    async def fire(self, event: str) -> None:
        for cb in self.once.pop(event, []):
            await cb(None)


class FakeConfig:
    def __init__(self, base: str) -> None:
        self.config_dir = base

    def path(self, *parts: str) -> str:
        return os.path.join(self.config_dir, *parts)


class FakeHass:
    def __init__(self, base: str) -> None:
        self.data: Dict[str, Any] = {}
        self.config = FakeConfig(base)
        self.app = make_ha_app()
        self.app["hass"] = self          # HA puts hass on the app too
        self.http = FakeHttp(self.app)
        self.config_entries = FakeEntries(self)
        self.bus = FakeBus()
        self._tasks: set = set()

    def create_task(self, coro):
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks))

    async def async_add_executor_job(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

    # ── flows ────────────────────────────────────────────────────────────
    def _bind(self, flow):
        flow.hass = self
        flow.async_show_form = lambda **kw: {"type": "form", "errors": kw.pop("errors", None) or {},
                                             "description_placeholders": kw.pop("description_placeholders", None) or {},
                                             **kw}
        flow.async_show_menu = lambda **kw: {"type": "menu", **kw}
        flow.async_create_entry = lambda **kw: {"type": "create_entry", **kw}
        return flow

    def config_flow(self) -> cf.ConfigFlow:
        return self._bind(cf.ConfigFlow())

    def options_flow(self, entry: FakeEntry) -> cf.OptionsFlow:
        flow = self._bind(cf.OptionsFlow.__new__(cf.OptionsFlow))
        flow.config_entry = entry
        return flow

    async def submit_form(self, step, user_input: Dict[str, Any]):
        """Submit *user_input* to a form the way HA's frontend + flow manager
        do: empty optional text fields are left out, number boxes send
        floats, and the form's schema fills in defaults - then the step
        runs with the validated data."""
        form = await step(None)
        assert form["type"] == "form", form
        sent = {}
        for marker, selector in form["data_schema"]._schema.items():
            if marker.key not in user_input:
                continue
            value = user_input[marker.key]
            if type(selector).__name__ == "NumberSelector" and isinstance(value, int) and not isinstance(value, bool):
                value = float(value)
            if type(selector).__name__ == "TextSelector" and value == "":
                continue
            sent[marker.key] = value
        extra = set(user_input) - {m.key for m in form["data_schema"]._schema}
        assert not extra, f"fields not on the form: {extra}"
        return await step(form["data_schema"](sent))

    async def add_endpoint(self, **user_input) -> tuple:
        """Run the setup form like a user would and set the entry up."""
        result = await self.submit_form(self.config_flow().async_step_user, user_input)
        assert result["type"] == "create_entry", result
        entry = FakeEntry(result["data"], title=result["title"])
        assert await self.config_entries.async_setup(entry)
        return entry, result


def make_ha_app() -> web.Application:
    @web.middleware
    async def ha_auth(request, handler):
        request["ha_authenticated"] = request.headers.get("Authorization") == HA_LOGIN["Authorization"]
        return await handler(request)

    app = web.Application(middlewares=[ha_auth])
    # HA does this too, so integrations can add views after startup.
    app.router.freeze = lambda: None   # type: ignore[method-assign]
    return app


async def start_ha(tmp_path) -> FakeHass:
    hass = FakeHass(str(tmp_path))
    await integration.async_setup(hass, {})
    return hass
