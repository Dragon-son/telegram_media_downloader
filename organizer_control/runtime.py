"""Durable Telegram polling/backfill runtime for optional organizer channels.

The runtime never owns or starts the supplied Pyrogram client. Its service
adapter stores only JSON metadata in SQLite; Telegram objects stay in memory.
"""
import asyncio
from concurrent.futures import TimeoutError as FutureTimeoutError
import hashlib
import inspect
import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from .errors import ConflictError, NotFoundError, UnavailableError, ValidationError
from .queue_groups import group_downloads
from .plugin_options import channel_options, aliases, canonical_policy, bounded_options, snapshot_options
from . import routing
from organizer.errors import RuleMatchSkip

# Bound hot-poll enrichment independently of the (potentially very large)
# archive. The status/seq index makes each active lookup bounded; seq handles
# the recent window. No COUNT, JSON predicate, Telegram or full-history scan.
_DOWNLOAD_JOBS_PER_STATUS = 128
_DOWNLOAD_RECENT_JOBS = 256
_DOWNLOAD_JOB_STATUSES = ("queued", "running", "downloading", "organizing")

_LOG = logging.getLogger(__name__)
_UNSET = object()
_MEDIA_TYPES = ("photo", "video", "audio", "document", "voice", "video_note", "animation", "sticker")
_SECRET_WORDS = ("password", "secret", "token", "session", "api_hash", "credential", "authorization", "cookie")


def _json_value(value):
    """Return JSON-safe data without any credential-shaped mapping keys."""
    if isinstance(value, dict):
        return {
            str(key): _json_value(item)
            for key, item in value.items()
            if not any(word in str(key).lower() for word in _SECRET_WORDS)
        }
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if value is None or type(value) in (str, int, float, bool):
        return value
    return str(value)


def _plugin_version(engine, plugin_id):
    plugins = getattr(engine, "plugins", None)
    getter = getattr(plugins, "get", None)
    if callable(getter):
        try:
            result = getter(plugin_id)
            if isinstance(result, dict):
                return result.get("version")
        except Exception:
            return None
    return None


def _safe_policy(channel, catalog=None, *, plugin_options=_UNSET):
    policy = {
        "channel_id": str(channel.get("id", "")),
        "chat_id": channel.get("chat_id"),
        **({"source_reference": channel["source_reference"]} if "source_reference" in channel else {}),
        "enabled": bool(channel.get("enabled", True)),
        "organizer": str(channel.get("organizer") or ""),
        "authors": list(channel.get("authors") or []),
        "output_dir": str(channel.get("output_dir") or ""),
        "download_filter": str(channel.get("download_filter") or ""),
        "media_types": list(channel.get("media_types") or []),
    }
    if policy["organizer"]:
        options = (channel_options(channel, catalog) if plugin_options is _UNSET
                   else bounded_options(plugin_options))
        policy["plugin_options"] = options
        policy.update(aliases(policy["organizer"], options, catalog))
    if channel.get('routing_mode') == 'first_match':
        policy.update(routing.configuration(channel, catalog, frozen=True))
        if channel.get('rule_id'):
            policy['rule_id'] = channel['rule_id']
    return policy


def _job_options(job, catalog=None):
    snapshot = dict(job.get("snapshot") or {})
    snapshot.setdefault("organizer", job.get("plugin_id") or "")
    return snapshot_options(snapshot, catalog)


def _numeric_chat_id(value):
    if type(value) is int or (isinstance(value, str) and re.fullmatch(r"-?\d+", value)):
        return int(value)
    return None


def _binding_key(channel):
    reference = channel.get("source_reference", channel["chat_id"])
    stamp = json.dumps([str(channel["id"]), str(reference)])
    return "chat_binding:" + hashlib.sha256(stamp.encode("utf-8")).hexdigest()


def _with_binding(channel, store):
    """Keep user configuration intact; enrich only this runtime snapshot."""
    channel = dict(channel)
    reference = channel.get("source_reference", channel["chat_id"])
    if _numeric_chat_id(reference) is None and store is not None:
        identity = store.get_state(_binding_key(channel))
        if type(identity) is int:
            channel.update(chat_id=identity, source_reference=reference)
    return channel


class OrganizerRuntimeService:
    """Adapter over ConfigStore, JobStore and OrganizerEngine.

    ``ConfigStore`` and ``JobStore`` remain independent of Telegram. This
    adapter gives the runtime a small, stable interface that a web service can
    also wrap or expose without creating another persistence layer.
    """

    def __init__(self, config_store, job_store, engine):
        self.config_store = config_store
        self.job_store = job_store
        self.engine = engine
        self.packages = getattr(engine, "packages", getattr(config_store, "packages", None))

    def channels(self):
        return self.config_store.channels()

    def get_channel(self, channel_id):
        value = str(channel_id)
        for channel in self.channels():
            if str(channel.get("id")) == value or str(channel.get("chat_id")) == value:
                return channel
        raise NotFoundError("频道不存在")

    def get_channel_by_chat(self, chat_id):
        return self.get_channel(chat_id)

    def get_job(self, job_id):
        return self.job_store.get(job_id)

    def claim(self):
        return self.job_store.claim()

    def update_job(self, job_id, **fields):
        return self.job_store.update(job_id, **fields)

    def retry_job(self, job_id):
        return self.job_store.retry(job_id)

    def persist_jobs_and_cursor(self, cursor_key, records, cursor):
        return self.job_store.persist_jobs_and_cursor(cursor_key, records, cursor)

    def persist_records(self, records):
        result = []
        for record in records:
            result.append(self.job_store.enqueue(**record))
        return result

    def get_cursor(self, cursor_key, default=0):
        return self.job_store.get_cursor(cursor_key, default)

    def set_cursor(self, cursor_key, cursor):
        return self.job_store.set_cursor(cursor_key, cursor)

    def enqueue_backfill(self, channel_id, spec):
        channel = _with_binding(self.get_channel(channel_id), self.job_store)
        self._check_channel(channel)
        if channel.get('routing_mode') == 'first_match':
            channel = routing.freeze(channel, self.engine, self.packages)
        normalized = _validate_backfill_spec(spec)
        plugin_id = str(channel.get("organizer") or "") or None
        snapshot = _safe_policy(channel, self.packages)
        version = _plugin_version(self.engine, plugin_id) if plugin_id else None
        identity = json.dumps(["backfill", channel["id"], normalized, snapshot, plugin_id, version], sort_keys=True)
        dedupe = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return self.job_store.enqueue(
            "backfill", channel_id=channel["id"], payload={"spec": normalized},
            source={"chat_id": channel["chat_id"]}, snapshot=snapshot,
            plugin_id=plugin_id, plugin_version=version,
            dedupe_key=dedupe, step="waiting_connection",
        )

    @staticmethod
    def _check_channel(channel):
        if not channel.get("enabled", True):
            raise ValidationError("频道已停用")


def _validate_backfill_spec(spec):
    if not isinstance(spec, dict):
        raise ValidationError("补采参数必须是对象")
    allowed = {"start_id", "end_id", "limit", "date_start", "date_end"}
    if set(spec) - allowed:
        raise ValidationError("补采参数包含不支持的字段")
    result = {}
    for key in ("start_id", "end_id"):
        value = spec.get(key)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value < 2**63:
                raise ValidationError(key + " 必须是正整数")
            result[key] = value
    limit = spec.get("limit")
    if limit is None:
        limit = 1000 if ("date_start" in spec or "date_end" in spec or len(result) < 2) else result["end_id"] - result["start_id"] + 1
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
        raise ValidationError("limit 必须是 1..10000 的整数")
    result["limit"] = limit
    for key in ("date_start", "date_end"):
        value = spec.get(key)
        if value is not None and value != "":
            if not isinstance(value, str) or len(value) > 64:
                raise ValidationError(key + " 必须是 ISO 日期或时间")
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValidationError(key + " 必须是 ISO 日期或时间") from exc
            result[key] = value
    if not any(key in result for key in ("start_id", "end_id", "date_start", "date_end")):
        raise ValidationError("补采至少指定 start_id、end_id、date_start 或 date_end；仅 limit 无效")
    if result.get("start_id") and result.get("end_id") and result["end_id"] < result["start_id"]:
        raise ValidationError("end_id 不能小于 start_id")
    if result.get("date_start") and result.get("date_end"):
        lower, upper = _parse_datetime(result["date_start"]), _date_end(result["date_end"])
        if lower is None or upper is None or lower > upper:
            raise ValidationError("date_end 不能早于 date_start")
    if result.get("start_id", 1) + limit - 1 >= 2**63:
        raise ValidationError("补采 ID 范围超出 64 位整数")
    return result


class TelegramRuntime:
    """Use a connected user client for bounded polling, backfill and downloads.

    The runtime reports polling, never push updates. The supplied client is
    shared with the legacy downloader and is neither started nor stopped here.
    ``legacy_download(client, message, node)`` must return ``(status, path)``
    or ``{"status": ..., "path": ...}`` and should delegate to the existing
    downloader so its naming and progress callbacks are retained.
    """

    def __init__(self, service, client, legacy_app=None, legacy_download=None,
                 *, legacy_process=None, poll_interval=30, batch_size=100, max_poll_ids=1000):
        self.service = service
        self.client = client
        self.legacy_app = legacy_app
        self.legacy_download = legacy_download
        self.legacy_process = legacy_process
        self.poll_interval = max(1, int(poll_interval))
        self.batch_size = min(100, max(1, int(batch_size)))
        self.max_poll_ids = max(self.batch_size, int(max_poll_ids))
        self._running = False
        self._accepting = True
        self._worker_tasks = []
        self._poll_task = None
        self._job_tasks = {}
        self._job_watchers = {}
        self._cancel_requested = set()
        self._wake = asyncio.Event()
        self._loop = None
        self._mode = "offline" if client is None else "disconnected"
        self._last_error = None
        self._claim_retrying = False
        self.packages = getattr(service, "packages", getattr(getattr(service, "engine", None), "packages", None))

    @property
    def running(self):
        return self.status()["running"]

    def _connected(self):
        return bool(self.client is not None and getattr(self.client, "is_connected", False))

    def _download_worker_count(self):
        """Use the downloader's task limit for durable queue consumers too."""
        value = getattr(self.legacy_app, "max_download_task", 1)
        try:
            return min(128, max(1, int(value)))
        except (TypeError, ValueError):
            return 1

    def status(self):
        connected = self._connected()
        worker_alive = any(not task.done() for task in self._worker_tasks)
        poller_alive = self._poll_task is not None and not self._poll_task.done()
        running = bool(self._running and connected and worker_alive and poller_alive)
        if self.client is None:
            mode = "offline"
        elif not connected:
            mode = "disconnected"
        elif running:
            mode = "recovering" if self._claim_retrying else "polling"
        elif self._running:
            mode = "degraded"
        else:
            mode = "connected-idle"
        return {
            "connected": connected,
            "mode": mode,
            "running": running,
            "worker_alive": worker_alive,
            "poller_alive": poller_alive,
            "consuming": bool(self._running and connected and worker_alive and not self._claim_retrying),
            "listening": bool(self._running and connected and poller_alive),
            "updates_enabled": False,
            "source": "bounded_polling" if self._running and connected and poller_alive else None,
            "poll_interval": self.poll_interval,
            "last_error": self._last_error,
            "download_state": self._download_state_name(),
        }

    async def start(self):
        """Start workers only when the externally-owned client is connected."""
        self._loop = asyncio.get_running_loop()
        self._accepting = True
        if not self._connected():
            self._mode = "offline" if self.client is None else "disconnected"
            return self.status()
        was_running = self._running
        self._running = True
        store = self._job_store()
        if store is not None and not was_running:
            desired = store.get_state("download_state", "continue")
            if desired in ("pause", "continue"):
                self.set_download_state(desired, persist=False)
        self._worker_tasks = [task for task in self._worker_tasks if not task.done()]
        # No await between the health check and worker creation, so concurrent
        # start calls cannot exceed the configured durable queue consumer count.
        desired_workers = self._download_worker_count()
        if len(self._worker_tasks) < desired_workers:
            self._claim_retrying = False
            for index in range(len(self._worker_tasks), desired_workers):
                task = asyncio.create_task(
                    self._worker_loop(), name="organizer-runtime-worker-{}".format(index + 1)
                )
                task.add_done_callback(self._runtime_task_done)
                self._worker_tasks.append(task)
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_loop(), name="organizer-runtime-poller")
            self._poll_task.add_done_callback(self._runtime_task_done)
        self._mode = "polling"
        self.wake()
        return self.status()

    def _runtime_task_done(self, task):
        if task.cancelled():
            if self._running:
                self._last_error = "CancelledError"
        else:
            error = task.exception()
            if error is not None:
                self._last_error = type(error).__name__

    def wake(self):
        """Thread-safe wake after a synchronous HTTP service commits durable work."""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._wake.set)
                return
            except RuntimeError:
                pass
        self._wake.set()


    async def poll_once(self):
        """Run one bounded listener poll (also used by deterministic tests)."""
        if not self._connected():
            return False
        processed = False
        for channel in self._channels():
            if channel.get("enabled", True) and channel.get("listen"):
                try:
                    await self._poll_source(channel)
                    processed = True
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._last_error = type(exc).__name__
                    _LOG.warning("Organizer bounded poll failed (%s)", type(exc).__name__)
        return processed

    async def stop(self):
        """Stop accepting runtime work without stopping the shared Telegram client."""
        self._accepting = False
        self._running = False
        tasks = list(self._worker_tasks)
        if self._poll_task:
            tasks.append(self._poll_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._worker_tasks = []
        self._poll_task = None
        self._wake.clear()
        return self.status()

    async def enqueue_backfill(self, channel_id, spec):
        """Persist a bounded ID-range backfill, including while offline."""
        callback = getattr(self.service, "enqueue_backfill", None) or getattr(self.service, "backfill", None)
        if not callable(callback):
            raise UnavailableError("Organizer service does not support durable backfill")
        job = callback(channel_id, _validate_backfill_spec(spec))
        if inspect.isawaitable(job):
            job = await job
        self.wake()
        return job

    async def retry_job(self, job_id):
        callback = getattr(self.service, "retry_job", None) or getattr(self.service, "retry", None)
        if not callable(callback):
            raise UnavailableError("Organizer service does not support job retry")
        job = callback(job_id)
        if inspect.isawaitable(job):
            job = await job
        payload = job.get("payload") or {}
        if payload.get("stage") == "organizing" and payload.get("media_paths"):
            job = await self._update_job(job["id"], step="retry_organizing")
        self.wake()
        return job

    async def submit_message(self, chat_id, message, *, source="external"):
        """Persist one incoming source after complete album parsing/filtering.

        The caller may use this to bridge a legacy hook. The bounded poller is
        still the cursor authority; inserting the same post through polling is
        harmless because both paths use JobStore's source dedupe key.
        """
        if not self._accepting:
            raise UnavailableError("Telegram organizer runtime is not accepting work")
        try:
            channel = self._find_channel(chat_id)
        except NotFoundError:
            # A legacy hook supplies Chat.id, not the editable username. On the
            # first ingress no durable mapping may exist yet: resolve, never
            # infer identity from the incoming message's mutable username.
            channel = None
            for candidate in self._channels():
                if (not candidate.get("enabled", True) or not candidate.get("organizer")
                        or _numeric_chat_id(candidate.get("chat_id")) is not None):
                    continue
                try:
                    bound = await self._resolve_channel(candidate)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Discovery must not couple unrelated sources or log secrets.
                    _LOG.warning("Organizer ingress candidate resolution failed (%s)", type(exc).__name__)
                    continue
                if str(bound["chat_id"]) == str(chat_id):
                    channel = bound
                    break
            if channel is None:
                raise NotFoundError("频道不存在")
        channel = await self._resolve_channel(channel)
        if not channel.get("enabled", True) or not channel.get("organizer"):
            return None
        record = await self._safe_message_record(channel, message)
        self._current_channel(channel)
        if source == "edit_poll":
            current = self._find_channel(channel["id"])
            if (not current.get("enabled", True) or not current.get("listen")
                    or (record.get("status") == "queued"
                        and record["payload"].get("stage") != "metadata_refresh")):
                return None
        result = await self._persist_records([record])
        self.wake()
        return result[0] if result else None

    def request_cancel(self, job_id):
        """Wake only the tracked child operation for one durable job.

        This method is safe for a synchronous HTTP thread.  Persisted status is
        still authoritative; the in-memory signal only reduces cancellation
        latency and cannot cancel the worker or poller task.
        """
        identifier = str(job_id)
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._signal_cancel, identifier)
                return True
            except RuntimeError:
                pass
        self._cancel_requested.add(identifier)
        self._signal_cancel(identifier)
        return True

    def _signal_cancel(self, job_id):
        identifier = str(job_id)
        self._cancel_requested.add(identifier)
        task = self._job_tasks.get(identifier)
        if task is not None and not task.done():
            task.cancel()

    def _job_status(self, job_id):
        try:
            store = self._job_store()
            if store is not None:
                return store.get(job_id).get("status")
            getter = getattr(self.service, "get_job", None)
            if callable(getter):
                value = getter(job_id)
                return value.get("status") if isinstance(value, dict) else None
        except (NotFoundError, sqlite3.Error):
            return None
        return None

    async def _drain_child(self, task):
        """Drain a child despite repeated outer cancellation signals."""
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        try:
            task.result()
        except BaseException:
            pass

    async def _watch_job_cancel(self, job_id, task):
        """Poll durable intent so direct store writers also stop the child."""
        identifier = str(job_id)
        while not task.done():
            if self._job_status(identifier) == "cancelling":
                self._cancel_requested.add(identifier)
                task.cancel()
                return
            await asyncio.sleep(0.05)

    async def _finish_cancel(self, job_id):
        callback = getattr(self.service, "finish_cancel", None)
        if callable(callback):
            result = callback(job_id)
        else:
            store = self._job_store()
            if store is None:
                raise UnavailableError("Organizer service does not support cancellation")
            result = store.finish_cancel(job_id)
        return await result if inspect.isawaitable(result) else result

    def _cleanup_transfer(self, job):
        """Remove only this job's live callback rows; never delete files."""
        payload = job.get("payload") or {}
        message = payload.get("message") or {}
        chat_id = message.get("chat_id")
        if chat_id is None:
            chat_id = (job.get("source") or {}).get("chat_id")
        ids = {str(value) for value in payload.get("media_message_ids", [])}
        if message.get("message_id") is not None:
            ids.add(str(message["message_id"]))
        if chat_id is None or not ids:
            return
        try:
            from module.download_stat import get_download_result
            raw = get_download_result()
            for key in list(raw):
                if str(key) != str(chat_id):
                    continue
                bucket = raw.get(key)
                if isinstance(bucket, dict):
                    for message_id in list(bucket):
                        if str(message_id) in ids:
                            bucket.pop(message_id, None)
        except Exception:
            _LOG.debug("Unable to clear cancelled transfer snapshot", exc_info=True)

    async def _execute_claimed_job(self, job):
        try:
            if job.get("kind") == "backfill":
                await self._process_backfill(job)
            elif job.get("kind") == "telegram_message":
                await self._process_message_job(job)
            elif job.get("kind") == "legacy_message":
                await self._process_legacy_message_job(job)
            else:
                await self._update_job(job["id"], status="failed", step="unsupported_job", error="不支持的任务类型")
        except asyncio.CancelledError:
            raise
        except _PolicySkip as exc:
            await self._update_job(job["id"], status="skipped", step="policy_skipped", error=None,
                                   result={"reason": "source_changed" if isinstance(exc, _SourceChanged) else "current_channel_policy_rejected"})
        except Exception as exc:
            await self._update_job(
                job["id"], status="failed", step=("organizing_failed" if (job.get("payload") or {}).get("stage") == "organizing" else "runtime_failed"),
                error="{}: 任务处理失败".format(type(exc).__name__),
            )
            self._last_error = type(exc).__name__

    async def _run_claimed_job(self, job):
        identifier = str(job["id"])
        operation = asyncio.create_task(self._execute_claimed_job(job), name="organizer-job-" + identifier)
        watcher = asyncio.create_task(self._watch_job_cancel(identifier, operation), name="organizer-cancel-watch-" + identifier)
        self._job_tasks[identifier] = operation
        self._job_watchers[identifier] = watcher
        try:
            try:
                await asyncio.shield(operation)
            except asyncio.CancelledError:
                requested = (identifier in self._cancel_requested
                             or self._job_status(identifier) in ("cancelling", "cancelled"))
                operation.cancel()
                await self._drain_child(operation)
                # A durable request can arrive while the cancelled operation drains.
                requested = (requested or identifier in self._cancel_requested
                             or self._job_status(identifier) in ("cancelling", "cancelled"))
                if requested:
                    self._cleanup_transfer(job)
                    await self._finish_cancel(identifier)
                    return True
                try:
                    await self._update_job(identifier, status="interrupted", step="interrupted",
                                           error="运行时停止，任务未完成；可安全重试")
                except asyncio.CancelledError:
                    # The update and cancel request serialize in the store. If
                    # cancellation won after the recheck, finalize that intent.
                    if self._job_status(identifier) not in ("cancelling", "cancelled"):
                        raise
                    self._cleanup_transfer(job)
                    await self._finish_cancel(identifier)
                    return True
                raise
            if self._job_status(identifier) == "cancelling" or identifier in self._cancel_requested:
                self._cleanup_transfer(job)
                await self._finish_cancel(identifier)
            return True
        finally:
            if not watcher.done():
                watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            self._job_tasks.pop(identifier, None)
            self._job_watchers.pop(identifier, None)
            self._cancel_requested.discard(identifier)

    async def process_pending_once(self):
        """Claim one job and supervise its child operation independently."""
        self._loop = asyncio.get_running_loop()
        if not self._connected():
            return False
        try:
            callback = getattr(self.service, "claim", None)
            if callable(callback):
                job = callback()
                if inspect.isawaitable(job):
                    job = await job
            else:
                store = self._job_store()
                if store is None:
                    raise UnavailableError("Organizer service does not support job claims")
                job = store.claim()
        except sqlite3.Error as exc:
            self._last_error = type(exc).__name__
            if (getattr(exc, "sqlite_errorcode", 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise _ClaimRetry from None
            raise
        if not job:
            return False
        return await self._run_claimed_job(job)

    def downloads(self):
        """Expose real legacy progress plus bounded durable message context.

        ``downloads`` keeps the original flat contract. Only message_groups
        uses nullable byte progress and complete durable media manifests.
        Neither this read nor its candidate query touches the Telegram client.
        """
        downloads, transfers, speed = [], [], 0
        try:
            from module.download_stat import get_download_result, get_total_download_speed
            raw = get_download_result()
            # Legacy callbacks may update their global dictionaries concurrently.
            for chat_id, messages in list(raw.items()):
                for message_id, value in list(messages.items()):
                    value = dict(value)
                    total = value.get("total_size", 0) or 0
                    done = value.get("down_byte", 0) or 0
                    row = {
                        "chat": str(chat_id), "id": str(message_id),
                        "filename": os.path.basename(str(value.get("file_name", ""))),
                        "save_path": str(value.get("file_name", "")),
                        "total_size": total, "downloaded": done,
                        "download_progress": round(done / total * 100, 1) if total else 0,
                        "download_speed": value.get("download_speed", 0) or 0,
                    }
                    downloads.append(row)
                    # Do not carry the compatibility view's synthetic zeroes
                    # into the nullable, evidence-based grouped representation.
                    transfers.append({**row, "total_size": value.get("total_size"),
                                      "downloaded": value.get("down_byte"),
                                      "status": value.get("status")})
            speed = get_total_download_speed()
        except Exception:
            _LOG.debug("Legacy transfer snapshot unavailable", exc_info=True)
        jobs, context = self._download_group_jobs()
        try:
            groups = group_downloads(transfers, jobs)
        except Exception as exc:
            # Durable enrichment must never hide real legacy transfers.
            _LOG.warning("Download grouping context unavailable (%s)", type(exc).__name__)
            groups = group_downloads(transfers, [])
            context["error"] = type(exc).__name__
        return {"downloads": downloads, "message_groups": groups,
                "message_groups_context": context, "download_speed": speed,
                "download_state": self._download_state_name()}

    def _download_group_jobs(self):
        """Read at most 768 candidates with indexed LIMITs, never all history.

        Include 128 newest per active status plus the 256 most recent jobs,
        so long-running transfers survive a busy completed-history window.
        One extra row per query detects a capped window without a COUNT scan.
        Outside this bounded context transfers safely fall back to (chat,id).
        Read-only SQLite also prevents accidental recovery/state writes.
        """
        maximum = _DOWNLOAD_RECENT_JOBS + len(_DOWNLOAD_JOB_STATUSES) * _DOWNLOAD_JOBS_PER_STATUS
        context = {"candidate_limit": maximum, "candidate_count": 0,
                   "truncated": False, "source": "bounded_persistent_jobs"}
        store = self._job_store()
        path = getattr(store, "path", None) if store is not None else None
        if path is None or not callable(getattr(store, "_row", None)):
            context["source"] = "legacy_only"
            return [], context
        try:
            uri = Path(path).absolute().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only=ON")
                # A single read snapshot keeps media paths and job revisions
                # coherent, without writer locks or control-state changes.
                conn.execute("BEGIN")
                rows_by_id = {}
                for status in _DOWNLOAD_JOB_STATUSES:
                    if status == "organizing":
                        # Reserve one indexed bounded query for cancellation
                        # intent as well as jobs at the publication boundary.
                        rows = conn.execute(
                            "SELECT * FROM jobs WHERE status IN (?,?) "
                            "ORDER BY CASE WHEN status='cancelling' THEN 0 ELSE 1 END,seq DESC LIMIT ?",
                            ("organizing", "cancelling", _DOWNLOAD_JOBS_PER_STATUS + 1),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT * FROM jobs WHERE status=? ORDER BY seq DESC LIMIT ?",
                            (status, _DOWNLOAD_JOBS_PER_STATUS + 1),
                        ).fetchall()
                    context["truncated"] |= len(rows) > _DOWNLOAD_JOBS_PER_STATUS
                    rows_by_id.update((row["id"], row) for row in rows[:_DOWNLOAD_JOBS_PER_STATUS])
                rows = conn.execute("SELECT * FROM jobs ORDER BY seq DESC LIMIT ?",
                                    (_DOWNLOAD_RECENT_JOBS + 1,)).fetchall()
                context["truncated"] |= len(rows) > _DOWNLOAD_RECENT_JOBS
                rows_by_id.update((row["id"], row) for row in rows[:_DOWNLOAD_RECENT_JOBS])
                candidates = sorted(rows_by_id.values(), key=lambda row: row["seq"], reverse=True)
                jobs = [store._row(row) for row in candidates]
            context["candidate_count"] = len(jobs)
            return jobs, context
        except Exception as exc:
            context.update(error=type(exc).__name__, source="legacy_only")
            return [], context

    def set_download_state(self, state, *, persist=True):
        if state not in ("pause", "continue"):
            raise ValidationError("download state 必须是 pause 或 continue")
        try:
            from module.download_stat import DownloadState, set_download_state
            set_download_state(DownloadState.StopDownload if state == "pause" else DownloadState.Downloading)
        except ImportError:
            if self.legacy_app is not None:
                self.legacy_app.download_state = state
        if persist:
            store = self._job_store()
            if store is not None:
                store.set_state("download_state", state)
        return state

    def _download_state_name(self):
        try:
            from module.download_stat import DownloadState, get_download_state
            return "pause" if get_download_state() is DownloadState.StopDownload else "continue"
        except ImportError:
            return getattr(self.legacy_app, "download_state", "continue")

    async def _worker_loop(self):
        delay = 0.1
        while self._running and self._connected():
            try:
                worked = await self.process_pending_once()
            except _ClaimRetry:
                self._claim_retrying = True
                await asyncio.sleep(delay)  # stop/cancel interrupts backoff
                delay = min(5.0, delay * 2)
                continue
            self._claim_retrying = False
            delay = 0.1
            if not worked:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass

    async def _poll_loop(self):
        while self._running and self._connected():
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = type(exc).__name__
                _LOG.warning("Organizer bounded poll failed (%s)", type(exc).__name__)
            try:
                await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                raise

    async def _poll_source(self, channel):
        # A forward-history failure must not starve known archives (or vice versa).
        for poll in (self._poll_channel, self._poll_archived_edits):
            try:
                self._current_channel(channel)
                await poll(channel)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = type(exc).__name__
                _LOG.warning("Organizer source poll failed (%s)", type(exc).__name__)

    async def _poll_archived_edits(self, channel):
        channel = await self._resolve_channel(channel)
        store = self._job_store()
        if (store is None or not channel.get("enabled", True)
                or not channel.get("listen") or not channel.get("organizer")):
            return
        key = "edit_poll:" + self._source_cursor_key(channel)
        position = store.get_state(key, 0)
        # Stable first-archive sequence, not an offset in a moving job list.
        # Latest includes pending/skipped/failed revisions, so an old completed
        # job cannot cause repeated submission of an already observed edit.
        query = """
            WITH sources AS (
                SELECT MIN(CASE WHEN status='completed'
                           AND json_array_length(result, '$.items') > 0
                           AND json_extract(snapshot, '$.output_dir') = ?
                           THEN seq END) AS position, MAX(seq) AS latest
                FROM jobs WHERE kind='telegram_message' AND channel_id=?
                    AND plugin_id=? AND CAST(json_extract(source, '$.chat_id') AS TEXT)=?
                GROUP BY json_extract(source, '$.media_group_id'),
                    CASE WHEN json_extract(source, '$.media_group_id') IS NULL
                         THEN json_extract(source, '$.message_id') END
            )
            SELECT jobs.*, sources.position AS edit_position FROM sources
                JOIN jobs ON jobs.seq=sources.latest
            WHERE sources.position > ? ORDER BY sources.position LIMIT ?
        """
        params = (str(channel.get("output_dir") or ""), str(channel["id"]),
                  str(channel["organizer"]), str(channel["chat_id"]))
        with store._connection() as conn:
            rows = conn.execute(query, (*params, position, self.batch_size)).fetchall()
            if not rows and position:
                rows = conn.execute(query, (*params, 0, self.batch_size)).fetchall()
            candidates = [(row["edit_position"], store._row(row)) for row in rows]
        for position, job in candidates:
            current = self._find_channel(channel["id"])
            if (not current.get("enabled", True) or not current.get("listen")
                    or _normalized_plugin(current) != _normalized_plugin(channel)
                    or str(current.get("chat_id")) != str(channel["chat_id"])):
                return
            try:
                previous = (job.get("payload") or {}).get("message") or {}
                seed = await self._get_messages(channel["chat_id"], [int(previous["message_id"])])
                self._current_channel(channel)
                if not seed:
                    continue  # Deleted/invisible sources never delete archives.
                group = await self._complete_group(channel["chat_id"], seed[0])
                self._current_channel(channel)
                latest = _serialize_group(group, channel["chat_id"])
                if (latest["message_id"] != previous.get("message_id")
                        or latest.get("media_group_id") != previous.get("media_group_id")
                        or latest["message_ids"] != previous.get("message_ids")):
                    raise UnavailableError("Telegram source identity changed")
                if latest["caption"] != previous.get("caption", ""):
                    await self.submit_message(channel["id"], group[0], source="edit_poll")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = type(exc).__name__
                _LOG.warning("Organizer archive edit check failed (%s)", type(exc).__name__)
            finally:
                store.set_state(key, position)

    async def _poll_channel(self, channel):
        channel = await self._resolve_channel(channel)
        latest = await self._latest_message(channel["chat_id"])
        channel = self._current_channel(channel)
        if not channel.get("enabled", True) or not channel.get("listen"):
            return
        cursor_key = self._source_cursor_key(channel)
        if latest is None:
            # A successful empty history establishes an edge too. Zero must
            # remain distinct from a channel that has never been polled.
            if await self._get_cursor(cursor_key, None) is None:
                self._current_channel(channel)
                await self._set_cursor(cursor_key, 0)
                await self._mirror_cursor(channel, 0)
            return
        self._assert_message_chat(channel["chat_id"], [latest])
        latest_id = int(getattr(latest, "id", 0) or 0)
        if latest_id <= 0:
            return
        cursor = await self._get_cursor(cursor_key, None)
        self._current_channel(channel)
        if cursor is None:
            # A listen-only channel starts at the current edge; it does not
            # silently perform a historical scan on application startup.
            await self._set_cursor(cursor_key, latest_id)
            await self._mirror_cursor(channel, latest_id)
            return
        if latest_id <= int(cursor):
            return
        stop = min(latest_id, int(cursor) + self.max_poll_ids)
        await self._scan_id_range(channel, int(cursor) + 1, stop, cursor_key)
        await self._mirror_cursor(channel, stop)

    @staticmethod
    def _source_cursor_key(channel):
        # The key is a persistent source stamp/initialization marker, including
        # cursor=0. Never import an unstamped legacy cursor of unknown ownership.
        stamp = [str(channel["id"]), str(channel["chat_id"])]
        if "source_reference" in channel:
            stamp.append(str(channel["source_reference"]))
        source = json.dumps(stamp)
        return "source:" + hashlib.sha256(source.encode("utf-8")).hexdigest()

    async def _mirror_cursor(self, channel, cursor):
        self._current_channel(channel)
        # Backward-compatible monotonic diagnostic aggregate. It is NEVER read
        # as the authoritative cursor for a source and cannot rewind any source.
        await self._set_cursor(str(channel["id"]), cursor)

    async def _latest_message(self, chat_id):
        iterator = self.client.get_chat_history(chat_id, limit=1)
        if hasattr(iterator, "__aiter__"):
            async for message in iterator:
                return message
            return None
        result = await iterator if inspect.isawaitable(iterator) else iterator
        if isinstance(result, (list, tuple)):
            return result[0] if result else None
        return result

    async def _process_backfill(self, job):
        channel = self._find_channel(job.get("channel_id"))
        self._assert_current_channel(channel, job)
        channel = await self._resolve_channel(channel, job)
        payload = job.get("payload") or {}
        plugin_options = _job_options(job, self.packages)
        routing_policy = job.get('snapshot') or {}
        if routing_policy.get('routing_mode') == 'first_match':
            routing_policy = routing.freeze(routing_policy, self.service.engine, self.packages, latest=True)
            versions = {rule['plugin_id']: rule['plugin_version'] for rule in routing_policy['organizer_rules']}
            version = versions.get(job.get('plugin_id'))
        else:
            version = _plugin_version(getattr(self.service, 'engine', None), job.get('plugin_id')) if job.get('plugin_id') else None
        if version is not None:
            job = dict(job, plugin_version=version)
            await self._update_job(job['id'], plugin_version=version)
        raw_spec = payload.get("spec")
        if not isinstance(raw_spec, dict):
            raw_spec = {key: payload[key] for key in ("start_id", "end_id", "limit", "date_start", "date_end") if key in payload}
        spec = _validate_backfill_spec(raw_spec)
        resolved = payload.get("resolved_range")
        if isinstance(resolved, dict) and resolved.get("start_id") and resolved.get("end_id"):
            start, stop = int(resolved["start_id"]), int(resolved["end_id"])
        else:
            resolved = await self._resolve_backfill_range(channel["chat_id"], spec, channel)
            self._assert_current_channel(self._find_channel(channel["id"]), job)
            if resolved is None:
                await self._update_job(job["id"], status="completed", step="backfill_completed", progress=100,
                                       result={"resolved_range": None, "sources": 0})
                return
            start, stop = resolved["start_id"], resolved["end_id"]
            payload = {**payload, "resolved_range": resolved}
            await self._update_job(job["id"], status="running", step="backfill_range_resolved", progress=0,
                                   payload=payload)
        cursor_key = "backfill:" + str(job["id"])
        cursor = await self._get_cursor(cursor_key, start - 1)
        self._assert_current_channel(self._find_channel(channel["id"]), job)
        if cursor < start - 1:
            cursor = start - 1
            await self._set_cursor(cursor_key, cursor)
        while cursor < stop:
            current = self._find_channel(job.get("channel_id"))
            self._assert_current_channel(current, job)
            page_end = min(stop, cursor + self.batch_size)
            await self._scan_id_range(
                current, cursor + 1, page_end, cursor_key,
                date_start=spec.get("date_start"), date_end=spec.get("date_end"),
                expected_plugin_id=job.get("plugin_id"), plugin_version=version,
                plugin_options=plugin_options,
                routing_policy=routing_policy,
            )
            self._assert_current_channel(self._find_channel(channel["id"]), job)
            cursor = page_end
            progress = (cursor - start + 1) * 100.0 / max(1, stop - start + 1)
            await self._update_job(job["id"], status="running", step="backfill_scanned", progress=min(99.9, progress))
        self._assert_current_channel(self._find_channel(channel["id"]), job)
        await self._update_job(job["id"], status="completed", step="backfill_completed", progress=100,
                               result={"resolved_range": resolved, "sources": cursor - start + 1})

    async def _resolve_backfill_range(self, chat_id, spec, channel=None):
        start, end, limit = spec.get("start_id"), spec.get("end_id"), spec["limit"]
        if start is not None and end is not None:
            return {"start_id": start, "end_id": min(end, start + limit - 1)}
        if start is not None:
            return {"start_id": start, "end_id": start + limit - 1}
        if end is not None:
            return {"start_id": max(1, end - limit + 1), "end_id": end}
        history = await self._history_window(chat_id, limit, spec.get("date_start"), spec.get("date_end"), channel)
        selected = [message for message in history if _date_matches(
            _message_date(message), spec.get("date_start"), spec.get("date_end"))]
        if not selected:
            return None
        start = min(int(message.id) for message in selected)
        end = max(int(message.id) for message in selected)
        if end - start + 1 > limit:
            raise ValidationError("日期候选消息 ID 跨度超过 limit，请指定有界 ID 范围")
        return {"start_id": start, "end_id": end}

    async def _history_window(self, chat_id, maximum, date_start=None, date_end=None, channel=None):
        """Resolve a date-only request with bounded, strictly descending history pages."""
        collected, offset_id, last_id = [], 0, None
        exhausted = False
        boundary = False
        while len(collected) < maximum:
            if channel is not None:
                self._current_channel(channel)
            request_limit = min(self.batch_size, maximum - len(collected))
            getter = getattr(self.client, "get_chat_history", None)
            if not callable(getter):
                raise UnavailableError("客户端不支持有界 get_chat_history")
            result = getter(chat_id, limit=request_limit, offset_id=offset_id)
            checkpoint = (lambda: self._current_channel(channel)) if channel is not None else None
            batch = await _collect_async(result, maximum=request_limit, checkpoint=checkpoint)
            if channel is not None:
                self._current_channel(channel)
            self._assert_message_chat(chat_id, batch)
            if not batch:
                exhausted = True
                break
            previous = last_id
            for message in batch:
                message_id = int(getattr(message, "id", 0) or 0)
                if message_id <= 0 or (previous is not None and message_id >= previous):
                    raise UnavailableError("Telegram history 未严格单调向旧消息推进")
                collected.append(message)
                previous = message_id
                if len(collected) >= maximum:
                    break
            last_id = previous
            offset_id = last_id
            oldest_time = _parse_datetime(_message_date(collected[-1]))
            lower_time = _parse_datetime(date_start) if date_start else None
            if lower_time and oldest_time and oldest_time < lower_time:
                boundary = True
                break
            if not batch:
                exhausted = True
                break
        if date_start and not (boundary or exhausted) and len(collected) >= maximum:
            raise ValidationError("日期范围早于有界 limit，请指定 start_id/end_id 或增大 limit")
        if date_end and not date_start and len(collected) >= maximum and collected:
            oldest_time = _parse_datetime(_message_date(collected[-1]))
            upper_time = _date_end(date_end)
            if oldest_time and upper_time and oldest_time > upper_time:
                raise ValidationError("date_end 超出有界 limit，请指定 ID 范围或增大 limit")
        return collected

    async def _scan_id_range(self, channel, start_id, end_id, cursor_key, *, date_start=None, date_end=None,
                             expected_plugin_id=_UNSET, plugin_version=_UNSET, plugin_options=_UNSET, routing_policy=None):
        if _numeric_chat_id(channel["chat_id"]) is None:
            channel = await self._resolve_channel(channel)
        cursor = start_id - 1
        while cursor < end_id:
            self._current_channel(channel)
            page_end = min(end_id, cursor + self.batch_size)
            ids = list(range(cursor + 1, page_end + 1))
            messages = await self._get_messages(channel["chat_id"], ids)
            self._current_channel(channel)
            by_id = {int(getattr(message, "id", 0)): message for message in messages
                     if message is not None and not getattr(message, "empty", False)
                     and cursor < int(getattr(message, "id", 0)) <= page_end}
            records = []
            seen = set()
            for message_id in sorted(by_id):
                message = by_id[message_id]
                group_id = getattr(message, "media_group_id", None)
                identity = ("group", str(group_id)) if group_id else ("message", str(message_id))
                if identity in seen:
                    continue
                seen.add(identity)
                current = self._current_channel(channel)
                if not current.get("enabled", True):
                    raise _PolicySkip("频道已停用")
                if str(cursor_key) in (str(current["id"]), self._source_cursor_key(channel)) and not current.get("listen"):
                    raise _PolicySkip("频道监听已停用")
                if ((routing_policy or {}).get('routing_mode') != 'first_match'
                        and expected_plugin_id is not _UNSET and _normalized_plugin(current) != (expected_plugin_id or None)):
                    raise _PolicySkip("频道整理插件已变更")
                if current.get("organizer"):
                    candidate = dict(current)
                    if routing_policy is not None:
                        candidate.update({key: routing_policy[key] for key in
                                          ('routing_mode', 'organizer_rules', 'organizer', 'authors', 'plugin_options',
                                           'download_filter', 'media_types', 'output_dir') if key in routing_policy})
                    records.append(await self._safe_message_record(
                        candidate, message, date_start=date_start, date_end=date_end,
                        plugin_version=plugin_version, plugin_options=plugin_options))
                else:
                    records.append(await self._safe_legacy_record(
                        current, message, date_start=date_start, date_end=date_end))
            # SQLite commits every durable source record and its monotonic cursor
            # together. An empty page advances only the explicitly scanned ID range.
            self._current_channel(channel)
            await self._persist_jobs_and_cursor(cursor_key, records, page_end)
            self._current_channel(channel)
            cursor = page_end
            self.wake()

    async def _safe_message_record(self, channel, message, *, date_start=None, date_end=None,
                                   plugin_version=_UNSET, plugin_options=_UNSET):
        if (channel.get('routing_mode') == 'first_match'
                or channel.get('organizer_rules') and channel['organizer_rules'][0].get('enabled') is False):
            return await self._routed_message_record(channel, message, date_start=date_start, date_end=date_end)
        # Freeze once before parsing. The failure path must retain the same
        # options/version even if a channel edit happens during engine work.
        plugin_options = (channel_options(channel, self.packages) if plugin_options is _UNSET
                          else bounded_options(plugin_options))
        if plugin_version is _UNSET:
            plugin_version = _plugin_version(getattr(self.service, "engine", None), _normalized_plugin(channel))
        try:
            record = await self._message_record(channel, message, date_start=date_start, date_end=date_end,
                                                plugin_version=plugin_version, plugin_options=plugin_options)
        except RuleMatchSkip as exc:
            group = await self._complete_group(channel['chat_id'], message)
            payload = _serialize_group(group, channel['chat_id'])
            record = dict(kind='telegram_message', channel_id=channel['id'],
                          payload=dict(stage='skipped', message=payload, decision=exc.decision,
                                       media_message_ids=[int(item['id']) for item in payload['media']]),
                          source={key: payload.get(key) for key in ('chat_id', 'message_id', 'media_group_id')},
                          snapshot=_safe_policy(channel, self.packages, plugin_options=plugin_options),
                          plugin_id=channel['organizer'], plugin_version=plugin_version,
                          status='skipped', step='rule_' + exc.status)
        except (UnavailableError, _PolicySkip):
            # Especially, never fall back to a partial album if get_media_group fails.
            raise
        except Exception:
            # Parsing/filter failures are durable and visible before the cursor advances.
            self._current_channel(channel)
            group = await self._complete_group(channel["chat_id"], message)
            channel = self._current_channel(channel)
            payload = _serialize_group(group, channel["chat_id"])
            source = {"chat_id": payload["chat_id"], "chat_title": payload.get("chat_title", ""),
                      "message_id": payload["message_id"], "media_group_id": payload.get("media_group_id")}
            plugin_id = str(channel.get("organizer") or "")
            version = plugin_version
            snapshot = _safe_policy(channel, self.packages, plugin_options=plugin_options)
            record = {
                "kind": "telegram_message", "channel_id": channel["id"],
                "payload": {"stage": "download", "parse_failed": True, "message": payload,
                            "media_message_ids": [int(item["id"]) for item in payload["media"]]},
                "source": source, "snapshot": snapshot, "plugin_id": plugin_id,
                "plugin_version": version, "status": "failed", "step": "parse_failed",
            }

        return self._source_revision(record)

    async def _routed_message_record(self, channel, message, *, date_start=None, date_end=None):
        # Freeze all versions/options before awaiting metadata or a worker.
        frozen = routing.freeze(channel, self.service.engine, self.packages)
        group = await self._complete_group(channel['chat_id'], message)
        current = self._current_channel(frozen)
        payload = _serialize_group(group, channel['chat_id'])
        snapshot = _safe_policy(frozen, self.packages)
        record = dict(kind='telegram_message', channel_id=channel['id'],
                      source={key: payload.get(key) for key in ('chat_id', 'chat_title', 'message_id', 'media_group_id')},
                      snapshot=snapshot, plugin_id=None, plugin_version=None,
                      payload=dict(stage='download', message=payload,
                                   media_message_ids=[int(entry['id']) for entry in payload['media']]),
                      status='queued', step='waiting_connection')
        try:
            if not _date_matches(payload.get('date'), date_start, date_end):
                decision = dict(status='filtered', reason='date_filtered', trace=[])
            elif not payload['media'] and not (self.legacy_app is not None and getattr(self.legacy_app, 'enable_download_txt', False) and payload.get('caption')):
                decision = dict(status='filtered', reason='no_supported_media', trace=[])
            elif not self._download_filter_accepts(frozen, payload) or not self._download_filter_accepts(current, payload):
                decision = dict(status='filtered', reason='download_filter', trace=[])
            else:
                decision = await self._call_engine('_routing_select', frozen, payload)
            record['payload']['decision'] = decision
            if decision.get('rule_id'):
                selected = next(rule for rule in frozen['organizer_rules'] if rule['id'] == decision['rule_id'])
                record.update(plugin_id=selected['plugin_id'], plugin_version=selected['plugin_version'])
                snapshot.update(rule_id=selected['id'], organizer=selected['plugin_id'],
                                authors=selected['authors'], plugin_options=selected['plugin_options'],
                                organizer_rules=[selected])
            if decision['status'] != 'matched':
                record.update(status='skipped', step='route_' + decision['status'])
                record['payload'].update(stage='skipped', skip_reason=decision.get('reason', ''))
            else:
                self._assert_current_channel(self._find_channel(channel['id']), record)
        except (UnavailableError, _PolicySkip):
            raise
        except Exception as exc:
            record.update(status='failed', step='routing_failed')
            record['payload'].update(parse_failed=True, routing_error=type(exc).__name__)
        return self._source_revision(record)

    def _source_revision(self, record):
        """Keep archive identity stable, but dedupe each observed caption revision."""
        store = self._job_store()
        if store is None:
            return record
        source = record["source"]
        where = """kind='telegram_message' AND channel_id=? AND plugin_id=?
            AND CAST(json_extract(source, '$.chat_id') AS TEXT)=?
            AND json_extract(source, '$.media_group_id') IS ?"""
        params = [str(record["channel_id"]), record["plugin_id"],
                  str(source["chat_id"]), source.get("media_group_id")]
        if not source.get("media_group_id"):
            where += " AND json_extract(source, '$.message_id')=?"
            params.append(source["message_id"])
        with store._connection() as conn:
            latest = conn.execute("SELECT * FROM jobs WHERE " + where + " ORDER BY seq DESC LIMIT 1", params).fetchone()
            archived = conn.execute("SELECT * FROM jobs WHERE " + where + """
                AND status='completed' AND json_array_length(result, '$.items') > 0
                AND json_extract(snapshot, '$.output_dir')=? ORDER BY seq DESC LIMIT 1
            """, (*params, record["snapshot"]["output_dir"])).fetchone()
            latest = store._row(latest) if latest is not None else None
            archived = store._row(archived) if archived is not None else None
        if latest is None:
            return record
        message = record["payload"]["message"]
        previous = (latest.get("payload") or {}).get("message") or {}
        same_caption = message.get("caption", "") == previous.get("caption", "")
        if (same_caption and canonical_policy(latest.get("snapshot") or {}, self.packages) == canonical_policy(record["snapshot"], self.packages)
                and latest.get("plugin_version") == record.get("plugin_version")):
            record["dedupe_key"] = latest["dedupe_key"]
            return record
        # Include the prior revision to allow A -> B -> A, not just unique text.
        record["source_key"] = {"chat_id": source["chat_id"],
                                "media_group_id": source.get("media_group_id"),
                                "message_id": None if source.get("media_group_id") else source["message_id"],
                                "caption": message.get("caption", ""), "revision_of": latest["id"]}
        if not same_caption and archived is not None and record.get("status") == "queued":
            old = archived["payload"]["message"]
            if message.get("media") == old.get("media") and message.get("message_ids") == old.get("message_ids"):
                # The engine validates/opens its own committed archive; stale
                # downloader cache paths are neither required nor trusted here.
                record["payload"].update(stage="metadata_refresh", media_paths={})
        return record

    async def _safe_legacy_record(self, channel, message, *, date_start=None, date_end=None):
        try:
            return await self._legacy_record(channel, message, date_start=date_start, date_end=date_end)
        except (UnavailableError, _PolicySkip):
            raise
        except Exception:
            self._current_channel(channel)
            group = await self._complete_group(channel["chat_id"], message)
            channel = self._current_channel(channel)
            payload = _serialize_group(group, channel["chat_id"])
            source = {"chat_id": payload["chat_id"], "chat_title": payload.get("chat_title", ""),
                      "message_id": payload["message_id"], "media_group_id": payload.get("media_group_id")}
            return {
                "kind": "legacy_message", "channel_id": channel["id"],
                "payload": {"stage": "legacy_download", "message": payload,
                            "message_ids": payload["message_ids"], "filter_failed": True},
                "source": source, "snapshot": _safe_policy(channel, self.packages),
                "status": "failed", "step": "legacy_filter_failed",
            }

    async def _message_record(self, channel, message, *, date_start=None, date_end=None,
                              plugin_version=_UNSET, plugin_options=_UNSET):
        expected_plugin = _normalized_plugin(channel)
        pinned_channel = dict(channel)
        group = await self._complete_group(channel["chat_id"], message)
        channel = self._current_channel(channel)
        if not channel.get("enabled", True) or _normalized_plugin(channel) != expected_plugin:
            raise _PolicySkip("频道已停用或整理插件已变更")
        payload = _serialize_group(group, channel["chat_id"])
        plugin_id = str(channel.get("organizer") or "")
        if not plugin_id:
            raise ValidationError("频道未启用整理插件")
        version = (_plugin_version(getattr(self.service, "engine", None), plugin_id)
                   if plugin_version is _UNSET else plugin_version)
        snapshot = _safe_policy(pinned_channel, self.packages, plugin_options=plugin_options)
        source = {
            "chat_id": payload["chat_id"],
            "chat_title": payload.get("chat_title", ""),
            "message_id": payload["message_id"],
            "media_group_id": payload.get("media_group_id"),
        }
        record_payload = {
            "stage": "download", "message": payload,
            "media_message_ids": [int(item["id"]) for item in payload["media"]],
        }
        if not _date_matches(payload.get("date"), date_start, date_end):
            record_payload.update({"stage": "skipped", "skip_reason": "date_filtered"})
            return {
                "kind": "telegram_message", "channel_id": channel["id"],
                "payload": record_payload, "source": source, "snapshot": snapshot,
                "plugin_id": plugin_id, "plugin_version": version,
                "status": "skipped", "step": "date_filtered",
            }
        if not payload["media"] and not (self.legacy_app is not None and getattr(self.legacy_app, "enable_download_txt", False) and payload.get("caption")):
            record_payload.update({"stage": "skipped", "skip_reason": "no_supported_media"})
            return {
                "kind": "telegram_message", "channel_id": channel["id"],
                "payload": record_payload, "source": source, "snapshot": snapshot,
                "plugin_id": plugin_id, "plugin_version": version,
                "status": "skipped", "step": "no_supported_media",
            }
        if not self._download_filter_accepts(snapshot, payload) or not self._download_filter_accepts(channel, payload):
            record_payload.update(stage='skipped', skip_reason='download_filter')
            return dict(kind='telegram_message', channel_id=channel['id'], payload=record_payload,
                        source=source, snapshot=snapshot, plugin_id=plugin_id, plugin_version=version,
                        status='skipped', step='download_filter')
        options = _preview_options(payload, version, snapshot.get("plugin_options", {}), snapshot.get('authors', []))
        preview = await self._call_engine("preview", plugin_id, payload, options)
        self._current_channel(channel)
        metadata = preview.get("metadata", {}) if isinstance(preview, dict) else {}
        author = str(metadata.get("author") or "").strip().lstrip("#").strip()
        allowed = [str(value).strip().lstrip("#").strip() for value in (channel.get("authors") or [])]
        pinned_allowed = [str(value).strip().lstrip("#").strip() for value in (snapshot.get('authors') or [])]
        accepted = (not allowed or author in allowed) and (not pinned_allowed or author in pinned_allowed)
        if accepted and not self._download_filter_accepts(channel, payload):
            accepted = False
            record_payload.update({"stage": "skipped", "skip_reason": "download_filter"})
        if not accepted and "skip_reason" not in record_payload:
            record_payload.update({"stage": "skipped", "skip_reason": "author_not_allowed"})
        return {
            "kind": "telegram_message", "channel_id": channel["id"],
            "payload": record_payload, "source": source, "snapshot": snapshot,
            "plugin_id": plugin_id,
            "plugin_version": version if version is not None else (preview.get("plugin_version") if isinstance(preview, dict) else None),
            "status": "queued" if accepted else "skipped",
            "step": "waiting_connection" if accepted else "author_filtered",
        }

    async def _legacy_record(self, channel, message, *, date_start=None, date_end=None):
        group = await self._complete_group(channel["chat_id"], message)
        channel = self._current_channel(channel)
        payload = _serialize_group(group, channel["chat_id"])
        source = {"chat_id": payload["chat_id"], "chat_title": payload.get("chat_title", ""),
                  "message_id": payload["message_id"], "media_group_id": payload.get("media_group_id")}
        policy = _safe_policy(channel, self.packages)
        record_payload = {"stage": "legacy_download", "message": payload,
                          "message_ids": payload["message_ids"]}
        if not _date_matches(payload.get("date"), date_start, date_end):
            return {"kind": "legacy_message", "channel_id": channel["id"],
                    "payload": {**record_payload, "stage": "skipped", "skip_reason": "date_filtered"},
                    "source": source, "snapshot": policy, "status": "skipped", "step": "date_filtered"}
        if not payload["media"] and not (self.legacy_app is not None and
                getattr(self.legacy_app, "enable_download_txt", False) and payload.get("caption")):
            return {"kind": "legacy_message", "channel_id": channel["id"],
                    "payload": {**record_payload, "stage": "skipped", "skip_reason": "no_supported_media"},
                    "source": source, "snapshot": policy, "status": "skipped", "step": "no_supported_media"}
        # Ordinary downloads evaluate the real per-message MetaData in the
        # legacy adapter; an album's first photo cannot represent its videos.
        return {"kind": "legacy_message", "channel_id": channel["id"],
                "payload": record_payload, "source": source, "snapshot": policy,
                "status": "queued", "step": "waiting_connection"}

    def _download_filter_accepts(self, channel, message_payload):
        return routing.filter_accepts(channel, message_payload, self.legacy_app)

    async def _complete_group(self, chat_id, message):
        self._assert_message_chat(chat_id, [message])
        group_id = getattr(message, "media_group_id", None)
        if not group_id:
            return [message]
        getter = getattr(self.client, "get_media_group", None)
        if not callable(getter):
            raise UnavailableError("客户端不支持 get_media_group，拒绝解析不完整相册")
        result = getter(chat_id, int(message.id))
        group = await result if inspect.isawaitable(result) else result
        if not isinstance(group, (list, tuple)) or not group:
            raise UnavailableError("未能完整获取 Telegram 媒体组")
        group = [item for item in group if item is not None and not getattr(item, "empty", False)]
        self._assert_message_chat(chat_id, group)
        if not group or any(str(getattr(item, "media_group_id", "")) != str(group_id) for item in group):
            raise UnavailableError("Telegram 返回的媒体组不完整或不一致")
        ids = [int(getattr(item, "id", 0) or 0) for item in group]
        if (any(item <= 0 for item in ids) or len(ids) != len(set(ids))
                or int(message.id) not in ids):
            raise UnavailableError("Telegram 媒体组包含无效或重复消息")
        return sorted(group, key=lambda item: int(item.id))

    async def _process_legacy_message_job(self, job):
        channel = self._find_channel(job.get("channel_id"))
        self._assert_current_channel(channel, job)
        channel = await self._resolve_channel(channel, job)
        payload = dict(job.get("payload") or {})
        message_payload = payload.get("message")
        if not isinstance(message_payload, dict):
            raise ValidationError("普通下载任务缺少 JSON 源消息")
        if payload.get("stage") == "skipped":
            await self._update_job(job["id"], status="skipped", step=str(payload.get("skip_reason", "skipped")),
                                   result={"reason": payload.get("skip_reason", "filtered")})
            return
        group = await self._materialize_source_group(channel["chat_id"], message_payload, channel)
        channel = self._find_channel(job.get("channel_id"))
        self._assert_current_channel(channel, job)
        callback = self.legacy_process
        if not callable(callback):
            raise UnavailableError("普通下载监听需要 legacy_process 适配器")
        await self._update_job(job["id"], status="downloading", step="legacy_download", progress=0)
        self._assert_current_channel(self._find_channel(channel["id"]), job)
        result = callback(self.client, group, channel)
        result = await result if inspect.isawaitable(result) else result
        self._assert_current_channel(self._find_channel(channel["id"]), job)
        if result is False or (isinstance(result, dict) and result.get("accepted") is False):
            await self._update_job(job["id"], status="skipped", step="legacy_filter", result=_json_value(result or {"reason": "legacy_filter"}))
            return
        await self._update_job(job["id"], status="completed", step="legacy_completed", progress=100,
                               result=_json_value(result if isinstance(result, dict) else {"legacy": "completed"}))

    async def _materialize_source_group(self, chat_id, payload, channel=None):
        message_id = int(payload.get("message_id", 0) or 0)
        if message_id <= 0:
            raise ValidationError("无效源消息 ID")
        seed = await self._get_messages(chat_id, [message_id])
        if channel is not None:
            self._current_channel(channel)
        if not seed:
            raise UnavailableError("源消息已不可用，message_id={}".format(message_id))
        group = await self._complete_group(chat_id, seed[0])
        if channel is not None:
            self._current_channel(channel)
        expected = {int(value) for value in payload.get("message_ids", [])}
        actual = {int(item.id) for item in group}
        if expected and actual != expected:
            raise UnavailableError("Telegram 媒体组成员与持久任务不一致")
        return group

    async def _process_message_job(self, job):
        channel = self._find_channel(job.get("channel_id"))
        self._assert_current_channel(channel, job)
        channel = await self._resolve_channel(channel, job)
        payload = dict(job.get("payload") or {})
        message = payload.get("message")
        if not isinstance(message, dict):
            raise ValidationError("消息任务缺少安全的 JSON 源数据")
        self._assert_current_channel(channel, job)
        plugin_options = _job_options(job, self.packages)
        # Resolve once per execution/retry. Every later preview/publication uses
        # that immutable version, even if the working rule is saved meanwhile.
        try:
            preview = await self._call_engine('preview', job['plugin_id'], message,
                                              _preview_options(message, None, plugin_options, (job.get('snapshot') or {}).get('authors', [])))
        except RuleMatchSkip as exc:
            await self._update_job(job['id'], plugin_version=exc.decision['plugin_version'])
            raise _PolicySkip(exc.reason) from None
        version = preview.get('plugin_version') if isinstance(preview, dict) else None
        if type(version) is not int or version < 1:
            raise UnavailableError('无法确认最新保存规则版本，未执行旧版本')
        job = dict(job, plugin_version=version)
        await self._update_job(job['id'], plugin_version=version)
        await self._assert_job_policy(channel, job, message, version, plugin_options)
        self._assert_current_channel(self._find_channel(channel["id"]), job)
        if not self._download_filter_accepts(channel, message):
            await self._update_job(job["id"], status="skipped", step="download_filter", error=None,
                                   result={"reason": "download_filter"})
            return
        output_dir = str((job.get('snapshot') or {}).get('output_dir') or channel.get('output_dir') or '')
        if not output_dir:
            raise ValidationError("频道尚未配置 output_dir")
        cached_paths = {}
        archived_ids = set()
        reader = getattr(getattr(self.service, 'engine', None), 'read_archive', None)
        if callable(reader):
            try:
                committed = await self._call_engine('read_archive', output_dir, {
                    'plugin_id': job['plugin_id'], 'plugin_version': 1, 'source': message, 'items': []})
            except FileNotFoundError:
                committed = None
            if isinstance(committed, dict):
                cached_paths = {file['media_id']: file['path'] for item in committed['items']
                                for file in item['files'] if 'media_id' in file}
                archived_ids = {entry['id'] for entry in committed['source']['media']}
        if cached_paths:
            payload['media_paths'] = {**(payload.get('media_paths') or {}), **cached_paths}
        if (archived_ids and all(entry['id'] in archived_ids for entry in message.get('media', []))
                or payload.get("stage") == "metadata_refresh"
                or (payload.get("stage") == "organizing" and payload.get("media_paths"))):
            await self._organize_job(job, payload, channel, output_dir)
            return
        if not callable(self.legacy_download):
            raise UnavailableError("未配置 legacy_download 适配器")
        await self._update_job(job["id"], status="downloading", step="downloading", progress=0)
        self._assert_current_channel(self._find_channel(channel["id"]), job)
        media_paths = {**(payload.get("downloaded_media_paths") or {}), **cached_paths}
        media_ids = [int(value) for value in payload.get("media_message_ids", [])]
        node = self._make_node(message["chat_id"])
        node.organizer_policy = self._execution_policy(channel, job)
        for index, message_id in enumerate(media_ids):
            key = str(message_id)
            if key in archived_ids:
                # Missing previously archived bytes are a visible organize
                # failure, never authority for an implicit network re-download.
                continue
            if key in media_paths and Path(media_paths[key]).is_file():
                continue
            self._assert_current_channel(self._find_channel(channel["id"]), job)
            source_message = await self._get_messages(message["chat_id"], [message_id])
            self._assert_current_channel(self._find_channel(channel["id"]), job)
            if not source_message:
                raise UnavailableError("源消息已不可用，message_id={}".format(message_id))
            channel = self._find_channel(job.get("channel_id"))
            self._assert_current_channel(channel, job)
            await self._assert_job_policy(channel, job, message, version, plugin_options)
            self._assert_current_channel(self._find_channel(channel["id"]), job)
            if not self._download_filter_accepts(channel, message):
                raise _PolicySkip("当前下载过滤器拒绝")
            node.organizer_policy = self._execution_policy(channel, job)
            outcome = self.legacy_download(self.client, source_message[0], node)
            outcome = await outcome if inspect.isawaitable(outcome) else outcome
            self._assert_current_channel(self._find_channel(channel["id"]), job)
            status, path = _download_result(outcome)
            if status not in ("success", "successdownload", "skip", "skipdownload") or not path:
                raise RuntimeError("媒体下载失败，message_id={}".format(message_id))
            media_paths[key] = os.path.abspath(path)
            payload["downloaded_media_paths"] = media_paths
            await self._update_job(job["id"], status="downloading", step="downloading_media",
                                   progress=(index + 1) * 90.0 / max(1, len(media_ids)), payload=payload)
            self._assert_current_channel(self._find_channel(channel["id"]), job)
        payload["stage"] = "organizing"
        payload["media_paths"] = media_paths
        payload.pop("downloaded_media_paths", None)
        await self._update_job(job["id"], status="organizing", step="organizing", progress=0, payload=payload)
        await self._organize_job(job, payload, channel, output_dir)

    async def _organize_job(self, job, payload, channel, output_dir):
        message = payload["message"]
        channel = self._find_channel(job.get("channel_id"))
        self._assert_current_channel(channel, job)
        plugin_options = _job_options(job, self.packages)
        await self._assert_job_policy(channel, job, message, job.get("plugin_version"), plugin_options)
        self._assert_current_channel(self._find_channel(channel["id"]), job)
        output_dir = str((job.get('snapshot') or {}).get('output_dir') or channel.get('output_dir') or '')
        if not output_dir:
            raise ValidationError("频道尚未配置 output_dir")
        media_paths = payload.get("media_paths") or {}
        options = _preview_options(message, job.get("plugin_version"), plugin_options, (job.get('snapshot') or {}).get('authors', []))
        # This durable transition is the cancellation boundary: the API refuses
        # cancellation once atomic archive publication is about to begin.
        await self._update_job(job["id"], status="organizing", step="organizing", progress=0,
                               payload=payload)
        try:
            result = await self._call_engine("organize", job["plugin_id"], message,
                                             media_paths, output_dir, options)
        except RuleMatchSkip as exc:
            raise _PolicySkip(exc.reason) from None
        except Exception:
            await self._update_job(job["id"], status="failed", step="organizing_failed",
                                   error="整理阶段失败；媒体已下载，可重试整理", payload=payload)
            return
        self._assert_current_channel(self._find_channel(channel["id"]), job)
        old_result = job.get('result')
        if (isinstance(old_result, dict) and isinstance(old_result.get('source'), dict)
                and isinstance(result, dict) and isinstance(result.get('source'), dict)):
            from .jobs import stable_archive_result
            # The committed tombstones are required when a deleted item kept an
            # old job offset; read through normal recovery before adopting it.
            read = getattr(getattr(self.service, 'engine', None), 'read_archive', None)
            committed = await self._call_engine('read_archive', output_dir, old_result) if callable(read) else result
            if committed and self.packages is not None:
                committed = dict(committed, archive_identity_owner=old_result.get('archive_identity_owner',
                    self.packages.owner(old_result, job, resolve_rules=False)))
            result = stable_archive_result(old_result, committed or result)
        await self._update_job(job["id"], status="completed", step="completed", progress=100,
                               payload={**payload, "stage": "completed"}, result=_json_value(result),
                               plugin_version=job['plugin_version'])

    async def _assert_author_allowed(self, channel, plugin_id, message, version, plugin_options=None):
        # Parsing always runs before media download; an empty allowlist accepts
        # every successfully parsed author, it does not skip plugin validation.
        try:
            preview = await self._call_engine(
                "preview", plugin_id, message, _preview_options(message, version, plugin_options, channel.get('authors', [])))
        except RuleMatchSkip as exc:
            raise _PolicySkip(exc.reason) from None
        self._assert_preview_allowed(channel, message, preview)

    @staticmethod
    def _assert_preview_allowed(channel, message, preview):
        metadata = preview.get("metadata", {}) if isinstance(preview, dict) else {}
        author = str(metadata.get("author") or "").strip().lstrip("#").strip()
        allowed = [str(value).strip().lstrip("#").strip() for value in (channel.get("authors") or [])]
        if allowed and author not in allowed:
            raise _PolicySkip("作者不在当前允许列表")
        permitted = channel.get('media_types') or []
        required = set(preview.get('required_media', [])) if isinstance(preview, dict) else set()
        if permitted and any(entry['id'] in required and entry['type'] not in permitted for entry in message.get('media', [])):
            raise _PolicySkip('媒体类型限制排除了规则必需的媒体')

    @staticmethod
    def _selected_policy(channel, job):
        snapshot = job.get('snapshot') or {}
        if snapshot.get('rule_id'):
            rule = next((rule for rule in channel.get('organizer_rules', [])
                         if rule.get('id') == snapshot['rule_id'] and rule.get('plugin_id') == job.get('plugin_id')), None)
            if not rule or not rule.get('enabled', True):
                raise _PolicySkip('已选规则被移除、替换或停用')
            return dict(channel, organizer=rule['plugin_id'], authors=rule['authors'], plugin_options=rule['plugin_options'])
        return channel

    def _execution_policy(self, channel, job):
        snapshot = dict(job.get('snapshot') or {})
        selected = self._selected_policy(channel, job)
        snapshot.setdefault('organizer', job.get('plugin_id') or '')
        old, new = snapshot.get('media_types') or [], selected.get('media_types') or []
        if old and new:
            intersection = [kind for kind in old if kind in new]
            if not intersection:
                raise _PolicySkip('当前媒体类型与固定策略不相容')
            snapshot['media_types'] = intersection
        elif new:
            snapshot['media_types'] = new
        return snapshot

    async def _assert_job_policy(self, channel, job, message, version, plugin_options):
        self._assert_current_channel(channel, job)
        snapshot = job.get('snapshot') or {}
        selected = self._selected_policy(channel, job)
        await self._assert_author_allowed(snapshot, job.get('plugin_id'), message, version, plugin_options)
        # Rejection checks retain execution options; edited package parameters
        # must never leak into an old job's parse/plan or generated artifacts.
        if (selected.get('authors', []) != snapshot.get('authors', [])
                or selected.get('media_types', []) != snapshot.get('media_types', [])):
            await self._assert_author_allowed(selected, job.get('plugin_id'), message, version, plugin_options)
        for policy in (snapshot, selected):
            if not self._download_filter_accepts(policy, message):
                raise _PolicySkip('下载过滤器拒绝（固定或当前策略）')

    def _assert_current_channel(self, channel, job):
        payload = (job.get("payload") or {}).get("message") or {}
        reference = channel.get("source_reference", channel.get("chat_id"))
        sources = [job.get("source") or {}, job.get("snapshot") or {}, payload,
                   (job.get("payload") or {}).get("source_binding") or {}]
        for source in sources:
            if ("source_reference" in source
                    and str(source["source_reference"]) != str(reference)):
                raise _SourceChanged
            value = source.get("chat_id")
            expected = channel.get("chat_id") if _numeric_chat_id(value) is not None else reference
            if value is not None and str(value) != str(expected):
                raise _SourceChanged
        if not channel.get("enabled", True):
            raise _PolicySkip("频道已停用")
        if (channel.get('routing_mode', 'single') == 'single' and channel.get('organizer_rules')
                and channel['organizer_rules'][0].get('enabled') is False):
            raise _PolicySkip('规则已停用')
        snapshot = job.get('snapshot') or {}
        if snapshot.get('routing_mode') == 'first_match':
            if channel.get('routing_mode') != 'first_match':
                raise _PolicySkip('频道路由模式已变更')
            if snapshot.get('rule_id'):
                self._selected_policy(channel, job)
            else:
                current = {(rule['id'], rule['plugin_id']): rule for rule in channel.get('organizer_rules', [])}
                for rule in snapshot.get('organizer_rules', []):
                    live = current.get((rule['id'], rule['plugin_id']))
                    if rule['enabled'] and (not live or not live['enabled']):
                        raise _PolicySkip('固定路由中的规则已移除或停用')
            return
        if _normalized_plugin(channel) != (job.get("plugin_id") or None):
            raise _PolicySkip("频道整理插件已变更")

    def _current_channel(self, channel):
        current = self._find_channel(channel["id"])
        self._assert_current_channel(current, {"snapshot": _safe_policy(channel, self.packages),
                                              "plugin_id": _normalized_plugin(channel)})
        return current

    async def _resolve_channel(self, channel, job=None):
        """Resolve each entry afresh, then use ONLY the pinned numeric peer.

        control_state holds the last verified reference mapping for ingress and
        offline enqueue. Jobs pin their own immutable source/snapshot, or (for
        never-resolved offline backfills) payload.source_binding before scanning.
        A listener may accept a new peer, but its source cursor includes that ID.
        """
        channel = self._current_channel(channel)
        reference = channel.get("source_reference", channel["chat_id"])
        if _numeric_chat_id(reference) is not None:
            return channel  # Numeric sources need no unrelated network lookup.
        getter = getattr(self.client, "get_chat", None)
        if not callable(getter):
            raise UnavailableError("客户端不支持固定数值源身份解析")
        result = getter(reference)
        chat = await result if inspect.isawaitable(result) else result
        self._current_channel(channel)  # Configuration can change during get_chat.
        identity = getattr(chat, "id", None)
        if type(identity) is not int or identity == 0:
            raise UnavailableError("Telegram 源身份必须是数值 chat ID")
        bound = dict(channel, chat_id=identity, source_reference=reference)
        if job is not None:
            self._assert_current_channel(bound, job)
        store = self._job_store()
        if store is None:
            raise UnavailableError("固定源身份需要持久任务存储")
        store.set_state(_binding_key(bound), identity)
        if job is not None and not (job.get("payload") or {}).get("source_binding"):
            payload = {**(job.get("payload") or {}), "source_binding": {
                "chat_id": identity, "source_reference": reference}}
            await self._update_job(job["id"], payload=payload)
            self._current_channel(bound)
            job["payload"] = payload
        return bound

    @staticmethod
    def _assert_message_chat(chat_id, messages):
        for message in messages:
            chat = getattr(message, "chat", None)
            values = (getattr(chat, "id", None), getattr(message, "chat_id", None))
            if _numeric_chat_id(chat_id) is None or not any(_numeric_chat_id(value) is not None for value in values):
                raise UnavailableError("Telegram 消息缺少固定数值源身份")
            for value in values:
                if value is not None and str(value) != str(chat_id):
                    raise UnavailableError("Telegram 返回的消息不属于固定源频道")

    async def _get_messages(self, chat_id, ids):
        getter = getattr(self.client, "get_messages", None)
        if not callable(getter):
            raise UnavailableError("客户端不支持 get_messages")
        result = getter(chat_id=chat_id, message_ids=ids if len(ids) != 1 else ids[0])
        result = await result if inspect.isawaitable(result) else result
        if result is None:
            return []
        if isinstance(result, (list, tuple)):
            messages = [item for item in result if item is not None and not getattr(item, "empty", False)]
        else:
            messages = [] if getattr(result, "empty", False) else [result]
        self._assert_message_chat(chat_id, messages)
        return messages

    def refresh_archive_reactions(self, job_id, item_index):
        """Fetch one archived source message on the already-running Telegram loop."""
        loop = self._loop
        if not self._connected() or loop is None or loop.is_closed() or not loop.is_running():
            raise UnavailableError("Telegram 运行时未连接，暂时无法刷新反应数量")
        try:
            if asyncio.get_running_loop() is loop:
                raise UnavailableError("请从管理网页线程提交反应刷新请求")
        except RuntimeError:
            pass
        future = asyncio.run_coroutine_threadsafe(
            self._refresh_archive_reactions(job_id, item_index), loop)
        try:
            return future.result(timeout=20)
        except FutureTimeoutError as exc:
            future.cancel()
            raise UnavailableError("读取 Telegram 反应数量超时，请稍后重试") from exc

    async def _refresh_archive_reactions(self, job_id, item_index):
        jobs = self._job_store()
        if jobs is None:
            raise UnavailableError("归档任务存储不可用")
        job = jobs.get(job_id)
        result = job.get("result") or {}
        items = result.get("items") if isinstance(result, dict) else None
        if (job.get("status") != "completed" or not isinstance(items, list)
                or type(item_index) is not int or not 0 <= item_index < len(items)
                or not isinstance(items[item_index], dict) or items[item_index].get("archive_deleted")):
            raise NotFoundError("归档作品不存在或已删除")
        source = result.get("source") if isinstance(result, dict) else None
        if not isinstance(source, dict):
            source = job.get("source") if isinstance(job.get("source"), dict) else {}
        chat_id = source.get("chat_id")
        raw_message_id = source.get("message_id")
        numeric_chat_id = _numeric_chat_id(chat_id)
        if (numeric_chat_id is None or type(raw_message_id) not in (int, str)
                or not re.fullmatch(r"[0-9]+", str(raw_message_id))):
            raise UnavailableError("归档缺少可验证的 Telegram 来源消息身份")
        message_id = int(str(raw_message_id))
        if message_id <= 0:
            raise UnavailableError("归档缺少可验证的 Telegram 来源消息身份")
        try:
            messages = await self._get_messages(numeric_chat_id, [message_id])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            delay = getattr(exc, 'value', None)
            if type(exc).__name__ in ('FloodWait', 'FloodPremiumWait') and type(delay) in (int, float) and 0 < delay <= 86400:
                from .errors import RateLimitedError
                raise RateLimitedError('Telegram 限流，请稍后重试', float(delay)) from exc
            raise UnavailableError("读取 Telegram 消息反应失败（{}）".format(type(exc).__name__)) from exc
        if not messages:
            raise NotFoundError("Telegram 来源消息已删除或当前账号无法访问")
        message = messages[0]
        returned_message_id = getattr(message, "id", None)
        if not isinstance(returned_message_id, int) or isinstance(returned_message_id, bool) or returned_message_id != message_id:
            raise UnavailableError("Telegram 返回的消息 ID 与归档来源不一致")
        chat = getattr(message, "chat", None)
        chat_title = (getattr(chat, "title", None) or getattr(chat, "first_name", None)
                      or source.get("chat_title") or str(numeric_chat_id))
        return {
            "chat_id": numeric_chat_id,
            "chat_type": _chat_type(chat),
            "message_id": message_id,
            "chat_title": str(chat_title),
            "source_url": _telegram_message_link(message, chat_id),
            "reaction_counts": _message_reaction_counts(message),
            "reaction_counts_checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

    async def _call_engine(self, method_name, *args):
        engine = getattr(self.service, "engine", None)
        if engine is None:
            raise UnavailableError("Organizer service has no engine")
        method = ((lambda channel, message: routing.select(engine, channel, message))
                  if method_name == '_routing_select' else getattr(engine, method_name, None))
        if not callable(method):
            raise UnavailableError("Organizer engine lacks " + method_name)
        # Plugin validation, media I/O and archive writes are synchronous in the
        # engine; never block the asyncio/Telegram worker thread.
        if inspect.iscoroutinefunction(method):
            return await method(*args)
        task = asyncio.create_task(asyncio.to_thread(method, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Cancelling the await does not stop the synchronous publication.
            # Shield and repeatedly drain the child so a second cancellation
            # cannot overlap another retry/publication.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            try:
                task.result()
            except BaseException:
                pass
            raise

    def _make_node(self, chat_id):
        try:
            from module.app import TaskNode
            return TaskNode(chat_id=chat_id)
        except Exception:
            return SimpleNamespace(chat_id=chat_id, is_stop_transmission=False)

    def _find_channel(self, channel_id) -> dict:
        for name in ("get_channel", "get_channel_by_chat"):
            callback = getattr(self.service, name, None)
            if callable(callback):
                try:
                    result = callback(channel_id)
                except NotFoundError:
                    continue
                if not inspect.isawaitable(result):
                    return _with_binding(result, self._job_store())
        for channel in self._channels():
            channel = _with_binding(channel, self._job_store())
            if str(channel.get("id")) == str(channel_id) or str(channel.get("chat_id")) == str(channel_id):
                return channel
        raise NotFoundError("频道不存在")

    def _channels(self):
        callback = getattr(self.service, "channels", None)
        if callable(callback):
            return callback()
        config_store = getattr(self.service, "config_store", None) or getattr(self.service, "config", None)
        return config_store.channels() if config_store is not None else []

    def _job_store(self):
        return getattr(self.service, "job_store", None) or getattr(self.service, "jobs", None)

    async def _persist_records(self, records):
        callback = getattr(self.service, "persist_records", None)
        if callable(callback):
            result = callback(records)
            return await result if inspect.isawaitable(result) else result
        jobs = self._job_store()
        if jobs is not None:
            return [jobs.enqueue(**record) for record in records]
        raise UnavailableError("Organizer service does not support durable records")

    async def _persist_jobs_and_cursor(self, cursor_key, records, cursor):
        callback = getattr(self.service, "persist_jobs_and_cursor", None)
        if callable(callback):
            result = callback(cursor_key, records, cursor)
            return await result if inspect.isawaitable(result) else result
        jobs = self._job_store()
        if jobs is not None:
            return jobs.persist_jobs_and_cursor(cursor_key, records, cursor)
        raise UnavailableError("Organizer service does not support durable cursors")

    async def _get_cursor(self, key, default):
        callback = getattr(self.service, "get_cursor", None)
        if callable(callback):
            result = callback(key, default)
            return await result if inspect.isawaitable(result) else result
        jobs = self._job_store()
        return jobs.get_cursor(key, default) if jobs is not None else default

    async def _set_cursor(self, key, value):
        callback = getattr(self.service, "set_cursor", None)
        if callable(callback):
            result = callback(key, value)
            return await result if inspect.isawaitable(result) else result
        jobs = self._job_store()
        if jobs is None:
            raise UnavailableError("Organizer service does not support cursors")
        return jobs.set_cursor(key, value)

    async def _update_job(self, job_id, **fields):
        callback = getattr(self.service, "update_job", None)
        if callable(callback):
            result = callback(job_id, **fields)
        else:
            jobs = self._job_store()
            if jobs is None:
                raise UnavailableError("Organizer service does not support job updates")
            result = jobs.update(job_id, **fields)
        result = await result if inspect.isawaitable(result) else result
        if ("status" in fields and fields["status"] not in ("cancelling", "cancelled")
                and isinstance(result, dict) and result.get("status") in ("cancelling", "cancelled")):
            raise asyncio.CancelledError
        return result

    async def _sleep_until_woken(self, timeout):
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass


def _parse_datetime(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        result = value
    else:
        try:
            result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            try:
                result = datetime.combine(date.fromisoformat(str(value)), datetime.min.time())
            except ValueError:
                return None
    if result.tzinfo is None:
        return result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _date_end(value):
    parsed = _parse_datetime(value)
    if parsed and isinstance(value, str) and len(value) == 10:
        parsed += timedelta(days=1) - timedelta(microseconds=1)
    return parsed


def _message_date(message):
    return getattr(message, "date", None)


def _normalized_plugin(channel):
    return str(channel.get("organizer") or "") or None


def _date_matches(value, date_start=None, date_end=None):
    if date_start is None and date_end is None:
        return True
    source = _parse_datetime(value)
    if source is None:
        return False
    start = _parse_datetime(date_start) if date_start else None
    end = _date_end(date_end) if date_end else None
    return not ((start and source < start) or (end and source > end))


async def _collect_async(value, maximum=None, checkpoint=None):
    if inspect.isawaitable(value):
        value = await value
        if checkpoint is not None:
            checkpoint()
    if hasattr(value, "__aiter__"):
        result = []
        async for item in value:
            if checkpoint is not None:
                checkpoint()
            result.append(item)
            if maximum is not None and len(result) >= maximum:
                break
        return result
    if value is None:
        return []
    result = list(value) if isinstance(value, (list, tuple)) else [value]
    return result[:maximum] if maximum is not None else result


class _PolicySkip(Exception):
    """Internal signal for a changed/failed channel policy."""


class _SourceChanged(_PolicySkip):
    """A stable channel ID now refers to another Telegram source."""


class _ClaimRetry(Exception):
    """A BUSY/LOCKED claim, before any job was acquired."""



def _preview_options(message, version, plugin_options=None, authors=None):
    options = {
        "expected_media_count": len(message.get("media", [])),
        "expected_media_ids": [item["id"] for item in message.get("media", [])],
    }
    if version is not None:
        options["plugin_version"] = version
    options.update(bounded_options(plugin_options or {}))
    options['authors'] = list(authors or [])
    return options


def _media_descriptor(message):
    for kind in _MEDIA_TYPES:
        media = getattr(message, kind, None)
        if media is None:
            continue
        media_type = "video" if kind == "animation" else kind
        return {
            "id": str(int(message.id)), "type": media_type,
            "file_name": str(getattr(media, "file_name", "") or ""),
            "mime_type": str(getattr(media, "mime_type", "") or ""),
            "size": int(getattr(media, "file_size", 0) or 0),
        }
    return None


def _message_reaction_counts(message):
    """Normalize supported reaction summaries; None means the shape is unknown."""
    if not hasattr(message, "reactions"):
        return None
    container = getattr(message, "reactions")
    if container is None:
        return []  # A successfully fetched message with no reaction summary has zero reactions.

    def field(value, name, default=None):
        return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)

    values = field(container, "results")
    if values is None:
        values = field(container, "reactions")
    if values is None and isinstance(container, (list, tuple)):
        values = container
    if not isinstance(values, (list, tuple)) or len(values) > 100:
        return None
    normalized = []
    for value in values:
        count = field(value, "count")
        if type(count) is not int or count < 0:
            return None
        if count == 0:
            continue
        reaction = field(value, "reaction", value)
        if isinstance(reaction, str):
            emoji, label = reaction, None
        else:
            emoji = field(reaction, "emoji") or field(reaction, "emoticon")
            label = field(reaction, "label")
        if isinstance(emoji, str) and emoji:
            normalized.append({"emoji": emoji[:64], "count": count})
        else:
            normalized.append({"label": str(label or "自定义表情")[:128], "count": count})
    return normalized


def _telegram_message_link(message, chat_id):
    """Prefer Pyrogram's canonical link, then derive supported channel links."""
    value = getattr(message, "link", None)
    if isinstance(value, str) and value.startswith(("https://t.me/", "https://telegram.me/")):
        return value
    chat = getattr(message, "chat", None)
    username = getattr(chat, "username", None)
    message_id = getattr(message, "id", None)
    if type(message_id) is not int or message_id <= 0:
        return None
    if isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_]{1,32}", username):
        return "https://t.me/{}/{}".format(username, message_id)
    match = re.fullmatch(r"-100([0-9]+)", str(chat_id))
    if match:
        return "https://t.me/c/{}/{}".format(match.group(1), message_id)
    return None


def _chat_type(chat):
    """Use SDK peer metadata, never the ambiguous -100 numeric prefix."""
    from .archive_query import source_type, SOURCE_LABELS
    kind = source_type(getattr(chat, 'type', None))
    return kind if kind in SOURCE_LABELS else 'unknown'


def _serialize_group(group, fallback_chat_id):
    messages = sorted(group, key=lambda item: int(item.id))
    first = messages[0]
    chat = getattr(first, "chat", None)
    chat_id = getattr(chat, "id", getattr(first, "chat_id", fallback_chat_id))
    chat_title = getattr(chat, "title", None) or str(chat_id)
    caption = ""
    date_value = None
    media = []
    for message in messages:
        candidate = getattr(message, "caption", None) or getattr(message, "text", None)
        if candidate and not caption:
            caption = str(candidate)
        if date_value is None and getattr(message, "date", None) is not None:
            date_value = message.date
        descriptor = _media_descriptor(message)
        if descriptor:
            media.append(descriptor)
    group_id = getattr(first, "media_group_id", None)
    reactions = _message_reaction_counts(first)
    result = {
        "chat_id": chat_id,
        "chat_title": str(chat_title),
        "message_id": int(first.id),
        "source_url": _telegram_message_link(first, chat_id),
        "message_ids": [int(item.id) for item in messages],
        "media_group_id": str(group_id) if group_id else None,
        "caption": caption,
        "date": date_value.isoformat() if hasattr(date_value, "isoformat") else str(date_value or ""),
        "media": media,
    }
    if reactions is not None:
        result["reaction_counts"] = reactions
        result["reaction_counts_checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    kind = _chat_type(chat)
    if kind != 'unknown':
        result['chat_type'] = kind
    return _json_value(result)


def _download_result(value):
    if isinstance(value, dict):
        status, path = value.get("status"), value.get("path")
    elif isinstance(value, (list, tuple)) and len(value) >= 2:
        status, path = value[0], value[1]
    else:
        status, path = None, None
    status = getattr(status, "name", status)
    normalized = re.sub(r"[^a-z]", "", str(status or "").lower())
    return normalized, str(path) if path else None
