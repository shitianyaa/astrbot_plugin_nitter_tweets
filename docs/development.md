# 开发与发布

[文档导航](../README.md#文档导航) · [运行时架构](./architecture.md) · [仓库协作规则](../AGENTS.md)

本文面向贡献者和维护者。首次修改先建立可重复的本地测试环境，再按改动范围选择回归用例。
正式发布由独立工作流执行，日常验证只需运行本地门禁。

## 开发环境

从仓库根目录运行命令。请使用完整 Git 工作区，打包和静态检查都需要读取 Git 文件清单。

| 工具 | 基线 | 用途 |
| --- | --- | --- |
| Python | 3.12 及以上，CI 用 3.13 | 运行插件、测试与构建工具 |
| AstrBot | 开发依赖固定 4.27.3 | 导入真实 SDK，运行契约测试 |
| Node.js | CI 用 24 | Dashboard 语法检查和行为测试 |
| Ruff | 0.15.22 | 静态检查和格式检查 |
| Git | 本机可用 | 枚举跟踪文件、检查差异和复现发布内容 |

[开发依赖](../requirements-dev.txt)固定 AstrBot、pytest、pytest-asyncio、Ruff 和 PyYAML。
宿主兼容范围以 [metadata.yaml](../metadata.yaml) 为准。开发依赖无需装进正在运行的机器人环境。

### 初始化

在专用虚拟环境中安装开发依赖。已有环境可以先检查版本和依赖一致性。

```powershell
python --version
node --version
git --version
python -m pip install -r requirements-dev.txt
python -m pip check
ruff --version
```

确认命令行的 Python 和 Ruff 属于预期环境。门禁会校验真实 AstrBot 模块和 Ruff 版本，并要求 Node 可用。
不要用手写的 SDK 空模块让导入通过。外部网络、模型和发送动作可以在测试边界替换。

### 目录与本地数据

- 长期测试放在 `tests/`，[pytest.ini](../pytest.ini)限定默认收集范围。
- 一次性探测、临时脚本和门禁产物放在 `Temp/<任务短名>/`。默认门禁目录是 `Temp/quality-gate/`。
- 本地排除规则可通过 `git rev-parse --git-path info/exclude` 定位。个人目录不写进共享忽略规则。
- `Progress/`、个人 `.agents/`、虚拟环境、缓存、数据库及 WAL / SHM 文件均不提交。
- 不把宿主数据目录当成测试夹具。SQLite 测试使用临时库，文件测试使用隔离目录。

## 贡献流程

1. 阅读 [AGENTS.md](../AGENTS.md)、相关模块和对应测试，确定本次变更涉及的对外行为。
2. 修复缺陷时先构造能重现问题的最小用例，明确触发条件和预期结果。
3. 在所属模块修改实现。公共接口或配置语义变化时，同步调用方、面板和回归测试。
4. 先运行相关用例，再按[完整门禁](#完整门禁)检查工作区。
5. 检查文件清单和差异，确认没有无关格式化、私有地址、测试数据或运行产物。
6. 根据授权分别处理提交、推送、PR、合并和发布。PR 描述背景、主要改动、影响范围和实际完成的检查。

修改一个专题时只更新其主文档，其他入口用相对链接指向对应章节。

| 改动 | 主维护位置 |
| --- | --- |
| 安装、常用命令或首次配置 | [首页](../README.md) |
| 配置选项、网络、媒体、AI、用户可见的平台差异 | [配置指南](./configuration.md) |
| 分组编辑、检查计划、名单和重推 | [订阅与推送](./subscriptions.md) |
| 升级、备份、恢复和故障定位 | [升级与排障](./troubleshooting.md) |
| 包边界、事务、调度和平台投递 | [运行时架构](./architecture.md) |
| 本地验证、测试入口与发布 | 本文 |

## 工程原则

### 保持依赖方向

`main.py` 只装配服务、注册入口和管理生命周期。新增行为下沉到对应模块。
按[四层依赖](./architecture.md#包与依赖方向)选择归属，公共能力尽量由调用方传入参数或回调。
仓库中需要同时支持包导入和本地测试导入的模块，沿用现有双导入形式。

命令入口负责权限、参数和会话范围。平台行为走 `PlatformResolver` 和适配器，版式由渲染层生成。
变更同时影响 Event 与 UMO 时分别验证两条调用路径。

### 配置演进

1. 在 [Schema](../_conf_schema.json) 定义字段、类型、默认值和提示，确认所在物理分区。
2. 全局字段在 `config/reader.py` 更新映射及解析。分组字段检查三个模板、`ScheduleGroup` 和实际读取方。
3. 有一次性转换时在 `config/migrations.py` 维护结构版本。纯读路径不得调用保存或补写持久字段。
4. 检查面板的字段分区、编辑快照、变更请求、后端校验和序列化。步骤失败要能区分已保存内容与剩余草稿。
5. 除新安装外，验证旧数据经过宿主加载、插件迁移、保存和再次加载的结果。重点检查未修改字段。

### 失败与取消

- 抓取层区分空页、过滤后为空、未完整扫描和请求失败。测试中提供原始 ID 与可发送候选两类数据。
- 调度测试同时核对来源进度、单目标回执和历史。涉及部分成功时至少有两个目标或两个分块。
- 异步取消要在实际挂起点注入，检查锁、租约、上下文和待重试状态能否恢复。
- 等待型重试可以替换局部等待函数并断言次数。验证真实任务交错时，避免全局替换 `asyncio.sleep`。
- 错误日志只记录定位所需的脱敏摘要。测试需覆盖嵌套字段、异常消息、URL 与分行媒体数据。

## 测试矩阵

当前有 30 个按模块组织的 `test_*.py` 文件。下表中的文件都在 `tests/` 目录下。
选择相关行可快速定位用例。合并前使用完整门禁检查跨模块影响。

### 配置和存储

| 文件 | 重点回归 |
| --- | --- |
| `test_config_contracts.py` | 配置读取、三模板、来源类型、默认值和只读约束 |
| `test_config_migrations.py` | 宿主清洗、受支持版本、旧格式保护、幂等和失败回滚 |
| `test_storage_sqlite.py` | 表结构、原子同步、去重、水位、逐目标状态与历史 |

### 命令、抓取与媒体

| 文件 | 重点回归 |
| --- | --- |
| `test_manual_commands.py` | 查询、搜索、趋势、镜像探测和参数解析 |
| `test_maintenance_commands.py` | 暂停恢复、缓存与记录清理 |
| `test_subscription_commands.py` | 订阅保存失败、订阅显示、检查结果和目标黑名单 |
| `test_status_link_preview.py` | 链接校验、双源解析、群聊范围、仲裁与防抖 |
| `test_fetch_routing.py` | 后端选择、FxTwitter 和回退路径 |
| `test_nitter_rss.py` | RSS 解析、合并抓取、按账号补查、List RSS 和回退 |
| `test_html_backend.py` | 页面分类、时间线解析、搜索、限流与轮换 |
| `test_list_support.py` | List 标识与模板、HTML 游标、水位、面板编辑和导出 |
| `test_network_http.py` | URL、HTTP 代理、请求头和重定向 |
| `test_media_service.py` | 候选、xdown、画质、下载限制、缓存租约和清理 |

### 翻译、渲染与投递

| 文件 | 重点回归 |
| --- | --- |
| `test_ai_translation.py` | 翻译分批、引用、超限拆分、模型重试与回退 |
| `test_rendering.py` | 正文、引用、链接、摘要及消息组件 |
| `test_delivery_concurrency.py` | 并发拒收标记、嵌套作用域和取消恢复 |
| `test_delivery_forward.py` | 合并转发、拆分、拒收和回执 |
| `test_delivery_platforms.py` | 平台识别、OneBot 直发、QQ 官方、Telegram 和图片拒收提示 |
| `test_delivery_transport.py` | 传输编码、预算、待核实保护、飞书 post 和仅媒体投递 |

### 调度

| 文件 | 重点回归 |
| --- | --- |
| `test_scheduler_timing.py` | 时间槽、启停、恢复与检查控制 |
| `test_scheduler_fetch_candidates.py` | 来源抓取、基线、候选归属、去重与组内额度 |
| `test_scheduler_prepare_dispatch.py` | 准备失败、重试耗尽、分块结算、水位和清理 |
| `test_scheduler_replay.py` | 单条与批量重推、并发防重和目标选择 |
| `test_scheduler_tag_and_list_delivery.py` | 标签与列表的增量扫描、重建和投递 |

### 面板与工具

| 文件 | 重点回归 |
| --- | --- |
| `test_web_config_api.py` | 配置读取、校验、保存和重载 |
| `test_web_groups_api.py` | 分组增删改、目标和旧数据保留 |
| `test_web_history_and_overview_api.py` | 历史分页、筛选、重推、总览与运维接口 |
| `test_dashboard_frontend.py` | 完整脚本行为、分组草稿、名单、配置分区和日志视图 |
| `test_observability.py` | 诊断脱敏、日志分级和任务摘要 |
| `test_release_tools.py` | 版本、打包、发布模拟、帮助图、文档结构和链接 |

### 共用工厂

[tests/conftest.py](../tests/conftest.py) 提供三个工厂。用 pytest 同名 fixture 注入，测试中只覆盖与场景有关的字段。

| 工厂 | 用法 |
| --- | --- |
| `make_config` | 生成可记录保存调用、可模拟保存失败的配置 |
| `make_sender` | 从配置构造完整 sender，再替换指定属性或协作者 |
| `make_scheduler` | 装配测试调度器，按用例注入依赖或覆盖属性 |

调度领域的辅助函数集中在 `tests/scheduler_test_helpers.py`。同一行为的断言留在所属测试文件。
跨层用例专注于接口组合和最终可观察结果。

### Dashboard 的 Node 测试

`tests/dashboard_node.py` 读取页面脚本信息，使用 Node `vm` 在共享上下文加载完整脚本。
加载顺序与页面保持一致，依次为 `core.js`、`ui.js`、`data.js`、`groups.js`、`views.js`、`config.js`、`boot.js`。
`tests/dashboard_dom.js` 提供测试所需的 DOM 行为。新增交互时触发实际函数并检查请求内容、界面或状态变化。

不要截取一段函数源码单独求值。静态检查适合保留脚本顺序和资源引用等结构契约。
Node 行为测试无法证明实际浏览器中的排版和字体效果，涉及视觉变化时还需检查页面呈现。

### 文档契约

`test_release_tools.py` 检查九份 Markdown 清单、旧目录和入口文件长度。
测试使用现有 AstrBot 依赖链中的 `pyromark` 渲染 Markdown，再解析标题、链接和 HTML 图片。
本地相对路径按来源文件解析，标题锚点按目标文档分别编号。代码示例和外部地址不参与本地文件检查。

```powershell
python -m pytest -q tests/test_release_tools.py -k "documentation or markdown_reader"
python -m pytest -q tests/test_dashboard_frontend.py
python -m pytest -q tests/test_config_contracts.py tests/test_config_migrations.py
```

## 完整门禁

修改 `scheduler/`、`delivery/sender.py`、`config/compat.py` 或公共模型后必须运行全量 pytest。
涉及事务和跨目标结算时还应覆盖中断恢复路径。日常可先分步排查。

```powershell
python -m pytest -q
ruff check .
ruff format --check .
git diff --check
```

使用与 CI 相同的[门禁脚本](../scripts/check.py)时，以下两种调用任选其一。

```powershell
python scripts/check.py
python scripts/check.py --temp-root Temp/local-gate
```

执行顺序如下。

1. 校验 Git 工作区、Python、真实 AstrBot SDK、Node 和固定 Ruff 版本。
2. 解析 Schema JSON，核对版本，遍历白名单中的 Git 跟踪 Python 文件并检查 AST。
3. 执行 Ruff 检查、格式检查、全量 pytest、工作区与暂存区的空白检查。
4. 对 `pages/dashboard/` 下每个 JS 文件运行 `node --check`。
5. 构建 ZIP，检查包内资源和 Python 语法，并在隔离环境做无网络导入冒烟。

AST 守卫使用 L0–L3 映射，当前拒绝 L0、L1 指向更高层的运行时导入。
同时检查标准库 `logging` 导入和 `RETIRED_MIGRATION_SYMBOLS` 中的旧迁移函数、清理入口与常量。
修改包边界时同时核对 `LAYERS`、发布白名单和相关测试，避免新文件漏检。

## 诊断脚本

门禁不需要真实实例、群聊或生产数据库。以下联网脚本仅在有相应授权的测试环境中使用。
保留当前网络环境及 `NO_PROXY`，不要把访问路径、代理凭据或原始响应粘贴进 Issue。

### Nitter 抓取

```powershell
python scripts/probe_nitter_fetch.py nasa 5 --instance http://nitter:8080
python scripts/probe_nitter_fetch.py nasa 5 --instance http://nitter:8080 --skip-plain-text
python scripts/probe_nitter_fetch.py nasa 5 --instance http://nitter:8080 --include-reposts
```

脚本复用 Nitter 获取和过滤逻辑。默认过滤转推、保留纯文本，`--instance` 可以重复提供。
对比过滤条件时尽量固定账号和输入内容，记录请求耗时、条目数、来源和失败分类。

### 视频候选与下载

```powershell
python scripts/test_video_download.py https://x.com/user/status/123 --resolve-only
python scripts/test_video_download.py https://x.com/user/status/123 --media-quality high --max-duration-minutes 8 --output-dir Temp/video-check
```

将示例链接换成允许测试的公开推文。先检查解析候选，再按需下载。
如要复现插件上限，请显式传入相同的 `--max-size-mb` 和 `--timeout`，脚本的默认值可能不同。

### 静态帮助图与字体

`/推文帮助` 直接读取 `rendering/assets/tweet_help.png`。
文案和命令分组在 `scripts/render_tweet_help.py` 的 `POSTER`、`GROUPS` 中维护。
生成时需要 Pillow、Playwright 和可用的 Chromium 浏览器，已有浏览器可以用 `--browser-executable` 指定。

```powershell
python scripts/render_tweet_help.py --output-dir Temp/tweet-help
```

检查 `tweet_help.html`、256 色 `tweet_help.png` 及 `evidence.json`，核对命令、权限、长行和裁切情况。
确认后再更新运行时帮助图。源字体和许可在 `pages/dashboard/fonts/`，见[第三方字体说明](../README.md#许可证与第三方字体)。

Dashboard 使用系统字体。离线帮助图生成所需的字体目录由 [.gitattributes](../.gitattributes) 标记 `export-ignore`，
发布工具还用 `_EXCLUDED_PACKAGE_PREFIXES` 显式排除该目录。维护两条归档路径时需同时检查。

## 发布契约

以 [scripts/release.py](../scripts/release.py) 和[发布工作流](../.github/workflows/release-from-changelog.yml)为准。
开发门禁、打包和正式发布分别有独立条件。

### 版本与说明

- [更新记录](../CHANGELOG.md)的首个二级标题使用 `## [X.Y.Z]`。候选阶段可不写日期。
- 发布前补成 `## [X.Y.Z] - YYYY-MM-DD`，日期必须有效且不晚于当天。首段至少有一条变更。
- 不使用 `Unreleased` 或「未发布」标题。历史段也会被检查。
- 同步 `metadata.yaml`、`main.py` 的 `@register` 版本和 README 徽章。说明只写相对主分支的用户可见变化。

### 打包与隔离验证

```powershell
python scripts/release.py package --output Temp/package-check
```

本地打包用 Git 索引确定跟踪文件集合，读取工作区内容。未跟踪的运行时文件不会自动进入包。
正式发布从已核验的提交读取 blob。`PACKAGE_ITEMS` 只允许插件运行时、元数据、许可和所需资源。
测试、脚本、开发依赖、Markdown、数据库、缓存和离线字体不随运行时 ZIP 分发。

包结构与时间戳固定，ZIP 上限 32 MiB。缺少白名单项、非法条目或导入失败都会中止流程。
分步提交时还要确认实际提交包含运行时依赖，避免依靠本机未提交内容通过门禁。

### CI 与发布门禁

- 指向 `main` 或 `refactor/v3` 的 PR 运行 Quality Gate，在合并预览提交检查并记录 Git tree。
- 推送到 `main` 时，`scripts/reuse_pr_gate.py` 校验对应已合并 PR、来源提交、工作流运行和未过期的同树凭据。
- 门禁输入发生变化、找不到匹配结果或查询失败时，重新执行完整检查。
- 通常 `main` 推送的差异包含 `CHANGELOG.md` 就会进入发布判断，包括仅修改历史链接的情况。缺少有效前序 SHA 时也会进入。
- 手动运行工作流默认只验证。发布要求 `main` 且明确开启 `publish`，发布作业依赖检查作业成功。

合并前应说明可能触发的自动发布。发布命令还会核对分支、事件 SHA、实际 HEAD、已跟踪文件状态和发行日期。
标签解引用必须指向同一提交。权限错误、限流和网络错误不能当作远端对象不存在。

已公开版本的提交、说明和附件一致时重跑可跳过，不一致时停止，禁止覆盖已发布内容。
已有草稿也需核对标签和附件，再按脚本允许的路径继续。执行后检查发布结果与下载包。
本地测试模拟 GitHub 响应，真实仓库权限、事件触发与分支保护由远端环境决定。
