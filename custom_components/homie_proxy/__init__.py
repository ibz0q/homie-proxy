"""
The Homie Proxy integration for Home Assistant.

This integration provides a configurable HTTP proxy service with 
CIDR-based access controls and token authentication.
"""

import logging
import os
import uuid
from datetime import datetime
from typing import Any, Dict, List

import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.helpers.typing import ConfigType
from homeassistant.components.http import HomeAssistantView
from homeassistant.exceptions import ConfigEntryNotReady

from .const import DOMAIN, DEFAULT_TIMEOUT
from .config_flow import _load_entry_data
from .proxy import HomieProxyService, close_shared_session

_LOGGER = logging.getLogger(__name__)

# Platforms that this integration supports
PLATFORMS: list[Platform] = []

# Configuration schema for YAML setup
CONFIG_SCHEMA = vol.Schema({
    DOMAIN: vol.Schema({
        vol.Optional("debug_requires_auth", default=True): bool,
    })
}, extra=vol.ALLOW_EXTRA)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Homie Proxy integration."""
    _LOGGER.info("Setting up Homie Proxy integration")
    
    # Initialize domain data
    hass.data.setdefault(DOMAIN, {})
    
    # Read global configuration from YAML
    homie_config = config.get(DOMAIN, {})
    debug_requires_auth = homie_config.get("debug_requires_auth", True)
    
    # Store global configuration
    hass.data[DOMAIN]["global_config"] = {
        "debug_requires_auth": debug_requires_auth
    }
    
    _LOGGER.info("HomieProxy global config: debug_requires_auth=%s", debug_requires_auth)

    async def _close_pool(_event) -> None:
        await close_shared_session()

    bus = getattr(hass, "bus", None)
    if bus is not None:
        bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _close_pool)
    
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Homie Proxy from a config entry."""
    _LOGGER.info("Setting up Homie Proxy instance: %s", entry.data.get("name"))

    # Read entry through canonical loader (handles legacy field migration).
    cfg = _load_entry_data(entry.data)
    name = cfg["name"]
    tokens = cfg["tokens"]
    restrict_out = cfg["restrict_out"]
    restrict_out_cidrs = cfg["restrict_out_cidrs"]
    restrict_in_cidrs = cfg["restrict_in_cidrs"]
    requires_auth = cfg["requires_auth"]
    timeout = cfg["timeout"]
    stream_chunk_size = cfg["stream_chunk_size"]

    # Read debug auth from the per-entry config (falls back to the legacy YAML
    # global config so existing deployments don't change behaviour on upgrade).
    debug_requires_auth = cfg.get(
        "debug_requires_auth",
        hass.data[DOMAIN].get("global_config", {}).get("debug_requires_auth", True),
    )

    if not tokens:
        _LOGGER.error("No tokens configured for Homie Proxy instance '%s'", name)
        raise ConfigEntryNotReady("No tokens configured")

    # Create proxy service
    try:
        proxy_service = HomieProxyService(
            hass=hass,
            name=name,
            tokens=tokens,
            restrict_out=restrict_out,
            restrict_out_cidrs=restrict_out_cidrs,
            restrict_in_cidrs=restrict_in_cidrs,
            timeout=timeout,
            requires_auth=requires_auth,
            debug_requires_auth=debug_requires_auth,
            stream_chunk_size=stream_chunk_size,
            allowed_hosts=cfg["allowed_hosts"],
            cache=cfg["cache"],
        )
        
        # Store service instance
        hass.data[DOMAIN][entry.entry_id] = {
            "service": proxy_service,
            "config": entry.data
        }
        
        # Register the proxy endpoint
        await proxy_service.setup()
        
        _LOGGER.info("Homie Proxy instance '%s' setup completed with %d token(s), timeout=%ds", name, len(tokens), timeout)
        
    except Exception as err:
        _LOGGER.error("Failed to setup Homie Proxy instance '%s': %s", name, err)
        raise ConfigEntryNotReady from err
    
    # No update listener: every options page saves the entry and then
    # reloads it, so changes are applied once, in order (unload, then setup).
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a Homie Proxy config entry."""
    _LOGGER.info("Unloading Homie Proxy instance: %s", entry.data.get("name"))

    # Get service instance
    instance_data = hass.data[DOMAIN].get(entry.entry_id)
    if instance_data:
        proxy_service = instance_data["service"]
        await proxy_service.cleanup()

        # Remove from domain data
        hass.data[DOMAIN].pop(entry.entry_id, None)

    # The shared keep-alive pool is NOT closed here: an unload is also the
    # first half of every reload (each options save), and closing the pool
    # would cut off downloads still streaming through the endpoint. It is
    # closed once, when Home Assistant stops (see async_setup).
    return True


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload a Homie Proxy config entry."""
    await async_unload_entry(hass, entry)
    await async_setup_entry(hass, entry) 


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Endpoint deleted: remove its disk cache files if it used the default
    folder (a folder the user chose is left alone apart from cache files)."""
    from .cache import CacheConfigError, DiskCache, parse_cache_config

    cfg = _load_entry_data(entry.data)
    default_dir = hass.config.path("homie_proxy_cache", cfg["name"])
    try:
        cache_cfg = parse_cache_config(cfg["cache"], default_directory=default_dir)
    except CacheConfigError:
        return
    if not await hass.async_add_executor_job(os.path.isdir, cache_cfg.directory):
        return
    try:
        cache = DiskCache(cache_cfg)
        await cache.ensure_loaded()
        await cache.clear()
        if cache_cfg.directory == default_dir:
            await hass.async_add_executor_job(_rmdir_if_empty, cache_cfg.directory)
    except (OSError, CacheConfigError) as err:
        _LOGGER.warning("Couldn't remove cache files in %s: %s", cache_cfg.directory, err)


def _rmdir_if_empty(path: str) -> None:
    for p in (os.path.join(path, ".tmp"), path):
        try:
            os.rmdir(p)
        except OSError:
            pass
