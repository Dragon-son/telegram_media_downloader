# 归档搜索、组合查询与插件批量功能

归档作品页使用本地已保存且通过原有归档权限/manifest 检查的完整集合，**先搜索、筛选、排序，再分页**。输入搜索词、翻页和排序不会连接 Telegram，也不会读取媒体正文建立索引。

## 使用方式与默认口径

- 默认按首次归档时间倒序，同值按稳定 `archive_id` 升序；未知值在两个方向都排在最后。首次归档时间取该作业第一次 `completed` 事件；重复来源归档取已保留记录中的最早归档时间，老记录无完成事件时使用创建时间，反应刷新不更改此时间。
- 媒体文件大小是已提交文件清单中带 `media_id` 的媒体字节总和，不包含生成的 NFO、JSON 或说明文本。清单缺大小时为未知，而非零；列表不会重新扫描或哈希视频。该值代表提交时记录，不是文件被其他软件修改后的实时磁盘用量。
- 基础搜索范围为标题、作者、文件名、作品/插件/规则标识及已有简介、来源名称；全部搜索还包含插件声明的搜索字段。搜索采用不区分大小写的连续文本匹配，不支持任意代码或 SQL。编号可通过已保存的标题、文件名、简介或插件专属字段检索。
- 来源类型、具体来源、插件包和规则可叠加。**不同维度 AND，同维度多选 OR**。包/规则选项来自本地安装注册，包下规则保持独立稳定 ID；未知/未关联包使用保留查询值 `__unassociated__`，不改变真实插件标识。
- 来源类型取真实 SDK 或已有持久元数据。不能仅凭 `-100` 前缀区分频道和超级群组；老记录缺类型时明确列入未知，新归档或显式反应刷新可补全真实类型。
- 页面显示可移除条件，可重置为默认查询；条件改变回到第一页，删除和元数据操作后保留条件并重新查询，越界分页自动修正。旧请求不能覆盖新查询。
- Emby 区分未知反应 `null`（反应未获取）与已知空数组 `[]`（总反应 0）；总反应排序按所有反应类型的计数总和，不是唯一用户人数。
- 插件全包任务保留执行前的范围确认，在后台运行，不再显示归档页进度区域及取消控件，也不在接收任务时弹出成功提示。任务结束并读回归档后，在右上角通知一次，6.5 秒后自动消失，无需确认或手动关闭；部分失败、取消和中断均显示真实统计。切换站内页面仍会核对已观察或本页提交的任务；旧的已完成任务不重复通知。状态或归档读回失败明确保持结果未确认，并在后台重试，不重复提交任务。普通通知的位置及行为保持不变。

## HTTP 合同

所有读取/写入保持原有身份认证；JSON 写入需会话 CSRF。以下路径均位于 `/api/organizer` 下。

- `GET /archives`：`q`、`search_field`、`sort`、`direction=asc|desc`；可重复的 `source_types/source_ids/plugin_ids/rule_ids`；`plugin_filters` 为有界 JSON 对象；最后使用 `limit/offset`。响应含 `archives/total/unfiltered_total/offset/query`。`total` 为筛选后的总数，`unfiltered_total` 为归档总数；越界 GET 返回空页，前端根据真实总数重查合法页。
- `GET /archive-options`：本地来源/包/规则选项以及 `search_fields/sorts/filters/actions/unavailable`。插件扩展 ID 为 `包ID:本地ID`；公开描述用 `local_id` 保留本地 ID，**不要叫 `key`**，因为原有安全脱敏会把 `key` 当作秘密字段。不能通过放宽全局脱敏来解决扩展描述问题。
- `GET /archive-actions/preview?plugin_id=<包ID>&action=<本地ID>`：返回 `scope=plugin_all`、准确数量和 `expected_revision`，仅预览不启动。
- `POST /plugin-packages/<包ID>/archive-actions/<本地ID>`：严格只接受 `{scope:"plugin_all",confirm:true,expected_revision:"64位hex",request_id:"32位随机hex"}`，返回 HTTP 202 `{task}`。作用范围是**该包全部归档，含关联规则**，与页面条件、分页无关。范围改变需重新预览确认；相同请求 ID 幂等，不重发任务。客户端需按任务 ID 精确 GET 读回，不把 202 当作完成。
- `GET /archive-actions`：最近 20 个任务，无内部目标快照。
- `GET /archive-actions/<任务ID>`：持久进度、状态、`total/processed/succeeded/failed/unavailable`、最多 100 项错误样例和限流重试时间。
- `POST /archive-actions/<任务ID>/cancel`：只接受空 JSON；持久取消标记，可由另一个管理线程/实例提交，当前作品读回完成后停止后续项。已成功结果保留，不回滚已更新元数据。

状态为 `queued/running/waiting_rate_limit/completed/partial/failed/cancelled/interrupted`。重启或执行者意外退出后，正常公开读取会将无人持锁的遗留任务收敛为 `interrupted`，**不自动重放联网请求**。任务进度存于独立的 `archive-actions.sqlite3`，不挤入普通下载队列；备份控制状态时应一并包含该文件。

## 插件声明与受信任 provider

在现有插件包 manifest 增加可选 `archive_query`：

```json
{
  "archive_query": {
    "search_fields": [{"id":"collection","label":"合集","type":"text"}],
    "sorts": [{"id":"score","label":"分值","type":"number"}],
    "filters": [
      {"id":"score","label":"分值范围","type":"number"},
      {"id":"kind","label":"分类","type":"select","options":[{"value":"docs","label":"文档"}]}
    ],
    "actions": [{"id":"refresh","label":"刷新全部归档元数据","description":"明确说明作用范围与影响"}]
  }
}
```

受信任后端实现：

```python
def archive_query_value(entry, local_id):
    # 只访问本地数据，返回声明类型的标量或 None（未知）。
    if local_id == "score":
        return entry["plugin_data"].get("score")
    return None

def archive_batch_item(service, entry, action, cache):
    # 仅处理服务端确认的该包归档；通过受保护接口写入并精确读回。
    # 不重新下载或改写媒体；规则更新时由受控引擎执行最新计划。
    # cache 为本次操作独享的 provider 缓存，不接受客户端注入。
    return {"status": "succeeded"}  # 或 unavailable / failed
```

每种扩展最多 32 项，ID 和描述有限长。支持 `text/number/select/boolean` 指标；数值条件为 `min/max`、选择条件为非空合法值数组。客户端不能传 SQL、路径、任意回调或代码。插件缺件、描述重复/非法或 hook 不可用时，只禁用该包扩展并给出提示，基础查询和其他健康包仍可用；不支持的历史展示 schema 不能执行该包专属动作，但原有安全目录删除不受影响。

Emby 提供评级搜索、总反应数排序/范围筛选、已获取/未获取筛选，以及单项与全包 `refresh_reactions` 动作。该显式刷新在成功读取并验证反应数后写入作品现有的本地管理 NFO：评分 = Telegram 各表情反应 count 之和 ÷ 10，保留小数、不封顶；已知空数组写 0，未知反应或读取失败不写 0；分类 `customrating` 保持原值。单项操作只有在服务端确认 NFO 写入和读回、且页面从完整归档列表读回到相同作品记录后才报告成功。全包操作的范围是该包的全部归档（包括关联规则），不受筛选和分页影响；使用确认预览和后台持久任务；页面以完成后的短暂通知反馈，持久进度及取消仍由 API 提供。归档页的查询/查看不写 NFO；正常整理仍由所选规则的 `plan` 决定其 NFO 输出。刷新在已验证所有权的管理 NFO 当前内容上只修改直接 `<rating>`，保留 Emby 扫描后补充的元数据，并同步索引摘要；同一输出库的快照写入与 NFO 提交串行执行。刷新不下载媒体或触发 Emby 库扫描。保存规则不自动全库重跑；下次单项/全包刷新在操作开始解析该规则最新版本并保持一致，版本变更时先以已有媒体执行最新计划、发布实际文件/索引并同步任务，再写评分。旧 `movie.nfo` 因而可改为新规则声明的视频同名 NFO；目标 NFO 与旧受管 NFO 的非规则覆盖字段（含 `fileinfo`、`lockdata`）保留，新规则字段优先。拒绝、缺必需媒体或不安全 XML 明确失败，不回退旧规则。新计划不能静默删除兄弟作品或复活墓碑；稳定归档身份和原任务 item 序号保持不变，跨索引/SQLite 中断可由正常列表读或重试补齐。Telegram 限流由后台任务处理，API 保留等待时间，每项最多重试两次；任务逐项限速、支持部分失败及取消。测试注入的 transport 不是实际 Telegram 联网证明。

## 验证与发布边界

- 新回归：`tests/organizer_control/test_archive_query_actions.py`（真实引擎、SQLite、认证 API、两个插件、持久批量动作）及 `tests/frontend/archive-query.cjs`（由 `organizer.test.cjs` 加载的 DOM 交互与乱序响应）。
- 旧来源表示、归档删除与包降级测试保留；完整回归使用与已部署源码核对过的基线，在相同依赖、可写隔离源码/媒体/状态下比较用例身份和失败集合。
- 浏览器验收使用真实候选 Flask 页面和显式合成归档/transport，不挂生产配置、会话或媒体。额外检验手机宽度、跨页查询和筛选不影响批量范围。
- 开发通过不等于部署。正式升级仍需单独授权，不能覆盖已保存规则、重排历史作业或默认执行批量刷新。
