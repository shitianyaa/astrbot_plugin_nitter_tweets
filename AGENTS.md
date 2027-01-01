# AGENTS.md

## 项目定位与文档入口

`astrbot_plugin_nitter_tweets` 是 AstrBot 的公开推文查询和订阅插件。
支持 FxTwitter、自建 Nitter / Shitter、聊天链接预览、媒体、翻译、分组推送与历史重推。
修改前阅读相关源码和测试。个人协作与本地访问边界遵循当前环境的授权约定。

| 主题 | 主维护位置 |
| --- | --- |
| 上手、命令、文档导航 | [README.md](./README.md) |
| 字段、类型、默认值 | [_conf_schema.json](./_conf_schema.json) |
| 实例、代理、预览、媒体、翻译与平台 | [配置指南](./docs/configuration.md) |
| 分组、过滤、计划、黑名单与重推 | [订阅与推送](./docs/subscriptions.md) |
| 升级、日志、备份与数据恢复 | [升级与排障](./docs/troubleshooting.md) |
| 模块关系、投递策略和调度终态 | [运行时架构](./docs/architecture.md) |
| 开发环境、测试矩阵、脚本与发布 | [开发与发布](./docs/development.md) |

业务细节维护在对应专题，入口只保留约束和链接。不增加重复索引。

## 代码入口与四层依赖

`main.py` 属于 L3，只做装配、注册、生命周期和委派。运行时有 10 个顶层包。
能力按 L0 → L1 → L2 → L3 提供，跨层导入从上层指向下层。

| 层 | 包 | 入口与职责 |
| --- | --- | --- |
| L0 | `shared/` | 模型、通用标识、脱敏日志、仲裁与投递上下文 |
| L1 | `config/` | `reader`、`groups`、`migrations`、`subscriptions` |
| L1 | `storage/` | `StorageAdapter`、SQLite 事务、进度与历史 |
| L2 | `media_support/` | 后端路由、RSS / HTML、单帖解析、媒体与租约 |
| L2 | `ai/` | 翻译条件、分批、模型调用与重试 |
| L2 | `rendering/` | 版式、组件和合并转发节点 |
| L2 | `delivery/` | `TweetSender`、平台识别、适配器与回执 |
| L3 | `scheduler/` | 计划、抓取、候选、准备、投递、重推与订阅写入编排 |
| L3 | `command_handlers/` | 手动命令、维护、订阅、目标黑名单和被动预览 |
| L3 | `plugin_api/` | Plugin Pages 路由、领域 API 和分组编辑 |

运行时 AST 守卫当前拦截 L0、L1 向上导入。其余层次同样遵循依赖方向。
沿用项目的包内相对导入与本地测试导入兼容写法。
命令调用 `event.stop_event()`，通过 `event.send(...)` 或 sender 响应。
管理命令加 `@filter.permission_type` 管理员鉴权，并保留会话和目标校验。

## 配置、Schema v3 与迁移

- 四个物理分区为 `basic`、`push`、`media`、`ai_translation`。Dashboard 小节只改变展示。
- `_config_version` 是唯一的配置迁移版本标记。升级逻辑在 `config/migrations.py`，保留失败回滚和未来版本保护。
- 纯读零写回。读取配置、解析分组、展示面板时不得修改持久配置或触发保存。
- 变更全局键时同步 Schema、`CONFIG_GROUP_BY_KEY`、实际读取方、界面、文档与测试。
- 变更分组字段时同步对应模板、`ScheduleGroup`、编辑快照、序列化和校验。

`push.tweet_groups` 采用博主和 List 两个独立模板。

| `__template_key` 与 `group_type` | 来源字段 | 约束 |
| --- | --- | --- |
| `blogger` | `watch_users` | 只有博主模板提供敏感过滤 |
| `list` | `watch_lists` | 公开列表，数字 ID，固定走自建 Nitter |

旧标签分组只跳过，不转成博主分组，不回写旧条目。
`group_id` 保持稳定，类型创建后锁定。分组编辑只提交实际变动字段，未编辑的旧条目原样保留。
检查间隔 0 只关闭间隔，运行时从有效每日时间派生定点启用状态。启动不立即检查。

## 核心业务与安全红线

**抓取与预览**

- 分开处理手动查询与订阅检查。保留转推时避免媒体专线和合并 RSS 丢掉转推。
- 纯文本过滤只认作者媒体。区分空页、过滤后为空、未完整扫描和抓取失败。
- 被动链接先验域名、会话和仲裁，合法命中后才接管事件，仅成功后防抖。
- 强制媒体使用调用局部选项，禁止临时修改共享 sender 开关。

**状态与取消**

- `seen` 和 `scan_watermarks` 按分组与规范化来源隔离。初始基线不推历史，多个目标共享来源进度。
- 发送成功、显式处理的失败、待核实均可结束该目标的自动投递。未提交目标不得算完成。
- 目标全部处理后再写批次已处理 seen。限额、敏感或媒体策略明确跳过时单独记录。
- 可重试准备失败不提前推进。累计第 3 次失败进入 `prepare_exhausted`，记失败历史并写已处理 seen。
- 取消时保留已提交回执，不把剩余内容记为完成。来源水位推进前核对入选 ID，重推不推进水位。
- SQLite 分组快照同步必须保持单事务。修改终态前阅读[调度流水线](./docs/architecture.md#调度流水线)。

**投递与文件**

- 以完整 UMO 和 `PlatformResolver` 识别平台。拒收结果使用 `DeliveryResult` 与 `ContextVar` 隔离。
- OneBot 先换无损编码再考虑丢视频或退纯文本，`uncertain` 不推进梯度。
- QQ 官方通道独立处理 Markdown。Lark 使用本地文件路径，Telegram 保留 flood retry。
- 普通媒体按进程级跨实例租约管理。成功、失败和取消均要释放，清理不能删除其他任务仍在使用的文件。

**日志与数据**

- 运行时 logger 从 `astrbot.api` 导入，禁止标准库 `logging` 及其常量和函数。
- 配置、异常和面板日志使用 `safe_task_log`、`safe_log` 或 `safe_block_log`，传字符串级别。
- 嵌套值、URL 和异常中的私有服务、实例、代理地址及凭据必须脱敏。省略 Base64 和整段响应正文。
- 保留必要的来源、匿名实例标识、轮换、状态码、统计、耗时及告警。禁止硬编码账号、凭据、实例或本机路径。

## 测试与门禁命令

- 修复缺陷优先扩展已有用例，保留能区分行为的断言。
- 参数化按等价类和边界选例，仅在条件交互影响结果时做组合测试。
- 复用共用工厂与夹具，避免为单个用例复制宿主或初始化流程。
- 只读构建产物可在模块内共享，确定性检查仍需独立构建两次。
- 重试测试局部替换等待并断言次数和退避时长，取消与锁竞争保留真实调度。
- 合并重复的全仓扫描和前端进程启动，保留各场景的独立断言。

使用真实 AstrBot SDK、Node 和 Ruff `0.15.22`。若仓库内有 `.agents/notes/astrbot-sdk.md`，
直接使用其中指定的 Python 和 Ruff。其他环境按[开发文档](./docs/development.md#开发环境)准备。
导入 SDK 前，为测试进程设置独立的 `ASTRBOT_ROOT`，避免自动迁移已有宿主数据。
完整检查运行 `python scripts/check.py`。
定位问题时可拆开运行以下命令。

```powershell
python -m pytest -q
ruff check .
ruff format --check .
git diff --check
```

| 改动 | 重点回归（`tests/` 下） |
| --- | --- |
| 配置与迁移 | `test_config_contracts.py`、`test_config_migrations.py` |
| 抓取与媒体 | `test_fetch_routing.py`、`test_nitter_rss.py`、`test_media_service.py` |
| 预览与日志 | `test_status_link_preview.py`、`test_observability.py` |
| 投递与并发 | `test_delivery_transport.py`、`test_delivery_concurrency.py` |
| 终态与历史 | `test_scheduler_prepare_dispatch.py`、`test_scheduler_replay.py`、`test_storage_sqlite.py` |
| Dashboard 与文档 | `test_dashboard_frontend.py`、`test_release_tools.py` |

修改 `scheduler/`、`delivery/sender.py`、`config/compat.py` 或公共模型后跑全量 pytest。
其余用例按[测试矩阵](./docs/development.md#测试矩阵)选择。使用共用工厂，修复缺陷补回归。

## Git、CHANGELOG 与发版约束

- 只修改任务相关内容。禁止未经授权的破坏性 Git 操作、覆盖他人改动或强推。
- 提交仅描述真实变更，无 AI 署名、`Co-Authored-By` 或生成工具尾注。
- 临时文件位置由执行者自行选择。不提交临时产物、`Progress/`、个人 `.agents/`、数据、缓存和下载物。
- 用户可见变化同步使用说明与 [CHANGELOG.md](./CHANGELOG.md)，只描述相对主分支的行为变化。
- 使用数字候选版本，禁止 `Unreleased` 和「未发布」标题。版本同步元数据、注册装饰器与 README 徽章。
- 发布前补实际日期。主分支的 CHANGELOG 变化可能触发自动发版，合并前说明影响并确认授权。
- [发布契约](./docs/development.md#发布契约)以 `scripts/release.py` 和 CI 工作流为准，禁止覆盖公开发布内容。
