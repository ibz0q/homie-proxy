"""Config & options flow for HomieProxy.

The options flow is menu-driven so each concern (tokens, restrictions, settings,
info) lives in its own focused step. Each form uses HA's `selector` helpers so
labels stay translatable and validation is delegated to the frontend.

Storage shape (canonical):
    {
        "name": str,
        "tokens": list[str],            # 1+ access tokens
        "restrict_out": str,            # "any" | "external" | "internal" | "custom"
        "restrict_out_cidrs": list[str],# only meaningful when restrict_out == "custom"
        "restrict_in_cidrs": list[str], # always a list, may be empty
        "allowed_hosts": list[str],     # hostname allow-list, may be empty
        "requires_auth": bool,
        "timeout": int,                 # seconds, 30..3600
    }

Legacy entries (created before this rewrite) had:
    - `restrict_out` as EITHER a mode string OR a single CIDR string
    - `restrict_in` as a single optional CIDR string
We migrate those at read-time via `_load_entry_data`.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import uuid
from typing import Any, Dict, List, Optional

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from .cache import (
    DEFAULT_MAX_FILE_MB, DEFAULT_MAX_SIZE_MB, DEFAULT_TTL, MAX_MB, MAX_TTL,
    CacheConfigError, DiskCache, check_directory_writable, parse_cache_config,
)
from .const import DOMAIN, DEFAULT_TIMEOUT

_LOGGER = logging.getLogger(__name__)

# ─── Constants ────────────────────────────────────────────────────────────────

RESTRICT_MODES = ["any", "external", "internal", "custom"]

# Selector definitions (HA shows the .label, ships the .value as form data — no
# fragile reverse mapping needed).
RESTRICT_MODE_SELECTOR = selector.SelectSelector(
    selector.SelectSelectorConfig(
        options=[
            selector.SelectOptionDict(value="any",      label="Allow all networks"),
            selector.SelectOptionDict(value="external", label="External networks only"),
            selector.SelectOptionDict(value="internal", label="Internal networks only"),
            selector.SelectOptionDict(value="custom",   label="Custom CIDR list"),
        ],
        mode=selector.SelectSelectorMode.DROPDOWN,
    )
)

CIDR_LIST_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(
        type=selector.TextSelectorType.TEXT,
        multiline=True,
    )
)

TOKEN_LIST_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(
        type=selector.TextSelectorType.TEXT,
        multiline=True,
    )
)

TIMEOUT_SELECTOR = selector.NumberSelector(
    selector.NumberSelectorConfig(
        min=30, max=3600, step=1, unit_of_measurement="seconds",
        mode=selector.NumberSelectorMode.BOX,
    )
)

# Stream chunk size — 0 means "low-latency mode" (yields whatever's in the
# socket buffer immediately; right default for live MJPEG/HLS). Anything
# >0 buffers up to N bytes per write, trading latency for throughput.
STREAM_CHUNK_SIZE_SELECTOR = selector.NumberSelector(
    selector.NumberSelectorConfig(
        min=0, max=1048576, step=1, unit_of_measurement="bytes",
        mode=selector.NumberSelectorMode.BOX,
    )
)

CACHE_TTL_SELECTOR = selector.NumberSelector(
    selector.NumberSelectorConfig(
        min=1, max=MAX_TTL, step=1, unit_of_measurement="seconds",
        mode=selector.NumberSelectorMode.BOX,
    )
)
CACHE_MB_SELECTOR = selector.NumberSelector(
    selector.NumberSelectorConfig(
        min=1, max=MAX_MB, step=1, unit_of_measurement="MB",
        mode=selector.NumberSelectorMode.BOX,
    )
)


# ─── Helpers ──────────────────────────────────────────────────────────────────

# Endpoint name becomes the URL slug at /api/homie_proxy/<name>. Restrict to
# characters that survive a URL path segment unencoded — letters, digits, hyphen,
# underscore, dot. No /, ?, #, %, spaces, etc.
_NAME_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_NAME_MIN_LEN = 2
_NAME_MAX_LEN = 64


def _name_error(name: str) -> Optional[str]:
    """Return an error key if [name] is not a valid endpoint slug, else None."""
    if len(name) < _NAME_MIN_LEN or len(name) > _NAME_MAX_LEN:
        return "invalid_name"
    if not _NAME_SLUG_RE.match(name):
        return "invalid_name_chars"
    return None


def _generate_token() -> str:
    """Generate a UUIDv4 access token."""
    return str(uuid.uuid4())


def _parse_cidr_list(text: str) -> List[str]:
    """Parse newline / comma separated CIDR text into a validated list.
    Raises `vol.Invalid` if any entry is malformed. The exception message
    starts with the offending entry so callers can surface it to the user
    via `description_placeholders`."""
    if not text:
        return []
    raw = [p.strip() for p in text.replace(",", "\n").splitlines()]
    parsed: List[str] = []
    for item in raw:
        if not item:
            continue
        try:
            ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise vol.Invalid(item)
        parsed.append(item)
    return parsed


MIN_TOKEN_LEN = 16


def _parse_token_list(text: str) -> List[str]:
    """Parse newline / comma separated tokens. Empty lines and duplicates
    are dropped (order kept)."""
    if not text:
        return []
    out: List[str] = []
    for item in (p.strip() for p in text.replace(",", "\n").splitlines()):
        if item and item not in out:
            out.append(item)
    return out


def _short_token(tokens: List[str]) -> Optional[str]:
    """Return the first token that is too short to be safe, else None.
    A token is the only secret on an endpoint with HA auth off."""
    for tok in tokens:
        if len(tok) < MIN_TOKEN_LEN:
            return tok
    return None


def _mask(token: str) -> str:
    return token[:4] + "…" if len(token) > 4 else "…"


def _bad_hint(lines: List[str]) -> str:
    """Render "which entry is wrong" lines for a form description."""
    return ("\n\n" + "\n\n".join(lines)) if lines else ""


_HOST_PATTERN_RE = re.compile(
    r"^(\*\.)?([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?$"
)


def _parse_host_list(text: str) -> List[str]:
    """Parse newline / comma separated hostnames (``example.com`` or
    ``*.example.com``). Raises ``vol.Invalid(entry)`` on a malformed one."""
    if not text:
        return []
    out: List[str] = []
    for item in (p.strip().lower() for p in text.replace(",", "\n").splitlines()):
        if not item:
            continue
        if not _HOST_PATTERN_RE.match(item):
            raise vol.Invalid(item)
        out.append(item.rstrip("."))
    return out


def _format_list(items: List[str]) -> str:
    """Format a list back into newline-joined text for re-editing."""
    return "\n".join(items or [])


def _load_entry_data(entry_data: Dict[str, Any]) -> Dict[str, Any]:
    """Read a config entry into the canonical shape, migrating legacy fields.

    Old entries stored:
      - `restrict_out`: mode OR a CIDR string (when "custom")
      - `restrict_in`: a single optional CIDR string
    New entries store explicit `restrict_out_cidrs` and `restrict_in_cidrs`
    lists with `restrict_out` always being one of the four modes.
    """
    raw_out = entry_data.get("restrict_out", "any")
    out_cidrs = entry_data.get("restrict_out_cidrs")

    if out_cidrs is None:
        # Legacy: `restrict_out` was either a mode or a CIDR.
        if raw_out in RESTRICT_MODES:
            mode = raw_out
            out_cidrs = []
        else:
            # Treat as a single custom CIDR.
            try:
                ipaddress.ip_network(raw_out, strict=False)
                mode = "custom"
                out_cidrs = [raw_out]
            except ValueError:
                mode = "any"
                out_cidrs = []
    else:
        mode = raw_out if raw_out in RESTRICT_MODES else "any"

    in_cidrs = entry_data.get("restrict_in_cidrs")
    if in_cidrs is None:
        legacy_in = entry_data.get("restrict_in")
        in_cidrs = [legacy_in] if legacy_in else []

    return {
        "name": entry_data.get("name", "external-api-route"),
        "tokens": list(entry_data.get("tokens") or []),
        "restrict_out": mode,
        "restrict_out_cidrs": list(out_cidrs or []),
        "restrict_in_cidrs": list(in_cidrs or []),
        "allowed_hosts": list(entry_data.get("allowed_hosts") or []),
        "requires_auth": bool(entry_data.get("requires_auth", True)),
        "debug_requires_auth": bool(entry_data.get("debug_requires_auth", True)),
        "timeout": int(entry_data.get("timeout", DEFAULT_TIMEOUT)),
        # 0 = low-latency (iter_any) — recommended for live streams.
        "stream_chunk_size": max(0, int(entry_data.get("stream_chunk_size", 0))),
        # Disk cache options; validated by cache.parse_cache_config.
        "cache": dict(entry_data.get("cache") or {}),
    }


# ─── Initial config flow ──────────────────────────────────────────────────────

class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Create a new HomieProxy instance.

    Single step: name + restriction settings + auto-generated initial token.
    Token management and CIDR list editing happen in the options flow afterwards.
    """

    VERSION = 1

    def __init__(self) -> None:
        self._user_input: Dict[str, Any] = {}

    async def async_step_user(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> config_entries.ConfigFlowResult:
        errors: Dict[str, str] = {}
        bad_lines: List[str] = []

        if user_input is not None:
            name = (user_input.get("name") or "").strip()
            name_err = _name_error(name)
            if name_err is not None:
                errors["name"] = name_err
            elif any(
                e.data.get("name") == name
                for e in self.hass.config_entries.async_entries(DOMAIN)
            ):
                errors["name"] = "already_configured"

            mode = user_input.get("restrict_out", "any")
            out_cidrs_text = user_input.get("restrict_out_cidrs", "") or ""
            in_cidrs_text = user_input.get("restrict_in_cidrs", "") or ""

            out_cidrs: List[str] = []
            in_cidrs: List[str] = []

            try:
                out_cidrs = _parse_cidr_list(out_cidrs_text)
            except vol.Invalid as e:
                errors["restrict_out_cidrs"] = "invalid_cidr"
                bad_lines.append(f"⚠ Bad outbound CIDR: `{e}`")

            try:
                in_cidrs = _parse_cidr_list(in_cidrs_text)
            except vol.Invalid as e:
                errors["restrict_in_cidrs"] = "invalid_cidr"
                bad_lines.append(f"⚠ Bad inbound CIDR: `{e}`")

            if mode == "custom" and not out_cidrs:
                errors["restrict_out_cidrs"] = "custom_requires_cidrs"

            allowed_hosts: List[str] = []
            try:
                allowed_hosts = _parse_host_list(user_input.get("allowed_hosts", "") or "")
            except vol.Invalid as e:
                errors["allowed_hosts"] = "invalid_host"
                bad_lines.append(f"⚠ Bad hostname: `{e}`")

            if not errors:
                token = _generate_token()
                data = {
                    "name": name,
                    "tokens": [token],
                    "restrict_out": mode,
                    # Only "custom" uses them; don't keep stale entries.
                    "restrict_out_cidrs": out_cidrs if mode == "custom" else [],
                    "restrict_in_cidrs": in_cidrs,
                    "allowed_hosts": allowed_hosts,
                    "requires_auth": user_input.get("requires_auth", True),
                    "timeout": int(user_input.get("timeout", DEFAULT_TIMEOUT)),
                }
                # Shown in HA's "Success!" dialog (config.create_entry.default)
                # so the user has the token without digging through menus.
                return self.async_create_entry(
                    title=f"HomieProxy — {name}", data=data,
                    description_placeholders={"endpoint": f"/api/homie_proxy/{name}", "token": token},
                )

        # See note on the options-flow restrictions step about why the CIDR
        # fields use `suggested_value` rather than `default=`.
        out_pref = user_input.get("restrict_out_cidrs") if user_input else ""
        in_pref = user_input.get("restrict_in_cidrs") if user_input else ""
        schema = vol.Schema({
            vol.Required("name", default=user_input.get("name") if user_input else "external-api-route"): str,
            vol.Required("restrict_out", default=user_input.get("restrict_out") if user_input else "external"): RESTRICT_MODE_SELECTOR,
            vol.Optional(
                "allowed_hosts",
                description={"suggested_value": user_input.get("allowed_hosts") if user_input else ""},
            ): CIDR_LIST_SELECTOR,
            vol.Optional(
                "restrict_out_cidrs",
                description={"suggested_value": out_pref},
            ): CIDR_LIST_SELECTOR,
            vol.Optional(
                "restrict_in_cidrs",
                description={"suggested_value": in_pref},
            ): CIDR_LIST_SELECTOR,
            vol.Required("requires_auth", default=user_input.get("requires_auth", True) if user_input else True): selector.BooleanSelector(),
            vol.Required("timeout", default=user_input.get("timeout", DEFAULT_TIMEOUT) if user_input else DEFAULT_TIMEOUT): TIMEOUT_SELECTOR,
        })

        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors,
            description_placeholders={"bad_hint": _bad_hint(bad_lines)},
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        return OptionsFlow()


# ─── Options flow (menu-driven) ───────────────────────────────────────────────

class OptionsFlow(config_entries.OptionsFlow):
    """Menu-driven options flow.

    The main step (`init`) shows a menu with five entries. Each leaf step edits
    one concern, persists, and returns to the menu so users can keep editing
    before exiting.
    """

    # The current canonical view of the entry's data — refreshed every time we
    # come back to the menu so concurrent edits don't get lost.
    def _data(self) -> Dict[str, Any]:
        return _load_entry_data(self.config_entry.data)

    def _persist(self, patch: Dict[str, Any]) -> None:
        merged = {**self.config_entry.data, **patch}
        self.hass.config_entries.async_update_entry(self.config_entry, data=merged)

    async def _reload(self) -> None:
        await self.hass.config_entries.async_reload(self.config_entry.entry_id)

    # ── Main menu ────────────────────────────────────────────────────────────

    async def async_step_init(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> config_entries.ConfigFlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=["rename", "tokens", "restrictions", "settings", "cache", "info"],
        )

    # ── Rename ───────────────────────────────────────────────────────────────

    async def async_step_rename(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> config_entries.ConfigFlowResult:
        """Let the user change the endpoint name (the URL path segment)."""
        errors: Dict[str, str] = {}
        data = self._data()

        if user_input is not None:
            new_name = (user_input.get("name") or "").strip()
            name_err = _name_error(new_name)

            if name_err is not None:
                errors["name"] = name_err
            elif new_name != data["name"] and any(
                e.data.get("name") == new_name
                for e in self.hass.config_entries.async_entries(DOMAIN)
                if e.entry_id != self.config_entry.entry_id
            ):
                errors["name"] = "already_configured"

            if not errors and new_name != data["name"]:
                await self._move_default_cache(data, new_name)

            if not errors:
                self._persist({"name": new_name})
                # Update the integration title shown in the UI.
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    title=f"HomieProxy — {new_name}",
                )
                await self._reload()
                return await self.async_step_init()

        schema = vol.Schema({
            vol.Required("name", default=user_input.get("name") if user_input else data["name"]): str,
        })

        return self.async_show_form(
            step_id="rename",
            data_schema=schema,
            errors=errors,
            description_placeholders={"current_name": data["name"]},
        )

    # ── Tokens ───────────────────────────────────────────────────────────────

    async def async_step_tokens(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> config_entries.ConfigFlowResult:
        errors: Dict[str, str] = {}
        bad_hint = ""
        preview: Optional[List[str]] = None
        data = self._data()

        if user_input is not None:
            action = user_input.get("action", "save")
            text = user_input.get("tokens_text", "") or ""
            tokens = _parse_token_list(text)

            if action == "generate_new":
                tokens = list(tokens) + [_generate_token()]
            elif action == "regenerate_all":
                tokens = [_generate_token()]
            # else: action == "save" → keep tokens as parsed

            short = _short_token(tokens)
            if not tokens:
                errors["base"] = "tokens_empty"
            elif short is not None:
                errors["tokens_text"] = "token_too_short"
                bad_hint = _bad_hint([f"⚠ Too short ({len(short)} characters): `{_mask(short)}`"])
            elif action == "save":
                self._persist({"tokens": tokens})
                await self._reload()
                return await self.async_step_init()
            else:
                # Add / replace only PREVIEW the new list; nothing changes
                # (no client is locked out) until the user saves it.
                preview = tokens

        shown = data["tokens"]
        if preview is not None:
            shown = preview
        elif errors and user_input is not None:
            shown = _parse_token_list(user_input.get("tokens_text", "") or "")
        # suggested_value, not default=: HA omits an emptied text box from the
        # submission, and default= would silently put the old tokens back.
        schema = vol.Schema({
            vol.Optional(
                "tokens_text",
                description={"suggested_value": _format_list(shown)},
            ): TOKEN_LIST_SELECTOR,
            vol.Required("action", default="save"): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(value="save",            label="Save changes"),
                        selector.SelectOptionDict(value="generate_new",    label="Append a new generated token"),
                        selector.SelectOptionDict(value="regenerate_all",  label="Replace all tokens with one new token"),
                    ],
                    mode=selector.SelectSelectorMode.LIST,
                )
            ),
        })

        return self.async_show_form(
            step_id="tokens",
            data_schema=schema,
            errors=errors,
            description_placeholders={"count": str(len(data["tokens"])),
                                      "bad_hint": bad_hint or (_bad_hint(["⚠ Not saved yet: choose *Save changes* to apply this list."]) if preview else ""),
                                      "min_len": str(MIN_TOKEN_LEN)},
        )

    # ── Restrictions ─────────────────────────────────────────────────────────

    async def async_step_restrictions(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> config_entries.ConfigFlowResult:
        errors: Dict[str, str] = {}
        data = self._data()
        # Track the specific bad CIDRs so the user sees which line(s) to fix.
        bad_out_cidr: Optional[str] = None
        bad_in_cidr: Optional[str] = None
        bad_host: Optional[str] = None

        if user_input is not None:
            mode = user_input.get("restrict_out", "any")
            out_text = user_input.get("restrict_out_cidrs", "") or ""
            in_text = user_input.get("restrict_in_cidrs", "") or ""
            hosts_text = user_input.get("allowed_hosts", "") or ""

            try:
                hosts_parsed = _parse_host_list(hosts_text)
            except vol.Invalid as e:
                errors["allowed_hosts"] = "invalid_host"
                bad_host = str(e)
                hosts_parsed = []

            try:
                out_cidrs_parsed = _parse_cidr_list(out_text)
            except vol.Invalid as e:
                errors["restrict_out_cidrs"] = "invalid_cidr"
                bad_out_cidr = str(e)
                out_cidrs_parsed = []

            try:
                in_cidrs_parsed = _parse_cidr_list(in_text)
            except vol.Invalid as e:
                errors["restrict_in_cidrs"] = "invalid_cidr"
                bad_in_cidr = str(e)
                in_cidrs_parsed = []

            # When mode isn't "custom" the outbound CIDR list is ignored by
            # the proxy logic — and it should be cleared from storage too,
            # otherwise stale entries silently reappear if the user flips
            # back to custom later. The user's complaint was that the
            # textarea kept showing old CIDRs after switching mode, which
            # implied (incorrectly) that they were still being enforced.
            out_cidrs_to_save = out_cidrs_parsed if mode == "custom" else []

            if mode == "custom" and not out_cidrs_parsed and "restrict_out_cidrs" not in errors:
                errors["restrict_out_cidrs"] = "custom_requires_cidrs"

            if not errors:
                # Build the merged patch and remove the lingering legacy key
                # rather than storing it as `None`.
                merged = {**self.config_entry.data}
                merged.pop("restrict_in", None)
                merged.update({
                    "restrict_out": mode,
                    "restrict_out_cidrs": out_cidrs_to_save,
                    "restrict_in_cidrs": in_cidrs_parsed,
                    "allowed_hosts": hosts_parsed,
                })
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=merged,
                )
                await self._reload()
                return await self.async_step_init()

        # Re-render: when there are errors, preserve what the user typed.
        # On a clean first render, fall back to the persisted values.
        if user_input is not None:
            mode_default = user_input.get("restrict_out", data["restrict_out"])
            out_default = user_input.get("restrict_out_cidrs", _format_list(data["restrict_out_cidrs"]))
            in_default = user_input.get("restrict_in_cidrs", _format_list(data["restrict_in_cidrs"]))
            hosts_default = user_input.get("allowed_hosts", _format_list(data["allowed_hosts"]))
        else:
            mode_default = data["restrict_out"]
            out_default = _format_list(data["restrict_out_cidrs"])
            in_default = _format_list(data["restrict_in_cidrs"])
            hosts_default = _format_list(data["allowed_hosts"])

        # CIDR fields use `suggested_value`, NOT `default=`. The `default=`
        # form makes voluptuous re-inject the previously-saved value when
        # the key is missing from user_input — and the HA frontend OMITS
        # empty multiline TEXT fields from the submission rather than
        # sending `""`. Net result with `default=`: user empties the box,
        # clicks save, voluptuous puts the old value back, save is a
        # no-op — exact symptom the user hit. `suggested_value` only
        # pre-fills the form; absent-on-submit stays absent, the handler
        # above sees `""` from `.get(..., "")`, parses to `[]`, persists.
        schema = vol.Schema({
            vol.Required("restrict_out", default=mode_default): RESTRICT_MODE_SELECTOR,
            vol.Optional(
                "restrict_out_cidrs",
                description={"suggested_value": out_default},
            ): CIDR_LIST_SELECTOR,
            vol.Optional(
                "restrict_in_cidrs",
                description={"suggested_value": in_default},
            ): CIDR_LIST_SELECTOR,
            vol.Optional(
                "allowed_hosts",
                description={"suggested_value": hosts_default},
            ): CIDR_LIST_SELECTOR,
        })

        # HA error keys can't carry parameters; surface the specific bad
        # entry as an extra description line instead. When neither field
        # errored we pass empty strings so the line renders blank.
        bad_lines: List[str] = []
        if bad_out_cidr:
            bad_lines.append(f"⚠ Bad outbound CIDR: `{bad_out_cidr}`")
        if bad_in_cidr:
            bad_lines.append(f"⚠ Bad inbound CIDR: `{bad_in_cidr}`")
        if bad_host:
            bad_lines.append(f"⚠ Bad hostname: `{bad_host}`")
        bad_hint = _bad_hint(bad_lines)

        return self.async_show_form(
            step_id="restrictions",
            data_schema=schema,
            errors=errors,
            description_placeholders={"bad_hint": bad_hint},
        )

    # ── Settings (auth + timeout) ────────────────────────────────────────────

    async def async_step_settings(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> config_entries.ConfigFlowResult:
        data = self._data()

        if user_input is not None:
            self._persist({
                "requires_auth": bool(user_input.get("requires_auth", True)),
                "debug_requires_auth": bool(user_input.get("debug_requires_auth", True)),
                "timeout": int(user_input.get("timeout", DEFAULT_TIMEOUT)),
                "stream_chunk_size": max(0, int(user_input.get("stream_chunk_size", 0))),
            })
            await self._reload()
            return await self.async_step_init()

        schema = vol.Schema({
            vol.Required("requires_auth", default=data["requires_auth"]): selector.BooleanSelector(),
            vol.Required("debug_requires_auth", default=data["debug_requires_auth"]): selector.BooleanSelector(),
            vol.Required("timeout", default=data["timeout"]): TIMEOUT_SELECTOR,
            vol.Required("stream_chunk_size", default=data["stream_chunk_size"]): STREAM_CHUNK_SIZE_SELECTOR,
        })
        return self.async_show_form(step_id="settings", data_schema=schema)

    # ── Disk cache ───────────────────────────────────────────────────────────

    async def async_step_cache(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> config_entries.ConfigFlowResult:
        data = self._data()
        default_dir = self.hass.config.path("homie_proxy_cache", data["name"])
        current = data["cache"]
        errors: Dict[str, str] = {}
        placeholders = {"default_directory": default_dir, "error_detail": "",
                        "status": self._cache_status()}

        if user_input is not None:
            raw = {
                "enabled": bool(user_input.get("enabled", False)),
                "directory": (user_input.get("directory") or "").strip(),
                "ttl": user_input.get("ttl", DEFAULT_TTL),
                "max_size_mb": user_input.get("max_size_mb", DEFAULT_MAX_SIZE_MB),
                "max_file_mb": user_input.get("max_file_mb", DEFAULT_MAX_FILE_MB),
            }
            if not raw["enabled"]:
                # Turning the cache off must always work: don't let a bad
                # (unused) folder block it.
                try:
                    parse_cache_config(raw, default_directory=default_dir)
                except CacheConfigError as exc:
                    if exc.field == "directory":
                        raw["directory"] = ""
            try:
                cfg = parse_cache_config(raw, default_directory=default_dir)
                if cfg.enabled:
                    await self.hass.async_add_executor_job(check_directory_writable, cfg.directory)
            except CacheConfigError as exc:
                errors[exc.field or "base"] = {
                    "directory": "cache_dir_invalid",
                    "max_file_mb": "cache_file_too_big",
                }.get(exc.field, "cache_invalid")
                placeholders["error_detail"] = str(exc)
            if not errors and user_input.get("clear_now"):
                # Clear the folder in use until now AND the one just chosen.
                # Only the cache's own <sha256>.bin/.json files are removed.
                folders = [cfg]
                try:
                    old = parse_cache_config(data["cache"], default_directory=default_dir)
                    if old.directory != cfg.directory:
                        folders.append(old)
                except CacheConfigError:
                    pass
                for folder in folders:
                    if not await self.hass.async_add_executor_job(os.path.isdir, folder.directory):
                        continue
                    try:
                        doomed = DiskCache(folder)
                        await doomed.ensure_loaded()
                        await doomed.clear()
                    except (OSError, CacheConfigError) as exc:
                        errors["base"] = "cache_clear_failed"
                        placeholders["error_detail"] = str(exc)
            if not errors:
                stored = {k: v for k, v in raw.items() if k != "directory"}
                if raw["directory"]:
                    stored["directory"] = cfg.directory
                for k in ("ttl", "max_size_mb", "max_file_mb"):
                    stored[k] = int(stored[k])
                self._persist({"cache": stored})
                await self._reload()
                return await self.async_step_init()
            current = raw

        schema = vol.Schema({
            vol.Required("enabled", default=bool(current.get("enabled", False))): selector.BooleanSelector(),
            vol.Optional("directory", description={"suggested_value": current.get("directory") or ""}): selector.TextSelector(),
            vol.Required("ttl", default=current.get("ttl", DEFAULT_TTL)): CACHE_TTL_SELECTOR,
            vol.Required("max_size_mb", default=current.get("max_size_mb", DEFAULT_MAX_SIZE_MB)): CACHE_MB_SELECTOR,
            vol.Required("max_file_mb", default=current.get("max_file_mb", DEFAULT_MAX_FILE_MB)): CACHE_MB_SELECTOR,
            vol.Required("clear_now", default=False): selector.BooleanSelector(),
        })
        return self.async_show_form(
            step_id="cache", data_schema=schema, errors=errors,
            description_placeholders=placeholders,
        )

    async def _move_default_cache(self, data: Dict[str, Any], new_name: str) -> None:
        """The default cache folder is named after the endpoint; carry it
        over on rename so the files aren't orphaned."""
        if data["cache"].get("directory"):
            return                      # user-chosen folder: leave it
        old = self.hass.config.path("homie_proxy_cache", data["name"])
        new = self.hass.config.path("homie_proxy_cache", new_name)

        def move() -> None:
            if os.path.isdir(old) and not os.path.exists(new):
                os.replace(old, new)
        try:
            await self.hass.async_add_executor_job(move)
        except OSError as err:
            _LOGGER.warning("Couldn't move cache folder %s to %s: %s", old, new, err)

    def _cache_status(self) -> str:
        """One line about the running cache, for the Disk cache form."""
        svc = (self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id) or {}).get("service")
        cache = getattr(getattr(svc, "proxy_instance", None), "cache", None)
        if cache is None:
            return "Currently **off**."
        st = cache.stats()
        return (f"Currently **on**: {st['entries']} file(s), {st['size_mb']} MB of {st['max_size_mb']} MB, "
                f"{st['hits']} hit(s) and {st['misses']} miss(es) since Home Assistant started.")

    # ── Read-only info ───────────────────────────────────────────────────────

    async def async_step_info(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_init()

        data = self._data()
        first_token = data["tokens"][0] if data["tokens"] else "(no tokens)"
        endpoint = f"/api/homie_proxy/{data['name']}"

        # Placeholder hostname shown in examples. Avoid `<…>` because HA's
        # markdown renderer parses those as unclosed HTML tags (UNCLOSED_TAG
        # translation error). Also: HACS's NO_URLS_IN_TRANSLATIONS check
        # rejects any literal `http(s)://` in the en.json string, so every
        # example URL has to live in a description_placeholder instead.
        base = "HA_HOST:8123"
        proxy_base = f"http://{base}{endpoint}"
        url_pattern = f"{proxy_base}?token=YOUR_TOKEN&url=TARGET_URL"
        target_example = "http://192.168.1.50/api"

        curl_sample = (
            f"curl -G '{proxy_base}' \\\n"
            f"  --data-urlencode 'token={first_token}' \\\n"
            f"  --data-urlencode 'url=https://httpbin.org/get'"
        )

        post_sample = (
            f"curl -X POST '{proxy_base}' \\\n"
            f"  --data-urlencode 'token={first_token}' \\\n"
            f"  --data-urlencode 'url=http://192.168.1.50/api/preset' \\\n"
            f"  -H 'Content-Type: application/json' \\\n"
            f"  -d '{{\"preset\": 1}}'"
        )

        auth_sample = (
            f"curl -G '{proxy_base}' \\\n"
            f"  --data-urlencode 'token={first_token}' \\\n"
            f"  --data-urlencode 'url=https://api.example.com/data' \\\n"
            f"  --data-urlencode 'request_header[Authorization]=Bearer upstream-secret' \\\n"
            f"  --data-urlencode 'response_header[Access-Control-Allow-Origin]=*'"
        )

        preflight_sample = (
            f"curl -X OPTIONS -G '{proxy_base}' \\\n"
            f"  --data-urlencode 'token={first_token}' \\\n"
            f"  --data-urlencode 'url=http://192.168.1.50/api' \\\n"
            f"  --data-urlencode 'cors_preflight=1' \\\n"
            f"  --data-urlencode 'response_header[Access-Control-Allow-Origin]=*' \\\n"
            f"  --data-urlencode 'response_header[Access-Control-Allow-Methods]=GET, POST, PUT' \\\n"
            f"  --data-urlencode 'response_header[Access-Control-Allow-Headers]=Content-Type'"
        )

        tls_sample = (
            f"curl -G '{proxy_base}' \\\n"
            f"  --data-urlencode 'token={first_token}' \\\n"
            f"  --data-urlencode 'url=https://192.168.1.50/api' \\\n"
            f"  --data-urlencode 'skip_tls_checks=all'"
        )

        js_sample = (
            f"const params = new URLSearchParams({{\n"
            f"  token: '{first_token}',\n"
            f"  url:   'http://192.168.1.50/api/status',\n"
            f"  'request_header[Authorization]': 'Basic ' + btoa('user:pass'),\n"
            f"  'response_header[Access-Control-Allow-Origin]': '*',\n"
            f"}});\n"
            f"const resp = await fetch(`{proxy_base}?${{params}}`);\n"
            f"const data = await resp.json();"
        )

        return self.async_show_form(
            step_id="info",
            data_schema=vol.Schema({}),
            description_placeholders={
                "name": data["name"],
                "endpoint": endpoint,
                "token_count": str(len(data["tokens"])),
                "first_token": first_token,
                "restrict_out": data["restrict_out"],
                "restrict_out_cidrs": _format_list(data["restrict_out_cidrs"]) or "(none)",
                "restrict_in_cidrs": _format_list(data["restrict_in_cidrs"]) or "(none)",
                "allowed_hosts": ", ".join(data["allowed_hosts"]) or "(any)",
                "cache": (
                    "on - {d}, ttl {t}s, max {m} MB".format(
                        d=data["cache"].get("directory") or self.hass.config.path("homie_proxy_cache", data["name"]),
                        t=data["cache"].get("ttl", DEFAULT_TTL),
                        m=data["cache"].get("max_size_mb", DEFAULT_MAX_SIZE_MB),
                    ) if data["cache"].get("enabled") else "off"
                ),
                "requires_auth": "yes" if data["requires_auth"] else "no",
                "debug_requires_auth": "yes" if data["debug_requires_auth"] else "**no (open)**",
                "timeout": str(data["timeout"]),
                "stream_chunk_size": (
                    "0 (low-latency / iter_any)"
                    if data["stream_chunk_size"] == 0
                    else f"{data['stream_chunk_size']} bytes"
                ),
                "curl_sample": curl_sample,
                "post_sample": post_sample,
                "auth_sample": auth_sample,
                "preflight_sample": preflight_sample,
                "tls_sample": tls_sample,
                "js_sample": js_sample,
                "debug_endpoint": f"http://{base}/api/homie_proxy/debug",
                # URL-bearing fragments — HACS rejects literal URLs in the
                # translation string, so we inject them here as placeholder
                # values that HA resolves at render time.
                "url_pattern": url_pattern,
                "target_example": target_example,
                "issues_link": "https://github.com/ibz0q/homie-proxy/issues",
                "hacs_link": "https://hacs.xyz/",
                "ha_auth_link": "https://www.home-assistant.io/docs/authentication/",
                "cors_link": "https://developer.mozilla.org/en-US/docs/Web/HTTP/CORS",
            },
        )
