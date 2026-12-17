"""Optional on-disk response cache for HomieProxy.

This file is shared VERBATIM by the Home Assistant integration
(custom_components/homie_proxy/cache.py) and the standalone server
(standalone_homie-proxy/homie_proxy_cache.py); a test fails if they differ.

How it works
  * One cache per proxy endpoint, in its own directory. Off by default.
  * Only GET/HEAD responses with status 200, no Content-Encoding, no
    Set-Cookie and no ``Cache-Control: no-store / private`` are stored, and
    only up to ``max_file_mb``.
  * Small buffered replies are stored as they pass through. Large / streamed
    replies (videos) are fetched once more in the background as a complete
    file while the first viewer streams; later requests - including Range
    requests, so video seeking works - are served from disk.
  * Entries older than ``ttl`` seconds are misses and get deleted.
  * When the cache grows past ``max_size_mb`` the least recently used
    entries are deleted. A fill is skipped when the disk is nearly full.
  * The cache only ever creates, reads or deletes its own files
    (``<sha256>.bin`` / ``<sha256>.json`` and ``.tmp/``), so pointing it at a
    directory that holds other files cannot delete them.

All blocking file work runs in the default executor so the event loop (Home
Assistant's) is never blocked.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

_LOGGER = logging.getLogger(__name__)

DEFAULT_TTL = 86400                 # 1 day
MIN_TTL = 1
MAX_TTL = 365 * 86400               # 1 year
DEFAULT_MAX_SIZE_MB = 2048
DEFAULT_MAX_FILE_MB = 1024
MAX_MB = 1024 * 1024                # 1 TB
MIN_FREE_BYTES = 512 * 1024 * 1024  # always leave this much disk free
FILL_CONCURRENCY = 2
CHUNK = 1024 * 1024

CACHE_OPTIONS = ("enabled", "directory", "ttl", "max_size_mb", "max_file_mb")
_ENTRY_RE = re.compile(r"^[0-9a-f]{64}\.(bin|json)$")
# ETag / Last-Modified are not kept: hits are served with aiohttp's
# FileResponse, which derives its own from the cached file and answers
# If-None-Match / If-Modified-Since / Range consistently with them.
_KEEP_HEADERS = (
    "content-type", "content-language", "content-disposition",
    "cache-control", "expires",
)


class CacheConfigError(ValueError):
    """Invalid cache option. ``field`` names the offending option."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(f"cache.{field} {message}")
        self.field = field
        self.message = message


@dataclass(frozen=True)
class CacheConfig:
    enabled: bool = False
    directory: str = ""
    ttl: int = DEFAULT_TTL
    max_size_mb: int = DEFAULT_MAX_SIZE_MB
    max_file_mb: int = DEFAULT_MAX_FILE_MB

    def as_dict(self) -> Dict[str, Any]:
        return {"enabled": self.enabled, "directory": self.directory, "ttl": self.ttl,
                "max_size_mb": self.max_size_mb, "max_file_mb": self.max_file_mb}


def parse_cache_config(raw: Optional[Dict[str, Any]], *, default_directory: str) -> CacheConfig:
    """Validate a cache config mapping. Pure (no file system access) -
    call ``check_directory_writable`` separately, in an executor."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise CacheConfigError("", "must be a mapping of cache options")
    unknown = sorted(set(raw) - set(CACHE_OPTIONS))
    if unknown:
        raise CacheConfigError(unknown[0], f"is not a cache option (valid: {', '.join(CACHE_OPTIONS)})")

    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise CacheConfigError("enabled", "must be true or false")

    def whole(name: str, default: int, lo: int, hi: int) -> int:
        v = raw.get(name, default)
        if v is None:
            v = default
        if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v:
            raise CacheConfigError(name, "must be a whole number")
        v = int(v)
        if not lo <= v <= hi:
            raise CacheConfigError(name, f"must be between {lo} and {hi}")
        return v

    ttl = whole("ttl", DEFAULT_TTL, MIN_TTL, MAX_TTL)
    max_size = whole("max_size_mb", DEFAULT_MAX_SIZE_MB, 1, MAX_MB)
    max_file = whole("max_file_mb", min(DEFAULT_MAX_FILE_MB, max_size), 1, MAX_MB)
    if max_file > max_size:
        raise CacheConfigError("max_file_mb", f"({max_file}) cannot be larger than max_size_mb ({max_size})")

    directory = raw.get("directory") or default_directory
    if not isinstance(directory, str) or not directory.strip():
        raise CacheConfigError("directory", "must be a path")
    directory = os.path.normpath(os.path.expanduser(directory.strip()))
    if not os.path.isabs(directory):
        raise CacheConfigError("directory", f"must be an absolute path (got {directory!r})")
    if os.path.dirname(directory) == directory:
        raise CacheConfigError("directory", "must not be the root of a file system")
    return CacheConfig(enabled, directory, ttl, max_size, max_file)


def check_directory_writable(directory: str) -> None:
    """Create *directory* if needed and prove we can write to it.
    Blocking - run in an executor. Raises CacheConfigError."""
    try:
        os.makedirs(directory, exist_ok=True)
        probe = os.path.join(directory, f".probe-{uuid.uuid4().hex}")
        with open(probe, "wb") as fh:
            fh.write(b"ok")
        os.remove(probe)
    except OSError as exc:
        raise CacheConfigError("directory", f"is not writable: {exc.strerror or exc}") from exc


def cache_key(target_url: str, qp: Dict[str, List[str]]) -> str:
    """Key = target URL + any request_header[] overrides (they can change the
    upstream reply). The token and proxy-only params are not part of it."""
    parts = [target_url] + sorted(
        f"{k}={v[0]}" for k, v in qp.items() if k.startswith("request_header[")
    )
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def is_cacheable(status: int, headers: Any, size: Optional[int], max_file_bytes: int) -> bool:
    if status != 200:
        return False
    cc = (headers.get("Cache-Control") or "").lower()
    if "no-store" in cc or "private" in cc:
        return False
    if headers.get("Set-Cookie"):
        return False
    if (headers.get("Content-Encoding") or "identity").lower() != "identity":
        return False
    if size is not None and size > max_file_bytes:
        return False
    return True


def total_size(status: int, headers: Any) -> Optional[int]:
    """Full size of the resource from Content-Length (200) or the total in
    Content-Range (206); None when unknown."""
    if status == 206:
        total = (headers.get("Content-Range") or "").rpartition("/")[2]
        return int(total) if total.isdigit() else None
    length = headers.get("Content-Length") or ""
    return int(length) if length.isdigit() else None


def worth_filling(status: int, headers: Any, max_file_bytes: int) -> bool:
    """Should a streamed reply trigger a background fill? Uses the headers of
    the reply already received (200 or 206) so we never start a download
    that would be refused anyway (no-store, too big, compressed, ...)."""
    if status not in (200, 206):
        return False
    return is_cacheable(200, headers, total_size(status, headers), max_file_bytes)


class DiskCache:
    """Per-endpoint disk cache. Create it, then ``await ensure_loaded()``."""

    def __init__(self, config: CacheConfig, *, now: Callable[[], float] = time.time) -> None:
        self.config = config
        self._now = now
        self._index: Dict[str, Dict[str, Any]] = {}
        self._inflight: set = set()
        self._tasks: set = set()
        self._loaded = False
        self._load_lock: Optional[asyncio.Lock] = None
        self._fill_sem: Optional[asyncio.Semaphore] = None
        self.hits = self.misses = self.stores = self.evictions = 0

    # ── paths / helpers ──────────────────────────────────────────────────
    @property
    def max_file_bytes(self) -> int:
        return self.config.max_file_mb * 1024 * 1024

    @property
    def max_size_bytes(self) -> int:
        return self.config.max_size_mb * 1024 * 1024

    def body_path(self, key: str) -> str:
        return os.path.join(self.config.directory, key + ".bin")

    def _meta_path(self, key: str) -> str:
        return os.path.join(self.config.directory, key + ".json")

    @property
    def _tmp_dir(self) -> str:
        return os.path.join(self.config.directory, ".tmp")

    async def _run(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

    def total_bytes(self) -> int:
        return sum(m["size"] for m in self._index.values())

    def stats(self) -> Dict[str, Any]:
        return {
            **self.config.as_dict(), "entries": len(self._index),
            "size_mb": round(self.total_bytes() / 1048576, 1),
            "hits": self.hits, "misses": self.misses, "stores": self.stores,
            "evictions": self.evictions, "filling": len(self._inflight),
        }

    # ── load ─────────────────────────────────────────────────────────────
    async def ensure_loaded(self) -> None:
        if self._loaded:
            return
        if self._load_lock is None:
            self._load_lock = asyncio.Lock()
        async with self._load_lock:
            if self._loaded:
                return
            self._index = await self._run(self._scan)
            self._loaded = True
            _LOGGER.debug("Cache %s: %d entries loaded", self.config.directory, len(self._index))

    def _scan(self) -> Dict[str, Dict[str, Any]]:
        check_directory_writable(self.config.directory)
        shutil.rmtree(self._tmp_dir, ignore_errors=True)   # partial fills from a crash
        index: Dict[str, Dict[str, Any]] = {}
        now = self._now()
        for name in os.listdir(self.config.directory):
            if not _ENTRY_RE.match(name) or not name.endswith(".json"):
                continue
            key = name[:-5]
            try:
                with open(self._meta_path(key), encoding="utf-8") as fh:
                    meta = json.load(fh)
                st = os.stat(self.body_path(key))
                if st.st_size != meta.get("size") or now - meta["stored_at"] > self.config.ttl:
                    raise ValueError("stale")
                meta["last_access"] = st.st_mtime
                index[key] = meta
            except (OSError, ValueError, KeyError, TypeError):
                self._delete_files(key)
        return index

    # ── lookup ───────────────────────────────────────────────────────────
    def lookup(self, key: str) -> Optional[Dict[str, Any]]:
        meta = self._index.get(key)
        if meta is not None and self._now() - meta["stored_at"] > self.config.ttl:
            self._index.pop(key, None)
            self._spawn(self._run(self._delete_files, key))
            meta = None
        if meta is None:
            self.misses += 1
            return None
        meta["last_access"] = self._now()
        self.hits += 1
        return meta

    def response_headers(self, meta: Dict[str, Any]) -> Dict[str, str]:
        return dict(meta.get("headers") or {})

    # ── store ────────────────────────────────────────────────────────────
    async def store_bytes(self, key: str, url: str, status: int, headers: Any, data: bytes) -> bool:
        """Store an already-buffered reply. Returns True when stored."""
        if key in self._index or not is_cacheable(status, headers, len(data), self.max_file_bytes):
            return False
        kept = {k: v for k, v in headers.items() if k.lower() in _KEEP_HEADERS}
        try:
            meta = await self._run(self._write_entry, key, url, kept, data)
        except OSError as exc:
            _LOGGER.warning("Cache write failed for %s: %s", self.config.directory, exc)
            return False
        self._add(key, meta)
        await self._evict()
        return True

    def schedule_fill(self, key: str, url: str, fetch: Callable[[], Any],
                      status: int = 200, headers: Any = None) -> bool:
        """Download *url* completely in the background and store it.
        *fetch* returns an aiohttp request context manager (``session.get(...)``);
        *status* / *headers* are those of the reply that triggered the fill."""
        if key in self._index or key in self._inflight:
            return False
        if headers is not None and not worth_filling(status, headers, self.max_file_bytes):
            return False
        self._inflight.add(key)
        self._spawn(self._fill(key, url, fetch))
        return True

    async def _fill(self, key: str, url: str, fetch: Callable[[], Any]) -> None:
        if self._fill_sem is None:
            self._fill_sem = asyncio.Semaphore(FILL_CONCURRENCY)
        tmp = os.path.join(self._tmp_dir, f"{key}.{uuid.uuid4().hex}")
        fh = None
        try:
            async with self._fill_sem:
                async with fetch() as resp:
                    length = resp.headers.get("Content-Length")
                    size_hint = int(length) if length and length.isdigit() else None
                    if not is_cacheable(resp.status, resp.headers, size_hint, self.max_file_bytes):
                        return
                    if not await self._run(self._has_room, size_hint or 0):
                        _LOGGER.info("Cache fill skipped (disk nearly full): %s", self.config.directory)
                        return
                    kept = {k: v for k, v in resp.headers.items() if k.lower() in _KEEP_HEADERS}
                    await self._run(os.makedirs, self._tmp_dir, 0o755, True)
                    fh = await self._run(open, tmp, "wb")
                    size = 0
                    async for chunk in resp.content.iter_chunked(CHUNK):
                        size += len(chunk)
                        if size > self.max_file_bytes:
                            return
                        await self._run(fh.write, chunk)
                    await self._run(fh.close)
                    fh = None
                    if size_hint is not None and size != size_hint:
                        return
                    meta = await self._run(self._commit_tmp, key, url, kept, tmp, size)
                    self._add(key, meta)
            await self._evict()
        except asyncio.CancelledError:
            raise
        except Exception as exc:   # network / disk problems just mean "not cached"
            _LOGGER.debug("Cache fill for %s failed: %s", url, exc)
        finally:
            if fh is not None:
                await self._run(fh.close)
            await self._run(self._remove_quietly, tmp)
            self._inflight.discard(key)

    # ── blocking file helpers (executor) ─────────────────────────────────
    def _has_room(self, size: int) -> bool:
        try:
            free = shutil.disk_usage(self.config.directory).free
        except OSError:
            return False
        return free - size > MIN_FREE_BYTES

    def _meta(self, url: str, headers: Dict[str, str], size: int) -> Dict[str, Any]:
        return {"url": url, "stored_at": self._now(), "size": size, "headers": headers}

    def _write_entry(self, key: str, url: str, headers: Dict[str, str], data: bytes) -> Dict[str, Any]:
        os.makedirs(self._tmp_dir, exist_ok=True)
        tmp = os.path.join(self._tmp_dir, f"{key}.{uuid.uuid4().hex}")
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
            return self._commit_tmp(key, url, headers, tmp, len(data))
        finally:
            self._remove_quietly(tmp)

    def _commit_tmp(self, key: str, url: str, headers: Dict[str, str], tmp: str, size: int) -> Dict[str, Any]:
        meta = self._meta(url, headers, size)
        os.replace(tmp, self.body_path(key))
        mtmp = tmp + ".json"
        with open(mtmp, "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
        os.replace(mtmp, self._meta_path(key))
        meta["last_access"] = meta["stored_at"]
        return meta

    def _delete_files(self, key: str) -> None:
        for p in (self._meta_path(key), self.body_path(key)):
            self._remove_quietly(p)

    @staticmethod
    def _remove_quietly(path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    # ── bookkeeping ──────────────────────────────────────────────────────
    def _add(self, key: str, meta: Dict[str, Any]) -> None:
        self._index[key] = meta
        self.stores += 1

    async def _evict(self) -> None:
        victims = []
        total = self.total_bytes()
        for key, meta in sorted(self._index.items(), key=lambda kv: kv[1].get("last_access", 0)):
            if total <= self.max_size_bytes:
                break
            victims.append(key)
            total -= meta["size"]
        for key in victims:
            self._index.pop(key, None)
            self.evictions += 1
        for key in victims:
            await self._run(self._delete_files, key)

    async def clear(self) -> None:
        keys = list(self._index)
        self._index.clear()
        for key in keys:
            await self._run(self._delete_files, key)

    def _spawn(self, coro: Awaitable) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def close(self) -> None:
        """Cancel background fills (called on unload / config change)."""
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            try:
                await task
            except BaseException:
                pass
