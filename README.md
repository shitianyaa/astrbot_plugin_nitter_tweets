# 推文订阅

<p align="center">
  <a href="https://github.com/shitianyaa/astrbot_plugin_nitter_tweets/releases"><img alt="Version" src="https://img.shields.io/badge/version-2.6.0-blue?style=for-the-badge" /></a>
  <a href="https://github.com/shitianyaa/astrbot_plugin_nitter_tweets/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/badge/license-AGPL--3.0-blue?style=for-the-badge" /></a>
  <a href="https://github.com/Soulter/AstrBot"><img alt="AstrBot" src="https://img.shields.io/badge/AstrBot-plugin-00A86B?style=for-the-badge" /></a>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.12+-3776AB?style=for-the-badge&logo=python&logoColor=white" />
  <br />
  <a href="https://github.com/shitianyaa/astrbot_plugin_nitter_tweets/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/shitianyaa/astrbot_plugin_nitter_tweets?style=for-the-badge&color=gold" /></a>
  <a href="https://github.com/shitianyaa/astrbot_plugin_nitter_tweets"><img alt="Last Commit" src="https://img.shields.io/github/last-commit/shitianyaa/astrbot_plugin_nitter_tweets?style=for-the-badge" /></a>
  <a href="https://qm.qq.com/q/cPQnFNtdN6"><img alt="QQ Group" src="https://img.shields.io/badge/QQ%E7%BE%A4-Bot%E6%B5%8B%E8%AF%95%E7%BE%A4-12B7F5?style=for-the-badge&logo=tencentqq&logoColor=white" /></a>
  <br />
  <img src="./logo.png" alt="推文订阅图标" width="160" />
  <br />
  <img src="https://count.getloli.com/@astrbot-plugin-nitter-tweets?name=astrbot-plugin-nitter-tweets&theme=booru-jaypee&padding=6&offset=0&align=top&scale=1&pixelated=1&darkmode=auto" alt="README 浏览量计数" />
</p>

通过 FxTwitter 或可信自建 Nitter（含 [Shitter](https://codeberg.org/shitter/shitter)）获取公开 X/Twitter 推文：手动查询与搜索、可选链接解析、按分组定时推送、图片/视频与翻译。默认优先 FxTwitter，失败后回退自建 Nitter；Public List 始终使用自建 Nitter。兼容 AstrBot `>=4.26.0`，需要 Python `3.12+`。

> 欢迎加入 QQ 群「Bot 测试群」**209949919**  一起玩

> 首页只保留**上手与定位**。边界行为、平台差异、完整配置见 [进阶说明](./docs/advanced.md)。

## 目录

- [预览（WebUI 面板、QQ 推送实拍）](#预览)
- [能做什么（查询、链接解析、分组推送、多平台）](#能做什么)
- [5 分钟上手（命令试跑、最小配置、推送目标）](#5-分钟上手)
- [一键部署 Nitter（Docker 部署、密钥路径、网络隔离）](#一键部署-nitter)
- [常用命令（查询、订阅、暂停恢复、维护）](#常用命令)
- [常用配置（抓取后端、代理、推送与媒体参数）](#常用配置)
- [常见问题（黑名单、重推、seen、待核实、限流）](#常见问题)
- [文档导航（进阶说明、FAQ、List 与实例指南）](#文档导航)
- [版本升级说明（2.3.0 与 2.2 升级行为）](#230-升级行为)
- [相关项目（nitter-cli、nitter-installer、合并转发工具）](#相关项目)
- [致谢（上游项目、内置字体、测试致谢）](#致谢)
- [许可证（AGPL-3.0、第三方字体授权）](#许可证)
- [免责声明（公开推文用途与速率限制边界）](#免责声明)

## 预览

<p align="center">
  <img src="./docs/assets/readme/dashboard-overview.png" alt="Nitter 推文控制台总览" />
  <br/>
  <sub>WebUI 运维面板（总览 · 分组 · 历史 · 实例诊断 · 配置）</sub>
</p>

<div align="center">
  <table>
    <tr>
      <td align="center" width="38%" valign="middle">
        <img src="./docs/assets/readme/qq-delivery-mobile.jpg" width="330" alt="QQ 真实推送效果"/>
        <br/>
        <sub>手机端 QQ 群真实推送<br/>（推文合并转发 / 高清图文直发）</sub>
      </td>
      <td align="center" width="62%" valign="top">
        <img src="./docs/assets/readme/dashboard-config.png" alt="双栏可视化插件配置"/>
        <br/>
        <sub>双栏可视化配置面板（即时检索 / 零配置门槛 / 运行时热重载）</sub>
        <br/><br/>
        <img src="./docs/assets/readme/qq-official-markdown.png" width="400" alt="QQ Official 官方 Markdown 效果"/>
        <br/>
        <sub>QQ Official 官方 Markdown 推送效果</sub>
      </td>
    </tr>
  </table>
</div>

更多界面说明见 [进阶说明 · WebUI](./docs/advanced.md#webui-运维面板)。

## 能做什么

| 场景 | 能力 |
| --- | --- |
| 手动 | `/推文帮助`、`/推文`、`/推图`、`/推文搜索`、`/推文搜图`、`/推特热搜`、`/镜像测试` |
| 链接 | 可选被动解析聊天中的 status 链接（默认关） |
| 定时 | `tweet_groups`：`blogger` / `tag` / `list` 分组推送 |
| 发送 | 私人号 OneBot 直发时正文与图片同消息，达到阈值时合并转发，视频/GIF 独立发送；QQ Official 正文使用官方 Markdown API，媒体独立发送；Telegram / Lark / 微信 OC 等普通发送；Telegram 推文链接保留但不展开网页预览 |
| 媒体与 AI | 图片；可选视频/GIF、翻译 |
| 运维 | WebUI 面板、推送暂停与恢复、推送历史（含待核实）与手动/多选批量重推、缓存与推送记录清理 |

## 5 分钟上手

### 1. 先试命令

```text
/推文帮助
/推文 nasa
/推图 nasa
/推文搜索 #标签
/推文搜索 deepseek娘 -3 -top
/推文搜图 关键词
/推特热搜
/镜像测试 https://your-nitter.example.com
```

数量可省略（用 `default_limit`）。支持 CLI 风格 flag：`-<数量>`（如 `-3`）、`-n <数量>`、`-top`（或 `--top`、`-热门`）、`-last`（或 `--last`、`-最新`，强制时间序），不影响查询内容。`/镜像测试` 仅管理员。说明与边界见 [进阶说明](./docs/advanced.md)。

### 2. 最小后台推送

```text
tweet_groups:
  - name: 默认分组
    group_id: default
    group_type: blogger
    enabled: true
    check_interval_minutes: 30
    watch_users: NASA, BBCWorld
    push_targets: aiocqhttp:GroupMessage:123456
```

**从旧版升级**时，插件将原检查间隔、无更新提示和翻译设置一次性写入各组。原后台总开关关闭时，已有组会保持停用，请按需逐组启用。`/推文恢复` 只解除暂停。启动或重载不再立即检查。

必知（3 条）：

1. 在目标会话发 `/sid`，把**完整 UMO** 填进 `push_targets`
2. `group_type` 与字段对应：`blogger`→`watch_users`，`tag`→`watch_queries`，`list`→`watch_lists`（勿混用）
3. **首次只记 seen，不推历史**

标签 / List 示例、风险与调度细节：[进阶说明](./docs/advanced.md) · [List 指南](./docs/twitter-lists.md)。**新建不久的 List 要过段时间才会被 Nitter 收录**，空结果先等再查。

### 3. 可选

| 需求 | 做法 |
| --- | --- |
| 聊天里自动解析推文链接 | 打开 `auto_parse_tweet_links_enabled`，可在「自动解析优先来源」选择 FxTwitter（默认）或 VxTwitter。群聊多 Bot 默认按表情仲裁防重复。 |
| 批量把关注加入 Public List | 见 [List 指南](./docs/twitter-lists.md)（第三方扩展；X 约 24h ~100 次量级限额） |
| WebUI 管分组 / 历史 / 实例诊断 / 配置 | AstrBot 插件页「Nitter 推文面板」 |

### 推送目标示例

```text
aiocqhttp:GroupMessage:123456
qq_official:GroupMessage:group-openid
telegram:GroupMessage:-1001234567890
lark:GroupMessage:oc_xxxxxxxxxxxxx
```

QQ Official 群主动推送需要 AstrBot `>=4.26.0`。正文 Markdown 主动发送直接使用官方 `group_openid` 接口，不依赖 AstrBot 的群场景缓存；图片、视频仍由 AstrBot 负责上传和发送，具体媒体能力以适配器为准。

以 `/sid` 返回为准，不要手猜平台 ID。

## 一键部署 Nitter

由于公共 Nitter 实例已不再作为可靠依赖，建议先在 Linux VPS 上使用 [nitter-installer](https://github.com/shitianyaa/nitter-installer) 部署自建实例。该脚本使用 Docker Compose 编排 Nitter 和 Redis，并可选配置端口、域名、Nginx 反代、代理和账号凭证：

```bash
curl -fsSL https://raw.githubusercontent.com/shitianyaa/nitter-installer/main/nitter.sh -o nitter.sh && chmod +x nitter.sh && ./nitter.sh
```

部署完成后，将 Nitter 地址填入本插件的 `instances`。同一列表同时用于用户 RSS、用户 HTML、搜索、List 和后台抓取。脚本会修改服务器上的 Docker、Nginx 和配置文件；执行远程脚本前请先阅读其源码，并按需限制 VPS 安全组的入站端口。

如果实例设置了**路径形式的访问密钥**，请把密钥路径一起填入 `instances`，保留大小写：

| 访问方式 | `instances` 填写示例 |
| --- | --- |
| 未设置访问密钥 | `http://nitter.example.com:8080` |
| 密钥为 `my-access-key` | `http://nitter.example.com:8080/my-access-key` |
| 通过 HTTPS 域名访问并带密钥 | `https://nitter.example.com/my-access-key` |

只填实例基础地址和密钥路径，不要附加用户名、`/rss` 或 `/search`；插件会在其后自动拼接请求路径。例如，上述带密钥地址查询 `nasa` 时，RSS 请求为 `http://nitter.example.com:8080/my-access-key/nasa/rss`。WebUI「实例节点」的测试 URL 也按同样格式填写；下方「已配置」原样显示完整实例地址，点击可填入测试框。测试框仅用于临时探测，长期使用仍需保存到 `instances`。

这里的访问密钥与部署脚本中录入的 Twitter 账号凭证不同；`auth_token`、`ct0` 等账号凭证只配置在 Nitter 服务端，不填入插件的实例地址。

如果需要关注较多账号，建议在 Nitter 中建立 List，再使用插件的 List 分组订阅。List 时间线通常比逐个轮询用户页产生更少请求，更不容易触发实例的 429。RSS 和 HTML 共用内置重试策略，最多 2 轮、轮间等待 5 秒。

实例地址按部署拓扑填写：AstrBot 与 Nitter 同一 Docker network 使用 `http://nitter:8080`；AstrBot 在容器、Nitter 在宿主机时使用宿主机可达地址（如 `http://host.docker.internal:8080`）；两者都在宿主机进程时可使用 `http://127.0.0.1:8080`；跨机器使用 Nitter 服务器的公网 IP 或域名。AstrBot 容器内的 `127.0.0.1` 只指向 AstrBot 容器本身。

只填写你自己控制且信任的 Nitter。插件允许访问本地、Docker 和私网 HTTP(S) 地址，并会继续访问实例响应中提供的媒体 URL 与重定向目标；请用 Docker network、防火墙和反向代理隔离 Redis、AstrBot/NapCat 管理面及其他内部服务。

> 资源说明：一次测试中，若只统计脚本和静态配置文件，观测到约 **10 MB**。这只是特定环境和版本下的静态文件观测值，不代表完整部署的磁盘或内存占用；Docker 镜像、Redis 数据、日志、缓存、系统依赖和 Nginx 都会额外占用资源。实际用量请在 VPS 上用 `du -sh ~/nitter`、`docker system df` 和 `free -h` 自行确认。

## 常用命令

| 命令 | 权限 | 说明 |
| --- | --- | --- |
| `/推文帮助` | 普通 | 查看全部指令的用法、参数与作用（帮助图） |
| `/推文 <用户名> [数量]` | 普通 | 查公开用户最近推文 |
| `/推图 <用户名> [数量] [图片/视频]` | 普通 | 筛选媒体推文，正文照常显示；指定“视频”可临时发送视频 |
| `/推文搜索 <关键词或标签> [-数量] [-top/-last]` | 普通 | 按 `fetch_backend` 选择 FxTwitter / Nitter 搜索；标签带 `#`，关键词直接写 |
| `/推文搜图 <关键词或标签> [-数量] [-top/-last]` | 普通 | 只搜带图片/视频的推文（`filter:media`）；正文照常显示 |
| `/推特热搜` | 普通 | 查看 Twitter/X 实时趋势榜单（别名 `/twitter热搜`、`/推文热搜`、`/推特趋势`） |
| `/镜像测试 [用户名] [数量] <实例URL>` | 管理员 | 临时测试一个自建 Nitter 实例（RSS 优先，HTML 自动后备） |
| `/推文状态` | 管理员 | 调度与分组状态 |
| `/推文暂停 [分组名]` | 管理员 | 暂停指定分组或全部订阅推送 |
| `/推文恢复 [分组名]` | 管理员 | 解除指定分组或全部指令暂停，首次检查跳过积压 |
| `/推文检查 [分组名]` | 管理员 | 当前会话须在该启用分组的 `push_targets`；匹配多个启用分组时须指定分组名 |
| `/推文黑名单 添加 [目标会话] <用户名列表>` | 管理员 | 仅屏蔽目标会话的后台推送，不接收分组名，跨分组共用 |
| `/推文黑名单 删除 [目标会话] <用户名列表>` | 管理员 | 解除作者在目标会话的后台推送屏蔽 |
| `/推文黑名单 查看 [目标会话]` | 管理员 | 查看当前或指定会话的作者黑名单 |
| `/推文缓存清理` | 管理员 | 清媒体缓存 |
| `/推文记录清理 [分组名]` | 管理员 | 重置推送进度；省略分组名时重置全部分组，面板推送历史保留 |
| `/订阅导入 <用户名列表> [分组名]` | 管理员 | 添加博主订阅；省略分组名时操作默认分组 |
| `/订阅删除 <用户名列表> [分组名]` | 管理员 | 移除博主订阅；省略分组名时操作默认分组 |
| `/订阅列表` | 管理员 | 查看全部分组的订阅概览 |
| `/订阅导出 [分组名]` | 管理员 | 省略分组名时导出全部分组 |
| `/订阅去重` | 管理员 | 只规范化默认分组的博主订阅 |
| `/标签导入 <标签或关键词列表> <分组名>` | 管理员 | 添加搜索订阅，必须指定已有标签分组 |
| `/标签删除 <标签或关键词列表> <分组名>` | 管理员 | 移除搜索订阅，必须指定已有标签分组 |

`<参数>` 为必填，`[参数]` 为可选，实际输入不带括号。批量导入或删除订阅时，多项用英文逗号分隔。标签带 `#`，关键词直接写。不填数量和排序时使用默认设置；图片和视频按媒体设置发送。黑名单默认用于当前会话的所有订阅分组，管理其他会话时填写该会话的 `/sid` 返回值。

`/推文记录清理` 无需再填写“确认”，管理员发送后立即执行；不填分组名时重置全部分组。它清除已处理推文记录和上次检查位置，保留面板推送历史、订阅和媒体文件。下次检查只记录当前推文，不发送；之后继续推送新内容。

暂停和恢复指令无需确认。暂停立即拦截后续发送，已经提交给平台的请求继续完成。恢复保留分组原有启停配置，下次有效检查先建基线。面板提供相同操作，手动查询、搜索和链接解析照常使用。

List 通过配置文件或 WebUI 添加 ID，暂无导入命令。

## 常用配置

完整默认值与 WebUI 文案见 [`_conf_schema.json`](./_conf_schema.json)。只列最常改的：

| 配置 | 说明 |
| --- | --- |
| `instances` | 自建 Nitter 和 Shitter 共用的实例列表，用于用户 RSS/HTML、搜索、List 和后台抓取 |
| `fetch_backend` | 推文抓取后端策略：`mix`（优先 FxTwitter，故障增量回退自建 Nitter，默认）、`nitter`（纯自建 Nitter）、`fx`（纯 FxTwitter；List 仍锁定 Nitter） |
| `http_proxy_scope` / `http_proxy_url` | [HTTP 抓取代理](./docs/advanced.md#http-抓取代理)，默认关闭。可用于全部抓取和媒体请求、仅推文解析 API 或仅 Nitter |
| `default_limit` | 手动命令默认条数 |
| `search_sort` | 搜索排序方式：`latest`（按时间序，默认）或 `top`（推特综合热门算法流）；手动搜索带「热门」可单次覆盖 |
| 分组 `enabled`、`check_interval_minutes` | 新组默认停用，启用后默认每 30 分钟检查。填 0 仅关闭间隔检查 |
| `send_batch_summary_enabled` | 是否发送推送统计与概括摘要（默认开）；关闭后进入极简纯净模式，全链路不再发送批次横幅、合并统计头节点及推文末尾的 📎 附件统计行，仅保留推文核心内容 |
| `push.target_blocked_users` | 按完整 UMO 保存作者黑名单；命令和 Dashboard 维护，跨分组共享 |
| `tweet_groups` | 订阅与推送分组 |
| `filter_manual_and_preview_sensitive_enabled` | 「抓取与查询」中的全局开关，默认开启。自动解析链接、`/推文`、`/推图`、`/推文搜索` 和 `/推文搜图` 跳过明确标记为敏感的推文。 |
| `filter_sensitive_enabled`（`tweet_groups` 分组字段） | 仅在博主分组生效，默认关闭。开启后跳过 FxTwitter 明确标记为敏感的推文。仅 Nitter 或混合模式回退到 Nitter 时，新推文缺少标记，正常推送。 |
| `filter_reposts_enabled` | 手动 /推文、/推图 转推过滤（订阅推送由各分组独立设置；/镜像测试保留转推；/推文搜索过滤纯转推） |
| `auto_parse_tweet_links_enabled` | 被动解析推文链接，默认关；开启后 OneBot 群聊默认带跨 Bot 仲裁（`link_preview_arbiter_enabled` 可关） |
| `omit_status_url`（`tweet_groups` 分组字段） | 定时推送是否省略插件附加的原帖入口。正文和译文中的链接照常显示。 |
| `media_only_enabled`（`tweet_groups` 分组字段） | 推送内容：完整推文 / 仅媒体（保留作者）/ 仅媒体（不含文字）；不含文字只发送图片、视频或 GIF，不附加概括或提示，QQ 合并转发仍按原设置执行 |
| `send_image_attachments` / `send_video_attachments` | 图 / 视频是否发送 |
| `translate_enabled` | 全局控制查询、搜索和链接解析，分组独立控制订阅和重推 |
| `merge_tweet_threshold` | 私人号 OneBot 合并转发条数阈值；QQ Official 不使用该阈值；`0` 关 |
| `forward_reject_plain_fallback_enabled` | 合并转发被风控拒收时是否降级纯文本；默认 `false`（略过违规推文并标记已读）；`true` 允许纯文本链接保底 |

实例架构与容错：[实例配置指南](./docs/instances-guide.md)。

1.9.0 起，旧日志简略开关和并发配置组已退役。Nitter 多账号请求与翻译/媒体准备串行，FxTwitter 博主抓取仍最多三并发，实例故障切换不变。日志在实例诊断页切换「摘要与告警 / DEBUG 过程」，两档各保留 200 条，重载即清。抓取摘要先展示结果，再合并相同回退路径与共同失败原因；逐源完整轨迹、RSS 重试和 HTML 请求过程放在 DEBUG。后备全部恢复时按分组告警一次，最终失败在任务摘要汇总；详见[日志诊断](./docs/advanced.md#日志诊断)。

## 常见问题

以下规则容易混淆，完整说明见 [常见问题](./docs/faq.md)：

- 作者黑名单属于完整推送目标 UMO，同一目标跨分组共享。
- 历史重推属于原分组，只能选择该分组当前目标，不自动套用目标黑名单。
- 推送历史提供表内固定表头、跨页连续序号、彩色送达状态（已送达 / 部分失败 / 发送失败 / 投递待核实）和中文来源，投递目标与时间分两行展示；每页可选 20、50、100 或 150 条，切换后立即查询并回到第一页；支持多选批量重推（单次最多 50 条、按分组选目标、后台异步执行），详见 [进阶说明](./docs/advanced.md)。
- seen 按分组和订阅源隔离，但同一分组内的多个推送目标共享 seen。
- 发送调用失败或投递待核实均不会自动重复提交（分别在推送历史记录失败或待核实）；发送前准备失败最多自动重试 3 次，耗尽后写入推送历史供手动重推。
- FxTwitter 线路报 404 多为匿名调用频控（社区观察约每小时 150 次/IP），请增大检查间隔或减少订阅数量，详见 [常见问题](./docs/faq.md)。

## 文档导航

| 文档 | 内容 |
| --- | --- |
| [进阶说明](./docs/advanced.md) | 平台、流程、全配置、行为边界、诊断 |
| [常见问题](./docs/faq.md) | 黑名单、历史重推、seen、发送失败、水位与后端限流 |
| [List 订阅](./docs/twitter-lists.md) | Public List、导入关注、故障排查 |
| [实例指南](./docs/instances-guide.md) | 容器地址、统一实例、协议行为与可信来源提醒 |
| [文档索引](./docs/README.md) | 全部 docs 入口 |
| [CHANGELOG](./CHANGELOG.md) | 版本记录 |
| [`_conf_schema.json`](./_conf_schema.json) | 配置真源 |

## 相关项目

- [nitter-cli](https://github.com/shitianyaa/nitter-cli)：同一作者的公开推文命令行客户端（附公开 Go SDK）。如果想给 Bot 更自主的能力，可以试试它：FxTwitter 公共 API 快车道 + 自建 Nitter 回退，覆盖单条推文、评论区、自帖串、引用、热搜、关注关系等本插件之外的端点，并支持持久化去重的 `watch` 监视与带命名模板的媒体下载；输出 NDJSON，适合 cron、systemd timer、Hermes 等调度器与 agent 直接编排调用。与本插件相互独立：插件负责 AstrBot 内的命令交互与分组推送，nitter-cli 负责进程外的自动化与编排。
- [nitter-installer](https://github.com/shitianyaa/nitter-installer)：一键部署自建 Nitter 实例的脚本，见上文[一键部署 Nitter](#一键部署-nitter)。
- [astrbot_plugin_forward_helper](https://github.com/shitianyaa/astrbot_plugin_forward_helper)：同作者的合并转发 demo 插件——把 QQ「合并转发」（Node/Nodes 聊天记录）封装成 agent 工具 `send_forward` 与可复用方法，不设门禁，平台不支持时自动降级逐条发送。

## 致谢

- [astrbot_plugin_parser](https://github.com/Zhalslar/astrbot_plugin_parser)、[Nitter](https://github.com/zedeus/nitter)、[xdown.app](https://xdown.app/)、[AstrBot](https://github.com/Soulter/AstrBot)
- 字体：WebUI 正文和诊断终端使用设备自带的界面字体和等宽字体。静态帮助图使用 [MiSans](https://hyperos.mi.com/font/)（小米，许可摘要见 `pages/dashboard/fonts/LICENSE-MiSans.txt`）。
- [count.getloli.com](https://count.getloli.com/)：提供 README 猫猫计数图片
- 感谢 [tutianyu101](https://github.com/tutianyu101) 参与新版本测试
- 图标风格参考 [PeeGayhub 表情包](https://t.me/addstickers/PeeGayhub)；素材由 GPT 生成

## 许可证

本项目基于 [GNU Affero General Public License v3.0 (AGPL-3.0)](./LICENSE) 协议开源。

- **开源互惠与网络服务约束**：私下使用、以及未分发的修改，不产生源码公开义务。分发本插件或其修改版时，需满足 AGPL-3.0 第 4–6 节，以相同协议提供对应源代码（或按第 6 节提供获取途径），并保留原作者的版权声明与修改记录；修改后以网络服务形式向远程用户提供交互功能时，需向这些用户提供该修改版的对应源代码（第 13 节）。未修改的网络服务不附加公开义务；
- **禁止闭源与盗用**：严禁任何未保留原作者版权的二次分发、闭源倒卖或二次封装为商业闭源软件的行为；
- **第三方资产独立授权**：`pages/dashboard/fonts/` 下内置的字体属于独立聚合分发资产，分别遵循其各自独立许可证（MiSans 字体遵循小米官方许可；JetBrains Mono 字体遵循 SIL Open Font License 1.1），详见各字体目录下的许可文本。

## 2.6.0 新增设置

- **批量翻译**默认关闭。在「AI 翻译」中开启后，订阅检查、手动查询与搜索、搜图、批量重推可以共用翻译请求。默认每批最多 20 条，可调整。转推原帖和引用跟随现有翻译开关，正文与引用合计一条。长文完整提交，明确超限后再拆分。聊天链接仍逐条处理。
- **思考模式**默认沿用模型设置。选择「关闭思考」只作用于翻译。部分供应商可能忽略设置或不支持关闭，明确无法关闭时回退默认模式，可能产生推理费用。
- **群聊解析范围**默认不限制。开启自动解析后，可在「抓取与查询」中选黑名单或白名单，每行填写一个群号或完整的 `/sid`。白名单为空时所有群都不解析。私聊、主动查询和订阅推送不受群名单影响。

详见[高级设置](./docs/advanced.md)。

## 2.5.0 升级行为

配置统一使用「抓取与查询」「订阅与发送」「媒体与附件」「AI 翻译」四个分组页签。原「后台检查」页签已移除，自动检查按组设置，启动首检已取消。请在升级前备份配置和数据库。

升级时，各组沿用原全局检查间隔、无更新提示和翻译设置。原先关闭间隔检查的组会设为 0 分钟，每日定时不受影响。原后台检查总开关关闭或缺失时，已有分组会停用，订阅、计划和暂停记录保留。请按需逐组启用。

## 2.3.0 升级行为

尚未迁移的旧版顶层关注账号和推送目标会自动迁入博主分组。已有默认分组是标签或 List 时，会创建独立的「旧版博主订阅」分组。其他旧版顶层兼容字段会在宿主加载时清理，仍依赖这些字段的配置请先通过旧版过渡迁移。转推过滤与译文原文显示由各分组独立控制，升级时保留原先实际生效的设置。

暂停后恢复、重新启用分组或长时间停机恢复时，各订阅源会先记录当前最新位置并跳过积压；短时重启继续增量检查。数据库自动升级到 SQLite schema v12，保留现有订阅与推送历史；回退旧版插件时需同步恢复升级前的配置和 `nitter_tweets.db`。

新建分组每轮默认最多推送 20 条（现有分组沿用原值）。`max_media_per_tweet` 仅限制订阅推送，默认改为 `0`（不限数量）；已有正数沿用，原有 `0` 同样按不限数量处理。

## 2.2 升级行为

分组重新启用后的首次成功检查只记录当前基线，随后检查推送新帖。旧 seen 和推送历史继续保留。已产生积压的分组可再次停用、启用以重建基线。

数据库随升级自动迁移，回退旧版插件需同时恢复升级前的配置和 `nitter_tweets.db`。旧版本中已发送但尚未同步到其他订阅源的中断副本，升级后可能再推送一次。

`max_tweets_per_check` 沿用旧数值，改为整个分组每轮合计上限。同组重叠订阅的相同推文只占一个名额并发送一次，各订阅源统一按推文 ID 从新到旧选择，超额旧帖跳过。0 表示不限量，范围 0–200。Pages 分组编辑器可以维护该上限。

Nitter 重试内置为 2 轮、间隔 5 秒，HTML 请求间隔内置为 3 秒，Base64 单文件上限内置为 8 MB。翻译最少 8 字，中文占比阈值为 0.2。旧自定义参数升级后采用这些数值。请求超时、翻页预算、媒体大小和时长仍可配置。

Pages 缓存清理立即显示实际删除、使用中跳过和失败数量，随后刷新统计。请求等待超过 30 秒时提示结果尚未返回，后台任务继续处理；统计刷新等待上限为 10 秒。

## 免责声明

仅用于公开可见推文的获取与转发。请遵守 X/Twitter、Nitter 实例、xdown 与各消息平台的服务条款与速率限制。不提供绕过访问控制或抓取非公开内容的能力。
