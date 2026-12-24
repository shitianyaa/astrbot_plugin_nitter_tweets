# 推文订阅

<p align="center">
  <a href="https://github.com/shitianyaa/astrbot_plugin_nitter_tweets/releases"><img alt="Version" src="https://img.shields.io/badge/version-3.0.0-blue?style=for-the-badge" /></a>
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

在 AstrBot 中查找公开的 X / Twitter 推文，或把关注的博主、关键词和公开列表定时推到聊天里。
可以只用查询命令，也可以开启聊天链接预览、图片、视频和 AI 翻译。

支持私人号 QQ（OneBot）、QQ 官方机器人、Telegram、飞书和微信 OC。
各平台的排版、合并转发和附件能力见[平台差异](./docs/configuration.md#平台差异)。

[安装](#安装) · [最小配置](#最小配置) · [一键部署 Nitter](#一键部署-nitter) · [常用命令](#常用命令) · [文档导航](#文档导航)

## 安装

需要 AstrBot `>=4.26.0` 和 Python `3.12+`。
已有安装请先看[升级、备份与回退](./docs/troubleshooting.md#升级前备份)。

1. 在 AstrBot 管理面板的插件市场搜索「推文订阅」。
2. 确认插件名为 `astrbot_plugin_nitter_tweets`，作者为 `shitianyaa`，安装并启用。
3. 也可以使用 AstrBot 的仓库安装入口，填入[项目仓库](https://github.com/shitianyaa/astrbot_plugin_nitter_tweets)地址。
4. 进入已接入机器人的会话，发送 `/推文帮助`。收到帮助图即表示命令已加载。

下文使用 `/` 作为命令前缀。如果 AstrBot 配置了其他唤醒方式，请按实际设置发送。

## 最小配置

### 先查一位博主

```text
/推文 nasa 1
```

默认先访问 FxTwitter。接口可用时，无需填写实例、账号凭据或模型就能试用查询。
如果查询失败，先看[抓取失败](./docs/troubleshooting.md#抓取失败)，再决定是否配置自建实例。

| 想做的事 | 还需要什么 |
| --- | --- |
| 按账号查最近几条推文 | 公开账号的用户名，例如 `nasa` |
| 搜索关键词或话题 | 能正常搜索的后端，建议先用命令验证 |
| 自动展开聊天中的推文链接 | 在「链接预览」开启自动解析，按需限制群聊 |
| 定时推送 | 一个启用的分组、订阅源、目标会话和检查计划 |
| 订阅公开 List | 可用的自建 Nitter 或 Shitter，以及数字 List ID |
| 翻译推文 | AstrBot 中可用的模型和对应场景的翻译开关 |

### 配置第一组推送

在需要接收推送的群聊或私聊里发送 `/sid`，复制返回的完整会话标识（UMO）。
到 AstrBot 插件页打开「Nitter 推文面板」，进入「分组订阅管理」。

1. 打开一个博主分组，或新建博主分组并命名为「航天」。
2. 在订阅源中添加 `nasa`，在推送目标中粘贴刚复制的 UMO。
3. 将检查间隔设为 30 分钟，启用分组并保存。
4. 管理员在该目标会话发送 `/推文检查 航天`，然后查看 `/推文状态`。

**首次取得可用结果时只记录基线，后续检查才推送新帖。**
启动或重载会等待下一次计划时间。想马上看已有内容，直接用 `/推文`。

下面是与上述设置对应的配置片段，供核对层级。请将示例目标替换为自己的 UMO。
已有配置应在面板中增改分组，直接替换整个列表会丢失其他分组。

```json
{
  "push": {
    "tweet_groups": [
      {
        "__template_key": "blogger",
        "group_type": "blogger",
        "name": "航天",
        "enabled": true,
        "watch_users": ["nasa"],
        "push_targets": ["aiocqhttp:GroupMessage:123456"],
        "check_interval_minutes": 30
      }
    ]
  }
}
```

需要多个目标、每天固定时间检查或只推带图内容，见[订阅与推送](./docs/subscriptions.md)。

## 一键部署 Nitter

使用 `mix` 时，自建实例能在 FxTwitter 请求失败后接手查询。
使用 `nitter` 或订阅公开 List 时，需要先配置自建实例。

已有实例可直接跳到[实例配置](./docs/configuration.md#自建实例)。
在 Linux 服务器上也可以用 [nitter-installer](https://github.com/shitianyaa/nitter-installer) 部署 Nitter 和 Redis。

先下载脚本并检查源码、端口和配置变更。

```bash
curl -fsSL https://raw.githubusercontent.com/shitianyaa/nitter-installer/main/nitter.sh -o nitter.sh
less nitter.sh
```

确认适合自己的环境后再执行。脚本可能修改 Docker、Nginx 和服务配置。

```bash
bash nitter.sh
```

部署完成后，在「插件配置 → 抓取与查询」的 `instances` 中填入可信实例的基础地址并保存。
如有访问路径，请保留完整路径。账号凭据只放在 Nitter 服务端。

在「实例节点」测试博主 RSS、HTML、搜索和可选的 List。
只开放需要的服务端口，按[网络隔离说明](./docs/configuration.md#网络隔离)保护内网管理面。

## 常用命令

`<参数>` 表示必填，`[参数]` 表示可选，发送时去掉尖括号和方括号。

### 查询与搜索

| 命令 | 用途 |
| --- | --- |
| `/推文帮助` | 查看指令帮助图 |
| `/推文 <用户名> [数量]` | 查询公开账号的最近推文 |
| `/推图 <用户名> [数量] [图片/视频]` | 筛选带媒体的推文，保留正文 |
| `/推文搜索 <查询> [-数量] [-top/-last]` | 搜关键词或带 `#` 的话题 |
| `/推文搜图 <查询> [-数量] [-top/-last]` | 搜索带媒体的推文 |
| `/推特热搜` | 查看趋势，别名有 `/推文热搜`、`/推特趋势` 和 `/twitter热搜` |

```text
/推图 nasa 2 视频
/推文搜索 #Python -3 -last
/推文搜索 space telescope -n 3 -top
/推文搜图 月食 -2
```

搜索可用 `-top` 看热门，`-last` 看最新。数量、冷却和排序见[抓取与搜索](./docs/configuration.md#抓取与搜索)。

### 订阅管理与维护

以下命令需要 AstrBot 管理员权限。

| 命令 | 用途 |
| --- | --- |
| `/订阅列表` | 查看各组订阅概况 |
| `/订阅导入 nasa,BBCWorld 航天` | 向博主组添加账号 |
| `/订阅删除 BBCWorld 航天` | 从指定组移除账号 |
| `/订阅导出 [分组名]` | 导出指定组或全部分组 |
| `/订阅去重` | 整理默认分组的博主订阅 |
| `/标签导入 #Python,天文 话题` | 向已有标签组添加查询 |
| `/标签删除 天文 话题` | 移除标签组中的查询 |
| `/推文黑名单 查看 [目标会话]` | 查看该目标的作者名单，另有 `添加` 和 `删除` |
| `/推文状态` | 查看调度和分组状态 |
| `/推文检查 [分组名]` | 仅在该组的目标会话触发，匹配多个组时指定名称 |
| `/推文暂停 [分组名]` | 暂停指定组或全部订阅推送 |
| `/推文恢复 [分组名]` | 解除暂停，保留各组的启停设置 |
| `/镜像测试 [用户名] [数量] <实例URL>` | 临时测试一个可信实例 |
| `/推文缓存清理` | 清理可释放的普通媒体缓存 |
| `/推文记录清理 [分组名]` | 立即重置推送进度，省略组名会作用于全部分组 |

批量维护见[聊天命令](./docs/subscriptions.md#聊天导入与导出)。执行清理前请确认[清理范围](./docs/troubleshooting.md#清理缓存与推送进度)。

## 预览

<p align="center">
  <img src="./docs/assets/readme/dashboard-overview.png" alt="Nitter 推文面板总览" />
</p>

| QQ 群推送 | QQ 官方机器人 Markdown |
| --- | --- |
| <img src="./docs/assets/readme/qq-delivery-mobile.jpg" width="300" alt="QQ 群图文及合并转发" /> | <img src="./docs/assets/readme/qq-official-markdown.png" width="400" alt="QQ Official 官方 Markdown 实际效果" /> |

## 文档导航

| 文档 | 适合查找的内容 |
| --- | --- |
| [配置指南](./docs/configuration.md) | 抓取后端、自建实例、代理、链接预览、媒体、翻译和平台差异 |
| [订阅与推送](./docs/subscriptions.md) | 分组、公开 List、过滤、检查计划、目标黑名单和历史重推 |
| [升级与排障](./docs/troubleshooting.md) | 备份回退、推送异常、日志、清理和旧文档对照 |
| [运行时架构](./docs/architecture.md) | 依赖方向、数据流、投递策略和状态一致性 |
| [开发与发布](./docs/development.md) | 环境、测试矩阵、诊断脚本、贡献和发布流程 |

配置字段以 [`_conf_schema.json`](./_conf_schema.json) 为准。各版本变化见[更新记录](./CHANGELOG.md)。

## 相关项目

- [nitter-cli](https://github.com/shitianyaa/nitter-cli) 提供独立的命令行客户端与 Go SDK。
- [astrbot_plugin_forward_helper](https://github.com/shitianyaa/astrbot_plugin_forward_helper) 演示 QQ 合并转发。
- [Bot 测试群](https://qm.qq.com/q/cPQnFNtdN6) 可用于交流使用体验。请先移除截图中的配置和凭据。

## 致谢

感谢 [AstrBot](https://github.com/Soulter/AstrBot)、[Nitter](https://github.com/zedeus/nitter)、
[Shitter](https://codeberg.org/shitter/shitter)、[FxTwitter](https://github.com/FixTweet/FxTwitter)、
[xdown.app](https://xdown.app/) 和 [astrbot_plugin_parser](https://github.com/Zhalslar/astrbot_plugin_parser)。
感谢 [tutianyu101](https://github.com/tutianyu101) 参与测试。

访问计数由 [count.getloli.com](https://count.getloli.com/) 提供。
图标风格参考 [PeeGayhub 表情包](https://t.me/addstickers/PeeGayhub)，素材由 GPT 生成。

## 许可证与第三方字体

本项目采用 [GNU Affero General Public License v3.0](./LICENSE)（AGPL-3.0）。
分发、修改及通过网络向用户提供修改版服务时，请遵守协议中的版权声明和对应源代码提供要求。

仓库中供离线生成帮助图使用的字体各自独立授权。Dashboard 使用设备字体。

- `pages/dashboard/fonts/MiSans-Regular.woff2` 和 `MiSans-Bold.woff2` 遵循[小米官方许可](https://hyperos.mi.com/font/)，见[仓库许可说明](./pages/dashboard/fonts/LICENSE-MiSans.txt)。
- `pages/dashboard/fonts/JetBrainsMono-Regular.woff2` 遵循 SIL Open Font License 1.1，见[许可全文](./pages/dashboard/fonts/JetBrainsMono-OFL.txt)。

## 免责声明

本插件仅用于获取和转发公开可见的推文。请遵守 X / Twitter、实例、媒体服务和消息平台的服务条款及速率限制。
请尊重原作者权益和会话隐私。插件不提供绕过访问控制或读取非公开内容的能力。
