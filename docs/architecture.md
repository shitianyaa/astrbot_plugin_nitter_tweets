# 运行时架构

[文档导航](../README.md#文档导航) · [开发与发布](./development.md) · [协作规则](../AGENTS.md)

插件从公开时间线或单条状态链接构造推文，按场景准备翻译和媒体，再交给平台适配器投递。
手动查询随事件返回。订阅检查还要维护来源边界和逐目标回执。历史重推从已保存的快照开始。

## 包与依赖方向

运行时有 10 个顶层包。下表按提供能力的顺序列出 L0 → L1 → L2 → L3。
跨层导入方向相反，上层使用下层，基础设施不反向依赖业务编排。
`main.py` 是 L3 装配入口，单独计为模块。

| 层 | 包 | 负责的边界 |
| --- | --- | --- |
| L0 | `shared/` | 推文模型、标识规范化、诊断、仲裁、投递上下文和控制信号 |
| L1 | `config/` | 配置读取与显式写入、分组结构、启动迁移和订阅编辑 |
| L1 | `storage/` | SQLite 事务、兼容数据导入、去重、调度状态和投递历史 |
| L2 | `media_support/` | 来源路由、RSS / HTML、链接解析、媒体选择与文件租约 |
| L2 | `ai/` | 翻译条件、分批、Provider 调用和失败恢复 |
| L2 | `rendering/` | 文本、组件、平台 Markdown 和合并节点 |
| L2 | `delivery/` | 平台识别、传输、发送决策和回执 |
| L3 | `scheduler/` | 计划、检查、暂停、持久化进度与重推 |
| L3 | `command_handlers/` | 命令参数、场景约束、事件响应和被动预览 |
| L3 | `plugin_api/` | Plugin Pages 路由、参数校验、配置编辑和面板数据 |

[静态门禁](../scripts/check.py)的 `LAYERS` 登记四层。当前 AST 反向依赖检查限定在 L0 和 L1 的运行时导入。
L2 与 L3 的边界仍需评审。`TYPE_CHECKING` 正分支的纯类型导入可豁免分层检查，`else` 分支照常检查。
退役迁移符号和标准库 `logging` 导入检查不享受这项豁免。

## 生命周期与入口

[main.py](../main.py) 注册插件、命令、正则和生命周期回调。
实例构造时处理配置迁移，装配 `NitterService`、`FxTwitterClient`、`MediaService`、`TweetSender` 和 `TweetTranslator`。
调度器接收这些服务，`NitterWebAPI` 连接插件实例和面板路由。

`initialize` 与 `on_loaded` 都可触发调度器启动。启动路径要避免重复创建循环。
`terminate` 等待调度器停止。存储初始化在独立异步锁下进行，手动和定时检查共享就绪状态。
迁移待完成时保护自动调度。存储未就绪的检查以 `storage_not_ready` 结束。

### 命令与面板

| 场景 | 入口及下游 |
| --- | --- |
| 博主及媒体查询 | `manual.py` 保留命令门面，`manual_query.py` 解析数量和类型并准备结果 |
| 镜像诊断 | `manual_probe.py` 接受单站临时参数，面板能力探测在 `api_probe.py` |
| 订阅与维护 | `subscriptions.py`、`target_blacklist.py`、`maintenance.py` 分别处理编辑、名单和调度操作 |
| 链接预览 | `link_preview.py` 处理会话、仲裁、防抖和本次发送选项 |

命令经装饰器鉴权，处理器继续校验分组、目标和事件范围。普通查询不写订阅进度。
`plugin_api/api.py` 负责路由和响应分发，按领域委派给 `api_config.py`、`api_groups.py`、
`api_history.py`、`api_maintenance.py`、`api_logs.py`、`api_overview.py` 等模块。

`pages/dashboard/` 中的脚本共享页面状态。`config.js` 从 Schema 生成展示分区，`groups.js` 比较分组快照并构造增量请求。
分组更新成功后再逐目标提交黑名单。一个目标失败时已成功的写入仍然有效。

## 配置边界

| 模块 | 主要职责 |
| --- | --- |
| [reader.py](../config/reader.py) | `CONFIG_GROUP_BY_KEY`、`config_get`、`config_set`、布尔值和媒体选项解析 |
| [groups.py](../config/groups.py) | 推断模板、保留稳定 ID、补齐结构并清理退役配置 |
| [migrations.py](../config/migrations.py) | 解析 `_config_version`，对副本执行一次性升级和旧调度保护 |
| [subscriptions.py](../config/subscriptions.py) | 规范化导入、分组订阅编辑、保存和失败回滚 |
| [compat.py](../config/compat.py) | 保留兼容导出，具体规则由上述模块维护 |

`config_get` 优先读取所属分区，缺键时兼容顶层值。读取和类型解析不能顺带补默认值或保存配置。
`SchedulerConfigReader` 在 `scheduler/config.py` 中构造 `ScheduleGroup`，从有效时间列表派生每日检查开关。
面板的 `WebUIGroupEditor` 只校验并改写请求中涉及的可编辑字段。

### 迁移和编辑

1. 入口对原配置做深拷贝，在草稿上解析版本。无效版本按 0 处理，未来版本跳过自动改写。
2. 旧版本执行 `_upgrade_config_v1`，消费旧调度状态并归一目标黑名单。分组模板和稳定 ID 在结构整理阶段补齐。
3. 当前版本且草稿无差异时直接返回。有变化时更新配置对象并调用可用的 `save_config`，失败则恢复内存快照。
4. 聊天订阅写入由 `scheduler/subscriptions.py` 在检查锁内协调配置编辑和数据库同步。L1 保持对调度器无依赖。

完整字段与升级操作分别见[配置指南](./configuration.md)和[迁移说明](./troubleshooting.md#v300-升级说明)。

## SQLite 与事务

`StorageAdapter` 提供异步入口。`SQLiteStorage` 持有连接，`sqlite_schema.py` 管理建表与升级，当前结构版本为 12。
`sqlite_serde.py` 处理快照序列化，`records.py` 定义历史记录等数据结构。

| 领域模块 | 持久化内容 |
| --- | --- |
| `storage/sqlite_groups.py` | `groups`、`group_users`、`group_targets`、分组指纹和运行数据清理 |
| `storage/sqlite_seen.py` | `seen_tweets`、`scan_watermarks`、基线和孤立来源清理 |
| `storage/sqlite_schedule.py` | 来源恢复、准备尝试、逐目标提交和中断恢复 |
| `storage/sqlite_history.py` | `push_history` 写入、查询、筛选和聚合 |

### 同步边界

`migrate_and_sync` 在连接就绪后迁入旧 KV 去重数据，有旧数据时在导入成功后清理旧 KV。
随后在线程中调用 `sync_config_groups`。同步成功后才发布旧全局组与默认组的映射关系。

`sqlite.py` 用连接级可重入锁串行化数据库访问。写入口通过 `_transaction` 显式开启 `BEGIN`。
嵌套调用复用已有事务，只有最外层事务拥有者提交或回滚。
`wait_for_sqlite` 协调异步取消与线程中仍在执行的数据库工作。

一次分组快照同步在同一事务中消费遗留开关、比较指纹，并在需要时更新组、来源、目标、清理孤立记录及写入新指纹。
中途异常不会留下只同步部分分组的数据库快照。相同指纹可以跳过重复更新。
配置文件保存、旧 KV 删除及对外平台发送各有独立边界，SQLite 回滚无法撤销这些操作。

### 四种进度证据

| 数据 | 回答的问题 | 使用范围 |
| --- | --- | --- |
| `seen_tweets` | 此来源近期见过哪些 ID，哪些已处理 | 分组与来源，近期列表上限 300 |
| `scan_watermarks` | 下次扫描在哪些 ID 处寻找上轮边界 | 每个来源最多 20 个锚点，允许显式空列表 |
| `schedule_tweets`、`schedule_delivery` | 哪些内容待重试，哪些目标已经提交或处理 | 逐推文状态与逐目标回执 |
| `push_history` | 哪次发送在哪个目标得到什么结果 | 保存可重推快照和来源，供历史查询 |

账号键按 `normalize_seen_account_key` 规范化。博主使用账号，列表使用 `list:<id>`。
同一分组不同来源分别保存边界，目标共享来源进度。历史表不参与候选新旧判断。

`handled` 区分已处理记录与仅在来源内见过的记录。首次基线不能抢占其他来源真正的新帖。
近期列表裁剪后，调度记录仍可提供额外去重依据。移除来源后，超过 30 天的孤立去重和水位记录可在同步中清理。

## 抓取与路由

`media_support/routing.py` 归一后端选择并解析可用 FxTwitter 客户端。
手动查询和 `scheduler/fetch.py` 的 `SchedulerFetcher` 各自决定请求数量、翻页与过滤，底层共用来源服务。

### 博主时间线

- `fxtwitter_client.py` 处理 FxTwitter 时间线。后台博主请求以信号量限制在最多 3 个并发。
- `FxTimelineScan` 按账号记录转推、纯文本过滤数及裁剪边界。过滤转推时，连续两个不同的有效 ID 在旧水位中同序出现即可停页。保留转推或自建媒体降级时不提前停页。
- `timeline_scan.py` 定义与 RSS 共用的 300 条原始记录上限。FxTwitter 和博主 HTML 增量扫描另有 15 页上限。存在旧锚点时必须找到可用边界，显式空水位需要读到末尾。首次建基线仍使用常规预算。完整增量交给候选阶段统一分配额度，首屏只保存前 20 个锚点。
- FxTwitter 和博主 HTML 共用 `timeline_boundary`。若首条原创命中旧水位，且下一条原创 ID 更大，则从后者开始寻找边界。保留转推时，夹在中间的转推仍参与去重、投递。若首条之后只有转推且含旧水位以外的 ID，则报告扫描未完整。候选裁剪沿用抓取层确认的边界。
- 同一分组检查内按账号完成顺序累计系统性失败。连续 3 次后停止放行，保留在途结果。成功和账号级错误打断连续计数，熔断后下次检查才恢复。
- 混合模式保留成功来源，只把失败和熔断跳过的博主交给 Nitter 补查，最后按原分组顺序合并结果。
- `nitter.py` 中的 `NitterService` 继承 `client.py` 的 `NitterClient`。客户端管理实例请求、分页、重试与扫描结果。
- `rss_parser.py` 解析条目、作者、转推、引用和发布时间，分离作者媒体与引用区、网页卡片和文章封面。

保留转推时走完整时间线并在本地筛选。只有同时跳过纯文本和过滤转推时，才可选择媒体专线。
这条约束适用于 FxTwitter 的 `/media` 与 Nitter 的媒体 RSS，避免相册端点丢掉转推。

### 合并 RSS

`merged_rss.py` 负责合并路径、分批、逐账号扫描及完整性判断。
有多个待查博主且过滤转推时可合并请求。按逗号连接后的账号串长度分批，预算为 250 个字符，每批最多扫描 3 页。
各账号独立匹配自己的基准。一个账号命中不能提前结束其他账号的扫描。

未确认的账号走单账号补查，整批请求失败时逐个补查。单账号 RSS 可按 `Min-Id` 继续翻页，必要时尝试 HTML。
当页所有条目都被过滤但仍有游标时，应继续按预算扫描。真正空 feed、过滤后为空和请求失败分别报告。
`rss_run_skip.py` 的本轮实例跳过状态由博主检查建立并在 `finally` 中结束。

### List 抓取

列表按来源串行检查。
List 固定由 Nitter 读取 `/i/lists/<id>/rss`，失败或未完整时回退 HTML。
正常完成的 List RSS 即使没有新帖也无需再走 HTML。

`html_backend/` 拆分会话、页面解析、实例池与限流。页面分类区分时间线、真实空页、登录、维护、错误及异常内容。
抓取层返回已扫描 ID、首屏锚点、候选推文、完整性和实例尝试，调度层据此决定进度。

### 被动解析

`status_link.py` 先用正则找候选，再校验主机和路径。`LinkPreviewMixin` 在停止事件前排除自身消息和不允许的群聊。
有效链接进入 `shared/arbiter.py` 的 OneBot 群聊仲裁，落选者返回，获胜或无需仲裁时再接管事件。

`status_resolve.py` 按首选顺序尝试 FxTwitter 与 VxTwitter，将各自返回值转换成共同推文模型。
防抖键由 UMO 和状态 ID 构成，仅在发送成功后登记。请求头、限制与名单见[链接预览](./configuration.md#链接预览)。

## 翻译与媒体准备

`ai/enrichment.py` 判断可译内容、组织正文和引用，并按原位置应用结果。`ai/batch.py` 处理批量请求和结果匹配。
`ai/provider.py` 管理模型调用、超时、限流与重试。翻译失败时保留可用原文，准备流程可以继续。

### 候选和下载

1. `media_support/service.py` 的 `MediaService` 组织已有媒体、来源补查、xdown 候选与下载。
2. `candidates.py` 负责去重、画质选择、时长过滤和大小预检。视频或 GIF 优先，避免把封面再作为图片发送。
3. `video_probe.py` 提供视频探测，`extensions.py` 处理文件后缀。下载限制和可降档候选在媒体层判断。
4. 完整推文可在媒体缺失时保留正文。仅媒体路径需区分准备就绪、策略跳过和可重试失败。

### 缓存与租约

`media_support/cache.py` 的 `_LEASE_LOCK` 与 `_ACTIVE_LEASES` 在进程内共享，以规范化文件路径引用计数。
多个服务实例可以同时使用同一个缓存文件。租约不跨进程，部署时应避免多个进程互相清理同一缓存目录。

复用文件时在锁内确认存在并取得租约。临时文件安装到目标路径时，在锁内转移租约。
清理操作跳过仍有使用者的文件。释放最后一个租约后才可删除相应普通缓存。
即使删除失败也要释放调用方的租约，否则后续运维清理会一直跳过该文件。

即时发送完成且没有缓冲目标时即可释放，合并目标仍需使用的批次留到结算后释放。
准备异常、取消、缓冲发送退出和历史重推都要覆盖清理路径，不能依靠正常返回才能释放。

## 渲染与发送

`TweetMessageRenderer` 保留渲染入口，平台网络调用由投递层执行。

| 文件 | 产物 |
| --- | --- |
| `rendering/tweets.py` | 组织单条和多条渲染，保留对外调用接口 |
| `rendering/formatting.py` | 正文、引用、译文、跳转入口、摘要和降级文案 |
| `rendering/components.py` | 直发文本、图片、视频和仅媒体组件 |
| `rendering/forward_nodes.py` | AstrBot 节点与 OneBot 原始节点，接受媒体片段构造回调 |

`delivery/sender.py` 中的 `TweetSender` 组合四个协作者。
事件发送从 `send` 进入，定向发送使用 `send_to_umo`，合并与摘要分别有 `send_merged_to_umo` 和 `send_summary_to_umo`。

| 协作者 | 实现 | 分工 |
| --- | --- | --- |
| `DirectDeliveryCoordinator` | `sender_direct.py` | 普通直发和拆分处理 |
| `ForwardDeliveryCoordinator` | `sender_forward.py` | 单来源转发决策与降级 |
| `MergedForwardCoordinator` | `sender_merged.py` | 多批次合并、分块和结果汇总 |
| `TransportDeliveryCoordinator` | `sender_transport.py` | 编码选择、传输重试和结果转换 |

`PlatformResolver` 从 Event 或 UMO 解析实际平台，`PlatformDeliveryRegistry` 选择适配器。
UMO 的第一段是平台实例 ID，不能直接据此断言平台类型。

### 拒收隔离

`delivery/outcomes.py` 中不可变的 `DeliveryResult` 返回单次调用的 `accepted` 和 `rejected`。
`SendAttempt` 等类型继续表达重试、回执不明等状态，最终按块和推文拆出投递回执。

共享 sender 上的 `ContextVar` 保存当前调用的拒收标记。进入作用域保存 token，退出时恢复外层值。
子任务继承的是不可变值。只有正常结束的公开调用发布兼容状态，取消和嵌套拆包不能污染并发调用。
预览强制媒体通过局部发送选项与浅副本实现，不临时翻转共享实例的附件开关。

## 投递策略

### OneBot

普通直发可将正文和图片置于同一消息，视频单独发送。达到阈值时使用合并转发，过长时分块处理。
`delivery/media_transport.py` 生成编码候选，`sender_transport.py` 负责执行，渲染层只接收注入的编码回调。

1. 优先尝试不丢内容的编码变换，候选包括本地路径、Base64、允许直传的 twimg URL。
2. Base64 单文件上限 8 MiB，合并批次另有 24 MiB 估算预算。含临时凭据的 xdown 直链不交给协议端。
3. `TransportMemo` 记住可用编码作为起点。一次失败仍可尝试其他可用档位。
4. 可行的无损方式耗尽后，才考虑跳过视频、拆分或纯文本保底。明确风控拒收受独立开关约束。
5. `uncertain` 表示可能已送达，不推进编码梯度，也不盲目换内容重发。

### 其他平台

- `qq_official.py` 与 `qq_official_support.py` 兼容 AstrBot `qq-bot-python-sdk`（`v4.31+`）与旧版 `botpy` 入口，区分 Event Markdown 与基于 OpenID 的 UMO 主动发送。按错误码（`40034012`、`50056`）与旧文案退回独立纯文本，支持限流等待重试与 4000 字上限自动分段；群主动发送同步预热会话场景以保障冷启动后的媒体上传，媒体仍单独发送。普通命令、无更新通知与纯文本链显式关闭隐式 Markdown。
- `lark.py` 优先原生 post，`lark_support.py` 解析客户端并读取本地图片。必须提供文件系统路径，失败可退到普通消息和附件。
- `telegram.py` 为文本关闭链接预览。flood control 的等待值不超过 120 秒时加 1 秒再重试同一条，超限或重试失败停止该降级路径。
- `default.py` 承接微信 OC 等普通适配器。仅媒体降级仍受文字可见性约束。非 OneBot 平台不走 OneBot 编码梯度。

## 调度流水线

`scheduler/runner.py` 的 `NitterTweetScheduler` 负责生命周期、存储就绪和检查锁。
`runner_control.py` 处理暂停、恢复、活动任务与提交检查点。`runner_fetch.py`、`runner_prepare.py`、`runner_send.py` 保留委派入口。

| 阶段 | 模块与职责 |
| --- | --- |
| 触发 | `timing.py` 的 `ScheduleTimingTracker` 管理间隔槽、每日时间和触发原因 |
| 查询 | `fetch.py` 提供博主、列表和回退结果 |
| 候选 | `candidates.py` 的 `CandidateStage.collect` 读取进度、调用抓取、过滤并选出组内候选 |
| 准备 | `prepare.py` 的 `PrepareStage.prepare` 协调翻译、逐条媒体准备和即时投递 |
| 结算 | `dispatch.py` 的 `DispatchStage.finish` 发送缓冲批次、补写副本、重建或推进水位 |
| 报告 | `reporting.py` 的 `SchedulerReporter` 结合 `models.py` 与 `formatting.py` 输出统计和诊断 |
| 重推 | `replay.py` 的 `PushHistoryReplayer` 使用历史快照和当前有效目标，独立于增量选取 |

启动时以北京时间初始化时间槽。间隔按时间戳整除周期计算，每日时间按日期和时分记录。
`run_check` 进入检查锁后，`_run_check_unlocked` 消费时间槽，拆分即时与缓冲目标，先校验来源和目标。
定时冲突可跳过，要求等待的手动入口可以等待。检查期间的名单缓存结束时清空。

### 候选归属和边界

1. 读取近期 seen、扫描水位与待恢复来源。恢复扫描重建各自基线，失败时保留待恢复状态。
2. 保留首屏锚点再截断旧边界，结合精确 ID、持久处理状态与时间边界排除历史内容。相关比较在 `runner_seen.py`。
3. 首次有效扫描只建立来源基线。List 真空首轮可维持未初始化，有记录但全部过滤时可写显式空水位。
4. 移除已处理的跨源副本和明确敏感项，按唯一状态 ID 选择最新 N 条。相同 ID 的第一份候选负责投递。
5. 保留裁剪前的来源副本关系。只有归属来源已处理该 ID，才能向其他命中来源补写 seen。

长时间中断的恢复阈值取 24 小时与有效周期两倍中的较大者。每日计划以相邻定点的最大间距计入，含跨日间距。
同时配置间隔和每日计划时取两类周期中的较短者。恢复阶段要区分观察到的旧内容和正常增量。

### 逐目标提交

`schedule_delivery` 先登记 `prepared`。真正提交某个分块前，通过 `shared/push_control.py` 的上下文回调将对应记录置为 `sending`。
每块返回后立即按 ID 结算并写相应历史，最终结果再合并已完成的分块。退出时恢复回调和推文 ID 上下文。

中断时区分未提交、已提交但无回执、已收到回执的部分。恢复时丢弃未提交的 `prepared` 意图，
遗留 `sending` 转成 `uncertain` 历史。已结算的目标有独立记录，不应因另一目标失败而重复提交。

### 终态与水位

| 结果 | seen 与后续处理 |
| --- | --- |
| 首次记录、历史筛除 | 仅作为来源内进度，不能据此吞掉另一来源的新帖 |
| `limit_skipped`、`sensitive_filtered`、`media_policy_skipped` | 明确策略跳过，记录处理状态并写 `handled=True` |
| 目标作者黑名单命中 | 仅该目标视为已处理，其他目标仍可发出 |
| 可重试准备失败，第 1 或 2 次 | 记录尝试，清理媒体，不提前写已处理 seen，相应入选项阻止推进水位 |
| 第 3 次准备失败 | `prepare_exhausted`，为没有投递记录的目标写失败历史，写已处理 seen，停止自动重试 |
| 成功、显式处理的发送失败或待核实 | 记录各目标结果，批次所需目标全部处理后写已处理 seen |
| 准备取消或仍有目标未处理 | 不把整批提前标为完成，保留已有回执，清理本轮媒体 |

`DispatchStage.finish` 依次完成缓冲投递、跨源补写、不完整扫描的重建和正常水位推进。
有候选的来源必须确认入选 ID 都在该来源 seen 中，才提交对应的新水位。本轮保留所有已写入的 ID，避免持久化的近期列表裁剪影响结算。没有候选的完整扫描可在候选阶段更新有效边界。

不完整扫描只有 List 在已有水位且首屏 ID 有效时可自动重建。上限为 0 时跳过发送直接重建，
正上限时先处理候选，确认入选 ID 已结算后再重建。缺乏有效锚点、仍有待准备内容或重建失败时保留旧边界。

### 历史重推和诊断

单条和批量重推共享 `_replay_inflight_ids`，在没有挂起点的区间检查并占用记录 ID，退出时释放。
重推重新核对原分组及当前目标，准备媒体与翻译，结果以 `replay` 来源写入历史。该路径不推进订阅扫描水位。

`shared/observability.py` 集中脱敏，`shared/log_buffer.py` 分开保存主日志和 DEBUG 过程。
排查时按来源、轮换轨迹、过滤统计、目标回执和耗时还原一次检查，详见[日志诊断](./troubleshooting.md#日志诊断与脱敏)。
