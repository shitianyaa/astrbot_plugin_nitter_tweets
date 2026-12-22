# 测试与回归检查

## 共享完整门禁

本地用 `python scripts/check.py` 运行与 CI 相同的检查，产物默认写入 `Temp/quality-gate/`，也可用 `--temp-root Temp/<任务短名>` 指定。CI 使用 runner 临时目录。

门禁确认真实 AstrBot SDK、Node 和固定 Ruff 可用，检查版本/schema/运行时语法及标准库 logging 禁用，再运行全量 pytest、Ruff/format、全部 Dashboard JS、Git diff 检查和真实 ZIP 包内隔离导入。缺环境立即失败；不靠 SDK 桩或 Node 缺失 skip 视为完整通过。只导入插件，不实例化、不联网、不发送消息。

包只含白名单内的 Git 跟踪文件，排除工具、测试、文档、缓存与数据库；输出在独立临时子目录，不修改源码。分步提交另从 index 导出隔离副本后运行，不能用后续工作树改动替早期提交验收。

## 订阅分组与升级

运行 `python -m pytest -q tests/test_group_schedule_migration.py tests/test_config_contracts.py tests/test_schedule_slots.py tests/test_sqlite_migrations.py tests/test_webui_group_push_targets.py` 检查旧配置加载、间隔与每日时间、数据库基线和分组局部保存。调度改动仍需全量回归。

## 基础命令

`pytest.ini` 将默认收集范围限制为 `tests/`。临时探测脚本放在 `Temp/<任务短名>/`。

```powershell
python -m pytest -q
ruff check .
ruff format --check .
git diff --check
python -m py_compile main.py scheduler/__init__.py scheduler/runner.py scheduler/config.py scheduler/models.py media_support/client.py media_support/service.py delivery/sender.py
```

## 批量翻译与群聊解析

`tests/test_ai_batch.py` 和 `tests/test_ai_provider.py` 覆盖按推文分批、正文与引用独立回填、长文超限拆分、失败补救与 SDK 模拟传输。与 `tests/test_ai_enrichment.py` 一起运行。调度回归需检查后批阻塞时的直发顺序和合并阈值，搜索回归需检查未发送部分。群聊名单在 `tests/test_status_link_preview.py` 覆盖，检查拦截前静默跳过及私聊不受影响。

## 测试维护

- 测试直接使用 `requirements-dev.txt` 中的真实 AstrBot SDK，不注入备用 SDK 桩。抓取、发送、存储等外部边界仍按用例模拟。
- 同一行为优先保留在对应专题文件；按功能归并小文件，不按 PR 编号或单次修复另开文件。跨层测试只验证接线和组合行为，不重复完整输入矩阵。相同准备代码用参数化或 `subTest` 合并，保留必要边界。
- 翻译显隐由 `test_tweet_layout.py` 覆盖，手动命令（`/推文`、`/推图`、搜索）由 `test_manual_commands.py` 覆盖，搜索去重由 `test_search_session_buffer.py` 覆盖，作者解析由 `test_search_display_username.py` 覆盖。
- 历史分页在 Quart 请求上下文中直接调用 `handle_history()`，再经 StorageAdapter 和 SQLite 验证四档条数及 150 条下的状态筛选分支；不覆盖路由注册或请求分发。各状态与重推最新结果语义由同文件的存储/序列化测试覆盖。
- Dashboard 日志增量去重、切档和重启由 Node 行为测试覆盖；静态断言保留行为测试尚未覆盖的安全、接线和布局约束，不锁定纯展示文案或无行为意义的函数名。
- 重试测试模拟等待并断言次数与延迟参数；并发、取消和仲裁测试需要真实任务交错时不全局替换 sleep。
- RSS 轮换重试和本轮失效主机隔离集中在 `test_rss_retry.py`；HTML 全局重试与限流线程安全在 `test_global_retry.py`。旧配置键只保留在兼容契约测试中。
- 历史投递聚合、分组编辑、附件渲染和媒体清理分别沿用对应专题文件，不按历史 PR 或修复阶段建独立文件。Dashboard 沙箱、安全和接线的源码约束集中在 `test_dashboard_contracts.py`，已有 Node 行为覆盖的守卫不再重复锁定源码。

## 分层验证矩阵

| 改动类型 | 最小检查 | 关注点 |
| --- | --- | --- |
| 调度、seen、私人号 OneBot 合并、QQ Official、Telegram 链接预览与 flood | `python -m pytest -q tests/test_delivery_platforms.py tests/test_scheduler_delivery.py tests/test_qq_official_delivery.py` | 独立扫描基准、发送调用失败跳过、准备失败不推进基准、合并顺序、官方 Markdown/纯文本切换、链接预览禁用与限流重试 |
| 仅媒体、纯媒体与 Lark 投递 | `python -m pytest -q tests/test_media_only_delivery.py` | `media_only` 三档部分成功语义、纯媒体不回退文本、Lark post 与媒体参数及空列表不虚成功 |
| 发布版本、CI 与工具 | `python -m pytest -q tests/test_release_tools.py` | 四处版本一致、首标题/日期/有效说明、tag/SHA、公开版本不可覆盖、草稿续跑与API失败、ZIP内容与包内导入、CI依赖和权限 |
| 结构化日志、双环与 HTML 页面分类 | `python -m pytest -q tests/test_observability.py tests/test_log_buffer.py tests/test_web_logs_api.py tests/test_html_quiet_log.py tests/test_html_gate_detection.py` | 脱敏字段、摘要统计、主环/DEBUG 独立容量与读取、HTML 过程分流、时间线/空页/登录维护/异常页分类 |
| WebUI 历史分页与状态筛选 | `python -m pytest -q tests/test_web_history_api.py` | 在 Quart 请求上下文中直接调用 `handle_history()` → StorageAdapter → SQLite，验证五组分页场景；不覆盖路由注册或请求分发。保留四档条数、带状态筛选的分页、双目标合并、总页数、下一页探测与末页完整性，以及独立的各状态筛选和最新投递语义测试 |
| Dashboard 历史、内容模式与主题 | `python -m pytest -q tests/test_dashboard_history.py` | 需要 Node；来源中文、状态标签、表头、跨页序号、空列表、宿主主题同步、首帧主题、实例脱敏、近期推送独立快照与内容草稿。浏览器另检查浅暗配色、表内吸顶、分页/选择/详情和响应式列对齐 |
| Dashboard 日志档位与跨文件契约 | `python -m pytest -q tests/test_dashboard_log_polling.py tests/test_dashboard_contracts.py` | 需要 Node；快速切档、迟到响应/错误/收尾、重启重拉、乱序游标、沙箱隔离与总览跳转映射 |
| 推文版式与订阅显示 | `python -m pytest -q tests/test_tweet_layout.py tests/test_search_display_username.py tests/test_subscription_display.py` | 来源链接清理、正文布局与翻译显隐、搜索作者、分组/实例显示 |
| 维护命令（进度清理/缓存/暂停恢复） | `python -m pytest -q tests/test_maintenance_commands.py tests/test_scheduler_delivery.py` | 无确认参数、默认全部/指定组、未知分组不清理、推送历史和订阅保留、媒体缓存清理与暂停恢复反馈 |
| 静态推文帮助图 | `python -m pytest -q tests/test_tweet_help.py` | 全部入口与真实注册一致、必填/可选参数、尖括号转义、字体/图标内联及随包 PNG；修改文案后另运行 `scripts/render_tweet_help.py` 并查看实际图片，见 `docs/dev/setup.md` |
| 媒体传输编码 | `python -m pytest -q tests/test_media_transport.py` | 梯度组成、base64 上限、URL 主机白名单、传输降级先于内容降级、`uncertain` 不推进、编码记忆、非 OneBot 恒 `path` |
| OneBot 普通直发图文 | `python -m pytest -q tests/test_onebot_direct_images.py` | Event/UMO 图文同消息、多图编码、视频独立发送、传输重试与拆分降级、可能已送达保护、拒收兜底及仅媒体行为 |
| 发送失败分类与提示 | `python -m pytest -q tests/test_image_send_rejected_notice.py` | 拒收签名识别、ENOENT 不误判、`rejected` 保持 retryable 以免跳过有损降级链、拒收判定排在 uncertain 之前、提示链接遵循 `omit_status_url`、仅媒体不补提示 |
| 媒体画质与视频大小预检 | `python -m pytest -q tests/test_media_quality.py` | 图片三档、视频分辨率中位选择、大小预检降档、未知大小及 FxTwitter bitrate/时长估算 |
| 媒体缓存文件名 | `python -m pytest -q tests/test_media_utilities.py` | 百分号编码尾巴、query `format` 脏值、无扩展名回落 |
| 合并 RSS 管道、分账号水位与补查 | `python -m pytest -q tests/test_merged_rss.py tests/test_scheduler_delivery.py` | 批次字符分批、三页预算、部分结果补查、转推不会误命中水位、补查未完整时保留旧水位 |
| Twitter List RSS 优先与增量游标 | `python -m pytest -q tests/test_list_rss.py tests/test_list_support.py` | List RSS 优先拉取、Min-Id 增量游标、Redis 缓存、失败自动回退 HTML 翻页 |
| 搜索排序与热门流 | `python -m pytest -q tests/test_html_search_rotate.py tests/test_html_backend_query.py tests/test_backend_mode_switch.py tests/test_manual_commands.py tests/test_search_session_buffer.py` | latest 时间序、top 热门度排序、Tag 后台强制时间序、手动命令路由与 session 缓存隔离 |
| 配置契约、类型解析与订阅导入 | `python -m pytest -q tests/test_config_contracts.py` | schema、迁移、空分组与旧混合订阅保留、标签查询可逆存储 |
| HTTP 抓取代理 | `python -m pytest -q tests/test_http_proxy.py` | 四档路由、HTTP 重定向与 CONNECT、代理拒绝连接、`NO_PROXY` 和错误配置 |
| WebUI 分组回写契约 | `python -m pytest -q tests/test_webui_group_push_targets.py` | 提交的 `push_targets` / `watch_users` 列表保留无效条目，列表内移除的条目删除；部分更新缺省字段保留原值，批量导入/移除保留隔离条目。真实 `NitterWebAPI` 保存三类分组后返回与查询接口一致的完整对象且不误报序列化警告；配置保存失败恢复原配置并跳过同步，数据库同步失败保留已保存配置并返回单独提示 |

## 高风险改动

| 改动 | 风险 | 要求 |
| --- | --- | --- |
| seen / 扫描水位写入时机 | 准备失败漏推或发送失败重复 | 补调度测试 |
| OneBot 合并转发 | 重复推送、视频节点失败 | 补 OneBot 平台测试 |
| 媒体传输编码梯度 | 有损降级抢在无损重试之前导致丢图丢视频；`uncertain` 推进梯度导致重复投递；base64 撑爆 payload | 补 `tests/test_media_transport.py` |
| QQ Official 官方 Bot | Markdown 原样泄漏、官方 UMO 字段错误、Markdown 拒绝降级、媒体失败导致重复推送 | 补 `tests/test_qq_official_delivery.py` |
| Lark post | 图片或文本降级异常；被误喂 base64 而不是文件路径 | 补 Lark 行为测试 |
| 纯文本过滤 | 引用媒体误判 | 补 RSS HTML 片段测试 |
| xdown 解析 | 下载错误或封面误发 | 补 media resolution 测试 |
| 配置迁移 | 老用户配置丢失 | 补 `config/compat.py` 相关测试 |
| 合并 RSS 水位边界与转推意图 | 多博主水位碰撞导致提前截断漏推；保留转推时误入合并流导致跨博主转推被静默丢弃 | 补 `tests/test_merged_rss.py`、`tests/test_scheduler_delivery.py` |

改公共模型、`scheduler/`、`delivery/sender.py` 或 `config/compat.py` 后跑全量 pytest。改变存储契约时，按受影响的调用方补充集成或全量验证。

网络探测按需运行，临时脚本放在 `Temp/<任务短名>/`。用环境变量或参数配置代理，记录代理方式时省略凭据和私有地址。
