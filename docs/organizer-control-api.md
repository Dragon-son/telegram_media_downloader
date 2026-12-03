# Organizer 控制层公共接口

控制层只操作传入的开发配置和显式 `state_dir`，不导入 Telegram 客户端，不访问默认生产会话。此文件记录供集成层依赖的稳定接口。

```python
from organizer_control import ConfigStore, JobStore
from organizer_control.service import ManagementService
from module.organizer_web import create_app

config = ConfigStore(config_path)
jobs = JobStore(state_dir / 'jobs.sqlite3')
service = ManagementService(config, engine, jobs, runtime=None, state_dir=state_dir)
app = create_app(service)
# 后续：service.runtime = TelegramRuntime(service, client, ...)
```

## ConfigStore

- `ConfigStore(config_path, state_dir=None)`
- `read() -> dict`：**PRIVATE 未脱敏配置**，仅供运行时内部使用，绝不可直接 HTTP 返回。
- `read_settings() -> {settings, configured_secrets, revision, restart_required_fields, schema}`：去除频道、递归脱敏。
- `update_settings(patch: dict, revision=None) -> {settings, revision, restart_required, ...}`：映射递归合并，不全量覆盖；空值/遮罩密钥保留；revision 不匹配抛 `ConflictError`。
  - `api_id` 遵从非敏感 `integer` schema：接受正 64 位整数，兼容 ASCII 十进制数字字符串并在校验后以 **YAML 整数** 保存；不修改调用者 patch。布尔值、浮点数（含 `123.0`）、分数/指数/非 ASCII 数字字符串、越界值返回 400，不写配置。
  - 网页 API ID 使用数字输入框，提交 JSON 安全整数；高级 JSON 的 API ID patch 也先校验类型并将十进制数字字符串转成整数，避免保存后读回类型不一致。未填写、清空或被服务端隐藏时不发送旧值/遮罩，也不影响其他设置的保存。API 直接提交空/遮罩 `api_id` 不是合法整数，应省略该字段以保留原值。真正敏感字段的密码输入框、递归脱敏、留空/遮罩保留与高级 JSON 的隐藏值保护不变。
- `channels() -> list[dict]`：持久稳定 `id`，规范化 `chat_id`，默认 `organizer=''`、`enabled=True`、`listen=False`。
- `save_channel(patch, channel_id=None, revision=None) -> channel`：无 id 创建，有 id 更新。
- `delete_channel(channel_id, revision=None) -> None`。
- `merge_runtime(snapshot: dict) -> dict`：**只合并现存频道的运行时字段** `last_read_message_id/ids_to_retry`；单调推进游标，不恢复网页已删除频道，也不覆盖网页规则/设置。返回最新原始配置。
- `secret_values() -> list[str]`：仅供内部日志脱敏。

## 规则与所属插件

`POST /api/organizer/plugins` 可显式提交已安装插件包的 `package_id`。`PUT /api/organizer/plugins/<rule-id>` 可为未关联规则提交 `package_id`、脚本与当前 `expected_version`，追加一个规则版本；已关联规则不可清空归属或改绑。GET 读回及规则列表公开 `package_id`，但保留规则自己的 `id`、文件名与版本。

作业和引擎的兼容字段 `plugin_id` 继续表示执行规则，不能替换为包 ID；新版本快照与引擎结果另外固定 `package_id`。归档 API 的 `plugin_id` 供包展示与动作查找，`rule_id` / `rule_name` 标识实际规则；历史记录通过显式关联兼容读取，不改任务、目录、去重 key 或既有归档 ID。频道参数和包设置使用同一归属，未知或冲突归属不回退其他包。

## 有序首命中路由

频道新增 `routing_mode: single|first_match` 和 `organizer_rules`（最多 8 项，每项为稳定 id、plugin_id、enabled、authors、plugin_options）。旧 organizer/authors/plugin_options 保持首项兼容投影；旧单规则读取规范化不改写配置。first_match 全部停用或未匹配时不普通下载，已识别规则拒绝时不尝试下一条。

`POST /api/organizer/routing/preview` 接受 `{channel: 当前任务草稿, message: 安全元数据}`，需认证、JSON 和 CSRF。返回 matched/unmatched/rejected/filtered、reason、trace 以及选中的稳定规则与版本；不接收未保存 code、不保存频道、不排队、不下载。普通规则 preview 的 RuleMatchSkip 返回正常跳过决定，worker 真错误仍是错误响应。

补采固定所有路由版本/顺序/参数/作者；子作业固定选中规则。重试不换插件或新默认，当前停用、移除和更严格过滤仍可停止下载。完整字段与作者语义见 [多规则分流](organizer-routing.md)。

## JobStore

- `JobStore(db_path, recover=True, secrets_provider=None)`：SQLite WAL/FULL，启动把遗留 running/downloading/organizing 改为 interrupted（不要在同一活跃 worker 旁以 recover=True 再建另一个 store）。
- **`enqueue(kind, channel_id=None, payload=None, source_key=None, *, source=None, snapshot=None, plugin_id=None, plugin_version=None, dedupe_key=None, status='queued', step='waiting_connection') -> row`**。
- `get(job_id) -> row`；包含 `id,kind,channel_id,status,payload,result,error,step,progress,attempts,source,snapshot,plugin_id,plugin_version,created_at,updated_at,steps`。
- `update(job_id, **fields) -> row`：接受 status/step/progress/error/result/payload；状态变更、进度和错误持久化。
- `list(status=None, limit=100, offset=0) -> {jobs,total}`：原平铺任务合同。
- `list_grouped(status=None, limit=100, offset=0) -> {jobs,total,offset,limit,group_by:'message'}`：同一 SQL 快照完整聚合后才筛选、分页；显式历史视图读取全部任务，不读取 steps、不连接 Telegram，不用于传输热点查询。
- `retry(job_id) -> row`：仅 failed/interrupted，清除当前错误/进度，attempts+1；旧步骤历史保留。
- `cancel(job_id) -> row`：仅 queued/running/downloading；queued 原子变为 cancelled，执行中先变为 cancelling，运行时确认停止后才变为 cancelled。重复请求幂等；取消为终态，不通过 retry 自动恢复。organizing 已进入原子发布，明确拒绝取消，不能将完成的文件发布伪称为停止。
- `claim(job_id=None) -> row|None`：事务性领取 queued，避免多 worker 重领。
- `stats() -> dict`：按真实持久状态计数，不把 queued 计为活跃。
- **`log(level, message=None, job_id=None) -> None`**：两参数标准为 level/message；单参数视为 info message。写入前脱敏。
- `events(limit=100, offset=0, since=None) -> {events,total}`，event 含 id/time/level/message/job_id。
- **`get_cursor(channel_id, default=0) -> int`**；**`set_cursor(channel_id, cursor, allow_rewind=False) -> int`**。
- `persist_jobs_and_cursor(channel_id, records: list[dict], cursor) -> list[row]`：同一事务持久消息任务再推进游标，任一失败整体回滚。records 为 enqueue 的关键字参数（kind 必填）。
- `get_state(key, default=None) -> JSON value` / `set_state(key,value)`：持久期望下载状态、插件软删除记录等控制状态。

任务 row 的 `payload` 是集成层消息/历史范围数据，`snapshot` 固定来源规则；消息来源通过 source（chat_id + media_group_id 或 message_id）、规则快照及 plugin_version 构造去重标识。传入 source_key 时亦纳入规则/版本；不传来源的手动 backfill 不被错误去重。

## Runtime 注入约定

`ManagementService(config, engine, jobs, runtime=None, state_dir=None)` 公开 `.config/.engine/.jobs/.runtime/.state_dir`。不传 runtime 为明确 offline，不连接 Telegram、不启动历史扫描。`module.organizer_web.create_app(service)` 返回独立 Flask app；`create_organizer_app` 为兼容别名。

可注入对象接口：`status()->dict`、`enqueue_backfill(channel_id,spec)`、`retry_job(job_id)`、`downloads()->dict`、`set_download_state(state)`。异步 `start/stop` 由 Telegram 集成层自己的 event loop 管理，HTTP 层不创建 Telegram loop。不在 HTTP 请求中执行异步 coroutine：集成层方法应线程安全地提交到已有 loop，或 HTTP 仅持久排队并由 worker 消费。

Web backfill 总是先持久写 JobStore，未连接时 queued + waiting_connection，绝不伪称完成。连接后由 worker 消费；不依赖 HTTP 重复提交同一任务。建议 Runtime `enqueue_backfill` 的 `spec` 接受 `job_id` 以引用已有 row，不能再次创建重复历史任务。

## 独立入口及认证

固定支持：

```sh
python organizer_server.py --config /data/config.yaml --state-dir /data/state --host 0.0.0.0 --port 5000 --offline
```

只挂载开发配置及 state，不挂载生产 sessions。首启无配置 web_login_secret 时生成 `state-dir/bootstrap.token`（0600），管理员在私有文件中取得 token 后向 setup 表单输入 token 和新密码。任何 GET/API/日志均不返回 bootstrap token。认证密码 hash 保存在私有 state；已有配置 `web_login_secret` 可直接登录。

HTTP 前缀、字段和动作见 `docs/organizer-contract.md`。全部写入需先 GET status 获取会话 CSRF（这不是 bootstrap token），再带 `X-CSRF-Token`，且 content-type application/json。session secret 随机持久化；cookie HttpOnly/SameSite=Strict，HTTPS 部署可开启 Secure。状态/设置及日志中的密钥递归脱敏。

## 整理规则与插件设置页面

页面统一显示为「整理规则与插件设置」，仍使用原 `#plugins` 路由和 `/api/organizer/plugins` 等接口，不拆分页面，也不提供完整插件包安装器。

- **工作规则**：当前可编辑的 Python 脚本由 `parse` 解析消息、`plan` 输出整理计划。「新增规则」只创建工作脚本，不等于安装完整插件包。
- **独立保存**：已有规则的名称/文件名通过「应用重命名」单独保存，脚本通过「保存脚本」保存；两者保留对方的未保存草稿。插件包参数由包设置入口独立保存，不随脚本保存或重命名提交。
- **规则版本**：库、编辑器、历史与预览中的 `v7` 等编号是规则版本，不是插件包发行版本。编辑脚本、重命名或历史回退会生成新的规则版本；回退不抹除历史，稳定 ID 不变。已排队任务仍使用各自固定的规则版本和参数快照，编辑或回退不会自动重跑历史消息。
- **插件包设置与编辑扩展**：已加载的插件包可提供自己的编辑扩展；包默认参数或已保存覆盖值仍通过 `/api/organizer/plugin-packages/<id>/settings` 独立保存，并以 `revision` 防止覆盖未知修订。此保存不改写工作脚本或已排队任务，宿主不内置单包参数或编辑逻辑。
- **校验与预览**：保留两项功能。校验检查当前脚本，不保存或执行脚本，也不写入作品；文案预览使用已保存规则，仅运行解析与计划，不下载、不落盘。预览接口不支持未保存 `code`，需先校验并保存规则；现有请求形状与明确拒绝未保存代码的后端行为不变。

## HTTP 实现与安全边界

- `GET /status` 未登录返回 `authenticated/setup_required/csrf_token/process_instance_id/restarting`，不泄露 runtime、计数、配置、bootstrap token；登录后增加真实 runtime/stats/download_state。`process_instance_id` 是每次创建管理应用时生成的非凭据随机标识，仅供区分重启前后的程序。
- 写入 `application/json` + 会话 CSRF；DELETE 无 body 也接受，但仍需 CSRF。不再将浏览器 Origin 与后端内部协议/Host 比较，允许外网 HTTPS 反代登录；密码认证、CSRF、SameSite=Strict Cookie 和登录限速保持不变，未开放跨站 CORS。认证失败有每来源 5 分钟 10 次的进程内限速。
- `POST /auth/setup` 新密码最少 12 字符；使用私有文件 token 后只存 PBKDF2-SHA256 hash，删除 bootstrap 文件。既有 `web_login_secret` 优先用于登录，凭据更新使其他旧会话失效。密码变更当前编辑会话保留。
- `PUT /settings` 接受普通 patch 加可选顶级 revision，或 `{settings: patch, revision}`。所有全局设置变更保守标为 restart_required（控制层不谎称已热应用到 Application）；频道规则由 runtime 每次重读。
- `POST /restart` 需认证、JSON 对象和 CSRF；受支持的在线启动模式返回 202 `{restarting: true, already_requested, process_instance_id}`，同一程序内重复请求幂等。响应仅表示已接受请求，不等于已经重启。主循环先停止任务并等待取消收尾、关闭客户端并保存进度，启动器再停止健康监控、释放会话锁，最后使用原解释器及启动参数原地 `execv`，不退出容器、不调用 Docker API。前端仅在 `/status` 的启动标识变化且不再 restarting 后确认新程序已启动；超时明确报告无法确认，不自动重发重启请求。离线管理或没有可重启运行端时返回 503。
- 插件 CRUD 响应 `{plugin}`，列表 `{plugins}`；validate/preview 直接返回引擎合同对象。新增 `DELETE /plugins/<id>` 使用 JobStore 持久软删除，因为引擎合同无删除接口；保留版本文件审计，禁止删除被频道或可执行/可重试任务引用的插件，不允许复用软删除稳定 id。
- 未保存脚本 preview 返回明确 400（引擎合同没有独立安全未保存代码执行接口）；已保存版本 preview 调用真实引擎隔离边界。引擎不可用返回 503，不生成假数据。
- `GET /channels/<id>` 和 `GET /jobs/<id>` 作为详情补充；频道列表和写入响应携带 YAML revision。
- `backfill` HTTP 202；payload 同时保留顶级范围字段和 `channel` 快照，row.snapshot 是频道快照；选中插件 version 固定在 row，离线 step=waiting_connection。`retry` HTTP 202，只对失败/中断生效。
  - **入队前**必须提供至少一项有效边界：`start_id`、`end_id`、`date_start`、`date_end`；空对象、仅 `limit`、全为 null/空日期或无效边界返回 JSON 400，既不写入任务也不唤醒 runtime。消息 ID 与 runtime 一致，只接受正 64 位整数，显式 0/负数即使搭配其他有效边界也非法；两端均有值时必须 `start_id <= end_id`。
  - `limit` 默认 1000，只接受 1–10000 的整数，布尔值/浮点数/null 非法。日期接受 ISO 日期/时间；无时区按 UTC，带偏移按真实时间比较，保留时分秒与微秒，不截日期前缀；必须 `date_start <= date_end`。单独有效日期或 ID 边界均可配合 limit 排队。
- `GET /jobs?group_by=message&status=&limit=&offset=` 返回消息组及组总数；默认无 group_by 的任务列表保持原合同。按频道及媒体组/消息身份聚合，再筛选和分页；媒体组展示全部已知成员的最小消息 ID，跨频道同 ID 不合并。status 表示“包含任一该状态子任务的消息组”，其余子任务、错误、版本与逐任务重试入口不丢失。无消息身份的历史补采保留独立批次。
- `/downloads` 在实际 runtime 中保留原 `downloads`，新增 `message_groups` 和 `message_groups_context`。文件清单合并持久媒体描述及真实传输回调，保留完成与等待项；未知大小或字节使下载比例为 null，绝不用任务流程 progress 代替字节。上下文最多 768 个候选任务，超限标记 capped；无可靠关联时按频道+单个消息回退，不猜测媒体组。旧注入 runtime/离线仍允许仅有平铺字段，网页兼容。
- `/downloads/state` 离线持久保存期望状态但 `applied=false`；响应 download_state=offline，不伪报暂停已应用。连接时调用 runtime 并读回 downloads 确认。
- `POST /jobs/<真实任务ID>/cancel` 必须使用已认证 JSON + CSRF，返回 HTTP 202 `{job}`。取消 queued 立即为 `cancelled`；运行/下载中为 `cancelling`，只有实际下载协程退出、同步线程排空后才记 `cancelled`。网页按同一真实 ID GET 核对，不能把 202 当作已经停止。单个取消不改变全局暂停/继续、不终止 worker 或监听，不删除已下载/未完成缓存、整理文件或 Telegram 消息。
  - `organizing` 正在原子发布，不可安全打断，返回 409；其他已结束状态不可取消，重复 cancelling/cancelled 请求幂等。取消的任务不自动重试、不在重启后恢复为排队；重启将遗留 cancelling 收敛为 cancelled。
  - 取消历史补采只停止该扫描任务后续扫描；已持久产生的独立消息子任务需各自取消，不做无来源关系的批量级联。消息组 ID 仅用于展示，写操作始终使用真实子任务 ID。
  - `/downloads.message_groups` 附 `cancellable_job_ids` 与 `cancelling_job_ids`，按真实持久状态生成；无可靠任务 ID 的旧式传输不显示虚假取消入口。`GET /jobs?status=cancelled` 可查询保留的取消审计。
- 归档列表只列 manifest 授权条目，同目录元数据刷新不重复计数。真实引擎使用 output/.organizer/index.json + .organizer-item.json 事务/来源标记；海报必须在声明 output_dir 下、与已提交 manifest 文件条目一致。图片大小有上限、检查 magic/MIME；逐级 O_NOFOLLOW 打开拒绝路径穿越/符号链接，不接受 path 查询参数。另兼容同目录 manifest.json/.organizer-manifest.json/.organizer.json 的显式海报清单。
- 归档列表附 `deletable/deletion_revision/deletion_reason`。`DELETE /archives/<job_id>/<index>` 必须显式提交 `{delete_files:true,expected_revision:<列表token>}`，拒绝任意 path/directory；保留密码、JSON 与 CSRF。只删除所选作品记录及本地整理文件，不删除同消息兄弟作品、原下载缓存或 Telegram 消息；历史任务保留审计及稳定 item offset，归档 tombstone 防止旧任务或元数据刷新复活。
- 删除只确认 manifest 对应的作品文件夹仍是实际目录，并使用目录锁、无跟随链接的移动与递归清理；不再核对文件清单、文件大小、摘要、内容、额外旁车文件或符号链接。这样 Emby 新增/改写的元数据不会阻止删除；文件夹不存在、路径被替换、归档所有权冲突或 revision 过期时仍拒绝。journal+隔离目录支持崩溃回滚或重试清理；网页删除成功也会重新 GET 全列表确认。
- `/archives` 条目提供 `plugin_id/plugin_version/plugin_data`：前两者来自生成该归档的固定规则，`plugin_data` 来自该规则 item 的可选有限 JSON `metadata`。插件可在 `plugin_data.schema_version` 保存独立的展示负载 schema 版本。前端按 `plugin_id` 调用同一插件的受信任卡片模块；卡片和详情布局、插件自有展示字段由插件实现，宿主不假设具体文件夹结构。历史归属通过插件包的显式 legacy-owner 声明解析，宿主不设置默认 Emby；不改写历史任务。稳定 `archive_id` 与 `schema_version` 独立于规则执行版本。
- Emby 插件在作品详情入口下方单行显示已记录的反应计数，刷新按钮靠右；未知反应显示“反应未获取”，已知空快照显示“总反应 0”。作品详情按来源频道/群组、原消息链接展示。归档条目带 `source_chat_title/source_chat_id/source_message_id/source_message_url` 以及 `reaction_counts/reaction_counts_checked_at`。反应是消息读取时的快照；旧归档可能是 `null`（尚未记录），空数组 `[]` 表示已确认无反应。`POST /archives/<job_id>/<index>/reactions` 需认证、JSON 对象和 CSRF；只读取该作品来源消息、核对频道和消息身份后更新 SQLite，并读回确认。该快照属于可变来源元数据，不改变归档作品的稳定身份或删除版本；刷新后仍可删除同一个作品目录。Telegram 不可用、消息不可访问、身份变化、响应格式不支持或持久化不一致时返回错误，保留先前快照；不获取反应者身份，也不启用后台持续轮询。
- JobStore 的 payload/snapshot 是 PRIVATE 运行时输入；HTTP jobs/channels/status/downloads/events 递归脱敏。日志中的已知配置值及 password/token/api_hash 等键值会被遮罩。

## 归档查询与插件批量功能

`GET /archives` 支持全库搜索、组合多选筛选以及首次归档时间/媒体总大小排序，再按 `limit/offset` 分页。`GET /archive-options` 提供本地来源、包和规则选项及带包命名空间的查询/功能扩展。公开描述的本地 ID 字段为 `local_id`，避免与秘密字段 `key` 的既有脱敏规则冲突。

`GET /archive-actions/preview` 预览插件全部归档范围及数量；`POST /plugin-packages/<包ID>/archive-actions/<本地ID>` 需确认范围、revision 和幂等请求 ID。任务独立持久化，可通过 `/archive-actions` 及任务精确 GET 查看进度，`POST /archive-actions/<ID>/cancel` 请求取消；不重跑历史下载或整理。Emby 实现总反应数查询扩展和全包反应刷新；未知反应显示未获取，真实空快照显示总反应 0。

默认口径、全部路由、扩展 manifest/provider 合同、限流/重启行为和隔离验证见 [归档查询与插件动作](archive-query-actions.md)。

## Telegram 集成注意事项

HTTP backfill/retry **直接持久排队 + 可选同步 runtime.wake()**，不调用 `async runtime.enqueue_backfill/retry_job`，防止重复排队或创建跨线程 Telegram event loop；worker 的 claim/poll 是正确性路径。`wake()` 应通过已有 loop 的 `call_soon_threadsafe` 唤醒，不能从 Flask 线程直接操作 asyncio waiter。

`TelegramRuntime(service,...)` 可直接使用 `ManagementService` 的 `.config/.jobs/.engine`，无需第二套 store。当前 runtime 的后续适配点由集成 owner 处理：

1. runtime 必须与控制层保持相同的显式边界规则：支持单端 ID 或日期边界，但禁止空范围/仅 limit；应解析为有界范围或以明确验证响应拒绝，不应在排队后伪报完成。
2. runtime 当前只处理 organizer 非空频道，普通下载 backfill/listen 仍应由 legacy 集成处理。
3. runtime 应在 start 时读取 `jobs.get_state('download_state','continue')` 应用离线保存的期望状态。
4. 对网页规则修改，worker 重读 config.channels；Application 的旧 update_config 不得用整份旧内存 YAML 覆盖网页编辑，应走 merge_runtime。
5. backfill 父任务 row.plugin_version 已固定，生成子消息任务时也应传递该版本，而非扫描时再取最新插件版本。

## 固定频道来源身份

- 配置可保留数值 chat ID、`@username` 或规范化后的公开链接；运行时对公开引用调用注入客户端的 `get_chat()`，取固定数值身份，再核对消息与相册的 `Chat.id`。匹配 username 本身不能代替身份验证，数值配置不额外要求解析。
- 已有持久数值绑定时，实际 HTTP 补采入队即固定该身份，即使管理服务离线也不能延后到 worker 首次处理才决定来源。首次未知的引用可在首次执行时解析，但必须在扫描前保存任务绑定，重启与重试不得改绑。
- 同一公开引用后来指向另一数值频道时，旧任务在获取消息前以 `skipped / source_changed` 结束；监听新来源使用独立游标，不继承旧来源进度。网页保存的引用不因此被改写，解析及媒体处理的异步边界仍检查当前配置。
- 数值消息首次入站需要查找对应公开引用时，先过滤停用或不适用的候选；无关候选的解析／配置变动失败不阻断其他正常来源。取消继续传播，明确目标自身的解析失败与数值身份校验仍保持有效。
- `tools/verify_organizer_runtime_http.py --source-reference numeric|username|public-link` 分别验证真实 loopback HTTP 入队、共享 SQLite、注入客户端、实际整理引擎及 manifest 海报读取。公开引用用例额外覆盖已知绑定的离线入队、重启与引用换源；全部只使用离线 fixture，不是实际 Telegram 联网验收。

## 后端验证

```sh
docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev \
  --user "$(id -u):$(id -g)" \
  -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/app \
  -v "$PWD":/app:ro -w /app \
  --entrypoint python telegram-media-organizer:test \
  -m pytest -q --import-mode=importlib tests/organizer_control -p no:cacheprovider
```

测试只创建临时开发配置/state/media，不连接 Telegram，不复用生产会话。包含真实 OrganizerEngine CRUD/版本/预览/归档 + 真实独立 Flask 子进程 HTTP setup/cookie/排队，以及 HTTP backfill → 共享 SQLite → 注入 Telegram fixture → 真实引擎 → manifest 海报读取。fake engine/client 仅在测试目录用于隔离分支，不是生产响应替代。

补采范围与 API ID 回归位于 `tests/organizer_control/test_config.py`、`test_web.py` 和 `tests/frontend/organizer.test.cjs`；真实引擎链路继续由 `test_engine_integration.py` 验证。前端可用已有 scratch 依赖运行 `NODE_PATH=<jsdom 所在 node_modules> node --test tests/frontend/organizer.test.cjs`，未安装 jsdom 的 DOM 跳过必须如实报告。测试数量及结果以当前实际执行输出为准，不将历史通过数量当作本轮验收。真实 Telegram 联网验收需另行授权，不修改生产配置/session/容器。
