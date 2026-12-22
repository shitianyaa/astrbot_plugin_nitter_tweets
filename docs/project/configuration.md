# 配置说明

配置真源是 `_conf_schema.json`。读取、迁移规则在 `config/compat.py`，分组解析规则在 `scheduler/config.py`。

## 分组

AstrBot WebUI 的 `tweet_groups` 添加时先选 **博主分组**（`blogger`）、**标签分组**（`tag`）或 **列表分组**（`list`）。
旧版单一模板 `group`（用户分组）启动时迁移为 `blogger`。

- **抓取与查询**（`basic`）：抓取后端、自建 Nitter、手动转推过滤、手动命令、链接解析与网络参数。
- **订阅与发送**（`push`）：推送分组、QQ 合并转发、推送统计与发送间隔。Dashboard 可从这里进入分组订阅管理。
- **媒体与附件**（`media`）：图片、视频、画质与附件限制。
- **AI 翻译**（`ai_translation`）：手动查询与链接解析翻译开关、共用模型与提示词、思考模式及批量条数（默认 20）。转推正文和可见引用沿用对应任务的翻译开关。群聊链接解析范围与名单在 `basic`，只作用于被动解析。

在 Dashboard 分组编辑器中，填好订阅源与推送目标后，再设置检查计划和推送规则。「过滤纯文本推文」决定哪些推文入选，「推送内容形式」决定如何发送入选推文。

后台检查或另一个分组操作正在进行时，Dashboard 的分组创建、更新和删除会立即提示稍后重试。尚未保存的表单内容会保留，本次请求不会在后台排队。

日志采用固定分级，不再暴露配置开关。实例诊断页切换摘要与告警 / DEBUG 过程，独立有界内存缓冲各保留 200 条，重载即清。旧日志与并发配置会在升级时静默清除，不影响其他配置与迁移标记。

## 抓取后端与实例配置

| 配置键 | 用途 | 说明 |
| --- | --- | --- |
| `fetch_backend`（`basic`） | 推文抓取后端策略 | 可选 `mix`（默认）、`nitter`、`fx`。控制博主与标签推文优先从 FxTwitter 还是自建 Nitter 拉取。 |
| `link_preview_preferred_source`（`basic`） | 自动解析优先来源 | 可选 `FxTwitter`（默认）或 `VxTwitter`。仅聊天链接预览按此顺序尝试两者，最后尝试 Syndication。媒体补全仍先用 FxTwitter。 |
| `filter_manual_and_preview_sensitive_enabled`（`basic`） | 链接预览和手动查询过滤敏感推文 | 默认开启。发送前跳过 `possibly_sensitive: true` 的结果。适用于链接预览、手动博主查询和搜索，包括搜图。链接预览还会独立隐藏有敏感标记的引用。 |
| `instances`（`basic`） | RSS、HTML 搜索、List RSS | 仅填写自建 Nitter，可配多个；无默认公共实例 |

### `fetch_backend` 抓取后端策略

- `mix`（默认，推荐）：博主推文与标签搜索优先调用 FxTwitter API 高速并发拉取；请求失败时由自建 Nitter 补抓。
- `nitter`：博主和标签抓取使用自建 Nitter 的 RSS 与 HTML。链接预览使用独立的解析来源。
- `fx`：博主与标签搜索仅走 FxTwitter API，失败时不向自建 Nitter 回退。

> **详细原理与架构约束**（包括 List 物理隔离、转推守卫 Retweet Guard、标签搜索回退等细节）：参见 [进阶说明 - 抓取后端策略](../advanced.md#抓取后端策略fetch_backend)。

同一自建实例同时承担 RSS 和 HTML。旧版 `search_instances`、`blogger_html_instances`、`concurrent_fetch_instances` 已删除，仅在启动日志中提示，不读取、不迁移、不写回。

后台 FxTwitter 博主抓取固定最多三并发；Nitter 优先合并 RSS，逐账号回退和媒体/翻译准备均串行。旧并发配置已退役，不影响多实例故障切换。

关注对象较多时建议优先使用 Nitter List 分组，减少逐用户抓取造成的请求量和 429；RSS 与 HTML 共用内置重试策略，最多 2 轮、轮间等待 5 秒。

相关配置包括 `cooldown_seconds`、`search_max_limit`、`html_max_pages`（同时控制 FxTwitter 媒体抓取及过滤翻页的最大深度）。`request_timeout` 同时作用于 RSS 和 HTML；HTML 请求间隔内置为 3 秒。

`auto_parse_tweet_links_enabled`（`basic`，默认 `false`）：被动解析聊天中的公开 status 链接；不进 `tweet_groups` 模板。翻译与 `show_original_when_translated` 跟随全局 AI 配置。

Dashboard 实例能力诊断一次检查统一 `instances` 的用户 RSS、用户 HTML、搜索和可选 List。URL 留空时按配置顺序测试全部实例；填写 URL 时只测试该站。

`media.max_media_per_tweet` 控制订阅推送中每条推文的媒体数量，手动触发订阅检查也使用此设置。范围 0–12，默认 `0` 表示不限数量，图片和视频是否发送仍由各自开关决定。手动查询、历史重推和聊天链接预览不读取此上限。已有配置数值沿用，`0` 统一按不限数量解释。

## `tweet_groups`

`tweet_groups` 是订阅和推送目标的主配置。

字段：

- `name`: 显示名，可用于命令。
- `group_id`: 存储 ID。新建默认分组为 `default`；由插件自动分配并保持稳定，已有值（包括旧 `global`）保留。缺失时，安全英文数字分组名会作为旧 ID 继承，否则自动补齐为 `group_N`。
- `group_type`: `blogger`（默认）、`tag` 或 `list`。创建后锁定；决定使用哪类订阅字段。Tag 组抓取由 `fetch_backend` 决定，`mix` 和 `fx` 模式优先走 FxTwitter（仅 `mix` 模式在失败时回退至 Nitter HTML 搜索，`fx` 模式不回退）；List 组物理隔离强制走自建 Nitter（优先走 RSS `/i/lists/<id>/rss`，失败回退 HTML 翻页）。
- `enabled`: 新建分组默认关闭。Pages 重新启用时同时保存内部 `_baseline_reset_token`，用于在数据库同步失败后重试恢复基线；该字段隐藏并由插件维护。
- `watch_users`: **Blogger 组**博主订阅源；其他类型忽略。
- `watch_queries`: **Tag 组**搜索订阅列表。**落盘为字符串列表**（如 `#圣娅`、`蔚蓝档案`）。前导 `#` → tag，否则 phrase；phrase 禁止自动加 `#`。仍可读旧 `{query,type}` 对象，但会规范成字符串，避免 AstrBot `list` 显示 `[object Object]`。
- `watch_lists`: **List 组**正 `uint64` List ID 列表（`1` 至 `18446744073709551615`）；其他类型忽略。List 走统一 `instances`，不新增手动命令。
- `push_targets`: 分组推送目标 UMO。
- `check_interval_minutes` 范围 0–1440，默认 30。0 只关闭间隔检查。
- `notify_no_updates` 默认关闭，仅控制自动检查的无更新和首次记录通知。
- `translate_enabled` 默认关闭，独立控制订阅、手动检查和重推。
- `daily_check_times`: 每日检查时间。
- `filter_reposts_enabled`: 分组转推过滤，默认 `true`，独立生效。
- `filter_sensitive_enabled`（默认 `false`）：仅在博主分组生效。开启后，在翻译、媒体准备和推送额度选择前跳过标记为 `possibly_sensitive: true` 的推文。FxTwitter 提供此标记。仅 Nitter 或混合模式回退到 Nitter 时，新推文缺少标记，正常推送。标签和 List 分组会忽略此字段。
- `filter_plain_text_enabled`: 是否过滤无作者媒体的纯文本推文。博主 RSS 在转发过滤也开启时改走 `/{user}/media/rss` 相册专线（含合并流），转发过滤关闭时保持主页 RSS 由本地过滤以保留转推；Tag 搜索追加 `filter:media` 服务端过滤并辅以本地兜底；List RSS 仅做本地过滤。手动命令不受影响。
- `omit_status_url`: 该分组定时发送时是否省略插件附加的原帖入口，默认 `true`。关闭后，完整推文的 Markdown 跳转入口位于消息末尾，普通推文显示「查看原帖」，带引用时显示「查看本帖」，有引用地址时还会显示「查看引用」。纯文本版式在正文和引用之后附上 URL。正文、译文和引用中的链接照常显示。Telegram 发送时关闭网页预览。
- `hide_original_when_translated`: 独立控制订阅推送与历史重推有译文时是否隐藏原文；Dashboard 显示为正向开关「有译文时显示原文」。
- `media_only_enabled`: 分组「推送内容」下拉，支持「完整推文」「仅媒体（保留作者）」「仅媒体（不含文字）」。旧布尔 false/true 分别兼容前两项。两种仅媒体模式均不调用翻译，受全局媒体类型与单条媒体数量上限控制；保留作者模式在全局媒体不可用时沿用完整内容回退，不含文字模式则不发送。后者不附加作者、正文、翻译、链接、概括或无更新提示，仍遵循现有 QQ 合并转发设置，节点昵称和时间由客户端显示。Pages 分组抽屉使用相同下拉，修改草稿后点击页脚保存生效。
- `max_tweets_per_check`: 整个分组单次检查最多推送的不同推文条数（新分组默认 20，旧配置沿用原值或原缺省行为，`0` 不限制，范围 0-200）；同组按状态 ID 去重，只准备和发送一次；Blogger、Tag、List 均生效。Tag/List 扫描未完整且找不到旧基准时，`0` 跳过推送并自动重建当前第一页基准，正数按上限推送后再重建；发送准备失败、首屏基准无效或基准写入失败时保留旧水位，发送调用失败则跳过当前批次并推进 seen。

「抓取与查询」中的「手动查询过滤转推」对应 `basic.filter_reposts_enabled`，控制手动 `/推文` 与 `/推图`。订阅推送只读取分组开关。升级时一次性保留各分组原先实际生效的过滤和原文显示设置。

单账号 RSS 确认整轮只有被过滤的转推时，首次检查记录空水位，后续检查保留旧水位；真正的空响应和抓取失败仍按原规则尝试 HTML 后备。

所有分组统一使用全局 `push.send_target_interval` 和 `push.send_user_interval`，后者也用于订阅源之间的串行抓取间隔。

全局 AI：

- `show_original_when_translated`（默认 `true`）：手动查询和链接预览有译文时是否显示原文。

全局推送：

| 配置键 | 默认 | 说明 |
| --- | --- | --- |
| `forward_reject_plain_fallback_enabled` | `false` | 合并转发被平台风控拒收时是否改发纯文本链接兜底；关闭则直接跳过并推进水位。 |
| `send_batch_summary_enabled` | `true` | 是否发送推送统计与概括摘要（例如“📬 默认分组 · 1 位博主 · 1 条新推文”）。关闭后进入纯净模式，全链路（定时、间隔、手动命令）不再发送批次横幅、合并统计头节点及推文末尾的 📎 附件统计行，仅保留推文核心内容。 |
| `manual_send_interval` | `0` | 手动命令逐条发送间隔秒数。 |
| `target_blocked_users` | `[]` | 隐藏列表配置，每项为完整 UMO 与其用户名列表；同一目标跨多个分组共享，命令和 Dashboard 维护，发送阶段按目标过滤。目标 UMO 需完整格式（如 `aiocqhttp:GroupMessage:123`）。 |

### `send_batch_summary_enabled` 推送统计摘要与极简纯净模式

- **解决痛点（Close #74）**：推送时默认会先发送一条推送统计与概括摘要（如“📬 默认分组 · 1 位博主 · 1 条新推文”）。部分推送群聊希望降低刷屏干扰，仅接收推文核心内容本身。
- **实现机制**：调度端在发送流程（`runner_send`）中当该配置项为 `false` 时，动态将目标批次概括内容置空；渲染端（`TweetMessageRenderer`）同步按开关省略合并统计头节点与推文末尾的 📎 附件统计行。
- **覆盖范围**：全链路（定时、间隔、手动命令）生效；开启时行为不变，合并转发时概括横幅作为整包的头部索引节点保留。

### `forward_reject_plain_fallback_enabled` 风控拒收回退控制

- **解决痛点**：在 QQ (OneBot/NapCat) 环境下，合并转发因包含大尺度 Coser 敏感图片等触发平台内容风控（如 `retcode 1200 / res_id 失败`）被拒收时，默认的纯文本保底容易在群聊中刷出突兀的未带图链接，且加剧风控风险。
- **行为契约**：
  - `false`（默认）：风控拒收时不发送纯文本降级消息，直接略过违规推文，并将相关推文 ID 记入 `delivered_status_ids` 写入 SQLite `seen` 推进水位，避免敏感链接刷屏，同时彻底防止下一轮重复拉取重试；
  - `true`：保留原有行为，合并转发被拒收后向群内发送一条包含推文文字与直链的纯文本降级消息。

`watch_users` 和 `push_targets` 在 `push.tweet_groups` 的各订阅分组中填写。2.3.0 起，移除旧版全局订阅列表的兼容读取和迁移；尚未完成分组迁移的旧配置需先通过旧版插件完成迁移。

后台**博主**检查固定扫描 RSS 首屏约 20 条；首屏未命中上次最多 20 个扫描基准 ID 时按 `Min-Id` 翻页查找基准，按推文 ID 与 seen 做差集收集候选。发送前按整组额度选取最新的不重复推文，超额旧帖标记为已处理；额度为 `0` 时不限制条数。旧配置中的 `scheduled_fetch_limit` 会在迁移时清理，不再作为运行参数。

后台**Tag**检查：每个 `watch_query` 的检索路由由 `fetch_backend` 决定：在 `mix`（默认）或 `fx` 模式下优先使用 FxTwitter 接口搜索，且仅在 `mix` 模式在 FxTwitter 请求失败时回退至自建 Nitter HTML 搜索；`nitter` 模式则固定使用 `instances` 的 HTML 搜索。组内串行、订阅源之间按 `send_user_interval` 等待。首轮最多取 20 条建立基准；已有水位时本轮扫描可超过 20 条，并按 `html_max_pages` 翻页到旧水位或游标结束，持久化水位仍最多保存 20 个 ID。达到页数上限仍未命中旧基准时，`max_tweets_per_check=0` 会跳过推送并自动重建当前第一页基准，正数会按上限推送后再重建；首屏没有有效状态 ID、发送准备失败或基准写入失败时保留旧水位，发送调用失败则跳过当前批次并推进 seen。按分组开关决定是否过滤转发，可选纯文本/仅媒体，再与 seen（`q:...`）差集后发送新帖（`max_tweets_per_check > 0` 时按该上限截断）。首次有可用结果只 init 不推历史；真正空首轮不初始化 seen 或扫描水位；有原始结果但全被过滤时记录空扫描水位。

后台**List**检查：每个 `watch_list` 优先走 `instances` 的 List RSS（`/i/lists/<id>/rss`，单次约 100 条，含 `Min-Id` 增量游标），按 `Min-Id` 分页到旧水位（同 Blogger RSS）；RSS 发生网络/HTTP 异常或扫描未完成时回退 HTML 翻页（同 Tag 的 `html_max_pages` 约束），扫描完成无新推文时不触发回退。其余过滤、纯文本/仅媒体、`max_tweets_per_check` 和首轮初始化行为与 Tag 一致，seen 键为 `list:<id>`。

启动时仅初始化时间槽。隐藏的 `schedule` 对象用于在 AstrBot 加载配置时保留旧值。默认分组归一化后，`migrate_group_schedule` 按旧总开关和各组启用状态计算有效状态，按旧间隔开关写入原周期或 0，并复制原通知与翻译开关。保存 `_group_schedule_migrated` 后不再继承。SQLite 旧表保留必填列以兼容原库，暂停状态独立保存。

批次摘要和检查结果使用类型化术语：Blogger 为“n 位博主”、Tag 为“n 个搜索订阅”、List 为“n 个 List”；内部 `q:` / `list:` seen 键不会出现在用户可见的检查、失败或历史文案中。

## 新增配置项清单

新增字段时同步 `_conf_schema.json`、实际读取方、使用说明与测试。全局分组字段在 `CONFIG_GROUP_BY_KEY` 登记，例如 `basic` 的 `http_proxy_scope` 和 `http_proxy_url`。这两项只由抓取客户端读取，默认保留原有网络行为。

新增配置在对应分组声明。旧版顶层 `watch_users` 和 `push_targets` 以隐藏字段保留，供宿主加载后一次性迁入博主分组。已迁移配置的旧值会清空，订阅以 `tweet_groups` 为准。仅属于 `tweet_groups` 的字段由 `ScheduleGroup` 和 `SchedulerConfigReader` 解析。

## 媒体传输编码

传输模式内置为 `auto`，Base64 单文件上限固定为 8 MB，twimg 白名单主机的 URL 档自动加入梯度。这套梯度只影响私人号 OneBot 的媒体投递，行为见
[平台发送指南](./platform-delivery.md#媒体传输编码)：

Base64 单文件上限固定为 8 MB，同时约束图片和视频。旧配置中的自定义上限在升级时清理。

内部解析函数为 `config/compat.py` 中的 `resolve_media_transport_base64_max_mb`，`TransportConfig.from_config()` 负责组装传输策略。

## 兼容规则

- `config_get()` 优先读取分组对象里的值，再 fallback 到扁平字段。
- AstrBot 加载配置时会清理 schema 未声明的字段，2.5.0 起使用四个可见配置分区和隐藏的旧调度迁移字段，旧顶层副本会被清理。
- `_...migrated` 是启动迁移和缓存清理使用的隐藏状态标记，在 schema 中保留以记录完成状态。
- 旧版全局关注账号及推送目标停止读取和迁移；升级前尚未迁移的扁平订阅配置需先通过旧版插件迁移。已有 `tweet_groups[].group_id` 保留，缺失时补齐。
- `__template_key` 必须保留，供 AstrBot `template_list` 使用。

## 文档同步

配置字段新增、删除、默认值变化、范围变化或 hint 变化时，同步：

- `README.md` 常用配置或行为要点。
- `docs/advanced.md` 完整配置说明。
- 本文件。
- 相关测试。

## 2.3.0 与 2.2 升级行为

2.3.0 清理已退役的顶层兼容字段，保留旧版顶层订阅的迁移入口，并升级到 SQLite schema v12。新建分组每轮默认最多推送 20 条，`max_media_per_tweet` 默认改为 `0`（不限）且仅约束订阅推送。完整说明见 [2.3.0 升级行为](../../README.md#230-升级行为)。

2.2 版本中分组重新启用基线重建、分组额度改为合计以及六项参数内置说明见 [2.2 升级行为](../../README.md#22-升级行为)。
