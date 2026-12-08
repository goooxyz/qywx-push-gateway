# 部署方案：Agent2API 在公网 VPS，推送服务在家宽内网

## 0. 为什么现在必然超时

```
Agent2API (公网 VPS)  ──POST http://192.168.1.x:5105/webhook──✗  192.168.1.x 是 RFC1918 私有地址
                                                                  VPS 上没有任何路由能到达它，TCP 连接超时
家宽内网 qywx-push-gateway :5105  ←── 根本收不到连接
```

内网 IP 从公网永远连不上，必须二选一：**把服务搬到 VPS**，或**在 VPS 与家宽之间打一条隧道**。

## 1. 三条路线怎么选

| 方案 | 要不要改企业微信「可信IP」 | 依赖家里电脑开机 | 暴露面 | 复杂度 |
|---|---|---|---|---|
| **A. 服务直接部署到 VPS** | 要（加 VPS 公网 IP） | 不需要 | 可只监听 127.0.0.1 | ★ 最低 |
| **B. frp 隧道（VPS 做服务端）** | 不用（出口 IP 仍是家里） | 需要 | 可只监听 127.0.0.1 | ★★ |
| **D. ZeroTier 组网** | 不用 | 需要 | ZT 网络内可见 | ★ 低 |

> **D 已实测通过**：本机与 Agent2API 所在服务器加入同一张 ZeroTier 网络后，
> Agent2API 直接填 `http://<本机 ZT 地址>:5105/webhook?...` 即可，无需端口映射或可信 IP 变更。

**推荐 A**：少一个环节、不怕家里断电/重启，Agent2API 与本服务同机还能走 `127.0.0.1`，完全不用开公网端口。
只有一种情况选 B/C：你不方便改企业微信后台的「企业可信IP」。

> 关键约束：企业微信的 `gettoken` 只认**可信 IP**。服务跑在 VPS，出口就是 VPS 的公网 IP，必须加进
> 企业微信后台「应用管理 → 企业可信IP」；走隧道则出口仍是家里的 IP（已在白名单里），不用动后台。

---

> 这一节只是「先在家用 ZT 跑通」的过渡方案。最终按方案 A 用 Docker 部署到云服务器更稳：
> 不依赖家里开机，也不用固定 ZT 地址。

## 方案 A：把服务部署到云服务器（Docker，最终方案）

### A1. 上传项目

```bash
# 在你自己的电脑上执行（Windows 用 scp 或 WinSCP 均可）
scp -r qywx-push-gateway/ root@<VPS_IP>:/opt/qywx-push-gateway
```

### A2. 在 VPS 上写 .env

```bash
cd /opt/qywx-push-gateway
cp .env.example .env
vi .env
```

`.env` 内容（凭据在 VPS 上直接填，不要提交、不要打进镜像）：

```ini
QYWX_SECRET_KEY=<强随机串，openssl rand -hex 16 生成>
QYWX_CORPID=<企业 ID>
QYWX_AGENTID=<应用1AgentId>,<应用2AgentId>,...
QYWX_SECRET=<应用1Secret>,<应用2Secret>,...   # 顺序必须与 AGENTID 一致
QYWX_DEFAULT_TOUSER=@all
QYWX_RATE_LIMIT=60
QYWX_PORT=5105
QYWX_BIND=0.0.0.0        # 用 systemd + 反代时改成 127.0.0.1
QYWX_TZ=Asia/Shanghai
```

### A3. 用 docker compose 起服务，并且**只监听本机**

Agent2API 和它在同一台 VPS 上，走回环最安全。把 compose 里的端口映射改成回环绑定：

```yaml
    ports:
      - "127.0.0.1:5105:5105"   # 只允许本机访问，公网扫不到
```

```bash
docker compose up -d --build
docker compose ps
curl -s http://127.0.0.1:5105/healthz
```

没有 docker 的话用 systemd 跑 gunicorn：

```ini
# /etc/systemd/system/qywx-push-gateway.service
[Unit]
Description=qywx webhook gateway
After=network-online.target

[Service]
WorkingDirectory=/opt/qywx-push-gateway
EnvironmentFile=/opt/qywx-push-gateway/.env
# 必须单 worker（限流桶是进程内状态），监听地址从 QYWX_BIND/QYWX_PORT 读取
ExecStart=/usr/bin/python3 -m gunicorn -c gunicorn_conf.py app:app
Restart=always
User=www-data

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload && systemctl enable --now qywx-push-gateway
```

（需先 `pip3 install -r requirements.txt`）

### A4. 企业微信加可信 IP

企业微信管理后台 → 应用管理 → 你的应用 → **企业可信IP** → 添加 VPS 的公网出口 IP：

```bash
curl -s https://ifconfig.me     # 在 VPS 上执行，得到出口 IP
```

四个应用都要确认可见（可信 IP 是企业的，加一次即可）。

### A5. Agent2API 里填

```
Webhook 地址：http://127.0.0.1:5105/webhook?num=4&toparty=1&title=Agent2API
请求头：      Authorization: Bearer <QYWX_SECRET_KEY>
```

先加 `&dry=1` 点一次「测试发送」，成功后再去掉。

---

## 方案 B：frp 隧道（不改企业微信配置）

VPS 跑 `frps`，家里的 Windows 跑 `frpc`，把本机 5105 映射到 VPS 的 `127.0.0.1:15005`。
Agent2API 与本服务虽然异地，但 Agent2API 访问的是 VPS 本地回环，公网不暴露端口；而发消息的出口 IP 仍是家里（无需改可信IP）。

```
Agent2API ──127.0.0.1:15005──> frps(VPS) ──加密隧道──> frpc(家里) ──> qywx-push-gateway:5105
                                    发消息出口 = 家里宽带 IP（已在可信列表）
```

### B1. VPS：`/etc/frp/frps.toml`

```toml
# /etc/frp/frps.toml
bindPort = 7000
auth.method = "token"
auth.token = "换成一段长随机串"

# 关键：所有映射端口只绑回环，公网扫不到 15005
proxyBindAddr = "127.0.0.1"
```

> frp v0.52+ 用 TOML 语法；老版本是 ini，`proxyBindAddr` 字段名相同。

```bash
docker run -d --name frps --restart=always --network host \
  -v /etc/frp/frps.toml:/etc/frp/frps.toml fatedier/frps:v0.58.1 -c /etc/frp/frps.toml
# 云厂商安全组只需放行 7000/tcp
```

### B2. 家里 Windows：`frpc.toml`

```toml
serverAddr = "<VPS_IP>"
serverPort = 7000
auth.method = "token"
auth.token = "与 frps 一致"

[[proxies]]
name = "qywx-push-gateway"
type = "tcp"
localIP = "127.0.0.1"
localPort = 5105
remotePort = 15005
```

```powershell
frpc.exe -c frpc.toml
# 建议做成 Windows 服务：nssm install frpc C:\frp\frpc.exe -c C:\frp\frpc.toml
```

### B3. 验证

```bash
# 在 VPS 上
curl -s http://127.0.0.1:15005/healthz
```

通了以后 Agent2API 填 `http://127.0.0.1:15005/webhook?num=1&toparty=<部门ID>`，请求头 `Authorization: Bearer <QYWX_SECRET_KEY>`。

---

## 方案 D：ZeroTier 组网（已实测通过）

它和 Tailscale 是同一类思路：两台机器加入同一个虚拟局域网，直接用虚拟 IP 互访，公网不暴露端口，
发消息的出口 IP 仍是家里宽带（所以**企业微信可信IP 不用动**）。

```
Agent2API (VPS, ZT 10.x.x.x) ──ZT 加密隧道──> 本机 ZT <10.x.x.x>:5105 ──> qyapi(出口=家宽)
```

### D1. 现状

- 本机 ZT 地址：`<10.x.x.x>`（ZeroTier Central 里可看到）
- 服务监听：`0.0.0.0:5105`（ZeroTier 网卡也在监听范围内）
- Agent2API 地址：`http://<10.x.x.x>:5105/webhook?num=1&toparty=<部门ID>&title=Agent2API`
- 已实测发送成功（`errcode=0` + `msgid`）。

### D2. 加固要点

1. **固定 ZT 地址**：ZeroTier Central → 该成员 → `Managed IPs` 里手工指定一个固定地址，
   否则重装/换网络后地址会变，Agent2API 那边又要改。也可以直接用 ZT 的短域名（`<成员名>.<网络ID>.zt`）。
2. **key 用强随机串**：至少 16 字节随机值，别用人能猜到的短串；能走请求头就不要放 URL（URL 会进各类日志）。
   建议 `openssl rand -hex 16` 生成新值，改 `QYWX_SECRET_KEY`，并在 Agent2API 里改用请求头传：

   ```
   Authorization: Bearer <新的长随机串>
   ```

   地址里的 `key=` 就可以删掉了。

### D3. 本机开机自启

当前是 `python app.py` 前台进程，关机/注销就没了。要长期稳定，任选一个：

```powershell
# 方式一：注册为 Windows 服务（需 nssm）
nssm install qywx-push-gateway "C:\Python313\python.exe" "app.py"
nssm set qywx-push-gateway AppDirectory "C:\path\to\qywx-push-gateway"
nssm set qywx-push-gateway AppEnvironmentExtra QYWX_SECRET_KEY=... QYWX_CORPID=... # 或读取 .env
nssm start qywx-push-gateway
```

```powershell
# 方式二：本机装 Docker Desktop 后
docker compose up -d --build   # 端口映射到 0.0.0.0:5105，ZT 网卡同样可达
```

> 用 Docker 时注意：docker-proxy 会把来源 IP 伪装成 Docker 网关（`172.17.0.x`），
> 所以「按来源 IP 限流」在容器化后意义不大；本项目默认不采信 `X-Forwarded-For`，
> 只有确实位于可信反代之后才设 `QYWX_TRUST_PROXY=1`。鉴权靠 `key` / Bearer，与来源 IP 无关。

---

## 方案 C：Cloudflare Tunnel / Tailscale（备选）

- **Cloudflare Tunnel**：家里装 `cloudflared`，`cloudflared tunnel --url http://127.0.0.1:5105` 会给出一个
  `https://xxx.trycloudflare.com` 公网地址，Agent2API 直接填它。临时域名每次重启会变；有域名可做命名隧道固定下来。
  优点：自带 HTTPS、无需 VPS 配置；缺点：依赖 Cloudflare 可达性。
- **Tailscale**：VPS 和家里电脑都装，加入同一 tailnet 后用 `100.x.y.z:5105` 互访。
  缺点：VPS 上要给该网段放行，且 Agent2API 需能访问 100.x 网段。

两者都**不需要改企业微信可信IP**（出口仍是家里）。

---

## 上线前自查清单

1. `curl http://<目标地址>/healthz` → `{"ok":true,...}`。
2. 带 `&dry=1` 从 Agent2API 点「测试发送」→ 返回里有 `rendered.content`。
3. 去掉 `dry` 真发 → `errcode: 0` 且有 `msgid`。
4. 手机确认收到；`invaliduser` 为空。
5. 只监听 `127.0.0.1`（方案 A/B），或加了 HTTPS + 仅放行 Agent2API 源 IP（若必须公网）。
6. `touser` 用成员 UserID；`@all` 受应用「可见范围」限制。
