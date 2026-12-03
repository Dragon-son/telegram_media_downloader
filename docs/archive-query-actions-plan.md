# Archive query and plugin actions implementation

Scope: approved archive search, combined multi-select source/type/package/rule filters, archive-time/media-size ordering, plugin-declared search/filter/sort/actions, Emby reaction-total ordering and background refresh of all Emby archives. No production deployment, media reorganization, rule upgrade or historical job replay is authorized by this development step. Work is performed directly, without subagents.

Baseline: d01db467f5962afc5b3fdbcedcc1ee27ba3b2c2d. Related public modules match the running production image. An independent development worktree and private original-file backup were created before editing.

Implementation:
1. Add a bounded backend query contract. Read verified complete archive metadata before pagination; preserve stable archive identity/revision and distinguish unknown values from zero. Catalog capabilities use package namespaces and trusted hooks, not executable client expressions.
2. Enrich archive rows with source identity/type, first archive time, committed media-byte sum and filenames. Recover legacy source type from persisted configuration/SDK metadata when available; unknown remains unknown. Do not infer channel versus supergroup from the numeric -100 prefix.
3. Add durable separate background-action storage, preview/confirm target scope, progress and bounded retry/limit handling. Snapshot stable IDs; revalidate ownership and source before every write. Missing plugins/actions fail closed. No media filesystem mutation or ordinary download queue entry.
4. Implement Emby search/filter/sort metrics and refresh action via existing validated reaction persistence; cache identical source reads within one action and retain source identity equivalence. Failures preserve old snapshots.
5. Replace current-page frontend search with server queries; add dynamic filters/sort/search fields, removable condition chips, reset and a generic plugin function menu with progress. Reconcile mutation readback globally while retaining active filters; invalidate stale queries.
6. Add focused unit, two-package authenticated HTTP and DOM tests; retain old safety coverage and run full organizer/control/integration and frontend suites in isolated copies/containers. Exercise an actual local served candidate without production sessions or media.
7. Document extension contracts, defaults, failure modes and scope, and deliver a runnable candidate with production unchanged.

Acceptance: AND across dimensions, OR within a dimension; global then paginated ordering; media-only summed bytes; default newest first with stable ID tie-break; unknown last; plugin/rule choices read local installations; all-plugin action scope independent of current filters/page; confirmed counts; progress plus per-entry failure; no re-download/reorganize; known-zero versus missing reactions; second non-Emby capability works; unhealthy plugin does not disable core queries; original archive IDs/revisions/history remain unchanged.
