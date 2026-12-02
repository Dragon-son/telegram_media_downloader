# Organizer extension contract

## Approved requirements

Extend tangyoha/telegram_media_downloader without replacing/breaking normal downloads. Never alter the running production container/config/session. Develop on feat/message-organizer with an isolated test instance. A monitored channel/group has enabled, listen, download rules, an optional organizer plugin (empty means ordinary downloads), author allowlist, output_dir, history-range actions. New UI manages these plus existing application settings and plugin scripts (create/edit/rename/validate/preview/version rollback).

Emby parser: first nonempty caption line is title; author is hashtag in the author line (e.g. 社区作者： #小智), NOT sender and NOT arbitrary hashtags from plot; remaining text after author is plot preserving line breaks. Photos/videos/caption belong to the same Telegram media group. Parse complete album BEFORE author filtering and BEFORE media download. Unmatched author is not downloaded. Empty author allowlist accepts all parsed authors. Multiple videos become separate movie entries named 标题 第一部 / 第二部, sharing poster and plot. First folder is author, second folder is work title; retain original extension, no transcoding. The NFO sidecar uses the corresponding video filename's basename (for example, `Title.nfo` beside `Title.mp4`); director and actor both equal author; no invented TMDB IDs. Preserve message.txt and message.json. Full post staging before publish, deterministic same-title collision identity, no overwrite across unrelated posts, source deletion never deletes archives. Text edits can update metadata without media redownload.

## Plugin engine contract (owner: engine implementation)

Python package `organizer/` (standard library only for domain engine).

`from organizer import OrganizerEngine`

`engine = OrganizerEngine(state_dir)`

`engine.plugins.list()` -> list of `{id,name,filename,version,...}`
`engine.plugins.get(plugin_id)` -> same plus `code`
`engine.plugins.create(plugin_id,name,filename,code)` -> plugin dict
`engine.plugins.update(plugin_id,code,name=None,filename=None,expected_version=None)` -> plugin dict
`engine.plugins.rename(plugin_id,name,filename=None)` -> plugin dict (stable ID retained)
`engine.plugins.validate(code)` -> `{valid:bool,errors:[str]}` (do not run untrusted code in HTTP process)
`engine.plugins.rollback(plugin_id,version)` -> plugin dict

`engine.preview(plugin_id,message,options=None)` -> `{metadata:{title,author,plot},items:[{title,author,plot,video_id,poster_id,...}],plugin_id,plugin_version}`
`engine.organize(plugin_id,message,media_paths,output_dir,options=None)` -> `{items:[{title,author,plot,directory,video,poster,nfo,...}],plugin_id,plugin_version}`

Message JSON: `{chat_id,chat_title,message_id,media_group_id,caption,date,source_url,media:[{id,type,file_name,mime_type,size}]}`. `media.type` is video/photo/document etc; id normalized to string for map keys. media_paths maps string media ID to local downloaded file path. No secrets or Telegram session objects go into plugin payloads. Preview uses same plugin version semantics as actual execution; accept options.plugin_version for pinned queued jobs.

Plugin scripts are editable Python rules with separate parse and plan/organize-plan phases returning JSON data, not unrestricted filesystem writers. Enforce a documented restricted execution boundary, subprocess timeout/resource limits/minimal environment; engine performs validated actual file writes. Path traversal and symlink escapes forbidden, no leaking credentials. The repository does not ship a built-in Emby plugin script: an existing unregistered `plugins/scripts/emby.py` may be adopted after validation, while a fresh state has no Emby plugin until an administrator explicitly creates or imports one. Engine read/write locations under its explicit state_dir and supplied output_dir only. Reject missing poster/video and incomplete files; do not publish partial posts. Metadata refresh is idempotent and preserves videos.

## Management and Telegram integration contract (owner: control implementation)

Own files outside organizer/: `organizer_control/`, `organizer_server.py`, `module/organizer_web.py`, modifications to media_downloader.py/module/app.py/module/web.py as required. Config store should atomic read-modify-write existing YAML, preserve unknown fields and concurrent cursor updates; secrets masked on GET, blank/mask updates preserve existing secrets. Use stable channel IDs and stable plugin IDs. Startup does not run historical scan unless requested for new monitored task. Existing legacy downloads remain accessible. Explicitly report restart-required settings and offline/disconnected runtime.

API prefix `/api/organizer`. All errors JSON `{error:message}` with non-2xx status. Authenticated JSON API, random persisted session secret (not upstream hardcoded tdl), CSRF header `X-CSRF-Token` on writes, strict cookie policy, no unauth script edit/run. Existing config web_login_secret may be used for admin login when configured; first-time secure setup uses private local bootstrap token, not an exposed unauthenticated takeover endpoint. Offline development server must not connect to Telegram or reuse production session.

- GET `/status` -> `{authenticated,setup_required,csrf_token,runtime:{connected,mode,...},stats:{...},download_state}`; safe public subset if logged out.
- POST `/auth/setup` `{setup_token,password}`, POST `/auth/login` `{password}`, POST `/auth/logout`.
- GET `/settings` -> `{settings,configured_secrets:[names],revision,restart_required_fields:[names]}`. settings excludes chat (managed separately) and masks nested secrets.
- PUT `/settings` patch mapping -> `{settings,revision,restart_required:[names]}`. Optional revision guards stale writes.
- GET `/channels` -> `{channels:[{id,chat_id,title,enabled,listen,organizer,authors,output_dir,download_filter,media_types,...}]}`.
- POST `/channels` create; PUT/DELETE `/channels/<id>` edit/remove; POST `/channels/<id>/backfill` `{start_id,end_id,limit,date_start,date_end}` -> persisted job.
- GET `/plugins` -> `{plugins:[plugin dict without code]}`; POST `/plugins` `{id,name,filename,code}`.
- GET/PUT `/plugins/<id>`; POST `/plugins/<id>/rename` `{name,filename}`; POST `/plugins/validate` `{code}`; POST `/plugins/<id>/preview` message payload (can include `code` for unsaved preview if safely supported); POST `/plugins/<id>/rollback` `{version}`.
- GET `/jobs?status=&limit=&offset=` -> `{jobs:[...],total}`; optional `group_by=message` groups complete channel/album/message identity BEFORE pagination and status filtering, retaining all children/errors/files in matching groups. POST `/jobs/<id>/retry` still targets a real child ID.
- GET `/archives` -> `{archives:[{job_id,index,title,author,plot,directory,poster_url,deletable,deletion_revision,deletion_reason,...}],total}`; `GET /archives/<job_id>/<index>/poster` validated manifest-backed image only. `DELETE /archives/<job_id>/<index>` requires JSON `{delete_files:true,expected_revision}` plus CSRF; the UI confirms scope and reads back after deletion. Deletes only that work's record and whole work folder, including extra Emby sidecars, never sibling works, download cache or Telegram messages. The folder must still exist as a real directory; physical file contents are not part of the deletion precondition.
- GET `/downloads` -> `{downloads:[...],message_groups:[...],message_groups_context:{...},download_speed,...}` using actual legacy/runtime progress. Group manifests retain per-file progress, unknown byte fractions stay null, and no-context transfers safely fall back to channel/message identity; older injected runtimes may omit the grouped extension. POST `/downloads/state` `{state:pause|continue}`.
- POST `/jobs/<real-id>/cancel` -> HTTP 202 `{job}` with existing JSON/auth/CSRF protection. queued becomes cancelled atomically; running/downloading becomes cancelling until its operation actually stops. Organizing (atomic publication) and ended noncancelled jobs reject cancellation with 409. Cancelling/cancelled requests are idempotent; cancelled jobs stay in history and never auto-retry. UI reads the exact ID back and distinguishes accepted requests from confirmed stops. Grouped downloads advertise real `cancellable_job_ids` / `cancelling_job_ids`; a display group ID is never a mutation target. Files, caches, remote messages, global pause, and unrelated jobs are unchanged. Cancelling a backfill stops further scanning, not already independent message jobs.
- GET `/events` -> `{events:[{time,level,message}]}` sanitized activity/log entries, no credentials.

Telegram integration: polling/listener on the existing authorized user client, grouped albums with get_media_group; all blocking plugin/file operations off event loop. Durable SQLite jobs (queued/running/downloading/organizing/cancelling/cancelled/completed/skipped/failed/interrupted), progress/failure reason and retry; bounded concurrency; dedupe by source chat+group/message ID and rule/version, source config snapshots. Recover interrupted jobs; per-channel polling cursors saved only after messages are persisted and reread current channel rules before scheduling. Historical range bounded and persisted; failure of one source not stall others. No new listener is claimed active in offline mode. Reusing core normal download helpers is preferable to reimplementing normal file naming/filter/upload behavior.

## Frontend contract (owner: frontend implementation)

Own only `module/templates/organizer.html`, `module/static/organizer/app.js`, `module/static/organizer/style.css` and optionally front-end tests/docs in separate agreed files. Serve from new root when management initialized; do not edit original legacy template. API as above; JSON envelope objects, credentials same-origin; obtain csrf_token from status then attach header. First unauth view login/setup; no fake authenticated fixtures in production UI. API mismatch report explicit error rather than fabricate data.

Chinese admin app, responsive desktop and phone, self-contained local CSS/JS/fonts (no CDN). Minimal dark dashboard using CSS semantic variables and var(--border), high contrast, visible labels/focus, meaningful empty/loading/error states; no #333 hardcoded separators or emoji as UI icons. Navigation Overview / 监听任务 / 下载队列 / 归档作品 / 整理插件 / 项目设置 / 日志. CRUD dialogs/forms support stable IDs. Plugin editor textarea with name+filename+version, save/rename/validate/preview/rollback, caption sample preview and metadata/output layout, dirty state confirmation. Channel form supports chat IDs/links, enabled/listen, organizer dropdown default none, author list, output_dir, download_filter and media types; backfill range. Settings: basic form for existing commonly used values plus redacted advanced JSON editor preserving unknown settings; secret fields are password inputs never replaced with redaction placeholders. Show restart required feedback. Poll only while visible, avoid overwriting active editor/drafts; use textContent/DOM safe building, never unescaped caption innerHTML.
