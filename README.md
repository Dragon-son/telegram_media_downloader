<h1 align="center">Telegram Media Downloader</h1>

<p align="center">Telegram downloads · Editable rules · Durable jobs · Media archive workbench</p>

<p align="center">
  <a href="./LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-blue.svg"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white">
  <img alt="Flask + JavaScript" src="https://img.shields.io/badge/Web-Flask%20%2B%20JavaScript-147D92">
  <img alt="Linux / POSIX" src="https://img.shields.io/badge/Platform-Linux%20%2F%20POSIX-555555">
</p>

<p align="center">
  <a href="./README_CN.md">简体中文</a> ·
  <a href="#features">Features</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="#workflow">Workflow</a> ·
  <a href="#development">Development</a>
</p>

## Overview

Built on [tangyoha/telegram_media_downloader](https://github.com/tangyoha/telegram_media_downloader), this fork adds an **Organizer media workbench** to the original downloader and Telegram Bot:

```text
Telegram channel / group / message
    → Complete message group and caption
    → Filtering, rule matching, author checks and output preview
    → Durable job queue → Media download
    → Rule-driven organization → Media, posters, NFO / TXT / JSON
    → Archive search, source inspection and plugin actions
```

The workbench uses **Flask and plain JavaScript / CSS**. Frontend assets ship with the repository; no Node.js build or external CDN is required to run it. Ordinary downloads and organized archives can coexist. The original download page remains available at `/legacy/`.

> **Fresh installations:** The public repository includes the Emby package's backend, cards and option definitions, but **not users' private Emby organization rules**. An administrator must create or import a rule before assigning it to a channel. Building or upgrading an image does not replace saved rules, their history or jobs already pinned to a version.

## Features

### 1. Seven-page media workbench

- **Overview:** Runtime health, job and archive statistics, recent jobs and events.
- **Listening tasks:** Channel / group settings, media and expression filters, ordinary downloads or rule-driven organization, author policies, ordered rules and explicit historical backfills.
- **Download queue:** Actual byte progress and speed, grouped by channel and message; status filters, retry, global pause / resume and per-job cancellation. Unknown byte progress stays unknown.
- **Archives:** Cards and details, full-library search, combined multi-select filters, sorting, pagination, source links and controlled directory deletion.
- **Rules and plugin settings:** Script editing, static validation, saved-rule caption previews, immutable version history and rollback, package association and separate package settings.
- **Project settings:** Redacted configuration editing, revision conflict checks and an apply-settings program restart.
- **Logs:** Runtime events, level filters and search within the current logs.

### 2. Existing download and Bot capabilities

- Audio, video, photos, documents, voice, video notes and animations, plus optional text-message saving.
- Custom ordinary-download filenames and directory layouts, expression filters, and `socks4` / `socks5` / `http` proxies.
- Existing Bot download, forwarding and forwarding-listener commands, plus optional `rclone` / `aligo` uploads. Each integration needs its own configuration.
- Downloads use an authorized user account's existing access. This project cannot join private groups for you, recover deleted content or bypass account access permissions. Archive only content you are entitled to save.

### 3. Durable jobs, polling and bounded backfills

Organizer jobs, events, source cursors and pinned policies are persisted in SQLite. Listening uses **bounded polling**, not Telegram push callbacks. Newly listened sources start at the current message edge rather than automatically scanning their history.

Workbench-created tasks require explicit message-ID or date bounds for historical downloads, subject to scan limits. Imported legacy tasks retain their existing startup-resume behavior. Jobs retain the selected rule identity, parameters and source/output bindings. Each execution or retry resolves that rule's latest saved version once and uses it consistently throughout the operation; rejection never falls back to old code.

Queued jobs cancel immediately; active jobs first become `cancelling`, then `cancelled` only after the operation actually stops. Publication already in progress cannot safely be cancelled. Cancellation does not delete cached media, archives or Telegram messages. Cancelling a backfill does not cascade to the independent message jobs it has already created.

### 4. Editable rules and ordered first-match routing

- Rules implement `parse(message, options)` and `plan(message, parsed, options)`, declaring relative output paths, media references and text files without receiving arbitrary filesystem or network capabilities.
- A plugin package can own several independent rules. Each keeps a stable ID, editable code and immutable history. Saving does not automatically rewrite archives; the next execution/retry or explicit archive refresh uses the latest saved rule.
- A listening task can try **up to eight rules in order**. Only a normal `unmatched` result proceeds to the next rule. Rejection, exceptions or a selected rule's validation failure do not fall through to a looser rule.
- If no rule matches or a policy rejects the message, **no media is downloaded and there is no fallback to ordinary downloading**. Author allowlists belong to individual rules, not Telegram senders.
- Static validation does not execute code. Caption previews use saved rules only and do not download or publish files.

See [routing](./docs/organizer-routing.md), [plugin development](./docs/organizer-plugin-development.md) and the [domain engine](./organizer/README.md).

### 5. Full-library queries and plugin batch actions

Search, filter and sort run **before pagination**, across all authorized local archive records. Search covers titles, authors, filenames, saved descriptions, sources and package-provided fields. Source type, specific source, package and rule filters combine with **AND across dimensions and OR within each multi-select**.

Sort by first archive time, committed media bytes or package-specific metrics. Unknown values remain distinct from zero. The Emby package adds rating search, total-reaction sorting / range filters, reaction-known / unknown filters and per-item or whole-package reaction refresh that updates the existing local NFO rating.

**“Refresh all reactions and update local NFO rating” covers every archive owned by that package and its associated rules, regardless of the current filters or page.** The action requires a scope preview and confirmation, then runs in the background without an on-page progress panel. Once the final task status and archive readback are confirmed, a single top-right notification reports the result and disappears automatically after 6.5 seconds, with no confirmation or close button. Partial failures, cancellation and interruption are reported truthfully; progress, rate-limit waits and cancellation remain available through the API. For each successfully read item, the score is the sum of the counts for all Telegram reaction types divided by 10; decimals are retained and the result is not capped. A known empty reaction list writes `0`; an unknown or failed read is never written as `0`. The categorical `customrating` value is left unchanged. Among archive-page plugin actions, only this explicit refresh writes the reaction-derived rating to the existing local NFO; viewing or querying archives does not. It does not download media or trigger an Emby library scan. When a rule has changed, refresh first replans with that latest version using archived media, publishes the new filenames and index, and synchronizes job results before rating. Thus an old `movie.nfo` can become the video's basename NFO. Scanner-added fields such as `fileinfo` and `lockdata` are preserved unless explicitly supplied by the new rule. Stable work IDs and job offsets survive plan reordering; siblings are not silently deleted and tombstones are not revived. Missing required media or invalid NFOs fail explicitly. Interrupted batch actions do not automatically replay network requests after restart.

See [archive queries and actions](./docs/archive-query-actions.md).

### 6. Controlled publication and package boundaries

The engine validates plans, media completeness and relative paths before publication. It prefers hardlinks and falls back to copying across filesystems; it does not move away or rewrite the input media. Repeated processing of the same source reuses an archive. Caption-only changes to known sources can refresh metadata using already archived media, without downloading video again. Source disappearance never automatically deletes archives.

Installed rules determine Emby NFO files, posters, message sidecars and directory layouts. The Emby package supplies rating options, archive cards, source information and reaction actions; the host does not force every plugin into an Emby layout.

Deletion requires explicit confirmation and the current archive revision. It removes only the selected managed work directory, not sibling works, input caches or remote messages. **Additional sidecars inside that selected directory are also deleted.**

Rules run with AST allowlists, a separate restricted process, timeouts and resource limits. This is **not a complete sandbox for arbitrary hostile Python**; rule editing is for trusted administrators only.

See the [engine's integrity guarantees and limits](./organizer/README.md) and [package ownership](./docs/organizer-plugin-packages.md).

## Quick Start

### Requirements

- Linux / NAS with Docker and Docker Compose is recommended. The Organizer engine requires **Python 3.11+** and POSIX facilities such as file locks.
- Commands below use `docker compose`. A standalone Compose v2 installation can use `docker-compose` instead.
- `Dockerfile.organizer` layers this repository's source onto the upstream downloader image and must be built locally. **Pulling upstream `latest` alone does not install this fork's workbench.**
- Existing deployments must retain their own mounts, configuration, sessions, rules and state paths. Do not replace production Compose files with the example blindly.

### 1. Clone and prepare directories

```bash
git clone https://github.com/Dragon-son/telegram_media_downloader.git
cd telegram_media_downloader
mkdir -p downloads organized log sessions temp rclone organizer-state-live
```

Edit `config.yaml` with your actual `api_id` and `api_hash`; see [Configuration](#configuration). A fresh installation can start with `chat: []` and add tasks after signing in. Ensure the container process can read / write the required configuration, session, state and output paths; do not use blanket `777` permissions.

### 2. Build and check configuration offline

```bash
docker compose -f compose.organizer.yaml build
docker compose -f compose.organizer.yaml run --rm telegram_media_downloader \
  python organizer_entrypoint.py --check
```

`--check` validates credential formats, proxy settings and the session-directory location. It **does not connect to Telegram or prove the credentials are valid or the account is logged in**.

### 3. Authorize in your local terminal

```bash
docker compose -f compose.organizer.yaml run --rm -it telegram_media_downloader \
  python organizer_entrypoint.py --login
```

Enter your phone number, Telegram code and two-step verification password, if applicable, in your own terminal. This mode authorizes only the user account and exits without starting downloads, the Bot or listeners. The session is saved at `./sessions/media_downloader.session`.

**Never send codes, passwords, API hashes or session files to chat, public logs or third-party session generators.** Login and online operation share an exclusive session lock. Stop an existing instance before authorizing the same session.

### 4. Start the service

```bash
docker compose -f compose.organizer.yaml up -d
docker compose -f compose.organizer.yaml ps
docker compose -f compose.organizer.yaml logs --tail=100 telegram_media_downloader
```

Open `http://<server-ip>:5000/`, or the host port you configured. If changing the internal `web_port`, also update the mapping target. Ordinary `compose run` does not publish service ports; use `up -d` for the persistent web service.

- With `web_login_secret` configured, sign in using that password.
- Otherwise, obtain the one-time initialization token from the private `./organizer-state-live/bootstrap.token` file and set a password of **at least 12 characters** in the setup form. APIs and logs never return the token.
- An empty password does not make the workbench anonymous. The legacy page at `/legacy/` has separate authentication and also needs a password and restricted access.
- Container health reads private runtime evidence and checks the account, worker / poller and configured Bot. An HTTP page responding does not by itself prove a Telegram connection.

### 5. Replace an account or upgrade safely

Stop the online instance before explicitly backing up and replacing its user session:

```bash
docker compose -f compose.organizer.yaml stop telegram_media_downloader
docker compose -f compose.organizer.yaml run --rm -it telegram_media_downloader \
  python organizer_entrypoint.py --login --replace-session
docker compose -f compose.organizer.yaml up -d
```

`--replace-session` backs up only the target user session and its SQLite companion files; it does not clear the whole sessions directory or delete Bot sessions. Before upgrades, back up configuration, complete control state and sessions. Stop the service for a consistent snapshot and preserve SQLite file families. Image upgrades do not upgrade saved rules; do not clear `organizer-state-live` to apply a release.

## Configuration

### Minimal starting configuration

Obtain your API ID / Hash from [my.telegram.org/apps](https://my.telegram.org/apps). Use a positive integer API ID. Login validation requires a 32-character hexadecimal API hash. Replace both the API hash and web-password placeholders below; use a random web password of at least 12 characters.

```yaml
api_id: 12345678
api_hash: "replace_with_your_api_hash"
bot_token: ""                       # Optional; obtain from BotFather
allowed_user_ids: ["me"]             # Bot permissions
chat: []                             # Add tasks through the workbench

media_types: [audio, video, photo, document, voice, video_note, animation]
file_formats:
  audio: [all]
  document: [all]
  video: [all]

save_path: /app/downloads
file_path_prefix: [chat_title, media_datetime]
file_name_prefix: [message_id, file_name]
file_name_prefix_split: " - "
date_format: "%Y_%m"
enable_download_txt: false

max_download_task: 5
max_concurrent_transmissions: 10
web_host: 0.0.0.0
web_port: 5000
web_login_secret: "replace_with_a_long_random_password" # Must replace; also protects legacy UI
language: ZH
log_level: INFO
```

- `max_download_task`: Parallel download jobs, including Organizer durable-queue workers.
- `max_concurrent_transmissions`: Telegram file-transfer concurrency, not the number of simultaneous queue jobs.
- `save_path`: Download root. Organizer input caches live under `.organizer-cache/<numeric-chat-id>/`; each task's `output_dir` separately selects the archive destination.
- `file_path_prefix` / `file_name_prefix`: Ordinary-download naming. Rule plans determine final organized layouts.
- After saving project settings, apply changes requiring restart with the workbench's restart-program button. Python is re-executed in place without restarting the container or accessing a Docker socket. Web access and active transfers may be briefly interrupted. Use the new address after changing the listening host or port.

### Sources and proxies

Use `me` for Saved Messages, `@username` for public channels, or an accessible numeric chat ID / Telegram message link. Private channel / supergroup links often use `https://t.me/c/<internal-id>/<message-id>` with a numeric chat ID prefixed by `-100`. **That prefix alone does not distinguish a channel from a supergroup.**

Enable / disable tasks, listening, filters, media types, authors, output paths and routing on the listening-tasks page. Package-specific options are declared by their package.

```yaml
proxy:
  scheme: socks5
  hostname: 192.168.1.10
  port: 7890
  # Add username / password only if authentication is required
```

Inside a container, `127.0.0.1` means that container, not the host. The proxy must be reachable from the container network.

### Entrypoints and environment variables

- `organizer_entrypoint.py`: Online by default. Supports `--config`, `--data`, `--state-dir`, `--sessions-dir`, `--host`, `--port` and mutually exclusive `--check` / `--login` / `--offline` modes.
- `TDL_CONFIG`: Launcher configuration path; `/config/config.yaml` in the Compose example.
- `TDL_ORGANIZER_STATE_DIR`: Control state; `/config/organizer-state-live` in the example.
- `TDL_ORGANIZER_RUNTIME=1`: Enables the shared runtime when running the original downloader directly. The online workbench launcher enables it explicitly.
- `TDL_ORGANIZER_POLL_SECONDS`: Poll interval, default 30 seconds.
- `TZ`: `Asia/Shanghai` in the Compose example.
- Host environment variables are not automatically passed through; add custom variables to the service environment or pass them explicitly.
- The standalone offline `organizer_server.py` instead uses `ORGANIZER_CONFIG`, `ORGANIZER_STATE_DIR`, `ORGANIZER_HOST` and `ORGANIZER_PORT`. Its `--cookie-secure` / `ORGANIZER_COOKIE_SECURE` option enables Secure cookies for HTTPS deployments. Do not confuse the two entrypoints' environment variables.

### Persistence and NAS deployments

Default mappings in [compose.organizer.yaml](./compose.organizer.yaml):

- `./config.yaml`, `./data.yaml`: Configuration and original download progress under `/config/`; the example bind-mounts the repository directory there.
- `./sessions/` → `/app/sessions/`: User / Bot sessions and exclusive locks.
- `./organizer-state-live/` → `/config/organizer-state-live/`: Jobs, authentication state, rules, plugin settings, immutable snapshots and batch-action progress.
- `./downloads/` → `/app/downloads/`: Ordinary downloads and Organizer input caches.
- `./organized/` → `/app/tg_downloader/`: A possible per-task archive root.
- `./log/`, `./temp/`, `./rclone/`: Logs, temporary transfers and rclone settings.

Point media servers at task `output_dir` paths, not the entire download root or caches. Keep the output `.organizer/` index and each work's `.organizer-item.json` ownership marker. Do not mix manually managed files into a managed work directory. Treat hardlinked media as immutable: later in-place changes to the input file also affect the archive's shared inode.

Cross-filesystem publication falls back to copying. Multi-directory publication is not an OS-level atomic transaction across directories. Configure remote-mount availability, permissions and propagation yourself; **this fork does not implement the reference project's dedicated CD2 mount-loss guard**.

## Workflow

1. **Create or import a rule.** Select its package, validate and save, then preview a redacted caption matching the source format. Select ordinary downloading explicitly when no organization is needed.
2. **Add a task.** Set the source, output root, filters and rule. Mixed-format channels can use ordered first-match rules with separate author policies and package options.
3. **Backfill explicitly.** Supply message-ID / date bounds and a scan cap. Creating a task does not authorize an unrestricted history download.
4. **Inspect the queue.** Check real transfer progress, skip reasons and errors; cancel / retry specific jobs. An accepted asynchronous request is not a completed operation.
5. **Manage archives.** Search, combine filters, sort and inspect sources. Whole-package actions confirm their actual scope; deletion targets only an explicitly selected managed work directory.

### Telegram Bot commands

With `bot_token` and `allowed_user_ids` configured, the original downloader supports:

- `/help`: Help.
- `/get_info <message-link>`: Source information.
- `/download`, `/forward`: Download / forward; send the command for its argument format.
- `/listen_forward`: Forwarding listener.
- `/add_filter`, `/set_language`, `/stop`: Filters, language and stopping Bot tasks.
- Sending a Telegram message link or forwarding media: Download that item.

Bot-command tasks and the workbench's durable jobs / routing are not a single control protocol. Use workbench tasks for pinned rules and bounded history policies.

<a id="development"></a>
## Project Layout and Development

```text
telegram_media_downloader/
├── organizer_entrypoint.py       # Online launcher, terminal login, offline checks
├── organizer_server.py           # Standalone offline administration
├── media_downloader.py           # Original downloads and shared runtime wiring
├── organizer/                    # Rules, restricted execution, IO and publication
├── organizer_control/            # Config, SQLite jobs, routing, queries and actions
├── plugins/emby/                 # Package UI / API / options, not private rules
├── module/
│   ├── organizer_web.py          # Workbench authentication and HTTP API
│   ├── templates/organizer.html  # Seven-page workbench
│   └── static/organizer/         # Plain JS / CSS, no frontend build step
├── docs/                        # API, plugin and integration contracts
├── tests/                       # Engine, control, integration and frontend tests
├── tools/                       # Isolated HTTP / runtime verification tools
├── Dockerfile.organizer         # Workbench image
└── compose.organizer.yaml       # Online workbench Compose example
```

### Offline development

With compatible Python dependencies installed, prepare a separate development configuration and run:

```bash
python organizer_server.py --offline \
  --config ./dev-config.yaml --state-dir ./organizer-state-dev \
  --host 127.0.0.1 --port 5002
```

This entrypoint does not import the Telegram client or read sessions. Offline management is not an operational downloader. Offline mode still writes configuration, authentication and job state; it is not read-only. Never share its control-state directory with an online instance. Explicit offline mode cannot perform apply-settings program restarts. The original `requirements.txt` retains historical pins requiring Python compatibility care; prefer the Docker dependency environment for the complete application.

### Tests

From the repository root, install compatible runtime dependencies plus `pytest` / `mock`. Backend suites mix unittest and pytest cases, so `unittest discover` alone is not a complete regression run. The paths and import mode below handle duplicate test filenames and shared fixtures. Use temporary / injected data rather than production configuration or sessions:

```bash
PYTHONDONTWRITEBYTECODE=1 \
PYTHONPATH=.:tests/organizer:tests/organizer_control:tests/integration \
python -m pytest -q --import-mode=importlib -p no:cacheprovider \
  tests/organizer tests/organizer_control tests/integration

# Frontend DOM tests: Node.js 20+ and isolated jsdom dependencies
npm install --prefix .cache/frontend-test-deps --no-save --package-lock=false jsdom@26
NODE_PATH="$PWD/.cache/frontend-test-deps/node_modules" node --test tests/frontend/organizer.test.cjs
```

`Dockerfile.organizer-test` supplies test dependencies on the upstream image but does not copy source; mount a disposable source copy when using it. Missing-dependency skips are not passes. Synthetic transport tests do not establish a real Telegram download, media-server integration or production deployment.

## Documentation and Security

- [Engine API, file layouts and limits](./organizer/README.md)
- [Control API and authentication](./docs/organizer-control-api.md)
- [HTTP / domain contracts](./docs/organizer-contract.md)
- [Ordered routing](./docs/organizer-routing.md)
- [Plugin development](./docs/organizer-plugin-development.md)
- [Packages, rule association and ownership](./docs/organizer-plugin-packages.md)
- [Archive queries and batch actions](./docs/archive-query-actions.md)
- [Telegram integration and history policy](./docs/telegram-integration-notes.md)

Workbench writes require authentication, JSON and session CSRF. Rule editors must be trusted administrators. Use HTTPS reverse proxying and network access controls for remote access, and separately protect `/legacy/` and its endpoints. Do not publish runtime configuration, sessions, bootstrap tokens, private rules, queue databases or media.

## Contributing and Acknowledgments

Report issues and suggestions to [this fork's issue tracker](https://github.com/Dragon-son/telegram_media_downloader/issues). Read the [contribution guidelines](./CONTRIBUTING.md) and [code of conduct](./CODE_OF_CONDUCT.md) before contributing.

Released under the [MIT License](./LICENSE). Thanks to [tangyoha/telegram_media_downloader](https://github.com/tangyoha/telegram_media_downloader) for the original downloader. The documentation structure draws inspiration from [bohe-bike/telegram_media_downloader](https://github.com/bohe-bike/telegram_media_downloader); all documented features and commands refer to this repository's implementation.
