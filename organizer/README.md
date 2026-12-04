# Organizer 领域引擎

仅使用 Python 标准库，支持 **Python 3.11+、Linux/POSIX**。不连接 Telegram，不读取应用配置/session，不启动监听。管理层应把阻塞调用放到工作线程；Telegram 适配层必须先取得完整 album、执行 preview/作者筛选，再下载媒体，最后 organize。

## 公共 API

```python
from organizer import OrganizerEngine, OrganizerError
engine = OrganizerEngine(state_dir)  # 可选 timeout=3.0，范围 0.05..30 秒
plugins = engine.plugins.list()      # 不含 code；get(id) 含 code
decision = engine.match("emby", message)  # matched/unmatched/rejected；旧规则 unsupported
preview = engine.preview("emby", message)
manifest = engine.organize("emby", message, {"media-id": "/download/video.mp4"}, output_dir,
                           options={"plugin_version": preview["plugin_version"]})
```

`create(id,name,filename,code)`、`update(id,code,name=None,filename=None,expected_version=None)`、`rename(id,name,filename=None)`、`validate(code)`、`rollback(id,version)` 均按约定提供。错误继承 `OrganizerError(ValueError)`；另导出 `PluginValidationError`、`PluginExecutionError`、`PluginTimeoutError`、`PluginNotFoundError`、`VersionConflictError`。

- 稳定 ID 是 1..64 位 ASCII `[A-Za-z0-9][A-Za-z0-9_.-]*`，不得修正/规范化传入 ID。文件名是安全 `.py` basename，可用中文。更名不改变 ID。
- `version` 是**正整数、单调增加**。每次编辑/更名/回退生成新版本。回退恢复历史代码，保留当前名称和文件名；不删除未来历史。
- 插件字典有 `id,name,filename,version,sha256,updated_at,versions`；`versions` 为 `{version,name,filename,created_at,sha256}` 列表。活动代码、历史与注册表在 `state_dir/data/plugins/<id>/{settings,state}/`，展示生成物在 `generated/`；旧共享路径经迁移后保留审计副本。详见 [插件包与数据归属](../docs/organizer-plugin-packages.md)。
- `options.plugin_version` 固定单次操作的不可变快照，parse、plan 与发布不受期间保存影响。管理运行时每次执行/重试先解析最新保存版本；归档显式刷新在版本变更时以最新计划惰性重发文件。保存本身不全库重跑，历史快照仅用于审计，不是失败回退分支；包参数仍取原任务快照。
- 编辑器调用 validate 只做 AST 校验，**不执行代码**。不提供未保存代码 preview 参数；先 create/update，或调用方使用独立临时 registry。
- 当前工作规则在插件独立 `settings/` 中：首次观察到有效直接编辑时校验并记新版本，不静默丢弃改动。非法直接编辑会让下一次最新版本解析明确失败，可 rollback 修复；旧 `plugins/scripts/` 在迁移后不是活动编辑位置。
- 仓库携带 Emby 包的接口实现、schema 和资源，但不公开用户私有规则。包可声明本地可选的默认规则；仅初始化缺失规则，绝不覆盖已安装代码。旧未登记工作脚本经验证迁移；没有提供规则的新安装需由管理员显式导入，不伪造已安装状态。

## 可编辑规则协议

规则必须定义 `parse(message, options)` 和 `plan(message, parsed, options)`；`organize_plan` 可作为 `plan` 的别名。函数只接收 JSON 数据，返回 JSON 数据，没有媒体/输出文件路径，没有 filesystem/network 能力。

```python
import json

def parse(message, options):
    return {"metadata": {"title": message["caption"].splitlines()[0],
                         "author": "自定义", "plot": message["caption"]},
            "items": []}

def plan(message, parsed, options):
    return {"items": [{"key": "note", "title": parsed["metadata"]["title"],
                       "directory": "文本归档/记录", "files": [
        {"path": "message.txt", "text": message["caption"], "role": "note"},
        {"path": "message.json", "text": json.dumps(message, ensure_ascii=False), "role": "json"}
    ]}]}
```

这个规则可以直接 `engine.plugins.create("notes", "文本归档", "notes.py", code)`，对无媒体消息实际输出 TXT/JSON，不会生成 NFO、封面或视频；领域测试也会修改 plan 证明输出布局由脚本决定，不是 Emby 的参数壳。

### 声明式 plan schema

- 顶层只允许 `items`、可选 `required_media`（源媒体 ID 列表）。1..128 个 item，合计最多 2048 个文件。
- item：`key`（建议稳定媒体 ID，默认 video_id 或序号）、`title,author,plot`（缺省从 metadata 继承）、`directory`（安全相对路径）、`files`；可选 `video_id,poster_id,metadata`。
- file：`path`（相对 item.directory）、`role`（小写标识符），**恰好一个** `media_id` 或 `text`。只支持 UTF-8 文本，不接受脚本提供的源路径、绝对目标路径、命令、文件描述符或任意执行动作。
- 核心验证路径、重复/重叠、媒体 ID 与文件尺寸，再执行真实 IO。目录不可嵌套；路径组件上限 240 UTF-8 字节，拒绝 `..`、绝对路径、反斜杠、控制字符、保留 `.organizer*` 名称。
- `safe_component(value,fallback="untitled",max_bytes=180)` 帮助脚本产生安全 Unicode 目录组件，按字节截断并加摘要防碰撞；`xml_escape(value)` 进行 XML 转义/移除非法 XML 控制字符。
- `preview.items` 包含声明式相对 directory/files；`organize.items` 包含绝对 `directory`、`relative_directory`、`files`（实际 path/relative_path/size/media_id/role/transfer）。每种 role 自动映射为同名绝对路径，重复 role 为路径列表。因此 emby 得到 `video,poster,nfo,message_txt,message_json`，通用插件可定义 `note,json` 等。

## 显式格式匹配

可选 `match(message, options)` 与 parse 同样接收两个位置参数，只返回有限决定 JSON。多规则首命中仅在 unmatched 后继续；rejected、非法计划、异常和超时不回退。新规则的 preview/organize 也执行同一个门禁，非匹配抛 `RuleMatchSkip`；旧无 match 规则保留单规则语义。插件 get/list 的 supports_match 通过 AST 静态发现。preview 另外返回 required_media，供下载前完整性与媒体类型检查。完整限制与适配层配置见 [多规则路由](../docs/organizer-routing.md)。

## 执行限制与真实边界

这是**受限规则执行器，不是完整沙箱**。仅允许可信管理员编辑规则；不能把普通子进程当作抵御任意恶意 Python、解释器漏洞、同 UID 本地攻击者的安全边界。更强隔离应另加低权限 UID、容器、只读挂载、seccomp/网络隔离。

实际措施：

- AST 节点、导入和**属性正向白名单**，禁止文件/网络/进程 API、动态代码、反射、dunder、frame/traceback/generator introspection、类和装饰器，禁止可反射读取属性的 str.format/format_map。
- 只导入精简代理模块 `json`（dumps/loads）、`re`、`math`；精简 builtins 与纯函数 helpers。常用字符串、容器、regex 方法可用，不提供任意属性/内省。
- 每次运行独立 `python -I -S` 进程，关闭继承 FD，独立进程组；环境只有 `LANG`/`LC_ALL`，不继承应用 token/password/session 环境。超时杀死整个进程组。
- Linux rlimit：CPU 2 秒、地址空间 256 MiB、核心转储 0、文件写入大小 0、打开 FD 32、额外进程 0；墙钟默认 3 秒。输入/输出各最多 2 MiB，代码最多 64 KiB。worker 再次验证 AST。资源限制不能替代 OS 沙箱，也不保证对所有 UID/平台等效。
- 消息通过字段白名单，只含约定的 chat/message/group/caption/date/source_url/media 数据，媒体 ID 转字符串。丢弃未知 session/api_hash/sender 等字段；source_url 仅保留 Telegram HTTP(S) URL 的主机/路径，移除查询串与 fragment。选项递归移除秘密类键。消息正文是用户原文，若其自身含秘密不会自动删文。
- **media_paths 是可信适配层授予的只读源文件能力**，不应直接接受匿名/远程请求提交的任意本地路径。规则从不收到这些路径。所有文件写入限定在显式 state_dir/output_dir 内；除源码与受权源媒体外，不读取应用文件。
- 输出、状态、源文件各级路径都用 `dir_fd + O_NOFOLLOW` 打开，拒绝符号链接穿越；只接受非空普通媒体文件，拒绝 `.part/.partial/.tmp/.download/.crdownload` 及尺寸不符的文件。

## 完整性、幂等性与发布

`output_dir/.organizer/` 存索引、独占 flock、私有 staging、事务日志；每个归档目录有 `.organizer-item.json` 所有权标记。不要删除这些管理文件，也不要在引擎管理的作品目录中混放其他手工文件（元数据刷新会替换整个受管理目录）。

目前单个管理 JSON（含全量归档索引）上限 16 MiB；超限会回滚本次操作，不会写入下次不可读的索引。大量归档应分 output_dir，或后续迁移索引存储；当前实现不是无限规模数据库。

1. 所有 required_media 与文件引用必须齐全。已知 `media.size` 必须精确相符。Emby 默认要求整条消息的所有视频/照片，不仅所选封面。
2. 上游必须提供完整 album；如果首次 album 缺项且上游未给出总数，领域引擎无法凭空推断未见过的媒体。可传 `expected_media_count` 或 `expected_media_ids` 让引擎强制核验。同源刷新若丢失此前见过的媒体 ID，会拒绝而不是删除原有作品。
3. 全部作品/文件先在同一输出文件系统的私有 staging 完成并 fsync，**没有一部在其余作品还未准备好时发布**。先 hardlink；EXDEV/策略拒绝时按块 copy；绝不 move、删除或改写下载源。
4. 以稳定 plugin_id + chat_id + media_group_id（无 group 时 message_id）作源身份。首个同名作品用普通目录；不同源同名加确定性摘要，不覆盖其他发布或已有手工目录。
5. 同源重跑复用目录和已归档媒体；文案/标题变化用既有媒体硬链接进入新 staging，正常支持硬链接的文件系统不会重新拷贝视频，即使下载源已删除也可刷新。不支持硬链接的文件系统会退回复制已有归档媒体（不是重新下载）。标题变化保留现有目录；NFO/message 等元数据更新。源消息删除不会删档。
6. 多目录 POSIX rename **不是跨目录原子事务**。所有条目在发布前均已准备完毕；普通发布异常回滚全部新目录/恢复旧目录；真实进程崩溃由持久事务日志在**下一次 organize 或管理归档读取同一 output_dir**时自动回滚未提交事务或清理已提交事务。崩溃到恢复之间、或发布的短暂 rename 窗口，外部 Emby 扫描器可能看到子集；无法宣称 OS 级整 album 可见性原子化。严格需要该性质时必须改布局/引入外部提交标记感知的消费者。
7. 硬链接共享 inode：引擎不会改写媒体，但外部程序之后对源媒体进行原地写入也会影响归档。下载完成文件应视作不可变；删除源文件不影响归档。

Emby 规则的解析、NFO 和文件布局由外部提供的可编辑插件决定；引擎本身没有 Emby 特例。规则可识别 `海角社区作者`、`社区作者`、`作者`、`原作者`、`创作者` 等作者标签行（中文或英文冒号），并由插件定义作者、正文、多视频和 XML 元数据行为。

正常整理时，规则仍可按 `plan` 声明生成 NFO。另有归档页的显式反应刷新动作：在归档页插件动作中，只有它会把当前 Telegram 反应评分写入已有本地 NFO；查询、筛选和查看不会写 NFO。评分为 Telegram 各表情反应 count 之和除以 10，保留小数且不封顶；已知空反应列表写 0，未知或读取失败不写 0；分类 `customrating` 不变。刷新动作不下载媒体或触发 Emby 扫描；规则版本改变时先复用归档媒体执行最新计划、原子发布文件与索引，再同步任务结果并评分，不执行旧版本回退。新计划遗漏已有作品会失败而非删除兄弟作品，墓碑保留。Emby 包的受信任 `merge_archive_text` 钩子只接收引擎有界、no-follow 读取的最新声明目标和旧索引 NFO，保留非规则覆盖的扫描器 XML 字段；不 glob 目录。跨索引/SQLite 提交中断由正常列表读取或重试重新同步，稳定 key 的原任务偏移不变。

视频布局为 `作者/安全作品标题/安全作品标题.原扩展名`，多视频使用 `安全作品标题 第一部.ext`、`安全作品标题 第二部.ext` 等；NFO 使用与安全视频标题相同的 basename（如 `安全作品标题.nfo`、`安全作品标题 第一部.nfo`），便于 Emby 按影片名称识别。视频标题使用现有 `safe_component` helper 过滤非法字符，按 UTF-8 字节截断并附摘要；海报及消息旁车仍为 `poster.jpg`、`message.txt`、`message.json`。标题修改后的刷新可更新视频与 NFO 文件名，无需重新下载；支持硬链接时复用既有视频 inode，不重新复制。

内置默认规则的更新只对首次植入规则的 fresh state 自动生效；已经初始化的 state 保留原有工作脚本与版本，不会自动替换成新版。需要切换命名规则或作者解析规则时，由管理员显式编辑/更新插件；已归档作品在下次显式刷新时按最新版本更新，不在保存时自动全库迁移。升级内置原版规则前应校验已保存脚本是否仍与旧默认一致，使用 expected_version 创建新版本，保留自定义脚本和队列中已固定的历史版本。

### Telegram 适配层下载缓存

启用整理插件的任务复用原下载、进度、重试和上传通道，但原始媒体改存全局 `save_path/.organizer-cache/<数值频道ID>/<消息ID>.原扩展名`，未完成传输位于该频道缓存的 `.partial/`。缓存不采用频道名称、日期或普通下载目录层级，频道改名不会导致重复下载。最终布局仍由各插件决定；Emby 默认规则发布到任务的 `output_dir/作者/作品标题/`，不是缓存目录。

缓存目录新建时使用 0700 权限；隐藏名称本身不等于权限隔离。Emby 媒体库应指向任务的 `output_dir`，不要把整个下载根及缓存加入扫描。缓存与下载根处于同一卷时可供归档硬链接复用；跨卷发布仍按引擎规则退回复制。

插件任务调用云盘上传时按次传递 `retain_source=True`，Telegram 转发也保留插件输入，避免“上传后删除”抢先删掉待整理媒体；不修改共享上传配置。保留缓存用于失败重试，不自动清理旧频道目录或搬动已有归档；普通未启用插件的任务继续沿用既有 `file_path_prefix`、临时目录、命名及上传后删除规则。不要对共享 inode 的已完成媒体原地修改。

## 本地验证

```sh
python -m unittest discover -s tests/organizer -v
python3.11 -m unittest discover -s tests/organizer -v
```

覆盖通用 TXT/JSON 插件、独立 plan 编辑、作者/正文、稳定 ID/重命名、历史快照固定/回退、并发期间版本编辑、默认不覆盖、超时/内存/AST、穿越/源和输出 symlink、跨设备 copy、缺媒体/尺寸错误、重复源/同名不同源、元数据免下载刷新、两阶段故障回滚与真实子进程崩溃恢复。
