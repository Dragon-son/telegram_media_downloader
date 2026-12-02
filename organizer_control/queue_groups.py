"""Pure message-level views of durable jobs and legacy transfer snapshots.

No Telegram, filesystem or database I/O is performed here. Call group_jobs on
ALL jobs before pagination. Its status filter means "has a child with this
status"; it never drops other versions, child errors, or files from that group.
Job progress is the controlling child's pipeline progress, NOT byte progress.
Byte progress is null unless every file has known size AND downloaded bytes.
"""
from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
import json
import math
import os

from .errors import ValidationError
from .jobs import STATUSES

__all__ = ["group_downloads", "group_jobs"]
_ACTIVE = {"queued", "running", "downloading", "organizing", "cancelling"}
# Errors remain visible even while another version of the source is running.
_STATUS_ORDER = ("failed", "interrupted", "cancelling", "downloading", "organizing", "running",
                 "queued", "cancelled", "completed", "skipped")


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _items(value):
    return value if isinstance(value, (list, tuple)) else []


def _message_id(value):
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if str(value) != str(number) or not 0 < number < 2**63:
        return None
    return number


def _chat_id(value):
    if isinstance(value, bool) or value is None or value == "":
        return None
    text = str(value)
    try:
        number = int(text)
        return number if str(number) == text else text
    except ValueError:
        return text


def _number(value, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return None
    if not math.isfinite(value) or value < 0 or (positive and value == 0):
        return None
    return value


def _first_number(*values, positive=False):
    return next((n for v in values if (n := _number(v, positive=positive)) is not None), None)


def _stable(kind, *values):
    stamp = json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return kind + ":" + hashlib.sha256(stamp.encode("utf-8")).hexdigest()


def _identity(job):
    payload = _mapping(job.get("payload"))
    message = _mapping(payload.get("message"))
    source = _mapping(job.get("source"))
    snapshot = _mapping(job.get("snapshot"))
    chat = next((_chat_id(s.get("chat_id")) for s in (source, message, payload, snapshot)
                 if _chat_id(s.get("chat_id")) is not None), None)
    album = source.get("media_group_id") or message.get("media_group_id") or payload.get("media_group_id")
    album = str(album) if album else None
    ids = set()
    for data in (source, message, payload):
        for value in [data.get("message_id"), *_items(data.get("message_ids"))]:
            mid = _message_id(value)
            if mid is not None:
                ids.add(mid)
    for media in _items(message.get("media")) or _items(payload.get("media")):
        if isinstance(media, dict):
            mid = _message_id(media.get("message_id", media.get("id")))
            if mid is not None:
                ids.add(mid)
    for value in _items(payload.get("media_message_ids")):
        mid = _message_id(value)
        if mid is not None:
            ids.add(mid)
    # Backfill specs contain ranges, not a source post. Never invent an ID from
    # start_id/end_id, a channel configuration ID, or a batch's position.
    if job.get("kind") == "backfill":
        ids, album = set(), None
    representative = min(ids) if ids else None
    if chat is not None and (representative is not None or album):
        key = _stable("album", str(chat), album) if album else _stable("message", str(chat), representative)
    else:
        key = _stable("batch", job.get("id") or job)
    return {"id": key, "chat_id": chat,
            "chat_title": str(source.get("chat_title") or message.get("chat_title") or ""),
            "message_id": representative, "message_ids": sorted(ids), "media_group_id": album}


def _rank(job):
    return (str(job.get("updated_at") or job.get("created_at") or ""),
            str(job.get("created_at") or ""), str(job.get("id") or ""))


def _file_id(chat, mid, token=None):
    return _stable("file", str(chat), mid, token)


def _job_files(job, identity):
    payload = _mapping(job.get("payload"))
    message = _mapping(payload.get("message"))
    media = [m for m in (_items(message.get("media")) or _items(payload.get("media"))) if isinstance(m, dict)]
    paths = {**_mapping(payload.get("media_paths")), **_mapping(payload.get("downloaded_media_paths"))}
    paths = {str(k): v for k, v in paths.items() if isinstance(v, str) and v}
    known = {_message_id(m.get("message_id", m.get("id"))) for m in media}
    # media_message_ids and path keys denote files. message_ids alone can also
    # contain caption-only messages and must NOT manufacture extra files.
    for value in [*_items(payload.get("media_message_ids")), *paths]:
        mid = _message_id(value)
        if mid is not None and mid not in known:
            media.append({"id": str(mid)})
            known.add(mid)
    counts = Counter(_message_id(m.get("message_id", m.get("id"))) for m in media)
    ordered_ids = [_message_id(value) for value in _items(payload.get("media_message_ids"))]
    first_pending = next((mid for mid in ordered_ids if mid is not None and str(mid) not in paths), None)
    result = []
    for descriptor in media:
        mid = _message_id(descriptor.get("message_id", descriptor.get("id")))
        if mid is None:
            continue
        filename = str(descriptor.get("file_name") or descriptor.get("filename") or "")
        # Normal Telegram descriptors use id=message ID, not a Telegram file ID.
        # Accommodate genuine multiple-file manifests without deduping by name
        # across DIFFERENT messages or counting a renamed retry twice.
        token = None
        if counts[mid] > 1:
            token = descriptor.get("file_unique_id") or descriptor.get("file_id") or filename
        path = paths.get(str(mid)) if counts[mid] == 1 else None
        size = _first_number(descriptor.get("size"), descriptor.get("total_size"), positive=True)
        done = _first_number(descriptor.get("downloaded"), descriptor.get("bytes"))
        status = "unknown"
        if path:
            status, done = "completed", size
        elif job.get("status") == "queued" and payload.get("stage") != "metadata_refresh":
            status, done = "queued", 0 if done is None else done
        elif job.get("status") in ("running", "downloading"):
            status = "unknown"
            # Only the organizer worker has a known sequential file manifest.
            # The first pending member may already be receiving bytes without
            # a callback: do NOT claim zero. Later members are reliably queued.
            # Legacy jobs have per-file filters and no durable paths, so missing
            # callbacks there cannot establish either completion or zero bytes.
            if (job.get("kind") == "telegram_message" and payload.get("stage") == "download"
                    and first_pending is not None and mid in ordered_ids):
                if ordered_ids.index(mid) > ordered_ids.index(first_pending):
                    status, done = "queued", 0 if done is None else done
                else:
                    status = "downloading"
        elif job.get("status") == "cancelling":
            status = "cancelling"
        elif job.get("status") in ("failed", "interrupted", "cancelled", "skipped"):
            status = job["status"]
        result.append({"id": _file_id(identity["chat_id"], mid, token),
                       "message_id": mid, "filename": os.path.basename(path or filename),
                       "save_path": path or "", "size": size, "total_size": size,
                       "bytes": done, "downloaded": done, "status": status,
                       "progress": _percent(done, size), "download_progress": _percent(done, size),
                       "download_speed": 0, "job_ids": [job["id"]] if job.get("id") else []})
    return result


def _percent(done, size):
    if done is None or size is None or size <= 0:
        return None
    return round(min(100, done / size * 100), 1)


def _totals(group):
    files = group["files"]
    sizes = [f["total_size"] for f in files]
    dones = [f["downloaded"] for f in files]
    total = sum(sizes) if sizes and all(v is not None for v in sizes) else None
    done = sum(dones) if dones and all(v is not None for v in dones) else None
    group.update(file_count=len(files), total_size=total, downloaded=done,
                 download_progress=_percent(done, total),
                 download_speed=sum(f["download_speed"] for f in files),
                 known_total_size=sum(v for v in sizes if v is not None),
                 known_downloaded=sum(v for v in dones if v is not None))


def _build_groups(jobs):
    records = [(job, _identity(job)) for job in jobs if isinstance(job, dict)]
    # A member without album context may join an album only if its (chat,id)
    # mapping is unambiguous. Identity never crosses a channel boundary.
    album_aliases = defaultdict(set)
    for _, identity in records:
        if identity["media_group_id"] and identity["chat_id"] is not None:
            for mid in identity["message_ids"]:
                album_aliases[(str(identity["chat_id"]), mid)].add(identity["id"])
    groups = {}
    for job, identity in records:
        key = identity["id"]
        if not identity["media_group_id"] and identity["message_id"] is not None:
            aliases = album_aliases.get((str(identity["chat_id"]), identity["message_id"]), set())
            if len(aliases) == 1:
                key = next(iter(aliases))
        if key not in groups:
            groups[key] = {**identity, "id": key, "jobs": [], "files": []}
        group = groups[key]
        group["jobs"].append(deepcopy(job))
        group["message_ids"] = sorted(set(group["message_ids"]) | set(identity["message_ids"]))
        if identity["media_group_id"]:
            group["media_group_id"] = identity["media_group_id"]
        if identity["chat_title"] and not group["chat_title"]:
            group["chat_title"] = identity["chat_title"]
    for group in groups.values():
        if group["message_ids"]:
            group["message_id"] = min(group["message_ids"])
        children = group["jobs"]
        counts = Counter(j.get("status") for j in children)
        status = next((s for s in _STATUS_ORDER if counts[s]), "unknown")
        controller = max((j for j in children if j.get("status") == status), key=_rank, default=children[0])
        files = {}
        # Newest evidence wins. Preserve older completion evidence only when
        # the newer descriptor is unknown, never override a retry's pending state.
        for job in sorted(children, key=_rank):
            for item in _job_files(job, group):
                previous = files.get(item["id"])
                if previous:
                    job_ids = sorted(set(previous["job_ids"]) | set(item["job_ids"]))
                    if item["status"] == "unknown":
                        item = {**previous, "filename": item["filename"] or previous["filename"]}
                    item["job_ids"] = job_ids
                files[item["id"]] = item
        group["files"] = sorted(files.values(), key=lambda f: (f["message_id"], f["id"]))
        group.update(status=status, step=controller.get("step") or "",
                     progress=_number(controller.get("progress")),
                     job_ids=[j["id"] for j in children if j.get("id")],
                     channel_id=controller.get("channel_id"),
                     source={k: deepcopy(group[k]) for k in ("chat_id", "chat_title", "message_id", "media_group_id")},
                     status_counts=dict(counts),
                     cancellable_job_ids=[j["id"] for j in children
                                          if j.get("id") and j.get("status") in ("queued", "running", "downloading")],
                     cancelling_job_ids=[j["id"] for j in children
                                        if j.get("id") and j.get("status") == "cancelling"],
                     errors=[{"job_id": j.get("id"), "status": j.get("status"),
                              "error": j["error"]} for j in children if j.get("error")],
                     created_at=min((str(j.get("created_at") or "") for j in children), default=""),
                     updated_at=max((str(j.get("updated_at") or "") for j in children), default=""))
        _totals(group)
    return list(groups.values())


def group_jobs(jobs, status=""):
    """Return complete message groups, preserving identity-less jobs as batches.

    Input: decoded JobStore row dicts, newest first (all pages, unfiltered).
    Output order follows first occurrence. status matches ANY child's exact
    JobStore status, retaining ALL children/errors in matching groups.
    Invalid nonempty status raises ValidationError like JobStore.list.
    """
    if status and status not in STATUSES:
        raise ValidationError("无效 status 过滤条件")
    groups = _build_groups(jobs)
    return [g for g in groups if not status or g["status_counts"].get(status)]


def _transfer_file(download, chat, mid):
    size = _first_number(download.get("total_size"), download.get("size"), positive=True)
    done = _first_number(download.get("downloaded"), download.get("down_byte"), download.get("bytes"))
    speed = _first_number(download.get("download_speed"))
    explicit_status = download.get("status")
    complete = (explicit_status == "completed" or
                explicit_status not in ("completed", "downloading") and
                size is not None and done is not None and done >= size)
    filename = str(download.get("filename") or download.get("file_name") or "")
    return {"id": _file_id(chat, mid), "message_id": mid,
            "filename": os.path.basename(filename),
            "save_path": str(download.get("save_path") or download.get("file_name") or ""),
            "size": size, "total_size": size, "bytes": done, "downloaded": done,
            "progress": _percent(done, size), "download_progress": _percent(done, size),
            "status": "completed" if complete else "downloading",
            "download_speed": 0 if complete else (speed or 0), "job_ids": []}


def group_downloads(downloads, jobs):
    """Overlay flat legacy transfers on COMPLETE persistent media manifests.

    Flat rows accept chat/id (runtime's compatible fields) or chat_id/message_id,
    real bytes and optional names/paths. Missing byte/size data stays unknown;
    a supplied percent without real byte data is deliberately not trusted.
    Return groups with a transfer or pending/active jobs with known files.
    Historical completed groups unrelated to current transfers are omitted.
    """
    groups = _build_groups(jobs)
    by_id = {g["id"]: g for g in groups}
    aliases = defaultdict(set)
    for group in groups:
        if group["chat_id"] is not None:
            for mid in group["message_ids"]:
                aliases[(str(group["chat_id"]), mid)].add(group["id"])
    touched = set()
    for download in downloads:
        if not isinstance(download, dict):
            continue
        chat = _chat_id(download.get("chat_id", download.get("chat")))
        mid = _message_id(download.get("message_id", download.get("id")))
        matches = aliases.get((str(chat), mid), set()) if chat is not None and mid is not None else set()
        key = next(iter(matches)) if len(matches) == 1 else (
            _stable("message", str(chat), mid) if chat is not None and mid is not None
            else _stable("transfer", download))
        if key not in by_id:
            by_id[key] = {"id": key, "chat_id": chat, "chat_title": str(download.get("chat_title") or ""),
                          "message_id": mid, "message_ids": [mid] if mid is not None else [],
                          "media_group_id": None, "job_ids": [], "files": [], "jobs": [],
                          "status": "downloading", "step": "legacy_download", "progress": None}
            groups.append(by_id[key])
        group = by_id[key]
        touched.add(key)
        item = _transfer_file(download, chat, mid)
        candidates = [f for f in group["files"] if f["message_id"] == mid]
        if len(candidates) > 1:
            candidates = [f for f in candidates if (item["save_path"] and f["save_path"] == item["save_path"])
                          or (item["filename"] and f["filename"] == item["filename"])]
        if len(candidates) == 1:
            previous = candidates[0]
            # Telegram's callback may omit size, while the durable descriptor
            # still knows it. Never use old job pipeline progress as bytes.
            if item["total_size"] is None:
                item["size"] = item["total_size"] = previous["total_size"]
            for field in ("filename", "save_path"):
                item[field] = item[field] or previous[field]
            item["id"], item["job_ids"] = previous["id"], previous["job_ids"]
            # A legacy callback with NO byte evidence must not erase durable
            # completion, but an explicitly active retry is authoritative.
            if (previous["status"] == "completed" and item["downloaded"] is None
                    and download.get("status") != "downloading"):
                item = {**previous, "filename": item["filename"], "save_path": item["save_path"]}
            item["progress"] = item["download_progress"] = _percent(item["downloaded"], item["total_size"])
            if (download.get("status") != "downloading" and item["total_size"] is not None
                    and item["downloaded"] is not None and item["downloaded"] >= item["total_size"]):
                item["status"], item["download_speed"] = "completed", 0
            group["files"][group["files"].index(previous)] = item
        else:
            # No unambiguous multi-file mapping: retain the observed file,
            # rather than attributing its bytes to the wrong manifest member.
            item["job_ids"] = list(group["job_ids"])
            existing = next((f for f in group["files"] if f["id"] == item["id"]), None)
            if existing:
                group["files"][group["files"].index(existing)] = item
            else:
                group["files"].append(item)
    result = []
    for group in groups:
        if group["id"] not in touched and not (group["files"] and any(j.get("status") in _ACTIVE for j in group["jobs"])):
            continue
        group["files"].sort(key=lambda f: (f["message_id"] is None, f["message_id"] or 0, f["id"]))
        _totals(group)
        # Downloads is a compact file-transfer view, not a second jobs payload.
        group.pop("jobs", None)
        result.append(group)
    return result
