<h1 align="center">Telegram Media Downloader</h1>

<p align="center">Telegram 媒体下载 · 可编辑规则 · 持久任务队列 · 归档工作台</p>

<p align="center">
  <a href="./LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-blue.svg"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white">
  <img alt="Flask + JavaScript" src="https://img.shields.io/badge/Web-Flask%20%2B%20JavaScript-147D92">
  <img alt="Linux / POSIX" src="https://img.shields.io/badge/Platform-Linux%20%2F%20POSIX-555555">
</p>

<p align="center">
  <a href="./README.md">English</a> ·
  <a href="#features">核心功能</a> ·
  <a href="#quick-start">快速开始</a> ·
  <a href="#configuration">配置说明</a> ·
  <a href="#workflow">使用流程</a> ·
  <a href="#development">开发与测试</a>
</p>

## 项目简介

本项目基于 [tangyoha/telegram_media_downloader](https://github.com/tangyoha/telegram_media_downloader)，在原有下载器与 Bot 功能之上，增加了面向自托管媒体库的 **Organizer 媒体工作台**：

```text
Telegram 频道 / 群组 / 消息
    → 完整消息组与文案
    → 过滤、规则匹配、作者检查与输出预览
    → 持久化任务队列 → 媒体下载
    → 规则化整理 → 作品、海报、NFO / TXT / JSON
    → 归档搜索、来源查看与插件专属操作
```

工作台采用 **Flask + 原生 JavaScript / CSS**，前端资源随仓库提供，不需要 Node.js 构建或外部 CDN。普通下载与规则化整理可以并存，原下载页面保留在 `/legacy/`。

> **新安装请注意**：公开仓库包含 Emby 插件包的接口、卡片与参数定义，**不包含用户私有的 Emby 整理规则**。需要由管理员创建或导入自己的规则，再绑定监听任务。构建或升级镜像不会替换已有工作规则、历史版本或已排队任务。

<a id="features"></a>
## 核心功能

### 1. 七页面媒体工作台

- **概览**：运行状态、队列与归档统计、最近任务和事件。
- **监听任务**：频道 / 群组配置、媒体与表达式过滤、普通下载或规则整理、作者条件、多规则排序，以及显式历史补采。
- **下载队列**：真实文件字节进度与速率，按频道和消息组聚合；任务状态筛选、重试、全局暂停 / 继续、逐任务取消。未知进度不会伪装为百分比。
- **归档作品**：作品卡片与详情、全库搜索、多选组合筛选、排序、分页、来源链接与受控目录删除。
- **整理规则与插件设置**：编辑脚本、静态校验、已保存规则的文案预览、版本历史与回退、规则所属插件和独立包设置。
- **项目设置**：脱敏配置编辑、保存冲突检查，以及“重启程序并应用设置”。
- **日志**：运行事件、级别筛选与当前日志搜索。

### 2. 复用原下载能力

- 支持音频、视频、图片、文档、语音、视频消息和动画；可选保存纯文本消息。
- 支持自定义文件名 / 目录层级、下载过滤表达式，以及 `socks4` / `socks5` / `http` 代理。
- 保留 Bot 下载、转发、监听转发及 `rclone` / `aligo` 上传适配；这些能力需要各自配置。
- 通过已授权的用户账号访问其有权限的频道或群组。项目不提供加入私有群、恢复已删除内容或绕过账号访问权限的能力；请仅归档有权保存的内容。

### 3. 持久队列、监听与有界补采

- Organizer 的作业、事件、来源游标和固定策略保存到 SQLite，重启后可按原策略恢复或重试。
- 监听采用**有界轮询**，不是 Telegram 推送回调。新监听从当前消息边缘开始，不默认扫描整个历史。
- 工作台新建任务的历史下载需要显式指定消息 ID 或日期范围，并受扫描数量上限约束；导入的旧任务保留原有启动续传语义。
- 取消排队任务立即生效；运行中的任务先进入“正在取消”，真实停止后才记为“已取消”。已进入整理发布阶段的任务不能中途取消。
- 取消不删除缓存、已归档文件或远端消息；取消补采也不会自动取消它已经生成的独立消息任务。

### 4. 可编辑规则与多规则首命中

- 规则使用 `parse(message, options)` 与 `plan(message, parsed, options)` 协议，声明相对输出目录、媒体引用和文本文件；不直接获得媒体路径或任意文件 / 网络能力。
- 同一插件包可关联多条独立规则，每条保留稳定 ID、自己的脚本和不可变历史版本。保存规则不会自动重写全库；任务下次执行/重试、作品下次显式刷新时统一使用该规则最新保存版本，单次操作内固定版本。任务参数及来源/输出根绑定仍保留原快照，并重验安全策略；新规则拒绝时明确跳过或失败，不回退旧规则。
- 一个监听任务可按顺序配置**最多 8 条规则**；仅正常 `unmatched` 才尝试下一条，明确拒绝、异常或命中后校验失败不会被宽松规则兜底。
- 全部未匹配或被拒绝时**不下载、不回退普通下载**。作者白名单属于具体规则，不等同于 Telegram 消息发送者。
- 规则静态校验不执行代码；文案预览只运行已保存规则的解析与计划，不下载、不发布文件。

详见 [多规则路由](./docs/organizer-routing.md)、[插件开发](./docs/organizer-plugin-development.md) 与 [领域引擎](./organizer/README.md)。

### 5. 全库归档检索与插件批量功能

- **先搜索、筛选、排序，再分页**，不是只筛选当前页面。可检索标题、作者、文件名、已有简介、来源及插件扩展字段。
- 来源类型、具体来源、插件包和规则可组合：**不同维度 AND，同维度多选 OR**。
- 支持首次归档时间、已提交媒体总大小和插件扩展指标排序；未知值与零明确区分。
- Emby 包提供评级搜索、总反应数量排序 / 范围筛选、反应数据是否已获取筛选，以及“刷新反应并更新本地 NFO 评分”的单作品 / 全包动作。
- **“刷新全包反应并更新本地 NFO 评分”作用于该包及关联规则的全部归档，不受当前筛选和分页限制**。执行前预览数量并确认，之后在后台执行，页面不再显示任务进度区域。任务结束并读回归档后，仅在右上角通知一次，6.5 秒后自动消失，无需确认或手动关闭；部分失败、取消、中断也按真实结果提示。持久进度、限流等待与取消仍可通过 API 查询或操作。
- 评分 = Telegram 各表情反应 count 之和 ÷ 10，保留小数且不封顶；已知空列表写 0，未知或读取失败不写 0；分类 `customrating` 保持不变。在归档页插件动作中，只有显式反应刷新会把反应评分写入本地 NFO；查看 / 查询不会写入。该动作不下载媒体；规则有更新时，先复用已归档媒体按最新计划发布文件并同步索引/任务结果，再评分。例如旧 `movie.nfo` 会按新规则改为视频同名 NFO，保留目标 NFO 的扫描器扩展字段（如 `fileinfo`、`lockdata`，新规则显式字段优先）。稳定 key 的归档身份与任务序号保留，兄弟作品不被删除、已删除作品不复活；缺必需媒体或无效 NFO 明确失败。不自动触发 Emby 扫描。意外中断的批量任务不会在重启后自动重放联网请求。

详见 [归档查询与插件批量功能](./docs/archive-query-actions.md)。

### 6. 安全归档与插件包边界

- 发布前验证规则计划、媒体完整性与相对路径；优先硬链接，跨文件系统时退回复制，不搬走或改写下载源。
- 同来源重跑复用已有作品；已知来源的纯文案更新可复用已归档媒体更新元数据，无需重新下载视频。源消息消失不会自动删档。
- Emby 的 NFO、海报、消息副本和目录布局由所安装规则决定；包提供评级参数、来源与反应展示，不把 Emby 格式硬编码为所有规则的输出。
- 归档删除要求明确确认和当前作品 revision，只作用于所选的受管理作品目录，不删除同消息的其他作品、原缓存或远端消息。**选中目录中的额外旁车文件也会一并删除。**
- 规则采用 AST 白名单、独立受限进程与超时 / 资源限制，但**不是用于执行任意恶意 Python 的完整沙箱**，只允许可信管理员编辑。

详见 [引擎完整性与限制](./organizer/README.md) 和 [插件包与数据归属](./docs/organizer-plugin-packages.md)。

<a id="quick-start"></a>
## 快速开始

### 环境要求

- 推荐在 Linux / NAS 上使用 Docker 与 Docker Compose；Organizer 引擎依赖 POSIX 文件锁等机制，Python 要求 **3.11+**。
- 以下使用 `docker compose`。如果系统安装的是独立 Compose v2，可将其替换为 `docker-compose`。
- `Dockerfile.organizer` 基于上游下载器镜像叠加本仓库源码，需在本地构建。**单独拉取上游 `latest` 不会获得本项目的工作台功能。**
- 已有部署应保留自己的挂载、配置、会话、规则和状态目录，不要直接用示例覆盖生产 Compose。

### 1. 克隆并准备目录

```bash
git clone https://github.com/Dragon-son/telegram_media_downloader.git
cd telegram_media_downloader
mkdir -p downloads organized log sessions temp rclone organizer-state-live
```

编辑仓库中的 `config.yaml`，填写真实 `api_id` 与 `api_hash`，参考下方[配置说明](#configuration)。新安装可先使用 `chat: []`，登录工作台后再创建任务。确保容器进程对配置、会话、状态和输出目录有必要的读写权限，不要用全目录 `777` 代替权限配置。

### 2. 构建与离线配置检查

```bash
docker compose -f compose.organizer.yaml build
docker compose -f compose.organizer.yaml run --rm telegram_media_downloader \
  python organizer_entrypoint.py --check
```

`--check` 检查 API 凭据格式、代理配置和会话目录位置，**不连接 Telegram，不证明凭据可用或账号已登录**。

### 3. 在本机终端完成首次登录

```bash
docker compose -f compose.organizer.yaml run --rm -it telegram_media_downloader \
  python organizer_entrypoint.py --login
```

在自己的终端输入手机号、Telegram 验证码与两步验证密码（如有）。此模式只授权用户账号，完成后退出，不启动下载、Bot 或监听。会话保存在 `./sessions/media_downloader.session`。

**不要将验证码、密码、API Hash 或 session 发到聊天、公开日志或第三方 session 生成器。** 同一会话只能由一个登录 / 在线实例持锁使用；已有服务运行时先停止它。

### 4. 后台启动

```bash
docker compose -f compose.organizer.yaml up -d
docker compose -f compose.organizer.yaml ps
docker compose -f compose.organizer.yaml logs --tail=100 telegram_media_downloader
```

访问 `http://<服务器IP>:5000/`。这是 Compose 示例的默认端口；修改宿主端口映射后使用相应地址；若修改容器内部的 `web_port`，也须同步调整映射目标。普通 `compose run` 不发布服务端口，常驻网页请使用 `up -d`。

- 设置了 `web_login_secret`：使用该密码登录工作台。
- 未设置：从私有状态文件 `./organizer-state-live/bootstrap.token` 取得一次性初始化令牌，在初始化表单设置**至少 12 字符**的密码。令牌不会通过网页 API 或日志返回。
- 工作台不是“密码留空即可匿名访问”；旧页面 `/legacy/` 的认证是独立机制，也必须设置密码并限制访问。
- 容器健康检查读取私有运行状态文件，检查账号、worker / poller 及已配置 Bot 的就绪情况；HTTP 页面能打开不等于 Telegram 已连接。

### 5. 更换账号与升级

更换账号时，先停止在线实例，再显式备份并重新登录：

```bash
docker compose -f compose.organizer.yaml stop telegram_media_downloader
docker compose -f compose.organizer.yaml run --rm -it telegram_media_downloader \
  python organizer_entrypoint.py --login --replace-session
docker compose -f compose.organizer.yaml up -d
```

`--replace-session` 只备份目标用户 session 及其 SQLite 附属文件，不清空整个会话目录，不删除 Bot 会话。升级前备份配置、完整控制状态与会话；需要一致快照时先停服务，并保存 SQLite 的完整文件族。升级镜像不等于升级已保存规则，不应重建或清空 `organizer-state-live` 来“应用更新”。

<a id="configuration"></a>
## 配置说明

### 最小起步配置

在 [my.telegram.org/apps](https://my.telegram.org/apps) 获取自己的 API ID / Hash。`api_id` 使用正整数；登录检查要求 `api_hash` 为 32 位十六进制字符串。请替换下方 API Hash 与网页密码占位符，网页密码建议使用至少 12 字符的随机字符串。

```yaml
api_id: 12345678
api_hash: "replace_with_your_api_hash"
bot_token: ""                       # 可选，来自 BotFather
allowed_user_ids: ["me"]             # Bot 使用权限
chat: []                             # 登录工作台后创建监听 / 下载任务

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
web_login_secret: "replace_with_a_long_random_password" # 必须替换；也保护旧页面
language: ZH
log_level: INFO
```

- `max_download_task`：并行下载任务数，也控制 Organizer 持久队列的作业并发。
- `max_concurrent_transmissions`：Telegram 文件传输层并发，不等同于队列作业数。
- `save_path`：下载根目录；规则整理输入缓存位于 `.organizer-cache/<数值频道ID>/`，最终归档目录另由任务的 `output_dir` 指定。
- `file_path_prefix` / `file_name_prefix`：普通下载的目录和命名；规则整理的最终布局由规则计划决定。
- 项目设置保存后，需重启的更改可通过工作台“重启程序并应用设置”生效：原地重启 Python，不重启容器，不需要 Docker socket。网页与下载可能短暂中断；修改监听地址或端口后使用新地址访问。

### 任务来源与代理

- 收藏夹使用 `me`；公开频道可用 `@username`，也可使用有权限访问的数字 ID / Telegram 消息链接。
- 私有频道 / 超级群消息链接常为 `https://t.me/c/<内部ID>/<消息ID>`；对应的数值 chat ID 带 `-100` 前缀。但**不能只凭前缀区分频道和超级群组**。
- 任务的启停、监听、过滤器、媒体类型、作者条件、输出目录与规则路由在“监听任务”中配置；包专属选项由包定义。

```yaml
proxy:
  scheme: socks5
  hostname: 192.168.1.10
  port: 7890
  # 需要认证时再填写 username / password
```

容器中的 `127.0.0.1` 指向容器自身，不是宿主机。代理需在容器网络中可达。

### 启动入口与环境变量

- `organizer_entrypoint.py`：默认在线启动；支持 `--config`、`--data`、`--state-dir`、`--sessions-dir`、`--host`、`--port`，以及互斥的 `--check` / `--login` / `--offline`。
- `TDL_CONFIG`：工作台启动器读取的配置文件；Compose 中为 `/config/config.yaml`。
- `TDL_ORGANIZER_STATE_DIR`：控制状态目录；Compose 中为 `/config/organizer-state-live`。
- `TDL_ORGANIZER_RUNTIME=1`：直接运行原下载器时启用共享 Organizer runtime；工作台在线启动器会显式启用它。
- `TDL_ORGANIZER_POLL_SECONDS`：轮询间隔，默认 30 秒。
- `TZ`：Compose 示例使用 `Asia/Shanghai`。
- 宿主机环境变量不会任意透传到容器；新增变量需写入服务 `environment` 或显式传入。
- 独立离线入口 `organizer_server.py` 使用 `ORGANIZER_CONFIG`、`ORGANIZER_STATE_DIR`、`ORGANIZER_HOST`、`ORGANIZER_PORT`；HTTPS 场景可用 `--cookie-secure` / `ORGANIZER_COOKIE_SECURE` 开启 Secure Cookie。不要混淆两套入口的环境变量。

### 持久目录与 NAS 部署

[compose.organizer.yaml](./compose.organizer.yaml) 的默认对应关系：

- `./config.yaml`、`./data.yaml` → `/config/` 下的配置与原下载进度（示例将仓库目录整体挂载为 `/config`）。
- `./sessions/` → `/app/sessions/`：用户 / Bot 会话与排他锁。
- `./organizer-state-live/` → `/config/organizer-state-live/`：任务 SQLite、认证状态、规则 / 插件设置、历史快照与批量动作进度。
- `./downloads/` → `/app/downloads/`：普通下载与 Organizer 输入缓存。
- `./organized/` → `/app/tg_downloader/`：可在任务中选择的归档输出根。
- `./log/`、`./temp/`、`./rclone/`：日志、临时传输与 rclone 配置。

媒体库应扫描任务的 `output_dir`，不要把整个下载根或隐藏缓存加入媒体服务器。保留输出目录的 `.organizer/` 索引与作品中的 `.organizer-item.json` 所有权标记；不要与手工文件混放。硬链接后的媒体应视为不可变，其他软件对源文件原地写入也会改变共享 inode 的归档。

跨卷会退回复制；多目录发布不是操作系统级跨目录原子事务。远程挂载的可靠性、权限与挂载传播需由部署者配置，**本项目未提供参考项目中的 CD2 专用掉挂载保护**。

<a id="workflow"></a>
## 使用流程

1. **创建或导入规则**：在“整理规则与插件设置”创建工作规则，选择所属包，校验并保存；再用真实格式的脱敏文案预览。无需整理时可明确选择普通下载。
2. **添加监听任务**：设置来源、输出目录、过滤和规则。混合格式频道使用有序首命中，每条规则单独设置作者与包参数。
3. **按需补采**：先给出消息 ID / 日期范围及数量上限，再提交。不会因新建任务而默认全量下载。
4. **查看处理队列**：核对真实下载进度、跳过原因与失败；逐任务取消 / 重试，不把“已接受请求”当作完成。
5. **管理归档**：检索、组合筛选、排序、查看来源；插件全包操作会再次确认真实范围。删除只针对明确选中的受管理作品目录。

### Telegram Bot 命令

配置 `bot_token` 与 `allowed_user_ids` 后，可使用原下载器的 Bot 功能：

- `/help`：帮助。
- `/get_info <消息链接>`：查看来源信息。
- `/download`、`/forward`：下载或转发，直接发送命令查看参数格式。
- `/listen_forward`：监听转发。
- `/add_filter`、`/set_language`、`/stop`：过滤、语言与停止 Bot 任务。
- 直接发送 Telegram 消息链接或转发媒体：触发对应下载。

Bot 命令任务不应与工作台的持久队列、多规则路由视作同一套控制协议；需要固定规则和有界历史策略时使用工作台任务。

<a id="development"></a>
## 目录结构与开发

```text
telegram_media_downloader/
├── organizer_entrypoint.py       # 默认在线启动、终端登录、离线配置检查
├── organizer_server.py           # 独立离线管理入口
├── media_downloader.py           # 原下载流程与共享 runtime 接线
├── organizer/                    # 规则注册、受限执行、受控 IO 与归档事务
├── organizer_control/            # 配置、SQLite 队列、路由、归档查询与动作
├── plugins/emby/                 # Emby 包、卡片、参数与专属 API（不含私有规则）
├── module/
│   ├── organizer_web.py          # 工作台认证与 HTTP API
│   ├── templates/organizer.html  # 七页面工作台
│   └── static/organizer/         # 原生 JS / CSS，无前端构建步骤
├── docs/                        # 接口、插件与集成合同
├── tests/                       # 引擎、控制层、集成与前端测试
├── tools/                       # 隔离 HTTP / 运行时验证工具
├── Dockerfile.organizer         # 工作台镜像
└── compose.organizer.yaml       # 在线工作台 Compose 示例
```

### 离线开发

在已具备兼容 Python 依赖的环境中，准备独立开发配置，再运行：

```bash
python organizer_server.py --offline \
  --config ./dev-config.yaml --state-dir ./organizer-state-dev \
  --host 127.0.0.1 --port 5002
```

它不导入 Telegram 客户端或读取 session；不连接 Telegram 不等于有可运行的下载器。离线模式仍会写入配置、认证和队列状态，不是只读模式；不要复用在线实例的控制状态目录。显式离线模式不支持“重启程序并应用设置”。原 `requirements.txt` 保留历史版本依赖，开发环境需处理其 Python 兼容性；完整应用优先使用 Docker 依赖环境。

### 运行测试

在仓库根目录、备齐运行依赖及 `pytest` / `mock` 的兼容环境中执行。后端同时包含 unittest 与 pytest 用例，不能只用 `unittest discover` 作为完整回归；下方路径与导入模式用于处理同名测试文件及共享 fixture。测试使用临时 / 注入数据，不应挂载生产配置和会话：

```bash
PYTHONDONTWRITEBYTECODE=1 \
PYTHONPATH=.:tests/organizer:tests/organizer_control:tests/integration \
python -m pytest -q --import-mode=importlib -p no:cacheprovider \
  tests/organizer tests/organizer_control tests/integration

# 前端 DOM 测试：Node.js 20+，在独立目录安装 jsdom
npm install --prefix .cache/frontend-test-deps --no-save --package-lock=false jsdom@26
NODE_PATH="$PWD/.cache/frontend-test-deps/node_modules" node --test tests/frontend/organizer.test.cjs
```

`Dockerfile.organizer-test` 提供基于上游镜像的测试依赖环境，但不复制源码，使用时需挂载隔离的源码副本。没有依赖而跳过用例不等于通过；合成传输测试也不等于真实 Telegram 下载、媒体服务器接入或生产部署验证。

## 文档与安全边界

- [Organizer 引擎 API、文件布局与已知限制](./organizer/README.md)
- [控制层 API 与认证](./docs/organizer-control-api.md)
- [HTTP / 领域合同](./docs/organizer-contract.md)
- [有序多规则路由](./docs/organizer-routing.md)
- [插件开发指南](./docs/organizer-plugin-development.md)
- [插件包、规则关联与数据归属](./docs/organizer-plugin-packages.md)
- [归档查询与插件批量功能](./docs/archive-query-actions.md)
- [Telegram 集成与历史策略](./docs/telegram-integration-notes.md)

工作台写接口需要登录、JSON 与会话 CSRF；不要向不可信用户开放规则编辑。对外访问建议使用 HTTPS 反向代理与网络访问控制，并单独保护 `/legacy/` 及其接口。不要上传运行配置、会话、初始化令牌、用户规则、队列数据库或媒体。

## 贡献与致谢

问题与建议请提交到 [本仓库 Issues](https://github.com/Dragon-son/telegram_media_downloader/issues)。参与开发前请阅读 [贡献指南](./CONTRIBUTING.md) 与 [行为准则](./CODE_OF_CONDUCT.md)。

本项目使用 [MIT License](./LICENSE)。感谢 [tangyoha/telegram_media_downloader](https://github.com/tangyoha/telegram_media_downloader) 提供基础下载器；本说明的组织方式参考了 [bohe-bike/telegram_media_downloader](https://github.com/bohe-bike/telegram_media_downloader)，功能与命令均以本仓库实现为准。
