# qywx-push-gateway

企业微信（WeCom）应用消息推送网关：单容器、无状态、非 root 运行。

[![build-and-push](https://github.com/goooxyz/qywx-push-gateway/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/goooxyz/qywx-push-gateway/actions/workflows/docker-publish.yml)
[![Docker Image](https://img.shields.io/docker/v/goooxyz/qywx-push-gateway?label=docker%20hub)](https://hub.docker.com/r/goooxyz/qywx-push-gateway)
[![Image Size](https://img.shields.io/docker/image-size/goooxyz/qywx-push-gateway?label=size)](https://hub.docker.com/r/goooxyz/qywx-push-gateway)

在 [`kukudemajia/qywx_api`](https://hub.docker.com/r/kukudemajia/qywx_api) 的基础上做的**兼容增强版**：
保留原版的 `/wechat` 接口与全部环境变量约定，新增一个能直接对接 **JSON Webhook** 发送方的 `POST /webhook`，
用来接 Agent2API 这类只有「Webhook 地址 + 自定义请求头」的系统的通知。

> 原镜像只接受 `GET /wechat?msgtype=&key=&num=&touser=&content=...` 这种「参数全部塞 URL」的调用方式，
> 发送方必须改 URL 才能改参数；而 Agent2API 的系统通知只会 POST 一段自己的 JSON 过来。
> 本项目做的就是：**收下任意 JSON → 渲染成中文消息 → 用原版的凭据与多应用机制发出去**，并且 URL 上的参数仍然可以随时覆盖。

---

## 1. 它长什么样

```
Agent2API（设置 → 通知 → Webhook (JSON)）
        │  POST  {event, account, level, message, ...} + 自定义请求头
        ▼
┌──────────── qywx-push-gateway + webhook :5105 ─────────────┐
│ /webhook?key=xxx&num=1&touser=@all&title=Agent2API       │
│  1. 鉴权：?key / Authorization: Bearer / X-Webhook-Key    │
│  2. 渲染：JSON → 「事件: xxx / 账号: xxx / 消息: xxx」     │
│  3. 组包：text / news / mpnews / markdown                 │
│  4. gettoken（进程内缓存 7200s，失效自动重试一次）         │
│  5. POST message/send                                    │
└──────────────────────────────────────────────────────────┘
        ▼
   企业微信「应用消息」→ 手机/桌面客户端
```

## 2. 与原镜像的差异

| 能力 | 原镜像 | 本项目 |
|---|---|---|
| `GET/POST /wechat` | ✅ | ✅ 完全兼容（含 JSON body 传 `key`） |
| 接收任意 JSON webhook | ❌ | ✅ `POST /webhook` |
| URL 预制参数（num/touser/title/msgtype…） | ✅ 但只能这样传 | ✅ 且可被 `body._qywx` 或 query 覆盖 |
| JSON 自动渲染成中文可读文本 | ❌ | ✅ 字段标签映射、时间戳转时间、嵌套展开 |
| 敏感字段打码 | ❌ | ✅ password/cookie/token… → `***已隐藏***` |
| token 缓存 | 未知 | ✅ 进程内缓存 + `42001/40014` 自动刷新重试 |
| 调试模式 | ❌ | ✅ `?dry=1` 只回显不发送，`?debug=1` 回显原始 body |
| 健康检查 | ❌ | ✅ `GET /healthz` |
| 限流 | ❌ | ✅ `QYWX_RATE_LIMIT`（默认关，单进程内全局生效） |
| 中文按字节截断 | 可能切坏字 | ✅ 按 UTF-8 字符边界截断 |
| 文本卡片 textcard | ❌ | ✅ `msgtype=2`（扩展） |
| markdown 消息 | ❌ | ✅ `msgtype=5`（扩展） |

## 3. 快速部署

> ⚠️ **先确认拓扑**：Agent2API 和本服务不在同一台机器上时，内网 IP（`192.168.x.x`）从公网**永远连不上**。
> 三种可行拓扑（VPS 直接部署 / frp 隧道 / Cloudflare Tunnel）见 **[docs/deploy-vps.md](docs/deploy-vps.md)**。
> 与 Agent2API 同机部署时用 `docker-compose.vps.yml`（端口只绑 `127.0.0.1`，公网扫不到）。

**容器与端口约定**：容器名 `qywx-push-gateway`，默认端口 **5105**（容器内外一致）。
端口可用 `QYWX_PORT` 改，但 compose 的端口映射右侧要同步改。
只允许同机访问的部署方式请用 `docker compose -f docker-compose.vps.yml up -d --build`，它只绑 `127.0.0.1:5105`。

### 3.1 docker compose（推荐）

```bash
# 1. 凭据放 .env
cp .env.example .env && vi .env

# 2. 起服务
docker compose up -d --build

# 3. 看健康状态（正常会返回 {"ok":true,...}）
curl http://127.0.0.1:5105/healthz
```

### 3.2 docker run

```bash
docker build -t <你的 DockerHub 账号>/qywx-push-gateway:1.0.0 .

docker run -d --name qywx-push-gateway \
  -e QYWX_SECRET_KEY=换成你的随机安全码 \
  -e QYWX_CORPID=你的企业ID \
  -e QYWX_AGENTID=应用1AgentId,应用2AgentId \
  -e QYWX_SECRET=应用1Secret,应用2Secret \
  -p 5105:5105 --restart=unless-stopped \
  <你的 DockerHub 账号>/qywx-push-gateway:1.0.0
```

> 多架构（群晖 ARM、树莓派）：
> `docker buildx build --platform linux/amd64,linux/arm64,linux/arm/v7 -t 你的仓库/qywx-push-gateway:1.0.0 --push .`

### 3.3 一次冒烟验证（部署完必做）

```bash
curl -s http://127.0.0.1:5105/healthz          # {"ok":true,...}，503 说明凭据没配全
curl -s -X POST 'http://127.0.0.1:5105/webhook?key=<你的安全码>&dry=1' \
  -H 'Content-Type: application/json' \
  -d '{"message":"hello"}'                     # dry=1 不真发，只看 rendered.content
```

去掉 `dry=1` 再发一次，返回 `wecom.errcode=0` 且有 `msgid` 即链路打通；最后用手机确认真的收到。
⚠️ **务必用真实接收人确认一次**——企业微信存在「接口返回成功但成员收不到」的静默失败（见 §9）。

## 4. 和 Agent2API 对接

Agent2API「设置 → 通知 → Webhook (JSON)」里只有两个输入框，填法：

**Webhook 地址**

```
http://<你的内网IP>:5105/webhook?key=你的安全码&num=1&touser=@all&title=Agent2API
```

**自定义请求头（可选）** —— 推荐用请求头传 key，URL 里就不用带 `key`，避免进代理日志：

```
Authorization: Bearer 你的安全码
```

这样地址可以简化成：

```
http://<你的内网IP>:5105/webhook?num=1&touser=@all&title=Agent2API
```

地址里的 `num` / `touser` / `title` / `msgtype` / `picurl` / `redirect_url` 都是「预制参数」，
**每个 URL 可以配不同的一套**，例如：

| 用途 | URL |
|---|---|
| 全员、文本、标题「系统通知」 | `/webhook?key=x&num=1&touser=@all&title=系统通知` |
| 只发给某个部门（推荐） | `/webhook?key=x&num=1&toparty=1&title=告警` |
| 指定成员 | `/webhook?key=x&num=1&touser=zhangsan&title=告警`（⚠️ 见 §3 实测结论，本企业下不投递） |
| 用第二个应用发 | `/webhook?key=x&num=2&touser=@all` |
| 文本卡片（推荐做通知，带按钮） | `/webhook?key=x&msgtype=2&title=Agent2API&redirect_url=https://your.panel/&btntxt=查看详情` |
| 卡片式（news，带封面图） | `/webhook?key=x&msgtype=3&title=Agent2API&picurl=https://your.panel/logo.png&redirect_url=https://your.panel/` |
| 图文 mpnews（需 `media_id`） | `/webhook?key=x&msgtype=4&title=Agent2API&media_id=<素材ID>` |
| markdown | `/webhook?key=x&msgtype=5&title=Agent2API` |

## 5. 联调三步走（强烈建议按这个顺序）

**第 1 步：确认能渲染**，点 Agent2API 的「测试发送」，URL 先加 `&dry=1`：

```bash
curl -X POST 'http://127.0.0.1:5105/webhook?key=x&dry=1&title=Agent2API' \
  -H 'Content-Type: application/json' \
  -d '{"event":"login_failed","level":"warning","account":"13800000000","ip":"1.2.3.4","message":"连续 3 次密码错误","timestamp":1765200000}'
```

返回里 `rendered.content` 就是将要发进企业微信的文本：

```
【Agent2API】
级别: warning
事件: login_failed
账号: 13800000000
IP: 1.2.3.4
消息: 连续 3 次密码错误
时间: 2025-12-08 21:30:00
```

**第 2 步：摸清 Agent2API 到底发了什么**，再加 `&debug=1`，返回里的 `received` 是原始 body
（超过 4000 字符会截断）。拿到真实字段名后，如果需要中文标签，去 `app.py` 的 `LABELS` 里补一行即可。

**第 3 步：去掉 `dry`，真实发送**。成功返回：

```json
{"ok": true, "wecom": {"errcode": 0, "errmsg": "ok", "msgid": "..."}}
```

失败会返回 `502` + 企业微信原始 `errcode/errmsg`，Agent2API 那边会显示发送失败。

## 6. 渲染规则

- **字段标签**：常见字段自动翻译（`event→事件`、`account→账号`、`ip→IP`、`message→消息`…），未收录的保持原名。
- **顺序**：级别/状态/事件/账号/IP… 优先，其余保持原始顺序。
- **时间戳**：`timestamp/created_at/ts` 等字段若是 Unix 时间（秒或毫秒）会自动转成 `QYWX_TZ`（默认 `Asia/Shanghai`）时区的 `YYYY-MM-DD HH:MM:SS`。容器镜像已内置 tzdata 并设 `TZ`，无需依赖宿主机时区。
- **嵌套**：字典/数组最多展开 3 层，缩进显示；标量数组用「、」连接。
- **正文优先**：如果 body 只有一个 `message`（或 `content/text/markdown/body`）字段，直接当正文，不加「消息:」前缀。
- **标题**：`title/subject/name` 会作为标题；`msgtype=1` 时以 `【标题】` 放在首行（`?no_title=1` 可关闭）。
- **打码**：键名含 `password/pwd/secret/token/cookie/authorization/session` 的字段值替换为 `***已隐藏***`（`QYWX_MASK_SENSITIVE=0` 关闭）。
- **长度**：标题 ≤128 字节；文本/markdown ≤2048 字节；news/mpnews 描述 ≤512 字节，超出按字符边界截断并补 `…`。
- **行数**：最多 30 行，超出显示「…（其余 N 行已省略）」（`QYWX_MAX_LINES` 可调）。

## 7. 参数与接口

### 7.1 URL / body 参数（`/webhook` 与 `/wechat` 通用）

| 参数 | 必填 | 说明 |
|---|---|---|
| `key` | 是* | 安全码；也可在webhook请求中用 `Authorization: Bearer <key>`、`X-Webhook-Key`，或 JSON body 里的 `key` |
| `msgtype` | 否 | `1` text（默认）/ `2` textcard / `3` news / `4` mpnews / `5` markdown |
| `num` | 否 | 用第几个应用，默认 `QYWX_DEFAULT_NUM`（1 起） |
| `touser` | 否 | 成员 UserID，多人用 `\|` 分隔，默认 `@all`。⚠️ 实测存在「指定 userid 静默不投递」，优先用 `toparty` |
| `toparty` | 否 | 部门 ID，多个用 `\|` 分隔。显式传了它且没传 `touser` 时不会再回落成 `@all` |
| `totag` | 否 | 标签 ID，多个用 `\|` 分隔（需先在后台建标签） |
| `title` | 否 | 标题，默认取 body 的 `title/subject/name`，再退到「最新消息」 |
| `content` | 否 | 直接覆盖正文（不写则自动渲染 body） |
| `picurl` | 否 | `msgtype=3`（news）的封面图 URL |
| `redirect_url` | `msgtype=2` 建议填 | 点击跳转地址，`msgtype=2/3/4` 用；等价别名 `url` |
| `btntxt` | 否 | `msgtype=2` 卡片按钮文案，默认「详情」，最长 4 字 |
| `media_id` | `msgtype=4` 必填 | 图文缩略图素材 ID（需先调素材接口上传） |
| `dry` | 否 | `1` 只回显 payload，不调用企业微信 |
| `debug` | 否 | `1` 在响应里回显收到的原始 body |
| `no_title` | 否 | `1` 时文本消息不加 `【标题】` 首行 |

\* 若显式设置 `QYWX_ALLOW_NO_AUTH=1` 可不带 key（仅限完全隔离的内网）。

**body 内覆盖**：发送方不方便改 URL 时，可在 JSON 里加 `_qywx` 对象：

```json
{"event":"login_failed","_qywx":{"num":2,"touser":"zhangsan","title":"来自 body"}}
```

### 7.2 消息类型对照

编号是本项目自定的（原镜像只有 1/2/3），**`msgtype` 编号已按下面顺序重排过一次**，老配置里的 `2`/`3`/`4` 含义已变，升级时务必核对。

| 编号 | 企业微信 `msgtype` | 用到的参数 | 说明 |
|---|---|---|---|
| `1` | `text` | `title`（可选）、`content` | 纯文本；给了标题时首行加 `【标题】`，`&no_title=1` 关闭 |
| `2` | `textcard` | `title`、`content`/`description`、`redirect_url`、`btntxt` | 文本卡片：标题 + 描述 + 可点击按钮，工作通知场景最稳，**不消耗素材** |
| `3` | `news` | `title`、`content`/`description`、`picurl`、`redirect_url` | 图文卡片（单篇），无 `picurl` 时用默认样式 |
| `4` | `mpnews` | `title`、`content`、`media_id`、`redirect_url` | 图文消息，正文支持 HTML；`media_id` 必须先上传素材获得 |
| `5` | `markdown` | `title`、`content` | 支持 `**加粗**`、`>` 引用、`<font color>`；微信插件端可能提示不支持 |

```bash
# textcard 最小示例（真实发送）
curl -X POST 'http://127.0.0.1:5105/webhook?num=4&toparty=1&msgtype=2&title=备份完成&btntxt=看日志&redirect_url=https://example.com/logs' \
  -H 'Authorization: Bearer <QYWX_SECRET_KEY>' \
  -H 'Content-Type: application/json' \
  -d '{"message":"10 台主机全部备份成功，耗时 3 分 12 秒"}'
```

> `textcard` 的 `title` 上限 128 字节、`description` 上限 512 字节，超长按 UTF-8 截断；
> 描述里可以写 `<div class="gray">次要说明</div>` 这类企业微信支持的 HTML，纯文本换行会自动转成 `<div class="normal">` 分行（企业微信文本卡片不渲染 `<br/>`）。

### 7.3 接口清单

> 与原镜像 `kukudemajia/qywx_api` 逐项核对：原版只有 `/wechat` 一个接口，**GET 与 POST 同名同路径**，参数全部走 query 或 JSON body（原版 `msgtype` 1/2/3、`key`、`num`、`touser`、`title`、`content`、`picurl`、`redirect_url`、`media_id`）。本项目的 `/wechat` 在路径、方法与参数名上与其完全一致；`/webhook`、`/healthz`、`/` 为新增。

| 方法 | 路径 | 与原镜像 | 说明 |
|---|---|---|---|
| POST | `/webhook` | 新增 | 接收任意 JSON，渲染后推送企业微信（推荐） |
| GET | `/wechat` | 一致 | 原版接口，参数全部拼在 URL 上 |
| POST | `/wechat` | 一致 | 原版接口，参数改放 JSON body |
| GET | `/healthz` | 新增 | 健康检查，返回版本、应用数量、API 地址；配置不全时 503 + `problems` |
| GET | `/` | 新增 | 服务自述，列出全部接口与参数名 |

`/wechat` 是同一个路由同时接受两种方法，下面按方法分别给示例；另有一个 `GET /webhook` 刻意返回 405 + 用法提示（避免探活工具看到空白），不算可用接口。

#### POST `/webhook`

必要请求头：`Content-Type: application/json` + `Authorization: Bearer <QYWX_SECRET_KEY>`（也可换成 `?key=`、`X-Webhook-Key`，或 body 里的 `key`）。查询参数 `num` / `touser` / `title` 为预制参数，请求体是发送方自己的原始 JSON：

```bash
curl -X POST 'http://127.0.0.1:5105/webhook?num=4&toparty=1&title=Agent2API' \
  -H 'Authorization: Bearer <QYWX_SECRET_KEY>' \
  -H 'Content-Type: application/json' \
  -d '{"event":"login_failed","level":"warning","account":"13800000000","ip":"1.2.3.4","message":"连续 3 次密码错误","timestamp":1765200000}'
```

#### GET `/wechat`

原版用法，参数全部拼在 URL 上（这里是 `msgtype=3` 图文 news，参数次序与原镜像文档一致）：

```bash
curl 'http://127.0.0.1:5105/wechat?msgtype=3&key=<QYWX_SECRET_KEY>&num=1&touser=@all&title=标题&content=内容&picurl=https://example.com/cover.jpg&redirect_url=https://example.com/'
```

> `content` 里的中文、空格必须做 percent-encoding：curl 不会自动编码 URL，未编码的请求行会被 HTTP 服务器直接判成 `400 Bad request syntax`；`&`、`#` 还会把参数截断。用 `curl -G --data-urlencode 'content=...'` 最省事。

#### POST `/wechat`

同样的参数换成 JSON body，`msgtype` / `num` 写成字符串也认（与原镜像一致）：

```bash
curl -X POST 'http://127.0.0.1:5105/wechat' \
  -H 'Content-Type: application/json' \
  -d '{"msgtype":"1","key":"<QYWX_SECRET_KEY>","num":"1","touser":"@all","title":"标题","content":"内容"}'
```

#### GET `/healthz`

不需要鉴权，Docker `HEALTHCHECK` 打的就是它：

```bash
curl -s http://127.0.0.1:5105/healthz
```

```json
{"ok":true,"version":"qywx-push-gateway/1.0.0","buildtime":"2026-12-09T00:20:00Z","apps":4,"auth":true,"api_base":"https://qyapi.weixin.qq.com"}
```

配置缺失时返回 **503**（不是 200），并列出具体问题，容器不会被误判为 healthy：

```json
{"ok":false,"problems":["QYWX_AGENTID(4) 与 QYWX_SECRET(3) 数量不一致"],"version":"...","apps":4,"auth":true,"api_base":"..."}
```

#### GET `/`

```bash
curl -s http://127.0.0.1:5105/
```

返回服务名、版本与 `endpoints` / `params` 清单，用来确认「这台机器到底暴露了哪些接口」。

`/webhook` 与 `/wechat` 的响应统一带 `version`、`buildtime`、`rendered`、`payload`、`wecom`（原版有 version/buildtime，这里保留）；`/healthz` 与 `/` 只返回自身状态，不含渲染结果。

## 8. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `QYWX_SECRET_KEY` | — | **必填**，webhook 安全码 |
| `QYWX_CORPID` | — | **必填**，企业 ID |
| `QYWX_AGENTID` | — | **必填**，AgentId，逗号分隔 |
| `QYWX_SECRET` | — | **必填**，应用 Secret，顺序对应 AgentId |
| `QYWX_DEFAULT_NUM` | `1` | 默认应用序号 |
| `QYWX_DEFAULT_TOUSER` | `@all` | 默认接收人 |
| `QYWX_DEFAULT_MSGTYPE` | `1` | 默认消息类型 |
| `QYWX_API_BASE` | `https://qyapi.weixin.qq.com` | 可指向私有代理/测试桩 |
| `QYWX_BIND` / `QYWX_PORT` | `0.0.0.0` / `5105` | 监听地址；`python app.py` 与 Docker（gunicorn）均生效。改端口时 compose 的端口映射右侧也要同步改 |
| `QYWX_TRUST_PROXY` | `0` | 置 1 才采信 `X-Forwarded-For`；只有确实位于可信反代之后才开，否则限流可被伪造头绕过 |
| `QYWX_TZ` | `Asia/Shanghai` | 时间戳渲染用的时区，支持 IANA 名或 `UTC+8` |
| `QYWX_RATE_LIMIT` | `0` | 每来源每分钟请求上限，0=不限 |
| `QYWX_MAX_LINES` | `30` | 渲染最大行数 |
| `QYWX_MAX_VALUE` | `200` | 单个字段最大字符数 |
| `QYWX_MASK_SENSITIVE` | `1` | 敏感字段打码 |
| `QYWX_TOKEN_SAFETY` | `300` | token 提前过期秒数 |
| `QYWX_HTTP_TIMEOUT` | `10` | 调用企业微信超时（秒） |
| `QYWX_ALLOW_NO_AUTH` | `0` | 允许无 key 访问（仅内网调试） |
| `QYWX_BUILDTIME` | `dev` | 只读，由镜像构建时注入（UTC ISO 8601），出现在 `buildtime` 字段；`python app.py` 直跑时为 `dev` |

## 9. 企业微信侧准备（容易踩的坑）

1. 管理后台 → 应用管理 → **创建自建应用**，拿 `AgentId` 与 `Secret`，企业 ID 在「我的企业」。
2. **配置企业可信 IP**：调用 `gettoken` 的出口公网 IP 必须加白名单，否则报 `60020 not allow to access from your ip`。
3. 应用「可见范围」要包含 `touser` 里的成员，否则接口返回成功但对方收不到（`invaliduser` 字段会列出无效成员）。
   **注意：可见范围包含 ≠ 一定收到。** 实测样本里出现过可见范围完全正确、`invaliduser` 为空、`errcode=0`，
   成员仍然收不到 `touser=<userid>` 的消息，而同应用 `toparty`/`@all` 正常 —— 这种静默失败
   没有任何 API 能查出来，只能靠「发一条让人确认」。上线前务必用真实接收人验一次。
4. 接收人填的是**成员 UserID**（不是姓名/手机号）；全员用 `@all`，按部门用 `toparty`。

## 10. 目录结构与镜像发布

```
qywx-push-gateway/
├── app.py                 # 全部业务逻辑（单文件 Flask 应用）
├── gunicorn_conf.py       # 监听地址/端口/worker 数，从环境变量读取
├── requirements.txt       # 生产依赖：flask / requests / gunicorn
├── Dockerfile             # python:3.12-slim + tzdata，非 root（uid 10001）
├── docker-compose.yml     # 通用：端口映射到宿主机 0.0.0.0:5105
├── docker-compose.vps.yml # 同机部署：只绑 127.0.0.1:5105
├── .env.example           # 复制成 .env 后填凭据（.env 被 .gitignore/.dockerignore 排除）
├── .dockerignore
├── .gitignore
├── deploy/install-vps.sh  # VPS 一键构建启动 + 健康检查 + 打印出口 IP
├── docs/deploy-vps.md     # 拓扑方案：VPS 部署 / frp 隧道 / ZeroTier / Cloudflare Tunnel
├── LICENSE                # MIT
└── README.md
```

发布版不含任何测试代码与联调脚本（单测、mock 企业微信、只读体检脚本均已在生产整理时移除）。

### 构建并推送到 Docker Hub

```bash
# 1. 构建（本机架构）
docker build -t <你的账号>/qywx-push-gateway:1.0.0 .

# 2. 多架构构建并直接推送（amd64 + arm64 + armv7）
docker buildx build --platform linux/amd64,linux/arm64,linux/arm/v7 \
  -t <你的账号>/qywx-push-gateway:1.0.0 \
  -t <你的账号>/qywx-push-gateway:latest \
  --push .

# 3. 跑起来（凭据只用 -e / env_file 注入，绝不打进镜像）
docker run -d --name qywx-push-gateway --restart=unless-stopped \
  --env-file .env -p 5105:5105 <你的账号>/qywx-push-gateway:1.0.0
```

镜像特性：约 130 MB、常驻内存 ~64 MB、`uid=10001(qywx)` 非 root、内置 `HEALTHCHECK` 打 `/healthz`、
`TZ=Asia/Shanghai` + tzdata（时间戳不会差 8 小时）、单 worker + 16 线程（限流依赖进程内状态）。

## 11. 已知限制

- **单实例无状态**：token 缓存在进程内，多副本会各取一次 token（企业微信允许，量级很小）。
- **不做去重/幂等**：同一事件重复推送会重复发消息；如需去重可在前面加一层 Nginx/Redis。
- **无消息落库**：不记录发送历史，日志只有 `num/msgtype/touser/errcode`，不含 key。
- **mpnews 需要素材 ID**：本服务不代理素材上传接口，需自己先调 `media/upload`。
- **Agent2API 的 JSON 结构未公开**：渲染器是自适应的，字段名不在 `LABELS` 里时显示原文；用 `?debug=1` 看实际 body 后补充标签即可。

## 12. 安全建议

- **鉴权用 URL 或 header 都行**，服务端四个通道同等对待：`?key=` → `X-Webhook-Key` / `X-Api-Key` / `X-Qywx-Key` → `Authorization: Bearer` → JSON body 的 `"key"`，任一命中即通过（`hmac.compare_digest` 定长比较）。
  - **URL 传 key 最省事**：`POST /webhook?key=<安全码>&num=1&toparty=<部门ID>`，上游只要支持「填个 URL」就能用，不需要配请求头。
  - **header 传 key 更隐蔽**：key 不进 URL，因此不会出现在反代日志、浏览器历史、截图与分享链接里。适合公网暴露、或上游支持自定义请求头的场景（Agent2API 的「自定义请求头」正好支持）。
  - 判断标准：**URL 会不会被第三方设备/服务记录**。全内网直连用 URL 没问题；过 Nginx / CDN / 云负载均衡就用 header。
- 访问日志已改为只记路径不记 query（`gunicorn_conf.py` 的 `access_log_format` 用 `%(U)s`），即便 key 写在 URL 上也不会落到容器日志。
- **Nginx 反代要同步改 `log_format`**，否则外层日志会把 key 记下来，上面那条加固等于被绕过：

  ```nginx
  # /etc/nginx/nginx.conf —— 关键是 $uri（不含 query），不要用 $request_uri
  log_format main '$remote_addr - $remote_user [$time_local] '
                  '"$request_method $uri $server_protocol" $status $body_bytes_sent '
                  '"$http_referer" "$http_user_agent"';

  server {
      listen 443 ssl;
      server_name push.example.com;

      location / {
          proxy_pass http://127.0.0.1:5105;
          proxy_set_header Host $host;
          # 必须「覆盖」而不是「追加」：本服务取 XFF 的第一个值，
          # $proxy_add_x_forwarded_for 会把客户端自带的伪造 IP 留在最前面，等于白开
          proxy_set_header X-Forwarded-For $remote_addr;
      }
  }
  ```

  - `$request_uri` = 原始 URI **含** query（会记录 `?key=...`）；`$uri` / `$document_uri` = 规范化后的路径，**不含** query。
  - **XFF 必须覆盖而非追加**：服务端取 `X-Forwarded-For` 的**第一个**值，用 `$proxy_add_x_forwarded_for` 时客户端自带的 `X-Forwarded-For: 9.9.9.9` 会排在真实 IP 前面，限流与日志都被伪造。用 `$remote_addr` 单值覆盖；若链路有多层代理，则改成信任最右一跳（或前置 real_ip 模块）后再传单值。
  - 只有确实位于可信反代之后才设 `QYWX_TRUST_PROXY=1`；否则任何人伪造 `X-Forwarded-For` 就能为限流造出无限多个桶。
  - 同理检查 CDN / 云 WAF / API 网关的访问日志：它们默认多记全 URL，key 放在 URL 上时会一并留痕。
- `QYWX_SECRET_KEY` 用 `openssl rand -hex 16` 生成，只用字母数字（避免 URL 百分号编码的坑）；不要用短词，`?key=` 在 URL 上更容易被扫到和撞库。
- 公网暴露再加两条：`QYWX_RATE_LIMIT`（例如 60/min）+ 前置 HTTPS。限流桶按来源 IP 计，注意容器化后 `docker-proxy` 会把来源 MASQUERADE 成网桥网关，实际是「所有外部来源共用一个桶」。
- `QYWX_SECRET`（企业微信应用 Secret）属于高敏凭据，用 docker secret / env_file 注入，别写进镜像、别提交进仓库。

## 13. CI：从 GitHub 自动构建并推送 Docker Hub

`.github/workflows/docker-publish.yml` 已就位，触发条件：推 `main`、推 `v*` tag、开 PR（PR 只构建不推送）、手动 dispatch。

| 事件 | 结果 |
|---|---|
| push `main` | 构建 `linux/amd64,linux/arm64` → 推 `:main` 与 `:latest`，并同步 README 到 Docker Hub 仓库页 |
| push `v1.0.0` tag | 额外推 `:1.0.0`、`:1.0`（semver 由 `docker/metadata-action` 生成） |
| PR | 只构建，验证 Dockerfile 没被改坏，不推送 |

首次启用需要两步：

1. 在 GitHub 仓库 → Settings → Secrets and variables → Actions 添加：
   - `DOCKERHUB_USERNAME`：Docker Hub 账号
   - `DOCKERHUB_TOKEN`：Docker Hub → Account Settings → Security → **New Access Token**（Read & Write，不是登录密码）
2. 本地提交并推送：

```bash
git init && git add -A && git commit -m "init: qywx-push-gateway 1.0.0"
git branch -M main
git remote add origin git@github.com:<你的GitHub账号>/qywx-push-gateway.git
git push -u origin main
git tag v1.0.0 && git push origin v1.0.0      # 打 tag 触发正式版本发布
```

> 注意：`.env` 与 `.workbuddy/` 已被 `.gitignore` 排除，不会进仓库；仓库里的 README 才会被 Action 同步到 Docker Hub 页面，
> 而 `docker push` 本身从不传 README。

### 13.1 发新版本的标准流程（以后每次更新照这个走）

版本号只认 **git tag**：tag 决定镜像 tag（`:1.0.0` / `:1.0` / `:latest`），也通过 `APP_VERSION` 注入到 `/healthz` 的 `version` 字段。

```bash
# 1) 改代码 → 确认能跑（本地构建 + 冒烟，可选但推荐）
docker build -t qywx-push-gateway:1.0.1 . && docker run --rm -p 5106:5105 --env-file .env qywx-push-gateway:1.0.1

# 2) 提交并推到 main（触发 :main 与 :latest 的滚动镜像）
git add -A && git commit -m "fix: xxx"
git push origin main

# 3) 打 tag 发布正式版本（触发 :1.0.1 / :1.0 与 README 同步）
git tag v1.0.1
git push origin v1.0.1
```

CI 跑完后 Docker Hub 上会有：`1.0.1`、`1.0`、`latest`（`latest` 始终指向 main 最新构建）。使用者换版本只需改 `docker run` 里的 tag 或 `docker pull` 新 tag。

不想走 CI 时也可以本机直推：

```bash
docker login
docker build -t <账号>/qywx-push-gateway:1.0.1 .
docker push <账号>/qywx-push-gateway:1.0.1
```

> `app.py` 里的 `VERSION` 默认值是内置兜底，容器内实际版本来自 `QYWX_VERSION`（Dockerfile 由 `APP_VERSION` 生成）；
> 本地 `python app.py` 想显示自定义版本可 `export QYWX_VERSION=qywx-push-gateway/dev`。
>
> `buildtime` 同理：CI 用 `BUILD_TIME`（`date -u +%Y-%m-%dT%H:%M:%SZ`）注入 `QYWX_BUILDTIME`，并写进 OCI 标签
> `org.opencontainers.image.created`；本地 `docker build` 不传则该字段为 `dev`，不再写死日期。


