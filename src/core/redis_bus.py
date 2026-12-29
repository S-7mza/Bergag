import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from src.config.settings import settings

logger = logging.getLogger(__name__)

# In-memory fallback registry used ONLY when Redis/ARQ is unavailable (e.g., offline pytest or dev without Redis)
_LOCAL_JOBS: Dict[str, Dict[str, Any]] = {}
_LOCAL_FEED_EPOCHS: Dict[str, str] = {}
_LOCAL_FEED_EPOCH_MEMO: Dict[str, tuple[float, str]] = {}
_LOCAL_LOCKS: Dict[str, Dict[str, Any]] = {}
_LOCAL_LIVE_STATES: Dict[str, Dict[str, Any]] = {}
_LOCAL_CONTROLS: Dict[str, Dict[str, Any]] = {}
_LOCAL_PENDING_JOBS: Dict[str, Dict[str, Dict[str, Any]]] = {}
_LOCAL_DEDUPE: Dict[str, tuple[float, str]] = {}
_LOCAL_RADAR_EPOCH: str = "init"
_LOCAL_RADAR_EPOCH_CHECKED_AT: float = 0.0
_LOCAL_TUNER_EPOCH: str = "init"
_LOCAL_TUNER_EPOCH_CHECKED_AT: float = 0.0

QUEUE_FAST = "arq:queue:fast"
QUEUE_AI = "arq:queue:ai"
QUEUE_CRAWL = "arq:queue:crawl"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_REDIS_POOLS: Dict[int, Any] = {}


async def get_redis_client():
    """Returns a pooled async Redis client (without per-call PING overhead), or None if unavailable."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    try:
        import redis.asyncio as aioredis
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        pool = _REDIS_POOLS.get(loop_id)
        if pool is None:
            pool = aioredis.ConnectionPool.from_url(
                settings.redis_url,
                encoding="utf-8",
                decode_responses=True,
                socket_connect_timeout=1.5,
                socket_timeout=2.0,
                max_connections=32,
            )
            _REDIS_POOLS[loop_id] = pool
        return aioredis.Redis(connection_pool=pool)
    except Exception:
        return None


def _resolve_redis_tid(tenant_id: Optional[object] = None) -> str:
    from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid
    tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
    return str(tid)


async def bump_feed_cache_epoch(
    profile_name: Optional[str] = None,
    tenant_id: Optional[object] = None,
) -> str:
    """
    Invalidates feed caches coherently across all Gunicorn web workers via tenant-namespaced Redis epoch key.
    """
    epoch = f"{time.time_ns()}"
    tid_str = _resolve_redis_tid(tenant_id)
    key = f"bergag:t:{tid_str}:feed_epoch:{profile_name or 'all'}"
    global_key = f"bergag:t:{tid_str}:feed_epoch:global"
    _LOCAL_FEED_EPOCHS[key] = epoch
    if profile_name is None:
        _LOCAL_FEED_EPOCHS[global_key] = epoch
    for mk in [k for k in _LOCAL_FEED_EPOCH_MEMO if k.startswith(f"{tid_str}:")]:
        _LOCAL_FEED_EPOCH_MEMO.pop(mk, None)
    r = await get_redis_client()
    if r is not None:
        try:
            await r.set(key, epoch, ex=86400)
            if profile_name is None:
                await r.set(global_key, epoch, ex=86400)
        except Exception as e:
            logger.debug(f"Redis epoch bump skipped: {e}")
        finally:
            await r.aclose()
    return epoch


async def get_feed_cache_epoch(
    profile_name: Optional[str] = None,
    tenant_id: Optional[object] = None,
) -> str:
    """
    Returns combined `(global_epoch, profile_epoch)` token for cross-worker feed cache coherence
    (memoized 2s locally to keep feed reads <1ms).
    """
    tid_str = _resolve_redis_tid(tenant_id)
    prof_slug = (profile_name or "all").strip() or "all"
    memo_key = f"{tid_str}:{prof_slug}"
    now_mono = time.monotonic()
    memo = _LOCAL_FEED_EPOCH_MEMO.get(memo_key)
    if memo and (now_mono - memo[0]) < 2.0:
        return memo[1]

    global_key = f"bergag:t:{tid_str}:feed_epoch:global"
    prof_key = f"bergag:t:{tid_str}:feed_epoch:{prof_slug}"
    g_val = _LOCAL_FEED_EPOCHS.get(global_key, "0")
    p_val = _LOCAL_FEED_EPOCHS.get(prof_key, "0")

    r = await get_redis_client()
    if r is not None:
        try:
            vals = await r.mget([global_key, prof_key])
            if isinstance(vals, (list, tuple)) and len(vals) >= 2:
                if vals[0]:
                    g_val = str(vals[0])
                    _LOCAL_FEED_EPOCHS[global_key] = g_val
                if vals[1]:
                    p_val = str(vals[1])
                    _LOCAL_FEED_EPOCHS[prof_key] = p_val
        except Exception:
            pass
        finally:
            await r.aclose()

    combined = f"{g_val}:{p_val}"
    _LOCAL_FEED_EPOCH_MEMO[memo_key] = (now_mono, combined)
    return combined


async def bump_tuner_cache_epoch() -> str:
    """Invalidates Active Tuner deck keys coherently across workers."""
    global _LOCAL_TUNER_EPOCH, _LOCAL_TUNER_EPOCH_CHECKED_AT
    _LOCAL_TUNER_EPOCH = uuid.uuid4().hex[:12]
    _LOCAL_TUNER_EPOCH_CHECKED_AT = time.monotonic()
    r = await get_redis_client()
    if r is not None:
        try:
            await r.set("bergag:tuner_epoch", _LOCAL_TUNER_EPOCH, ex=7 * 86400)
        except Exception:
            pass
        finally:
            await r.aclose()
    return _LOCAL_TUNER_EPOCH


async def get_tuner_cache_epoch() -> str:
    """Returns shared Active Tuner epoch across workers (memoized 2s locally)."""
    global _LOCAL_TUNER_EPOCH, _LOCAL_TUNER_EPOCH_CHECKED_AT
    now_mono = time.monotonic()
    if (now_mono - _LOCAL_TUNER_EPOCH_CHECKED_AT) < 2.0:
        return _LOCAL_TUNER_EPOCH
    r = await get_redis_client()
    if r is None:
        _LOCAL_TUNER_EPOCH_CHECKED_AT = now_mono
        return _LOCAL_TUNER_EPOCH
    try:
        val = await r.get("bergag:tuner_epoch")
        if val:
            _LOCAL_TUNER_EPOCH = str(val)
        _LOCAL_TUNER_EPOCH_CHECKED_AT = now_mono
        return _LOCAL_TUNER_EPOCH
    except Exception:
        return _LOCAL_TUNER_EPOCH
    finally:
        await r.aclose()


async def set_cached_json(key: str, payload: Any, ttl_seconds: int = 3600) -> bool:
    r = await get_redis_client()
    if r is None:
        return False
    try:
        await r.set(key, json.dumps(payload, ensure_ascii=False), ex=ttl_seconds)
        return True
    except Exception as e:
        logger.debug(f"Redis set_cached_json skipped ({key}): {e}")
        return False
    finally:
        await r.aclose()


async def get_cached_json(key: str) -> Optional[Any]:
    r = await get_redis_client()
    if r is None:
        return None
    try:
        raw = await r.get(key)
        return json.loads(raw) if raw else None
    except Exception as e:
        logger.debug(f"Redis get_cached_json skipped ({key}): {e}")
        return None
    finally:
        await r.aclose()


async def get_radar_cache_epoch() -> str:
    """Returns shared Radar epoch across worker/web processes (memoized 3s locally to avoid Redis chatter)."""
    global _LOCAL_RADAR_EPOCH, _LOCAL_RADAR_EPOCH_CHECKED_AT
    now_mono = time.monotonic()
    if (now_mono - _LOCAL_RADAR_EPOCH_CHECKED_AT) < 3.0:
        return _LOCAL_RADAR_EPOCH
    r = await get_redis_client()
    if r is None:
        _LOCAL_RADAR_EPOCH_CHECKED_AT = now_mono
        return _LOCAL_RADAR_EPOCH
    try:
        val = await r.get("bergag:radar_epoch")
        if val:
            _LOCAL_RADAR_EPOCH = str(val)
        _LOCAL_RADAR_EPOCH_CHECKED_AT = now_mono
        return _LOCAL_RADAR_EPOCH
    except Exception:
        return _LOCAL_RADAR_EPOCH
    finally:
        await r.aclose()


def _clear_local_radar_process_caches() -> None:
    try:
        from src.engine.radar_opportunities import clear_radar_opportunities_process_cache
        clear_radar_opportunities_process_cache()
    except Exception:
        pass
    try:
        from src.api.routes.radar_opportunities import clear_radar_opportunities_route_cache
        clear_radar_opportunities_route_cache()
    except Exception:
        pass


async def invalidate_radar_caches(prefix: str = "bergag:radar:") -> int:
    """Deletes scoped Radar cache keys (`bergag:radar:*`), bumps shared epoch, and clears local process caches."""
    global _LOCAL_RADAR_EPOCH, _LOCAL_RADAR_EPOCH_CHECKED_AT
    _LOCAL_RADAR_EPOCH = uuid.uuid4().hex[:12]
    _LOCAL_RADAR_EPOCH_CHECKED_AT = time.monotonic()
    _clear_local_radar_process_caches()

    r = await get_redis_client()
    if r is None:
        return 0
    deleted = 0
    pattern = f"{prefix}*"
    try:
        batch: list[str] = []
        async for key in r.scan_iter(match=pattern, count=200):
            # Never delete durable SWR `last_good` snapshots during invalidation.
            if key.startswith("bergag:radar:last_good:") or key.startswith("bergag:radar_last_good:"):
                continue
            batch.append(key)
            if len(batch) >= 200:
                deleted += int(await r.delete(*batch))
                batch.clear()
        if batch:
            deleted += int(await r.delete(*batch))
        await r.set("bergag:radar_epoch", _LOCAL_RADAR_EPOCH, ex=7 * 86400)
        return deleted
    except Exception as e:
        logger.debug(f"Redis invalidate_radar_caches skipped ({pattern}): {e}")
        return deleted
    finally:
        await r.aclose()


async def invalidate_all_scoring_caches(
    profile_id: Optional[str] = None,
    tenant_id: Optional[object] = None,
    *,
    clear_local_feed: bool = True,
) -> Dict[str, Any]:
    """
    Coherent cross-worker invalidation hub after scoring/YAML/Art.91/ingestion mutations.
    Bumps shared feed, tuner, and radar epochs, removes pulse/awards stats keys, and clears local RAM caches.
    """
    feed_ep = await bump_feed_cache_epoch(profile_id, tenant_id=tenant_id)
    tuner_ep = await bump_tuner_cache_epoch()
    radar_deleted = await invalidate_radar_caches()

    r = await get_redis_client()
    if r is not None:
        try:
            await r.delete("bergag:market_pulse", "bergag:awards_global_stats", "bergag:awards_tgr_audit_cache")
        except Exception:
            pass
        finally:
            await r.aclose()

    try:
        from src.api.routes import analytics as analytics_mod
        analytics_mod._MARKET_PULSE_CACHE = None
    except Exception:
        pass
    try:
        from src.engine.scoring_cascade import ScoringCascadeEngine
        s23 = getattr(ScoringCascadeEngine, "_STAGE23_CACHE", None)
        if isinstance(s23, dict):
            s23.clear()
    except Exception:
        pass
    if clear_local_feed:
        try:
            from src.api.routes.feed import invalidate_feed_cache
            invalidate_feed_cache(profile_id, prewarm=False, tenant_id=tenant_id)
        except Exception:
            pass

    return {
        "feed_epoch": feed_ep,
        "tuner_epoch": tuner_ep,
        "radar_epoch": _LOCAL_RADAR_EPOCH,
        "radar_keys_deleted": radar_deleted,
    }


async def get_cache_epochs_snapshot(
    profile_name: Optional[str] = None,
    tenant_id: Optional[object] = None,
) -> Dict[str, str]:
    """Returns shared feed, radar, and tuner epoch strings for telemetry & client SWR validation."""
    feed_ep = await get_feed_cache_epoch(profile_name, tenant_id=tenant_id)
    radar_ep = await get_radar_cache_epoch()
    tuner_ep = await get_tuner_cache_epoch()
    return {
        "feed_epoch": feed_ep,
        "radar_epoch": radar_ep,
        "tuner_epoch": tuner_ep,
    }


async def update_job_state(
    job_id: str,
    *,
    status: Optional[str] = None,
    progress: Optional[int] = None,
    message: Optional[str] = None,
    result: Optional[Any] = None,
    error: Optional[str] = None,
    tenant_id: Optional[object] = None,
) -> Dict[str, Any]:
    """Updates job progress/result in Redis with tenant attribution (and local fallback)."""
    record = dict(_LOCAL_JOBS.get(job_id) or {"job_id": job_id, "created_at": _now_iso()})
    r = await get_redis_client()
    if r is not None:
        try:
            raw = await r.get(f"bergag:job:{job_id}")
            if raw:
                record.update(json.loads(raw))
        except Exception:
            pass

    if tenant_id is not None or not record.get("tenant_id"):
        record["tenant_id"] = _resolve_redis_tid(tenant_id)
    if status is not None:
        record["status"] = status
        if status in ("complete", "failed"):
            record["finished_at"] = _now_iso()
    if progress is not None:
        record["progress"] = max(0, min(100, int(progress)))
    if message is not None:
        record["message"] = message
    if result is not None:
        record["result"] = result
    if error is not None:
        record["error"] = error
    record["updated_at"] = _now_iso()

    _LOCAL_JOBS[job_id] = record
    if len(_LOCAL_JOBS) > 500:
        oldest = list(_LOCAL_JOBS.keys())[:100]
        for k in oldest:
            _LOCAL_JOBS.pop(k, None)

    if r is not None:
        try:
            await r.set(f"bergag:job:{job_id}", json.dumps(record, ensure_ascii=False), ex=86400)
        except Exception:
            pass
        finally:
            await r.aclose()
    return record


async def get_job_status(job_id: str) -> Optional[Dict[str, Any]]:
    """Reads job status from Redis/ARQ (or local fallback registry)."""
    r = await get_redis_client()
    if r is not None:
        try:
            raw = await r.get(f"bergag:job:{job_id}")
            if raw:
                return json.loads(raw)
        except Exception:
            pass
        finally:
            await r.aclose()
    return _LOCAL_JOBS.get(job_id)


_ACTIVE_JOBS_CACHE: Dict[str, tuple[float, List[Dict[str, Any]]]] = {}
_ACTIVE_JOBS_CACHE_TTL = 3.0


async def list_active_jobs(
    max_age_seconds: int = 1200,
    tenant_id: Optional[object] = None,
    is_platform_admin: bool = False,
) -> List[Dict[str, Any]]:
    """Lists recent queued/in-progress jobs filtered by caller tenant_id unless platform admin."""
    now_ts = time.time()
    filter_tid = str(tenant_id) if (tenant_id is not None and not is_platform_admin) else None
    cache_key = f"{filter_tid or 'all'}:{int(is_platform_admin)}:{int(max_age_seconds)}"
    cached = _ACTIVE_JOBS_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) < _ACTIVE_JOBS_CACHE_TTL:
        return [dict(x) for x in cached[1]]

    def _is_fresh_active(rec: Any) -> bool:
        if not isinstance(rec, dict) or rec.get("status") not in ("queued", "in_progress"):
            return False
        if filter_tid and str(rec.get("tenant_id") or "") not in ("", filter_tid):
            return False
        if filter_tid and str(rec.get("tenant_id") or "") != filter_tid:
            return False
        upd = rec.get("updated_at") or rec.get("created_at")
        if not upd:
            return True
        try:
            dt = datetime.fromisoformat(str(upd).replace("Z", "+00:00"))
            return (now_ts - dt.timestamp()) <= max_age_seconds
        except Exception:
            return True

    by_id: Dict[str, Dict[str, Any]] = {}
    for jid, rec in _LOCAL_JOBS.items():
        if _is_fresh_active(rec):
            by_id[jid] = dict(rec)

    r = await get_redis_client()
    if r is not None:
        try:
            cursor = 0
            while True:
                cursor, keys = await r.scan(cursor=cursor, match="bergag:job:*", count=500)
                if keys:
                    values = await r.mget(keys)
                    for raw in values:
                        if not raw or ('"queued"' not in raw and '"in_progress"' not in raw):
                            continue
                        try:
                            rec = json.loads(raw)
                            jid = str(rec.get("job_id") or "")
                            if jid and _is_fresh_active(rec):
                                by_id[jid] = rec
                        except Exception:
                            continue
                if cursor == 0:
                    break
        except Exception:
            pass
        finally:
            await r.aclose()

    result = sorted(by_id.values(), key=lambda x: str(x.get("updated_at") or ""), reverse=True)[:8]
    _ACTIVE_JOBS_CACHE[cache_key] = (time.monotonic(), result)
    return [dict(x) for x in result]


async def release_job_dedupe(
    dedupe_key: Optional[str],
    tenant_id: Optional[object] = None,
) -> None:
    """Releases a singleton ARQ dedupe key when a coalesced job finishes."""
    if not dedupe_key:
        return
    eff_tid = _resolve_redis_tid(tenant_id)
    rkey = f"bergag:t:{eff_tid}:job_dedupe:{dedupe_key}"
    _LOCAL_DEDUPE.pop(rkey, None)
    r = await get_redis_client()
    if r is not None:
        try:
            await r.delete(rkey)
        except Exception:
            pass
        finally:
            await r.aclose()


async def enqueue_job(
    task_name: str,
    *args: Any,
    queue_name: str = QUEUE_FAST,
    local_coro_factory: Optional[Callable[[str], Awaitable[Any]]] = None,
    _defer_by: Optional[Any] = None,
    _dedupe_key: Optional[str] = None,
    _dedupe_ttl_s: int = 300,
    tenant_id: Optional[object] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """
    Enqueues an async job onto Redis/ARQ (optionally deferred by timedelta or coalesced via `_dedupe_key`)
    with tenant attribution. If Redis/ARQ is unavailable, executes cleanly in local background asyncio.
    """
    eff_tid = _resolve_redis_tid(tenant_id)
    job_id = uuid.uuid4().hex
    if _dedupe_key:
        rkey = f"bergag:t:{eff_tid}:job_dedupe:{_dedupe_key}"
        r_dedupe = await get_redis_client()
        if r_dedupe is not None:
            try:
                claimed = await r_dedupe.set(rkey, job_id, nx=True, ex=max(10, int(_dedupe_ttl_s)))
                if not claimed:
                    existing_jid = await r_dedupe.get(rkey)
                    return {
                        "job_id": str(existing_jid or job_id),
                        "task_name": task_name,
                        "queue_name": queue_name,
                        "status": "queued",
                        "deduplicated": True,
                        "backend": "arq",
                    }
            except Exception as e:
                logger.debug(f"Redis dedupe skipped for {task_name}: {e}")
            finally:
                await r_dedupe.aclose()
        else:
            now_m = time.monotonic()
            prev = _LOCAL_DEDUPE.get(rkey)
            if prev and prev[0] > now_m:
                return {
                    "job_id": prev[1],
                    "task_name": task_name,
                    "queue_name": queue_name,
                    "status": "queued",
                    "deduplicated": True,
                    "backend": "local_asyncio",
                }
            _LOCAL_DEDUPE[rkey] = (now_m + max(10, int(_dedupe_ttl_s)), job_id)
    meta = await update_job_state(
        job_id,
        status="queued",
        progress=0,
        message=f"Tâche '{task_name}' mise en file ({queue_name})",
        result={"task_name": task_name},
        tenant_id=eff_tid,
    )
    meta["task_name"] = task_name
    meta["queue_name"] = queue_name

    # Try ARQ + Redis first outside pytest
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from arq import create_pool
            from arq.connections import RedisSettings

            pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
            try:
                enq_kwargs: Dict[str, Any] = {
                    "_job_id": job_id,
                    "_queue_name": queue_name,
                    **kwargs,
                }
                if _defer_by is not None:
                    enq_kwargs["_defer_by"] = _defer_by
                await pool.enqueue_job(task_name, *args, **enq_kwargs)
                meta["backend"] = "arq"
                await update_job_state(
                    job_id, status="queued", progress=5, message=f"En file ARQ ({queue_name})", tenant_id=eff_tid
                )
                return meta
            finally:
                await pool.aclose()
        except Exception as e:
            logger.debug(f"ARQ enqueue unavailable for {task_name}, using local asyncio fallback: {e}")

    # Graceful local fallback
    meta["backend"] = "local_asyncio"
    if local_coro_factory is not None:
        async def _runner():
            from src.core.tenant_context import use_tenant_context

            if _defer_by is not None:
                try:
                    delay_s = max(0.0, float(_defer_by.total_seconds()))
                    if delay_s > 0:
                        await asyncio.sleep(delay_s)
                except Exception:
                    pass
            with use_tenant_context(eff_tid):
                await update_job_state(
                    job_id, status="in_progress", progress=15, message="Traitement en cours...", tenant_id=eff_tid
                )
                try:
                    res = await local_coro_factory(job_id)
                    await update_job_state(
                        job_id, status="complete", progress=100, message="Terminé", result=res, tenant_id=eff_tid
                    )
                except Exception as exc:
                    logger.warning(f"Local background task {task_name} failed: {exc}")
                    await update_job_state(
                        job_id, status="failed", progress=100, error=str(exc), tenant_id=eff_tid
                    )

        try:
            asyncio.get_running_loop().create_task(_runner())
        except RuntimeError:
            pass
    return meta


_FENCE_COUNTERS: Dict[str, int] = {}

_LUA_RELEASE_LOCK = """
local cur = redis.call('get', KEYS[1])
if not cur then return 0 end
if ARGV[1] == '' or string.find(cur, ARGV[1], 1, true) then
    return redis.call('del', KEYS[1])
end
return 0
"""

_LUA_RENEW_LOCK = """
local cur = redis.call('get', KEYS[1])
if not cur then return 0 end
if string.find(cur, ARGV[1], 1, true) then
    return redis.call('expire', KEYS[1], tonumber(ARGV[2]))
end
return 0
"""


async def next_fencing_token(domain: str) -> int:
    """Monotonic per-domain fencing token (Redis INCR with in-memory fallback)."""
    key = f"bergag:fence:ingestion:{domain}"
    r = await get_redis_client()
    if r is not None:
        try:
            return int(await r.incr(key))
        except Exception:
            pass
        finally:
            await r.aclose()
    nxt = _FENCE_COUNTERS.get(domain, 0) + 1
    _FENCE_COUNTERS[domain] = nxt
    return nxt


async def acquire_ingestion_lock(domain: str, owner: str, ttl_seconds: int = 1800) -> bool:
    """Single-flight distributed lock across Gunicorn web workers and ARQ/daemon workers."""
    key = f"bergag:lock:ingestion:{domain}"
    payload = json.dumps({"owner": owner, "acquired_at": _now_iso()}, ensure_ascii=False)
    r = await get_redis_client()
    if r is not None:
        try:
            acquired = await r.set(key, payload, nx=True, ex=ttl_seconds)
            return bool(acquired)
        except Exception:
            pass
        finally:
            await r.aclose()
    if key in _LOCAL_LOCKS and time.monotonic() < _LOCAL_LOCKS[key]["exp"]:
        return False
    _LOCAL_LOCKS[key] = {"owner": owner, "acquired_at": _now_iso(), "exp": time.monotonic() + ttl_seconds}
    return True


async def renew_ingestion_lock(domain: str, owner: str, ttl_seconds: int = 1800) -> bool:
    """Extends TTL only if the caller still owns the lock (heartbeat for long crawls)."""
    key = f"bergag:lock:ingestion:{domain}"
    owner_needle = f'"owner": "{owner}"'
    r = await get_redis_client()
    if r is not None:
        try:
            res = await r.eval(_LUA_RENEW_LOCK, 1, key, owner_needle, str(int(ttl_seconds)))
            return bool(res)
        except Exception:
            pass
        finally:
            await r.aclose()
    entry = _LOCAL_LOCKS.get(key)
    if entry and entry.get("owner") == owner and time.monotonic() < entry["exp"]:
        entry["exp"] = time.monotonic() + ttl_seconds
        return True
    return False


async def release_ingestion_lock(domain: str, owner: Optional[str] = None) -> None:
    key = f"bergag:lock:ingestion:{domain}"
    if owner is None or (_LOCAL_LOCKS.get(key, {}).get("owner") == owner):
        _LOCAL_LOCKS.pop(key, None)
    r = await get_redis_client()
    if r is not None:
        try:
            if owner:
                await r.eval(_LUA_RELEASE_LOCK, 1, key, f'"owner": "{owner}"')
            else:
                await r.delete(key)
        except Exception:
            pass
        finally:
            await r.aclose()


async def set_waf_cooldown(domain: str, seconds: int = 180, reason: str = "waf_403") -> None:
    key = f"bergag:waf:cooldown:{domain}"
    await set_cached_json(key, {"domain": domain, "reason": reason, "until_ts": time.time() + seconds}, ttl_seconds=seconds)


async def get_waf_cooldown(domain: str) -> Optional[Dict[str, Any]]:
    data = await get_cached_json(f"bergag:waf:cooldown:{domain}")
    if isinstance(data, dict) and float(data.get("until_ts") or 0) > time.time():
        return data
    return None


async def get_ingestion_lock(domain: str) -> Optional[Dict[str, Any]]:
    key = f"bergag:lock:ingestion:{domain}"
    r = await get_redis_client()
    if r is not None:
        try:
            raw = await r.get(key)
            if raw:
                return json.loads(raw)
        except Exception:
            pass
        finally:
            await r.aclose()
    entry = _LOCAL_LOCKS.get(key)
    if entry and time.monotonic() < entry["exp"]:
        return {"owner": entry["owner"], "acquired_at": entry["acquired_at"]}
    return None


async def publish_live_ingestion_state(domain: str, state: Optional[Dict[str, Any]], ttl_seconds: int = 600) -> None:
    """Publishes live crawl X/Y/Z progress so all 4 Gunicorn workers show identical real-time status."""
    key = f"bergag:live:ingestion:{domain}"
    if state is None:
        _LOCAL_LIVE_STATES.pop(key, None)
        r = await get_redis_client()
        if r is not None:
            try:
                await r.delete(key)
            except Exception:
                pass
            finally:
                await r.aclose()
        return

    _LOCAL_LIVE_STATES[key] = dict(state)
    await set_cached_json(key, state, ttl_seconds=ttl_seconds)


async def get_live_ingestion_state(domain: str) -> Optional[Dict[str, Any]]:
    key = f"bergag:live:ingestion:{domain}"
    cached = await get_cached_json(key)
    if cached is not None:
        return cached
    return _LOCAL_LIVE_STATES.get(key)


async def request_batch_control(
    domain: str,
    batch_id: Optional[str],
    mode: str = "pause",
    requested_by: str = "Admin",
) -> None:
    """Broadcasts an instant pause/abort control signal across web & worker processes."""
    key = f"bergag:control:ingestion:{domain}"
    payload = {
        "domain": domain,
        "batch_id": batch_id,
        "mode": mode,
        "requested_by": requested_by,
        "requested_at": _now_iso(),
    }
    _LOCAL_CONTROLS[domain] = payload
    await set_cached_json(key, payload, ttl_seconds=3600)


async def get_batch_control(domain: str) -> Optional[Dict[str, Any]]:
    key = f"bergag:control:ingestion:{domain}"
    cached = await get_cached_json(key)
    if isinstance(cached, dict):
        return cached
    return _LOCAL_CONTROLS.get(domain)


async def clear_batch_control(domain: str) -> None:
    key = f"bergag:control:ingestion:{domain}"
    _LOCAL_CONTROLS.pop(domain, None)
    r = await get_redis_client()
    if r is not None:
        try:
            await r.delete(key)
        except Exception:
            pass
        finally:
            await r.aclose()


async def register_deferred_job(
    domain: str,
    job_key: str,
    *,
    task_name: str,
    label: str,
    defer_seconds: int = 90,
) -> None:
    """Tracks a scheduled/manual job waiting for an active domain lock."""
    redis_key = f"bergag:pending:ingestion:{domain}"
    current = await get_cached_json(redis_key)
    if not isinstance(current, dict):
        current = dict(_LOCAL_PENDING_JOBS.get(domain) or {})
    entry = {
        "domain": domain,
        "job_key": job_key,
        "task_name": task_name,
        "label": label,
        "queued_at": _now_iso(),
        "retry_in_seconds": defer_seconds,
    }
    current[job_key] = entry
    _LOCAL_PENDING_JOBS[domain] = current
    await set_cached_json(redis_key, current, ttl_seconds=max(300, defer_seconds * 4))


async def unregister_deferred_job(domain: str, job_key: str) -> None:
    redis_key = f"bergag:pending:ingestion:{domain}"
    current = await get_cached_json(redis_key)
    if not isinstance(current, dict):
        current = dict(_LOCAL_PENDING_JOBS.get(domain) or {})
    if job_key in current:
        current.pop(job_key, None)
        _LOCAL_PENDING_JOBS[domain] = current
        await set_cached_json(redis_key, current, ttl_seconds=600)


async def list_deferred_jobs(domains: tuple[str, ...] = ("bdc", "ao", "ao:awards", "awards", "awards:bdc")) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for dom in domains:
        current = await get_cached_json(f"bergag:pending:ingestion:{dom}")
        if not isinstance(current, dict):
            current = _LOCAL_PENDING_JOBS.get(dom) or {}
        for _, entry in current.items():
            if isinstance(entry, dict):
                items.append(entry)
    return items


async def clear_all_deferred_jobs(domains: tuple[str, ...] = ("bdc", "ao", "ao:awards", "awards", "awards:bdc")) -> int:
    """Clears all deferred job entries across Redis and local fallback."""
    cleared = 0
    r = await get_redis_client()
    try:
        for dom in domains:
            if dom in _LOCAL_PENDING_JOBS:
                cleared += len(_LOCAL_PENDING_JOBS.pop(dom, {}) or {})
            if r is not None:
                try:
                    res = await r.delete(f"bergag:pending:ingestion:{dom}")
                    cleared += int(res or 0)
                except Exception:
                    pass
    finally:
        if r is not None:
            await r.aclose()
    return cleared
