# Organizer 插件开发说明

本文只说明可编辑 Organizer 规则的开发合同，不包含任何内置插件脚本、运行时状态或生产配置。

## 1. 规则职责

插件是声明式的消息解析与输出布局规则，不是下载器扩展，也不是任意文件脚本。规则只返回 JSON 数据；下载、路径校验、媒体完整性检查和真实文件写入由 Organizer 引擎完成。

一个规则必须提供：

```python
def parse(message, options):
    ...

def plan(message, parsed, options):
    ...
```

也可以使用 `organize_plan` 作为 `plan` 的兼容名称。两个函数都只接收有限 JSON 数据，不接收 Telegram 客户端、源文件路径、输出目录或会话对象。

## 2. 输入合同

`message` 只包含经过字段白名单处理的数据，常用字段如下：

- `chat_id`、`message_id`、`media_group_id`
- `chat_title`、`caption`、`date`、`source_url`
- `media`：媒体数组，每项至少有字符串形式的 `id` 和 `type`，也可有 `file_name`、`mime_type`、`size`

`options` 是有限 JSON。队列任务使用 `options.plugin_version` 固定执行版本；规则不能依赖未写入合同的字段，也不能读取应用密钥、Telegram session 或 sender 对象。

`parse` 至少返回：

```python
{
    "metadata": {"title": "", "author": "", "plot": ""}
}
```

可在返回值中增加供 `plan` 使用的 JSON 中间数据，例如 `items`。元数据字段最终都必须是字符串。

## 3. 输出合同

`plan` 只能返回 `items` 和可选的 `required_media`：

```python
{
    "items": [
        {
            "key": "稳定的源媒体或消息标识",
            "title": "作品标题",
            "directory": "安全/相对目录",
            "metadata": {"card_label": "插件自定义展示数据"},
            "files": [
                {"path": "说明.txt", "text": "UTF-8 文本", "role": "note"},
                {"path": "原始文件.bin", "media_id": "媒体 ID", "role": "asset"}
            ]
        }
    ],
    "required_media": ["媒体 ID"]
}
```

每个文件必须恰好提供 `text` 或 `media_id` 之一：

- `text` 由引擎以 UTF-8 生成；
- `media_id` 只能引用输入消息中已有的媒体；
- `path` 必须是相对 item 目录的安全路径；
- 不允许绝对路径、`..`、反斜杠、控制字符、符号链接通道、命令或文件描述符；
- 目录和文件名中的不可信文本使用注入的 `safe_component`；XML 文本使用 `xml_escape`。
- `directory` 与 `files` 由规则决定最终输出布局；引擎只负责验证并执行声明，不按标题或作者强加目录结构。
- 可选 `metadata` 是规则专属有限 JSON；归档 API 以 `plugin_data` 暴露给同一插件的展示界面。建议在其中保留独立的正整数 `schema_version`，用于卡片数据迁移；它与规则版本 `plugin_version` 不同。不得放入凭据、绝对路径或未清理的文件清单。

`required_media` 用于声明完整输入要求，不是让插件指定任意本地路径的通道。稳定的 `item.key` 应优先使用源媒体 ID，不能使用会随标题或排序变化的名称。

## 4. 归档展示与产物归属

- 归档条目以稳定 `plugin_id` 选择展示模块；不要根据标题、目录名或字段形状猜所属插件。API 同时提供 `plugin_version` 和 `plugin_data`，历史任务/归档仍按其实际版本展示。
- 每个受信任的前端插件模块放在 `module/static/organizer/plugins/<plugin-id>/archive-card.js` 与可选 CSS 中，并向公共 renderer registry 注册 `renderCard(item, context)` 和 `renderDetail(item, context)`。卡片函数返回一个 DOM 元素；详情返回 `{kicker, title, nodes}`。
- `context.ui` 提供安全 DOM、图片/Telegram URL 校验和详情字段助手；`context.actions` 提供宿主验证过的删除与反应刷新操作。插件决定卡片和详情的内容、顺序与布局，并根据 `plugin_data.schema_version` 兼容历史负载；宿主只负责插件查找、分页、认证/API，以及稳定归档身份和安全操作。
- 前端模块是随程序部署的受信任代码，不是 state_dir 中可编辑的 Python 规则；绝不把用户规则代码当 JavaScript 执行。未知插件只显示通用不可用提示并保留安全操作入口。
- 规则 `plan` 声明 NFO、消息副本、海报和媒体等文件及目录。Organizer 引擎是通用、受约束的文件写入执行器，不替插件选择 Emby 命名或目录布局。既有无 `plugin_id` 的单插件历史条目仅在 API 读取时兼容归属 `emby`，不重写任务历史。

## 5. 执行边界

规则运行在受限执行器中，但这不是抵御恶意管理员或同 UID 攻击者的完整安全沙箱。只允许项目合同规定的标准库代理和注入 helper；不要导入项目模块、网络库或操作系统模块，不要使用 `open`、动态代码、反射、类、装饰器、异步函数或可变参数。

规则不应：

- 下载、移动、删除或改写源媒体；
- 直接创建目录或文件；
- 读取环境变量、配置、凭据或 session；
- 根据客户端传入的路径执行文件操作；
- 把未经转义的用户文本拼入 XML。

## 6. 运行流程

标准流程是：

1. Telegram 适配层先收齐完整消息组；
2. 调用 `parse`，再执行作者/规则筛选；
3. 按 `required_media` 和文件引用下载并校验媒体；
4. 调用 `plan`；
5. Organizer 引擎在受控输出目录中完成 staging、发布和事务恢复。

插件只描述最终布局。普通下载缓存、上传、转发和 Telegram 消息保留策略由适配层负责，不应写进规则。

## 7. 版本与编辑

插件 ID 是稳定标识，版本号为单调递增的正整数。创建、编辑、重命名和回退都会产生新的不可变版本；队列任务必须保存预览返回的版本，执行和重试时继续使用该版本，不跟随当前工作脚本漂移。

直接编辑已注册的工作脚本时，注册表在下次读取时校验哈希并自动生成新版本、索引记录和版本快照。不要手动修改索引或版本历史文件。默认规则只在首次缺少对应插件 ID 时植入，不会覆盖已经保存的工作脚本。

## 8. 验证清单

提交前至少验证：

- AST/导入限制通过；
- `parse` 的标题、作者和正文边界正确；
- 单项、多项和空媒体输入符合预期；
- 文件名、目录名、XML 特殊字符和 Unicode 长文本安全；
- 缺媒体、尺寸不符、路径穿越和符号链接输入被拒绝；
- `preview` 与真实 `organize` 使用同一固定版本；
- 同源重试、标题更新、不同源同名和并发版本编辑不会覆盖其他作品；
- 进程中断后事务可以在下一次整理时恢复。

验证时区分“AST 通过”“预览通过”“合成媒体 IO 通过”“真实媒体验证”和“生产部署”。其中任一项通过，都不能替代其他层级的验证。

## 9. 仓库提交边界

公开同步仓库代码时，可以提交下载器、Organizer 引擎、管理层、测试和开发文档等源代码；但不要提交：

- `organizer/defaults/emby.py` 或任何其他内置/已保存的插件脚本；
- `state_dir`、插件注册表、版本快照和任务数据库；
- 下载缓存、归档媒体、会话、token、密码或本地配置；
- 生产备份、临时验证输出和含真实频道/用户数据的样例。

新安装不会因为缺少该脚本而伪造 Emby 插件；需要时由管理员在受保护的插件管理界面/API 中显式创建或导入规则。
