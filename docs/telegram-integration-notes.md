# Telegram integration notes

The optional runtime below is implemented and tested with injected Telegram fixtures and disposable state. No Telegram connection, production container/config/session change, or service deployment is claimed.

## Optional live wiring

- `TDL_ORGANIZER_RUNTIME` is off by default. Only `1/true/yes/on` enables the shared runtime after the existing authorized client starts. It does not construct another client or change `no_updates=True`: listening is bounded polling, not push updates.
- `_build_organizer_runtime()` shares one `ConfigStore`, SQLite `JobStore`, and `OrganizerEngine` with a `ManagementService`; `service.runtime` points back to the same runtime. State defaults to `organizer-state` beside the development config, overridden with `TDL_ORGANIZER_STATE_DIR`. Poll interval uses `TDL_ORGANIZER_POLL_SECONDS` (default 30 seconds).
- With opt-in, `module.web.create_live_web_app()` serves the management UI at `/` and authenticated API at `/api/organizer`. The old UI remains at `/legacy/`; its absolute action endpoints also remain compatible. Management uses its own persisted random secret, `organizer_session` cookie, bootstrap/password and CSRF checks, never the legacy hardcoded `tdl` secret. Legacy cookies are named `tdl_legacy_session` in this mode. Without opt-in, `init_web(app)` still serves only the original application.
- Ordinary jobs (empty organizer) call the legacy per-message `set_meta_data`/`exec_filter` and `download_task` helpers, retaining naming, progress, Telegram forwarding and cloud-upload handling; author allowlists are not applied. Organizer media also use `download_task`, not a parallel transfer implementation. Runtime-owned jobs do not mutate the legacy YAML cursor. Ordinary output paths continue to follow the original application naming settings; per-channel `output_dir` is the organizer archive destination.

## Bounded history semantics

- Management creation alone persists the internal, server-owned `startup_history_policy: explicit_only`; edits, stable-ID assignment and legacy import never add/change it. `Application` retains this policy across restart. With no explicit message-ID range, those tasks never invoke legacy history, retries or queue submission at startup, independent of `listen`, plugin, enabled/media flags or runtime opt-in. Missing policy means `legacy_resume`: existing legacy tasks retain their startup continuation, and explicit bounded backfill remains available. The marker is not a user setting or UI decision.
- Only opt-in runtime wiring binds `Application.organizer_config_store` to the same store as management. Legacy `update_config()` then merges only `last_read_message_id` (monotonic) and `ids_to_retry`, by startup-pinned stable ID **and** matching `chat_id` with `merge_runtime(require_identity=True)`, under that store’s fresh-read lock/atomic-write path; initially ID-less legacy tasks bind once before web startup (never lazily rebind), and deleted/recreated/moved identities are skipped, while default public merges retain legacy chat-only/ID-only compatibility; it never dumps stale settings/channels or resurrects deletions. Management owns settings in this mode; in-memory legacy setting edits are not implicitly persisted. `immediate=False` stays non-persisting, no task objects are hot-reloaded, and unbound legacy mode retains the original writer.
- At least one nonempty valid `start_id`, `end_id`, `date_start`, or `date_end` is mandatory. Empty objects, limit-only requests and null/blank dates do not authorize latest-N scans. `limit` is 1..10000; default is the explicit two-ID span, otherwise 1000. An implicit span larger than 10000 must provide a cap.
- ID bounds are inclusive. `start_id` alone scans forward at most `limit` IDs; `end_id` alone scans backward at most `limit` IDs (not below 1). Both IDs scan from start through `min(end, start+limit-1)`. Supplying dates additionally filters that ID window. Albums are fetched in full even if another member lies just outside the requested seed-ID window.
- Date-only requests page descending history with exclusive `offset_id`, inspecting at most `limit` source messages. They fail visibly if the requested lower boundary (or an upper boundary older than all candidates) cannot be reached within the cap. Sparse candidate IDs whose inclusive span exceeds `limit` also fail rather than turning a small date request into an unbounded ID scan. No date-only failure silently falls back to all history.
- Explicit timezone offsets are converted to UTC. Naive timestamps and date-only values mean UTC; a date-only `date_end` includes the entire day. Full timestamps are compared, not only their date prefixes. Messages without a usable date cannot pass an explicit date filter.
- The resolved ID range is persisted for restart/retry. Every scanned page atomically commits source records and cursor in SQLite. Source identity plus rule snapshot and pinned plugin version dedupe live/backfill posts. Newly listened sources initialize their cursor at the current edge without scanning existing history. Each source failure is isolated from later sources.
- Stop cancels workers before closing the external client and records active jobs as interrupted. Synchronous engine work runs off the event loop and is drained before shutdown returns, so a retry cannot race a still-publishing engine thread.
- Per-job web cancellation is durable and separate from process shutdown/global pause. Queued jobs atomically become `cancelled`; running/downloading jobs first become `cancelling`, then `cancelled` only after the tracked operation and any synchronous engine work drain. The worker/poller continues with unrelated jobs, including when the cancelled download is paused or reports no bytes. An organizing job has crossed the atomic-publication boundary and returns a conflict rather than pretending publication stopped. Restart preserves completed cancellation intent, never requeues it; late updates cannot resurrect a cancelled job. No cache, partial, archive, or Telegram message deletion is implied. A cancelled backfill stops scanning only; independent jobs it already persisted remain explicit separate cancellation targets.

## Known-source caption edit polling

- Only completed/archived Telegram sources recorded in the job ledger under the current plugin/output directory are eligible. Unknown history is never discovered by edit polling, and disabled or non-listening channels are not checked.
- Each poll checks at most `batch_size` known posts per channel (maximum 100). A durable round-robin position in existing control state covers old archives across restarts. Deleted/invisible posts and individual errors do not starve later entries; both `poll_once` and the background loop share this isolation. The network/source-check budget is bounded; selecting candidates still queries the channel's local ledger.
- Checks use `get_messages` and complete `get_media_group` parsing. Changed album membership is rejected rather than treated as a caption-only refresh. The newest source revision, including pending/failed/skipped jobs, is the comparison baseline: unchanged captions enqueue nothing, even after a plugin-version change.
- Direct submission and detected edits retain the existing author/current-policy checks. Each execution/retry resolves the selected rule's latest saved version once, keeping it pinned throughout that operation; parameters and source/output bindings remain frozen. Caption edits create distinct retryable revisions (including edit-back-to-original) without changing the engine archive identity; repeated submission of the same current revision dedupes.
- A caption-only revision of already archived, unchanged media uses `metadata_refresh` and an empty media-path map. The real engine validates and reuses its own committed media even after downloader cache removal. An unavailable archive fails visibly for retry; edit polling does not fall back to downloading. Source disappearance never deletes archives.

## Offline regression commands and boundaries

From the development source root:

```sh
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests/integration -v
docker run --rm --network none --read-only --tmpfs /tmp \
  -e TMPDIR=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$PWD:/app:ro" -w /app --entrypoint python \
  telegram-media-organizer:test -m unittest discover -s tests/integration -v
```

Host tests skip dependency-heavy Flask/legacy cases when those modules are absent; the disposable image exercises them without installing anything into a running container. Tests cover an actual `OrganizerEngine`, late-member captions, pinned editable rules, movie/NFO/message artifacts, real legacy metadata/filter/naming helpers, injected live web routing and shutdown thread draining. Network transfers and upload transports remain fixtures, not live service verification. No archive deletion is scheduled when a source disappears.

## Current downloader hooks

- `media_downloader.py:add_download_task()` (upstream source around 258) is the common queue boundary.
- `download_chat_task()` (around 541) handles history and retry messages; both retry and normal enqueue must pass through the organizer policy or author filtering can be bypassed.
- `download_task()` (around 298) and `download_media()` (around 352) own progress/retry and final path behavior. Organizer must not change legacy paths when a channel has no plugin.
- `main()` starts a Pyrogram client with `no_updates=True` in the running image's `media_downloader.py` and starts historical download workers. A real push listener cannot be claimed until a separate runtime starts the client with updates enabled or polling is explicitly used.
- The current Bot monitor (`module/bot.py:check_new_messages/start_message_monitor`) is a 60-second forwarding poll with only in-memory state; it is not a durable monitoring cursor and should not be reused as the organizer's source of truth.
- `module/get_chat_history_v2.py` has an unsafe empty-page/backoff path for bounded history: it can treat message IDs as counts and make non-monotonic/out-of-range requests. Organizer backfill must enforce explicit `[start_id,end_id]`, monotonic progress, and no-progress termination itself.

## Recommended integration boundary

Add an adapter around the common queue boundary rather than writing a second downloader:

```python
async submit(client, message, node, *, source, job_id=None)
async start_history(chat_id, *, start_id, end_id, policy_revision)
async apply_config(validated_snapshot)
async on_item_finished(job_id, message_id, status, path)
```

For an organizer-enabled channel, fetch/assemble the complete album (caption included) before parsing and author filtering; persist the job before moving the source cursor; enqueue media only after acceptance. Use the same durable dedupe ledger for live and historical paths. Run plugin/file work off the event loop. Organizer completion must be asynchronous and must not block all workers while waiting for an album.

A single source post is keyed by `(chat_id, media_group_id)` when an album exists, otherwise `(chat_id, message_id)`. A real Telegram message group may require `get_media_group()` to obtain all members before the caption is evaluated. Text edits can refresh metadata without re-downloading video; source deletion never deletes archives.

## Runtime state and shutdown

Do not use `Application.load_config()` as an unchecked hot-reload: it rebuilds `ChatDownloadConfig`, can lose runtime state and does not safely handle concurrent web writes. Keep organizer configuration snapshots/versioned policies in the independent SQLite store and re-read the current policy before scheduling a message.

Do not use the legacy `update_config()` cursor as proof that all work completed: it advances based on a max message ID and can move past failures. Persist pending jobs first and advance per-channel organizer cursor only after the source message is durably represented.

Legacy queue workers currently do not pair `queue.get()` with `task_done()`; don't introduce `queue.join()` without fixing cancellation/failure accounting. On shutdown: stop accepting new messages, persist/cancel work and wait for workers/runtime, then stop the Telegram client. The existing runtime stops the client before cancelling workers; organizer shutdown must not copy that order.

## Runtime-difference evidence

The production container's `media_downloader.py` differs from the cloned upstream only by adding `no_updates=True` at the client constructor. `module/app.py` and `module/pyrogram_extension.py` also differ from upstream; `module/web.py` and `module/filter.py` match. Keep these files backed up and compare before replacing the production image. No production file, session, configuration, or Telegram request was changed during this analysis.
