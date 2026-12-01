# minimax-code2api

把 **MiniMax Code 桌面端（Coding Plan 额度）** 变成标准的 HTTP 接口，同时提供
**OpenAI Chat Completions** 和 **Anthropic Messages** 两种协议。任何能配
`base_url` + `api_key` 的客户端都能直接接进来，不用改代码。

- 一个进程，两个协议：`/v1/chat/completions`（OpenAI）、`/v1/messages`（Anthropic）
- 流式、工具调用（function calling）、思考内容（`reasoning_content`）全支持
- 13 个模型一次性列全（8 对话 + 5 多模态），M3 / M3.1-Flash 是 **512K 上下文 / 128K 输出**
- **多模态同一条通道**：文生图、文/图生视频、TTS、音乐，一起变成 HTTP 接口
- 无状态、单容器、可 Docker 部署；token 到期自动续期

---

## 一、它用的是什么通道

不是 MiniMax 开放平台的 API Key，而是桌面端登录后的 **托管通道**（managed-login）。

| 项目 | 事实 | 依据 |
|---|---|---|
| 上游协议 | Anthropic Messages（不是 OpenAI） | 客户端 `config.yaml`：`@ai-sdk/anthropic` |
| 上游地址 | `https://agent.minimax.io/mavis/api/v1/llm/v1` | 同上，`en-prod` 预设 |
| 鉴权 | `Authorization: Bearer <OAuth accessToken>` **且** `x-api-key: sk-xxx` | 反编译 `local-model-resolver.js`，实测通过 |
| `x-api-key` 为什么是 `sk-xxx` | 这是客户端写死的占位符，缺了会返回 `token is required` | `MANAGED_PROVIDER_API_KEY_PLACEHOLDER` |
| Token 来源 | 设备码 OAuth，`client_id=mcode-public`，`scope=agent.default`，`audience=agent-backend` | `@mavis/oauth-core`，已在本机复现 |
| Token 有效期 | 12 小时，带 refresh token 可续 | `auth.json` 的 `expiresAtMs` |
| 计费 | 走账号 Credits，**不是按 token 计费的 API 额度** | 桌面端左下角 Credits 余额 |

### 可用模型（清单直接取自上游 provider config）

`GET https://agent.minimax.io/mavis/api/v1/models` 是这个通道自己的权威清单：`providers[0].config`
里的 `whitelist` 和 `model_order` **都只有两个** —— `MiniMax-M3.1-Flash` 和 `MiniMax-M3`
（512K 上下文 / 128K 输出，输入支持文本 + 图片 + 视频）。两者的 `context_window_options` 还带一个
`1000000`（标注 `higher_usage`），网关不透传该选项，所以对外按 512K 报。
M2.7 / M2.5 已不在白名单，但**实测仍返回 200 和真实补全**，保留为 `legacy`；
M2 / M2.1 是真的下线了（`404 The model "MiniMax-M2" is no longer available. (2069)`），默认不列出。

| 模型 | 类型 | 上下文 | 最大输出 | 输入 | 思考 | 实测结果 |
|---|---|---|---|---|---|---|
| `MiniMax-M3.1-Flash` | 对话 | 512,000（另有 1M 选项） | 128,000 | 文本/图片/视频 | **强制开启** | `200`，白名单 + 默认 |
| `MiniMax-M3` | 对话 | 512,000（另有 1M 选项） | 128,000 | 文本/图片/视频 | 可切换 | `200`，白名单 |
| `MiniMax-M2.7` / `-highspeed` | 对话 | 204,800 | 131,072 | 文本 | 可切换 | `200`，非白名单 |
| `MiniMax-M2.5` / `-highspeed` | 对话 | 204,800 | 131,072 | 文本 | 可切换 | `200`，非白名单 |
| `MiniMax-M2` / `M2.1` / `M1` / `Text-01` | 对话 | — | — | — | — | `404 ... no longer available (2069)` |
| `minimax-h3-image`（别名 `minimax-image` / `image-01`） | 图像 | — | — | 文本/图片 | — | `POST /v1/images/generations` |
| `minimax-speech` / `minimax-music` | 语音 | — | — | 文本 | — | `/v1/audio/speech`、`/v1/music/generations` |
| `MiniMax-H3` / `MiniMax-H3-Max` / `MiniMax-Hailuo-2.3` | 视频 | — | — | 文本/图片 | — | `POST /v1/videos/generations` |

`GET /v1/models` 默认列出 **12 个**（6 对话 + 6 多模态），每条带 `type`、`context_length`、
`capabilities`、`legacy`；只要对话模型就加 `?include_media=0`。

**这就是这条通道的全部模型面**：图像、语音、音乐三条链路的上游工具**没有 `model` 参数**
（图像只有 `prompt` / `reference_images` / `aspect_ratio` / `area`，TTS 只有 `voice_id`），
模型由后端默认路由；唯一能在参数层换模型的是视频。想用 `image-01`、`image-01-live`、
`MiniMax-H3-Image-Highspeed` 这些，只能直连开放平台 `POST /v1/image_generation` 自己带 `model`。
（图像那几个几何参数是**上游**的形状；网关对外只收 Ark 的 `size`，换算见 [3.4](#34-文生图)。）

**调试时怎么选**：

| 场景 | 选它 | 原因 |
|---|---|---|
| 通用对话、写代码、长文档 | `MiniMax-M3.1-Flash` | 默认值，512K 上下文，思考强制开 |
| 要低延迟 / 省钱 | `MiniMax-M3` + `"thinking":{"type":"disabled"}` | 唯一能真正关掉思考的大上下文模型 |
| 高并发小任务（分类、抽取） | `MiniMax-M2.5-highspeed` | 快，204K 够用 |
| 看图 / 看视频 | `MiniMax-M3.1-Flash` 或 `MiniMax-M3` | 只有这两个收图，输入模态含 `video` |

```bash
# 模型清单 + 元数据（上下文、模态、是否支持关思考）
curl -s -H "X-API-Key: $KEY" http://127.0.0.1:8080/v1/models | python -m json.tool

# 同一个请求换模型：只改 model 一行
curl -s http://127.0.0.1:8080/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H 'content-type: application/json' \
  -d '{"model":"MiniMax-M3","thinking":{"type":"disabled"},"max_tokens":64,
       "messages":[{"role":"user","content":"hi"}]}'
```

别名可用：`m3`、`m3.1`、`m2.7`、`m2.5`、`minimax`、`default`。不在表里的 id 会**原样转发**给上游
（例如 `MiniMax-M3.1`、`MiniMax-M3-flash` 实测也能出结果），所以新模型上线不必等网关发版。

### 多模态能力（同一条通道，另一组端点）

| 能力 | 上游工具 | 网关端点 | 实测状态 |
|---|---|---|---|
| 文生图 / 图生图 | `image_synthesize` | `POST /v1/images/generations`（**Ark / Seedream 协议**） | ✅ 200，1 张 1K 实测 27–94 秒（随上游负载波动） |
| 文生视频 / 图生视频 | `submit_video_generation` + `query_video_generation` | `POST /v1/videos/generations` | ✅ 提交成功（202 + task_id），查询状态流转 `running → succeeded`；**文件交付环节见 §3.7** |
| 语音合成 | `synthesize_speech` | `POST /v1/audio/speech` | 端点与参数已验证；实测时余额已耗尽（402） |
| 音色列表 | `get_voice_list` | `GET /v1/audio/voices` | ✅ 200，332 个音色 |
| 音乐 / BGM | `batch_text_to_music` | `POST /v1/music/generations` | 端点与参数已验证；同上受余额限制 |
| 图片 / 视频 / 音频理解 | `images_understand` 等 | 暂未封装 | 上游要的是本地 workspace 路径，需先做文件上传，见下方边界 |

视频模型：`MiniMax-H3`、`MiniMax-Hailuo-2.3`。

---

## 二、30 秒跑起来

```bash
git clone https://github.com/rsfree/minimaxcode2api-com.git && cd minimaxcode2api-com
python -m venv .venv && .venv/bin/pip install -r requirements.txt   # Windows: .venv\Scripts\pip

GATEWAY_API_KEY=sk-local .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8080
```

**凭证要显式给，网关不会自己去拿。** 启动日志里如果看到这一行，说明本机有桌面端凭证但没被使用：

```
WARNING found the desktop client's credential at ~/.minimax/.../auth.json but not using it
```

这是刻意设计的。原因是一份 OAuth 会话只能有一个刷新者：refresh token 单次使用，上游收到重复值会
**revoke 整个会话**。网关只要拿它续期一次，桌面端下次刷新就是 `invalid_grant`，用户被迫重新登录。
所以「顺手帮你找到凭证」实际是一次接管，必须你点头。

两种接法，按你的情况选一个：

**只想让网关用这个号（桌面端可以不用）** —— 显式授权，接受桌面端被踢：

```bash
MINIMAX_AUTH_FILE=~/.minimax/auth/prod/en/mcode-public/auth.json \
GATEWAY_API_KEY=sk-local .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8080
```

网关写回时会**按桌面端的 schema 改**（只动 `accessToken` / `refreshToken` / `expiresAtMs` /
`generation`，`schemaVersion`、`clientId`、`scopes`、`audience`、`tokenType` 原样保留），
所以桌面端下次启动不会因为格式问题报 `CREDENTIAL_RECORD_CORRUPT`。但会话归属仍是同一个，
两边同时刷新时后到的一方会失败。

**桌面端和网关都要用** —— 别共用同一个号。给网关单独登一个账号进池子，桌面端用另一个：

```bash
.venv/bin/python -m app.login --out data/tokens/second-account.json
```

```bash
TOKEN_POOL=data/tokens GATEWAY_API_KEY=sk-local \
  .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8080
```

> 反过来说：**不要把桌面端的 `auth.json` 拷进 `TOKEN_POOL` 当第二个来源。** 拷过去之后两边仍然是
> 同一个 refresh token，谁先刷新谁就把对方踢掉。

```bash
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-local" -H "Content-Type: application/json" \
  -d '{"model":"MiniMax-M3.1-Flash","messages":[{"role":"user","content":"你好"}]}'
```

服务器部署请看 **[DEPLOY.md](DEPLOY.md)**（含出口网络要求、Docker、反代、排障）。

不想自己构建就用现成镜像，每次 push 自动构建并跑过冒烟才推上去：

```bash
docker pull ghcr.io/rsfree/minimaxcode2api-com:latest
```

tag 有三个：`latest`、`master`、`sha-<7位>`（打 `v*` 标签时另有 semver）。
镜像页在仓库右侧 **Packages**，或直接访问
[ghcr.io/rsfree/minimaxcode2api-com](https://github.com/rsfree/minimaxcode2api-com/pkgs/container/minimaxcode2api-com)。

---

## 二点五、多账号池（多份额度轮着用）

一个账号的额度有限。网关支持把多个账号放进 `TOKEN_POOL`，请求按轮询分摊，
某个号 401/402/429 就自动停用一段时间再换下一个，不会把整个网关拖死。

### 建池

邮箱 + 密码即可，**不需要浏览器、不需要验证码、不需要邮箱收信**：

```bash
# 单个账号
python -m app.provision --email someone@mail.example --password 'secret'

# 批量：accounts.txt 每行 "邮箱<tab>密码"（空格分隔也行）
python -m app.provision --file accounts.txt

# 手工续期池里所有 token（平时不用跑，网关会自己续）
python -m app.provision --refresh
```

生成的文件长这样，一个账号一个文件：

```json
{
  "region": "en",
  "email": "someone@mail.example",
  "username": "MiniMax322212",
  "user_id": "576841688080293888",
  "group_id": "2120731921469153576",
  "accessToken": "mmoat_...",
  "refreshToken": "mmort_...",
  "expiresAtMs": 1794511512549,
  "signin": {"day": "2026-11-18", "claim_id": "...", "points": 400, "day_no": 3, "claimed_at_ms": 1763...}
}
```

> `refreshToken` 每次续期都会轮换，网关会就地写回文件，**不要手工拷贝旧值**。
> `signin` 是签到日志（网关自动写，用来保证一天只领一次）；删掉它只会让网关再问一次上游，
> 上游会说「今天已领」，不会重复发积分。

### 本地验证别和线上抢同一个号

`refreshToken` 每次刷新都会轮换，**一个号同时只能有一个刷新者**：本地跑一次刷新，线上那份就
`invalid_grant`。所以本地要做验证，是从线上池里**借一个出来**，不是复制一份：

```bash
# 1) 线上：把这个号移出池子（移进归档目录，不删，随时能放回去）
ssh root@<服务器> 'cd /opt/minimax-code2api/data && mkdir -p token-archive \
  && mv tokens/<名字>.json token-archive/'

# 2) 本地：取线上那份「最新的」凭证（本地旧副本的 refreshToken 早已被线上用掉，救不回来）
mkdir -p data/tokens
ssh root@<服务器> 'cat /opt/minimax-code2api/data/token-archive/<名字>.json' > data/tokens/<名字>.json

# 3) 启动。中国大陆出口会被 307 到 agent.minimaxi.com（旧 CN 源），必须给一条海外出口
#    ssh -N -D 1080 root@<服务器>  先在另一个窗口开着
TOKEN_POOL=data/tokens GATEWAY_API_KEY=sk-local UPSTREAM_PROXY=socks5://127.0.0.1:1080 \
  .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8099
```

> 本地实例停掉之后再把它放回线上：`mv token-archive/<名字>.json tokens/`。
> 两边同时持有同一个号，只会互相把对方踢下线。账号文件里的 `signin` 日志不参与这件事。

### 网页加号：在控制台里贴账号

`/ui → 账号池 → ＋ 添加账号`，把 `邮箱 密码` 一行一个贴进去就行（空格 / Tab / 逗号都认），
一次最多 200 个。后台串行分组去换 token，逐个回显「已加入 / 已更新 / 失败 + 原因」，
写完立刻进池，不用重启、不用 SSH。

背后就是同一套流程，也有接口：

```bash
curl -s -H "X-API-Key: $KEY" -H 'content-type: application/json' \
  -d '{"text":"a@mail.example pw1\nb@mail.example pw2"}' \
  http://127.0.0.1:8080/admin/accounts/import
# → {"job": {"state": "running", "total": 2, "rows": [...]}}

curl -s -H "X-API-Key: $KEY" http://127.0.0.1:8080/admin/accounts/import   # 轮询进度
```

- **一次只跑一个导入任务**（登录接口有速率限制，并发开多像撞库），并发数默认 3，
  用 `PROVISION_CONCURRENCY` 调；
- 密码只在内存里过一遍，**不落盘、不进日志**，写进目录的只有 access/refresh token；
- 同一邮箱再提交一次等于重新授权并覆盖旧 token 文件（回显「已更新」），不会出现两个同号；
- 失败原因会区分「登录被拒 / 没有可授权分组 / 超时」，一个号失败不影响整批。

### 扩容第二种：贴 cookie（不需要密码）

先给结论：**一段已登录浏览器的 cookie，和「邮箱 + 密码」等价，而且覆盖面更大。**

原因是换成 token 的四个步骤里，只有中间两步要身份，而它们是 cookie 鉴权的：

```
POST /oauth2/device/code        不要身份
GET  /oauth2/device/authorize   cookie ← 只有这步认人
POST /oauth2/device/authorize   cookie + 请求体签名
POST /oauth2/token              device_code + PKCE
```

密码登录（`/oauth2/login`）唯一的作用就是把这口 cookie jar 填满。所以拿 cookie 直接进，
就跳过了密码：Google / Apple / 邮箱验证码注册的号，**不知道密码也能进池**。

**取 cookie**

1. 浏览器打开 `https://agent.minimax.io` 并登录（cn 区域是 `https://agent.minimaxi.com`）；
2. F12 → Network → 随便点一个请求 → Request Headers → 复制 `Cookie` 整行的值
   （带不带 `Cookie:` 前缀都行，解析器认）；
3. 也可以贴 Cookie-Editor 导出的 JSON，或 `cookies.txt`（Netscape 格式）——三种形态都认。

**贴进去**

```bash
# 单条
python -m app.provision --email someone@mail.example \
  --cookie '_token=...; sessionid=...'

# 批量：cookies.txt 每行 "邮箱<tab>cookie"
python -m app.provision --cookies cookies.txt
```

控制台：`/ui → 账号池 → ＋ 添加账号 → 切到「邮箱 Cookie」`，每行 `邮箱 Cookie`，一次最多 200 个。
接口同一个，只是多一个 `mode`：

```bash
curl -s -H "X-API-Key: $KEY" -H 'content-type: application/json' \
  -d '{"mode":"cookie","text":"a@mail.example _token=...; sessionid=..."}' \
  http://127.0.0.1:8080/admin/accounts/import
```

写出来的文件比密码模式多三块：

```json
{
  "accessToken": "mmoat_...",
  "refreshToken": "mmort_...",
  "source": "cookie",
  "session": {"cookie": "_token=…; sessionid=…", "obtainedAtMs": 1763…, "region": "en"},
  "signin_check": {"claimable": true, "today_points": 400, "today_day": 3}
}
```

**两种方式的实际差别**

| | 邮箱 密码 | 邮箱 Cookie |
|---|---|---|
| 需要密码 | 要 | 不要 |
| 密码登录注册（Google / Apple / 验证码）的号 | 进不来 | 能进 |
| refresh token 被上游拒了 | **只能人重新加号** | **网关用 cookie 自己重换** |
| 失败主要来自 | 密码错、验证码、风控 | cookie 过期、域或区域不对 |

**自愈机制**（这是 cookie 模式真正的价值）

`refreshToken` 一次性轮换，被拒（改密码、上游吊销、长期不用）以前就是死号。现在
`_refresh_once` 的顺序是：先读磁盘 → 再试 refresh → **只有 refresh 被拒之后**才用保存的 cookie 重铸一对新凭证，
写回同一个文件，账号不用人管。

**绝不提前重铸**是刻意的：refresh token 复用会被上游当成凭证泄露，连带吊销刚发出来的 access token。
所以源码里没有任何"提前续一次试试"的路径。

**必须知道的边界**

- **域**：cookie 必须属于账号站（`account.minimax.io`，cn 是 `account.minimax.cn`）。解析器把 cookie 写成
  `.minimax.io` 域，所以 `agent.*` 和 `account.*` 都会带上；但如果浏览器里那条 cookie 是 host-only
  （DevTools 的 Domain 列没有开头的点），导出后仍可能拿不到 —— 报错会是
  「session 没被识别成已登录用户（HTTP 200 但 groups 为空）」。
- **区域**：哪个区的号就用哪个区导，`--region cn` 或环境变量 `MINIMAX_REGION`。跨区导入会在验证步骤直接失败。
- **设备**：每导入一次，账号里就多一条设备授权（和网页端扫码登录一样），可在上游设备列表里撤销。
- **导入即验证**：换到 token 后会拿签到面板试一次，被业务码拒绝就直接标失败、**不写文件**，
  避免往池里塞一个每次请求都 401 的死号。网络错误只记录不判死。
- **安全**：cookie 等价于账号登录态，写进 `/data/tokens/*.json`（`0600`）。控制台、`/healthz`、
  请求日志都不返回它（日志里只打 cookie 的**名字**不打值），但**能读这个文件的人就能接管该账号**——
  按密码的级别保护 `/data` 卷。

### 启动

```bash
TOKEN_POOL=./data/tokens UPSTREAM_PROXY=http://127.0.0.1:7890 \
GATEWAY_API_KEY=sk-local python -m uvicorn app.main:app --port 8080
```

### 扩容：加号不用重启

`TOKEN_POOL` 目录默认**每 10 秒扫一次**：新写进去的账号文件自动进池、被删掉的文件自动退池，
不用 restart，也不会打断正在跑的请求。

```bash
# 1) 把新号写进网关正在用的那个目录
python -m app.provision --email new@mail.example --password 'secret'
#    Docker 部署就写卷里的同一路径，一次性的临时容器即可：
#    docker compose run --rm --entrypoint python minimax-code2api \
#      -m app.provision --email new@mail.example --password 'secret' --out /data/tokens

# 2) 10 秒后看池子（不用重启）
curl -s -H "X-API-Key: $KEY" http://127.0.0.1:8080/healthz |
  python -c "import json,sys;d=json.load(sys.stdin);print(d['pool_size'],[a['label'] for a in d['accounts']])"
```

日志里会出现 `pool: +1 account xxx` 和 `pool reloaded: 9 account(s) (+1/-0)`。

- 热加载做**新增 / 移除**；已在内存里的账号保留计数、冷却和停用标记，但凭证以**磁盘为准**——
  只要文件里的 `accessToken` 比内存新（`expiresAtMs` 更晚），就采纳它。原因见下面「续期」；
- 扫描间隔由 `TOKEN_POOL_WATCH` 控制（秒，默认 `10`，填 `0` 关掉）；
- 想按账号下线，直接 `rm` 对应 json 即可，正在进行的请求不受影响。

### 续期

`accessToken` 12 小时过期（`expires_in=43200`），`refreshToken` **一次性轮换**：换一次，
旧值立刻 `invalid_grant`，**而且上游把「复用旧 refresh token」当成凭证泄露，会连带吊销刚发出来的 access token**
（实测：第二次用旧值换失败后，几秒前刚拿到的 access 也变成 `invalid token`）。
所以刷新有两个写者——网关的 `renew` 和签到线程（直接读写文件）——文件是它们共享的真相，内存只是缓存，
顺序永远是**先看磁盘、再决定是否换**：

1. 请求前发现 `expiresAtMs` 已过（提前 120 秒）→ **先重读该账号的 json**；文件里已有更新的凭证就直接用，
   绝不再拿旧 refresh token 去换（换一次就等于把会话做掉）；
2. 磁盘也没有更新值时，用内存里的 `refreshToken` 换新，**原子写回**该账号的 json；
3. 上游回 `401` → 先重读磁盘（通常是签到线程刚轮换过），采纳后重试一次；磁盘无变化才 `renew`；
4. `_pool_watch_loop` 每 10 秒和签到跑完各同步一次：文件里的 `expiresAtMs` 比内存晚就采纳，
   计数、冷却、停用标记保留在内存对象上；
5. 签到**不会自己换 token**：网关先在有锁的路径上把快过期的号续好（`pre-check-in renewal`），
   再让签到线程只读文件。否则两边同时换同一个 refresh token，必有一方 `invalid_grant`，
   而 reused token 会连带吊销整个会话。

**唯一不会自动恢复的情况**：`refreshToken` 本身被拒（密码改过、上游吊销）。
密码不落盘（`write_record` 会剔除 `password`），所以**密码模式**的号这时只能重新加号。
**用 cookie 导进来的号是例外**：它把 session 存进了文件，refresh 被拒时网关会用 cookie
自动重铸一对新凭证，不需要人介入（见下面「扩容第二种：贴 cookie」）。

### 看池状态

`GET /healthz` 不返回任何 token，但**会列出每个账号的 label（邮箱）**，所以它和业务接口一样要带密钥；
只有容器本机的健康检查（`127.0.0.1`）免鉴权：

```bash
curl -s -H "X-API-Key: $KEY" http://127.0.0.1:8080/healthz | python -m json.tool
```

```json
{
  "status": "ok",
  "pool_size": 8,
  "usable": 8,
  "cooling": 0,
  "usable_media": 6,
  "cooling_media": 2,
  "usable_video": 0,
  "cooling_video": 8,
  "accounts": [
    {"label": "someone@mail.example", "usable": true, "uses": 12,
     "cooling_for": 0, "usable_media": true, "video_cooling_for": 0,
     "last_error": null}
  ]
}
```

三个可用数是**三本账**，不能互相推导：`usable` 是对话，`usable_media` 是图片（还要求余额买得起一张图），
`usable_video` 是视频（要求这个号有该视频模型的额度/权限）。「72 可用、72 图片可用、0 视频可用」是完全正常
的一个状态——打包号池靠 legacy 额度只能跑 `MiniMax-Hailuo-2.3`。

### 失效行为

号池里有三个**互相独立**的通道：`text`（对话 / Messages）、`media`（图片 / 语音 / 音乐）和
`video`（视频）。冷却按通道分别记，因为三者的计费来源不同：文本一轮个位数积分，一张 1K 图约 115 积分，
而一条视频按模型走**完全不同的账本**——`MiniMax-Hailuo-2.3` 吃 legacy Token Plan 额度，`MiniMax-H3` /
`H3-Max` 只认 M Plan 周额度或付费积分（2026-11-25 实测：H3 4 秒报价 320 积分，H3-Max 5 秒 480P 报价 250）。

视频单独成通道的直接原因：打包的号池里**没有一个号付得起 H3**，每次尝试都回 402。如果这个 402 停的是
`media`，那生图通道会被一起停 900 秒——调用方试几次 H3，整池的**图片**能力就被打掉了。

| 上游返回 | 网关动作 |
|---|---|
| `401` | 先尝试刷新一次；仍失败则**两个通道都**停 10 分钟（凭证死了就是死了） |
| `429` | **两个通道都**停用：首次 60 秒，连续命中翻倍（60→120→240→480），封顶 10 分钟（限流是账号级的，跟余额无关） |
| 对话 `402` / `1008 insufficient balance` | 第一次只停 2 小时（复核，防止一次超长请求被当成没钱）；**连续第二次起停到下一个 00:10**。同时把**媒体也停同一时长**——积分都没了，生成也不可能成，不必再花一次 300 秒去确认 |
| **媒体** `402`（HTTP 402，或包在 HTTP 200 里的业务码） | **只停媒体通道 900 秒**，对话照常可用。以前这里停的是整个账号，等于用「画不起一张图」把「还能聊」的号也关掉 |
| 业务码 `402` 换号 | 与 HTTP 402 一致：停该号**出错的那条通道**、换下一个。以前这种 402 会直接抛给调用方、其它号闲置，是图片偶发「额度不足」的真因 |
| **视频** `402`（M Plan 周额度 / 积分不足） | **只停视频通道 900 秒**。同一条 402 在生图上是「画不起一张图」，在视频上是「这个模型这条号跑不了」，互不代表 |
| 业务码 `503`（仅视频提交） | `video generation is temporarily unavailable` 是**该号没有视频权限**，稳定而非瞬时，因此停视频通道 900 秒再换号。以前只换号不停，导致每个视频请求都要把 72 个号全部问一遍 |
| 业务码 `503`（仅视频查询） | `the video is ready but could not be prepared for delivery` 是**上游没备好文件**，与账号无关：**不停任何通道**，让调用方继续查同一个 `task_id` |
| 余额回血后 | 探针每轮读到 `credit > 0` 就解除额度冷却（30 分钟最多试一次），**只解对话和媒体**——它们共用同一份余额。**视频不解**：H3 卡的是 M Plan 周额度，积分变正说明不了它；视频冷却只由真的签到到账或 TTL 自然到期解除；**签到真的领到**（`claim_result=1`）也会立刻解除并把退避计数归零。**只有「领到」才算数：「今天已领过 / 没得领 / 调用失败」一律不动冷却**——这个号此刻可能一分都没有（见二点六） |
| `400 unknown model` | 该号没有这个模型的权限，换下一个账号重试 |
| `307` 跳转 | 直接报配置错误，提示换出口代理（跳转会丢 Authorization） |

全池都不可用时的状态码分三种：**额度全空** → `503`（消息里带 `earliest retry in …`）；
**凭证/网络故障** → `502`；**只是付不起这一单生成** → `402`（见下一节）。

### 图片余额不够 ≠ 这个号废了

`402 insufficient balance (1008)` 说的是**同一份积分余额**不够付这次请求，但两种请求的价格差得很远：

| 用途 | 单次大约消耗 | 一个只剩 40 积分的号 |
|---|---|---|
| 对话一轮 | ~0.04（实测，短上下文） | 还能聊上千轮；长上下文按 token 线性涨 |
| 1 张 1K 图 | **~115**（实测） | **一张也画不出来** |
| 1 条视频 | ~250–320 | 提交必然 402 |

所以网关判「能不能派生成任务」时看的是**余额够不够这一次**，而不是「这个号是不是还能用」：

- **预筛**：探针读到余额后写进号池，派图片 / 视频前先按 `MEDIA_MIN_CREDITS`（默认 115，
  运行配置里可改）过滤。1 张图按 1 份算，`n` 张图按 `n × 100` 算。
  低于门槛的号**本次跳过**，不进冷却、文本请求照常使用它——冷却要留给真正的事实（上游已经 402 过）。
- **余额未知不拦**：探针没跑过、探针失败、或读数超过 30 分钟，一律当作「不知道」，照发请求。
  宁可白试一次，也不能因为探针没启动就把整个池饿死。
- **全池都不够**：返回 `402`（文案仍是中性的 `upstream quota exhausted ...`），日志里写明
  `need 400 credits, best probed balance 40`，操作员看得到差多少，调用方看不到。
- **预筛只是下限**：100 积分保证「不可能付得起」，不保证「一定付得起」——4K 图、多张图仍可能
  在上游 402，那时走上面的媒体通道冷却 + 换号。

`MEDIA_MIN_CREDITS=0` 关闭预筛，退回「打了才知道」。

**线上 38 个号的实测分布**（2026-11-13，`/admin/probes`）正好三种都有：

| 余额区间 | 号数 | 对话 | 生图 |
|---|---|---|---|
| `credit >= 115` | 28 | 正常 | 正常 |
| `0 < credit < 115` | 4（0.8 / 0.96 / 24.5 / 94.8） | 正常 | **402 `plan balance has run out`**（0.8 的号实测过） |
| `credit == 0` | 6 | 看日额度，撞到就 1008 | **402**（实测过） |

所以「积分 0 的号还在正常回对话」和「它画不出图」可以同时成立，不必再猜。
上线后首个生图请求打到 28 个达标号之一，19 秒返回 1024×1024，日志里
`plan balance has run out` 为 0 次——低余额号一次都没被打扰。

所有账号的 `accessToken` 12 小时过期，但有 `refreshToken` 兜底，长期不用管。

---

## 二点六、每日签到（唯一的免费加额度方式）

账号余额用完就是 `402`，唯一不花钱的回血途径是**每日签到**。规则（2026-11-12 实测）：

| 项 | 值 |
|---|---|
| 单日奖励 | 400 积分（第 4 天、第 7 天各 1000） |
| 一轮 | 7 天，合计 **4000 积分** |
| 有效期 | 领到手起 **30 天** |
| 用途 | **仅限 MiniMax Code** 消耗，不能用于开放平台 API；H3 视频自 2026-09-15 起只认付费积分（见 3.5） |
| 接口 | `GET /minimax-cloud/api/v1/signin/status` / `POST .../signin/claim`，域名 `agent.minimax.io` |

### 积分 ↔ 人民币：**1,000 积分 = ¥7**

签到送的积分和付费买的积分是**同一个池、同一套扣费率**，所以下面的折算对两者都成立：

| 量 | 积分 | 折人民币 |
|---|---|---|
| 1 积分 | 1 | ¥0.007 |
| 1 张 1K 图（实测 277.4 → 162.4） | ~115 | ¥0.81 |
| 1 条 H3 4s | ~320 | ¥2.24 |
| 1 条 H3-Max 5s 480P | ~250 | ¥1.75 |
| 一天签到（普通日） | 400 | ¥2.80 |
| 一周签到（含第 4/7 天 1000） | 4000 | **¥28** |
| 8 号池一周理论产出 | 32000 | ¥224 |
| 整池余额（2026-11-18 实测 `totals.balance`） | **4.74** | **¥0.03** |

批量买更便宜：¥30 → 5,000 积分（¥6/1000，约 86 折）、¥500 → 105,000 积分（¥4.76/1000，约 68 折）。

**这条汇率的证据等级要看清**：

| 说法 | 依据 | 等级 |
|---|---|---|
| 1,000 积分 = ¥7，365 天有效 | Token Plan 产品说明原文（多家转载措辞完全一致） | 高，但属**产品说明**口径 |
| 免费 / 付费积分同池、按各模型 API list price 扣 | 同上，且与实测吻合：115 积分/张 ↔ 开放平台 `¥0.143/张` 同量级 | 高 |
| 官方定价页写明了汇率 | **没有** —— `platform.minimax.cn/docs/pricing/overview` 只列按量 token 单价 | — |
| 国际站 1,000 积分 = $1（≈¥7.1） | 单一二手来源 | 中 |

网关**不**做任何金额换算：上游只回积分数，折算随时可能变，写死在代码里就是假精度。

网关**默认每次启动都会替池子里所有账号签到**，之后每 6 小时补一次（幂等，
签过就跳过），日志里能看到：

```
daily check-in: 7/8 accounts, +2800 credits
skip a@x: already signed in today (+400, claim-xxx)
```

### 签到幂等，且只有「真的领到」才让号可用

这两件事必须分开，混在一起就是「签到一下，0 积分的号又回到轮换里」：

| 事实 | 来源 | 网关动作 |
|---|---|---|
| **真的领到了**（`claim_result=1`） | 本次调用的返回值 | 写签到日志 → 解除三条通道的额度冷却、退避计数归零 → 把到账积分写进余额提示 |
| 今天已经领过（`claim_result=2`，可能是在浏览器里领的） | 上游的"已领"答复 | 只写日志（标记 `external`），**不解冷却**——这个号此刻可能一分都没有 |
| 今天没得领 / 已在上次领过 | 本地签到日志 | 直接跳过，**一个上游请求都不发** |
| 调用失败 | 异常 | 什么都不改 |

- **日志在哪**：写进令牌文件本身的 `signin` 键（`day` / `claim_id` / `points` / `claimed_at_ms`），
  因为循环（读文件）、控制台按钮（读内存池）、命令行三个入口只有文件是共享的。
  刷新凭证时会保留该键，不会把它擦掉。
- **幂等的判据是本地自然日**（`SIGNIN_TIMEZONE` 的 `YYYY-MM-DD`），不是滚动 24 小时。
- **并发**：同一个号在「看到可领」和「记账」之间有一段窗口，两个调用方同时进来会各领一次、
  再互相说对方已领。所以按号文件加互斥锁，第二个进来读到的就是第一个刚写的日志。
- 冷却只由两件事解除：**真的领到**、或**探针读到余额 > 0**。控制台上显示「已领」不代表解锁。

### 撞到 1008 之后：第一次复核，第二次停到次日

免费号的进账是**按天**的（每天一次签到），而且**只有在签到那一刻才真正到账**，没有「每天自动
给一份」这回事。所以一个号当天真的耗干之后，
15 分钟后再试、4 小时后再试，结果都只是再吃一个 402 —— 幂等签到上线后这点更确定：
一天只可能到账一次（当天签过就跳过），当天不可能再补钱。

| 场景 | 冷却 | 谁受影响 | 谁会解除 |
|---|---|---|---|
| 对话 `402` / `1008 insufficient balance`，**第一次** | `min(2 小时, 距下一个 00:10)` | 对话 + 媒体 | 签到**真的领到**；探针读到余额回正 |
| 同一号**连续第二次** `402` | 到**下一个 00:10** | 对话 + 媒体 | 同上 |
| 媒体一次性扣费不够（视频 ~320、1K 图 ~115） | 900 秒 | **只有媒体**，对话照常 | 自己到期；或探针读到余额回正 |
| `401` 凭证失效 | 600 秒 | 两条通道 | 网关自己续期 |
| `429` 被限流 | **60 秒起，连续命中翻倍**（60→120→240→480），封顶 10 分钟 | 两条通道 | 任意一次请求成功即清零 |

**为什么第一次不直接停到次日**：上游也会为一个超长请求、或余额刷新在途时回 402。直接信它，
就是把一个还有几百积分的号埋一整天。两小时后复核一次成本很低，足够分辨「这个号真的空了」
和「刚才那单太贵」。

**为什么第二次可以停死**：额度一天只到账一次，第二次 402 说明当天确实没救了，再试只是白花上游
调用。旧的「15 分钟起翻倍」方案，一天要给同一个号付 6–7 次 402 才肯相信它没钱。

**00:06 耗干那个坑怎么补的**（2026-11-14 事故）：

- `seconds_until_next_day()` 取**下一个** 00:10，不是「明天」00:10；
- 签到循环用 `_next_checkin_delay()` 主动跨过 00:10 窗口，额度一到账就 `claim` 并解锁；
- 探针每轮读到 `credit > 0` 也会立刻解锁 —— 手动充值、别处领过、包到账晚，都走这条；
- 所以真正停满一天的只有「签到也领不到」的号，那本来就不该占着轮换。

**`429` 为什么不能固定 60 秒**：限流是账号级的突发问题，固定一分钟会变成节拍器 —— 每分钟
撞一次同一片饱和的节点，一直撞不过去。改成每次翻倍、封顶 10 分钟，一次成功就回到 60 秒。

全池都停额度冷却时，请求返回：

```json
{"error":{"message":"no usable account: every account is out of credits right now; earliest retry in 12m (Asia/Shanghai)","type":"upstream_error","code":503}}
```

给的是**真实剩余时间**（最短那个号），不是笼统的 502，也不再假装「00:10 就好」。同一状态每分钟
最多打一条日志（带 `(+N similar requests)`），不会再刷出几千行。

控制台账号行会显示剩余冷却时间：图片通道被停时下面多一行小字「图 12m」，视频通道被停时是「视 12m」，
鼠标悬停写明原因。所以「积分 400 却写着冷却」不一定矛盾：先看是哪条通道。

全池都跑不了视频时的文案与生图不同——视频回的是「额度/权限」而不是「没积分」：

```json
{"error":{"message":"no usable account: no account can run this video job right now (plan limit or credits); earliest retry in 15m (Asia/Shanghai)","type":"upstream_error","code":503}}
```

手动跑或只是想看进度：

```bash
python -m app.signin --dir data/tokens            # 直接签到
python -m app.signin --dir data/tokens --status   # 只看状态，不领
```

```
aaa@mail.example.com            day 1 claimed   cycle=4000 pts
bbb@mail.example.com            day 1 claimable cycle=4000 pts

8 account(s), 2800 credits still claimable this cycle
```

关键点：`timezone_id` 必须是 IANA 名字（`Asia/Shanghai`），传偏移量 `480` 会被服务端
以 `1406010011 invalid timezone_id` 拒绝——这个坑没有文档，只有前端 bundle 里能看出来。

**规模效应**：8 个账号 × 4000/周 = **3.2 万积分/周**，足够抵消日常刷请求的消耗。
这也是多账号池真正的价值所在：单号每天 400 不够用，八个号一起签到才够。

---

## 二点七、内置控制台

浏览器打开 **`http://<host>:8080/ui`** 即可，不需要另外部署前端容器。**页面本身也要鉴权**：
没登录时返回一个登录页，输入 `.env` 里的 `GATEWAY_API_KEY`，服务端种 30 天 cookie，之后直接进。

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/ui          # 401 + 登录页
curl -s -o /dev/null -w '%{http_code}\n' 'http://127.0.0.1:8080/ui?key=sk-local'  # 200 并种 cookie
```

| 分组 | 页面 | 做什么 |
|---|---|---|
| 使用 | 对话 | 流式输出、思考过程折叠、耗时与 token 用量 |
| 使用 | 图像 | 文生图，结果直接预览并给 CDN 链接 |
| 使用 | 语音 | TTS，音色从 `/v1/audio/voices` 拉（332 个），合成后直接播放 |
| 运营 | 账号池 | 7 项池状态 + 异常汇总条；每号积分、成功/失败、在途、token、签到状态；搜索 / 状态筛选 / 排序 / 分页；**＋ 添加账号**（贴邮箱密码批量开通，逐行回显结果）；单号签到与禁用开关；批量签到 |
| 运营 | 用量 | 请求数、成功率、失败、输入/输出 token、P95 延迟；token 时序图；按账号 / 按模型明细 |
| 运营 | 容量规划 | 余额可撐天数、日均消耗与签到日供给、行动建议、1/3/7/14 天补号测算 |
| 观测 | 请求日志 | 每个请求的时间、结果、类型、模型、账号、耗时、token、**错误正文**、请求 ID；顶部有「近 24h 失败聚合」，**点任意一行看完整字段与报错**并一键复制；5 秒自动刷新 |
| 配置 | 模型 | 13 个模型的上下文 / 最大输出 / 能力 / 模态，可按类型与能力筛选；**在线调试**（改请求体、发真实请求、复制 cURL） |
| 配置 | 运行配置 | **可在线改**（重试次数、媒体积分门槛、超时、传输、探针/签到间隔等 12 项）：改完立即生效，写入 `/data/runtime.json`，重建容器后保留；下方是完整生效配置快照（密钥脱敏） |

设计令牌与 [WorkBuddy2API](https://wb2api.1task.cn/panel/) 控制台同一套（冷石墨底 + 靛蓝强调、
等宽数字、明暗双主题），两个面板观感一致；分区也照它分：运营 / 观测 / 配置。

鉴权用同一个 api key：cookie（页面）和 `Authorization: Bearer` / `X-API-Key`（接口）等价，
`/ui/logout` 清掉 cookie。静态 HTML 里不含任何密钥。

### 控制台的数据从哪来

| 来源 | 内容 | 存活 |
|---|---|---|
| `app/store.py` + `/data/metrics.db` | **每个请求一行**（时间、账号、结果、耗时、token、错误、来源 IP） | 落盘，默认留 3 天，**重启不清** |
| `app/store.py`（`kind=console`） | **面板自己的失败请求**：`/admin/*` 回 4xx/5xx、抛异常、或超过 1.5 秒时记一行 | 同上；正常轮询不记，不占地方 |
| `Token` 计数器 | 每号「本进程」成功 / 失败 / 在途 | 进程内，重启归零（累计值由上一行聚合） |
| `app/probe.py` | 每号签到面板 + 积分批次（`credit/details`）+ **真实余额**（`get_membership_info`） | 缓存，每 `PROBE_INTERVAL` 秒刷一次 |

请求历史落 SQLite（标准库，WAL，后台线程批量写，单条延迟 1 秒内），落在 token 文件旁边
的 `/data` 卷上。`METRICS_DB` 可以改路径，`off` 退回纯内存；打不开时网关照常跑，
页面会写「仅内存」而不是假装有历史。

**两种计数口径不一样，这是特性不是 bug**：

| 数字 | 单位 | 在哪看 |
|---|---|---|
| 用量页「请求数 / 成功率」 | **一次客户端请求** | 一次请求重试 3 个号算 1 条 |
| 账号行「成功 / 失败」 | **一次账号尝试** | 同一个请求会同时记 A 号失败、B 号成功，所以尝试数总和 > 请求数 |

账号行的小字「累计 N · 失败 M」是含重启前的全量，上面那组是本次进程的。

#### 报错在哪看：三处，缺一不可

以前面板只会弹一句 `HTTP 502`，服务器这边查不到任何记录 —— 这不是「没问题」，而是**没有证据**。
现在失败一定留痕，分三处：

| 位置 | 内容 | 什么时候看 |
|---|---|---|
| 请求日志 → **错误 / 说明** 列 | 每行的上游报错原文（截断 800 字），失败行左侧有红条 | 某个请求为什么失败 |
| 点开任意一行 | 全字段 + 完整报错，可「复制这一行 JSON」/「只复制报错」 | 要贴给上游或工单 |
| 请求日志顶部 → **近 24h 失败聚合** | 同一句报错出现多少次、首末时间；点一下就筛出这一条 | 不是「坏了一次」而是「一直在坏」 |
| 类型列 `面板` 的行 | 面板自己调 `/admin/*` 失败（4xx/5xx / 抛异常 / 超 1.5 秒） | 面板报错但接口日志里没有对应请求 |
| 顶部 **诊断** 按钮 | 浏览器逐个打 4 个接口 + 服务器自述 + 容器 WARNING 日志 + 面板请求流水，可整份复制 | 说不清是哪一层断了 |

**判读规则**（这也是「诊断」弹层会直接告诉你的结论）：

| 现象 | 结论 |
|---|---|
| 浏览器报 502，请求日志里**没有**对应的 `面板` 行 | 请求没到网关。问题在浏览器 → 服务器之间：代理 / VPN / 端口转发 / 运营商 |
| 有 `面板` 行、状态 502、**响应体为空** | 同上。网关自己回的每个错误都带 JSON 体，空体不是它产的 |
| 有 `面板` 行、状态 0 | 连接断了但网关没回响应（进程重启、客户端中断） |
| 请求日志里有 `chat` 失败行 | 网关收到了，是上游/账号问题，看错误正文与账号列 |

对应的只读接口（都要 key）：

```bash
curl -s -H "Authorization: Bearer $KEY" "$BASE/admin/errors?hours=24&limit=8"   # 失败聚合
curl -s -H "Authorization: Bearer $KEY" "$BASE/admin/diagnostics?lines=80"      # 一键自述
```

`/admin/diagnostics` 返回版本、运行时长、区域、出口、号池、落盘状态（含写入队列与错误）、
最近 6 条失败、失败聚合、**容器日志里 WARNING 以上的最后 N 条**（等于不用 ssh 看 `docker logs`），
以及一组「怎么读这些数字」的提示。

#### 账号身份只在日志里，不在响应里

排查需要「哪个号坏了」，调用方不需要知道。所以同一条错误在两处长得不一样：

| 位置 | 内容 |
|---|---|
| 请求日志 / `metrics` / `docker logs` | 原文：`no usable account: account aav2dfsmiw@mail.giie.eu.org has no refresh token`，账号列也是完整邮箱 |
| 返回给调用方的 `error.message` | `no usable account: account <account> has no refresh token` |

出口统一过滤（`app/redact.py`）：邮箱 → `<account>`，`Bearer xxx` / JWT / 长串 token /
表单里的 `refresh_token=…` → `<redacted>`，号池里现存的 label 与 access token 前缀
（`Token.short` 是 `access_token[:12]`，正则认不出来）按实际值替换。
**出口一处、入口一处都不留**：`error_response`、`media_error_response`、SSE 中途的错误帧、
视频查询的错误体都过同一个 `redact.for_caller()`；`/admin/*` 不过滤，管理员要看到原文。

#### 额度错误也不说我们买的是哪个套餐

上游 402 的原话是给我们看的账本，不是给调用方的建议：

```
the remaining M Plan weekly limit and account credits cannot cover this
MiniMax-H3 video generation; ... upgrade your plan
```

这句话同时交代了我们买的是哪个订阅、按什么计费、想升级该买什么——调用方既充不了
我们的号，也不该知道号池的成本结构。所以 402 的文案**整句替换**，不做过滤：

| 位置 | 内容 |
|---|---|
| 请求日志 / `metrics` / 面板 | 原文（含 `M Plan weekly limit`、`account credits`） |
| 返回给调用方的 `error.message` | `upstream quota exhausted for this account; please retry later`，`type` 为 `insufficient_quota` |

`schema` 里的业务码（`code: 1008` 等）照常保留，调用方要判断仍可判断。
兜底还有一条正则：即使某条路径没传状态码，`M Plan` 也会被抹成 `<plan>`，套餐名不会漏出去。

想验证：

```bash
# 响应里不该出现任何邮箱：打印 LEAK 就是有漏
curl -s -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
  -d '{"model":"MiniMax-M3","messages":[{"role":"user","content":"hi"}]}' \
  "$BASE/v1/chat/completions" | grep -q '@' && echo LEAK || echo clean
```

#### 时间显示用哪个时区

控制台的时间戳按 `SIGNIN_TIMEZONE`（默认 `Asia/Shanghai`）格式化，**不依赖容器 TZ** ——
容器默认跑在 UTC，早期版本直接用 `time.localtime`，日志比北京时间慢 8 小时，看起来像坏了。
`docker compose logs` 的时间由 compose 里的 `TZ` 控制（本仓库默认也设成 `Asia/Shanghai`）。
日志表带日期（`11-12 20:24:44`），因为历史跨天。

#### 探针在做什么，花不花钱

探针**不发对话、不采样模型**。它只是把号池里每个账号自己的 `access_token` 拿去向三个
**账号侧只读接口**问几句话：

| 调用 | 拿什么 | 计费 |
|---|---|---|
| `GET /minimax-cloud/api/v1/signin/status` | 七天签到面板：今天能不能领、领多少、本周期还欠多少 | 免费 |
| `GET /minimax-cloud/api/v1/credit/details` | 有偿积分台账（买过 / 发过的包） | 免费 |
| `POST /matrix/api/v1/commerce/get_membership_info` | 真实余额、免费/付费拆分、计划名 | 免费（`POST` 但 body 是 `{}`，纯查询） |

**实测**（一个余额 399.99 的号，容器内直接跑）：

```
before          balance=399.99
after 10 sweeps balance=399.99      # 30 次上游调用，耗时 8.7s
delta = 0.0

对照：1 次真实对话 399.99 → 399.95  (−0.04)
      15 次探针    399.95 → 399.95  (0.00)
```

所以：**探针零积分消耗**，花积分的只有转发出去的对话 / 生图 / TTS / 音乐请求。
签到是**进账**（+400，第 4、7 天 +1000），不是开销。

跑一轮的代价只有上游请求数和几秒时间：

- `PROBE_AUTO=1` 时后台每 `PROBE_INTERVAL`（默认 300 秒）跑一轮，`0` 或 `PROBE_AUTO=0` 关掉自动；
- 一轮 = 账号数 × 3 个请求，4 并发。30 个号实测 **7.6 秒、0 个失败**，约 0.3 req/s；
- 结果进内存，**控制台页面不触发上游**：`/admin/overview` 读的是缓存快照，只有点「刷新探针」
  或 `POST /admin/probes/refresh` 才同步重跑一轮；
- 历史保留 288 个采样点（300 秒一轮 ≈ 24 小时），容量页的消耗速率就是这两点之间的差值。

**探针不碰账号状态机**：不 `park`、不计 `in_flight`、不改冷却。某个号查询失败只会让那一行
显示红色 `error`，**不会把号冷却掉**，业务请求照常可以用它。

一个已知限制：探针直接用号池里现成的 token，**不会主动续期**。access token 过期而还没被
业务请求触发刷新时，那一轮会报 `401`；发出一个正常请求、让 `token_manager` 续期后就恢复。

#### 两个「积分」不是一回事

| 接口 | 是什么 | 免费号的表现 |
|---|---|---|
| `GET /minimax-cloud/api/v1/credit/details` | **有偿积分台账**：买过 / 发过的包 | `total_count: 0`，没有 `details` 字段 —— 空账本，不是错误 |
| `POST /matrix/api/v1/commerce/get_membership_info` | **真实余额**：`op_credit_summary.total_remaining_amount`（免费 + 付费）、计划名、赠送 | 签到到账未花 = **400**；花完或没签 = **0** |

控制台那张「积分余额」卡片读的是**后者**，账号行的积分列也是。早期版本读台账、发现是空的就画 `—`，
看起来像坏了，其实是查错了表。

同一个响应里还有个 `total_remains_credit`，**恒为 0**（连手里握着 400 分的号也是 0），
早期按它显示就永远是空。真实可用额度只看 `op_credit_summary`。

**余额为 0 就是不能用**（2026-11-18 更正；此前这里写的是「免费额度按天另算，0 不影响继续跑」）。

| 证据（2026-11-18 快照） | 实测 |
|---|---|
| `get_membership_info` 的全部字段 | 只有 `op_credit_summary{total, purchased, free}`，**没有独立日额度字段** |
| 55 个 `credit = 0` 的号 | **全部** `1008 insufficient balance` |
| 8 个 `credit = 0.15–0.91` 的号 | 也全部 `402`——付不起最小的一单 |
| `max_tokens=8` 的最小探针 | `402` |

`op_credit_summary.free_remaining_amount` **就是**签到积分那一栏，没有第二个池子。响应里唯一带
`daily` 字样的字段是 `daily_login_gift_credit_remaining`，它表示「今天还能不能领签到」，不是
「还能花多少」。

免费号的全部进账只有签到（每天 400，第 4、7 天 1000，30 天有效），所以跑空之后：网关先停
2 小时复核、确认仍为 402 后停到下一个 00:10，**只有下一次签到真的到账（`claim_result=1`）才会
放回轮换**。

> 旧表述大概率来自上游迁移前的观测。`get_membership_info` 现在带 `is_migrated_to_op=true`，
> 积分已并入 op 账本——迁移前是否真有过独立日额度，**没有证据**，只能说现在没有。
> 这条影响排障判断：看到 `1008` 就直接判「没钱」，不要去等一个不存在的日额度。

容量页的消耗速率取「余额合计」两次采样之间的差值，**不按 token 折算**：不同模型单价不同，
折算会给出假精度。采样不足时它直接说「还测不出消耗速率」，而不是编一个数字。

---

## 三、接口

### 3.1 OpenAI 协议

```
POST /v1/chat/completions
GET  /v1/models
```

```bash
# 流式
curl -N http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-local" -H "Content-Type: application/json" \
  -d '{
    "model": "MiniMax-M3.1-Flash",
    "stream": true,
    "messages": [{"role": "user", "content": "数到 3"}]
  }'
```

OpenAI 官方 SDK（只改两个值）：

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="sk-local")
resp = client.chat.completions.create(
    model="MiniMax-M3",
    messages=[{"role": "user", "content": "用一句话解释 HTTP/2"}],
)
print(resp.choices[0].message.content)
```

工具调用：

```python
tools = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "查询城市天气",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    },
}]
resp = client.chat.completions.create(
    model="MiniMax-M3",
    messages=[{"role": "user", "content": "深圳天气怎么样？"}],
    tools=tools,
)
print(resp.choices[0].message.tool_calls[0].function)
# function(name='get_weather', arguments='{"city": "Shenzhen"}')
```

思考内容在 `choices[0].message.reasoning_content`，和正文分开，不会污染 `content`。

**`usage` 口径（流式与非流式一致）**：上游是 Anthropic 形状，输入被拆成三段，`prompt_tokens` 是三者之和：

| `usage` 字段 | 来源 | 说明 |
|---|---|---|
| `prompt_tokens` | `input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens` | OpenAI 的 `prompt_tokens` 是**总输入**，Anthropic 的 `input_tokens` 只是新增部分，两者不能直接等同 |
| `completion_tokens` | `output_tokens` | 含思考 token |
| `total_tokens` | 前两者相加 | |
| `prompt_tokens_details.cached_tokens` | `cache_read_input_tokens` | 缓存命中的那部分，按需打折 |

上游在流式 `message_start` 里把 `input_tokens` 置为 **0**（占位），真实值只出现在 `message_delta`。网关从后者补齐，因此流式请求的 `prompt_tokens` 不再为 0。

#### 工具历史自愈

客户端（尤其 agent CLI）在上下文压缩或工具中断后会留下不完整的历史。本通道的上游比 OpenAI 严格，**残缺的工具历史会被整段拒绝**，而不是忽略其中坏的那条：

| 实测形态（2026-12-01） | 上游响应 | 网关处置 |
|---|---|---|
| 孤儿结果：`tool` 找不到对应调用 | `400 tool result's tool id(x) not found` | 折叠成 `user("(tool returned: …)")`，放到工具块之外 |
| 未闭环调用：`tool_calls` 没有任何结果 | `400 tool call result does not follow tool call` | 从 `tool_calls` 移除，把调用事实写进 assistant 文本 |
| 一批调用只有部分结果 | `400 tool call and result not match` | **只保留有结果的那几个**，其余同上降级 |
| 调用缺 id / 同一 id 重复声明 | （投影后必然变成孤儿） | 降级为文本；不编造 id，编造的 id 配不上调用方的 `tool_call_id` |
| 单请求超过 9 个调用 | 未实测上限 | 从最早的开始折叠，保留最近的 |

不采用"补占位结果"：调用生成在 assistant 处，占位只能追加到消息末尾，会产出 `tool_use → user → tool_result`，上游照样拒绝。折叠成文本不丢语义，模型能准确复述。

实测**不**被上游强制、因此网关不做改动：首条消息是 assistant、`temperature > 1`、`stop_sequences` 含空串、`tool_result` 顺序、空的 `tool_result.content`。

工具定义无法投影时（如 `type: "custom"`）返回 `400`，不静默丢弃——丢掉工具会让模型缺少调用方以为已经给它的能力，故障会伪装成模型出错。

### 3.2 Anthropic 协议

```
POST /v1/messages
```

模型输出的 `thinking` 块原样保留，所以 Claude Code、Cline 这类客户端能直接看到思考过程。

### 思考开关在各模型上的真实行为

`thinking.type=disabled` 和 `reasoning_effort=none` 都是"关掉思考"的表达，但只有 `switchable`
的模型能真的关掉。`MiniMax-M3.1-Flash` 是 `forced_on`：上游对它回
`400 requires adaptive thinking (2013)`。网关**不会把这种请求变成 400**——它把 `thinking`
字段整个丢掉再发，实测这样能 200。

| 模型 | 能力 | 请求关闭时 | 实际结果 |
|---|---|---|---|
| `MiniMax-M3.1-Flash` | forced_on | 字段被丢弃 | 200；但模型仍可能自行思考，无法保证纯文本 |
| `MiniMax-M3` / `M2.5` / `M2.7` | switchable | 透传 `{"type":"disabled"}` | 200，只有 `text` 块 |

**注意**：forced_on 模型上"关闭思考"只是尽力而为。要确定拿到不带思考的输出，请换
`MiniMax-M3`。这一条是实测结论：同一形状的两次请求，M3.1-Flash 一次返回
`["thinking","text"]`、一次只返回 `["text"]`。

```bash
curl -s http://127.0.0.1:8080/v1/messages \
  -H "Authorization: Bearer sk-local" -H "Content-Type: application/json" \
  -d '{"model":"MiniMax-M3","max_tokens":256,"messages":[{"role":"user","content":"你好"}]}'
```

```python
from anthropic import Anthropic

client = Anthropic(base_url="http://127.0.0.1:8080", api_key="sk-local")
msg = client.messages.create(
    model="MiniMax-M3.1-Flash",
    max_tokens=256,
    messages=[{"role": "user", "content": "你好"}],
)
print(msg.content[0].text)
```

接入 Claude Code 之类的工具：

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8080
export ANTHROPIC_AUTH_TOKEN=sk-local
export ANTHROPIC_MODEL=MiniMax-M3
export ANTHROPIC_SMALL_FAST_MODEL=MiniMax-M3.1-Flash
```

### 3.3 运维端点

| 端点 | 说明 |
|---|---|
| `GET /` | 名称、端点清单、模型列表（不需要 key） |
| `GET /ui` | **内置控制台**（使用 / 运营 / 观测 / 配置 九页），单文件零依赖；需要 key（登录页种 cookie） |
| `POST /ui/login` | 控制台登录，`key=…` 表单；`GET /ui?key=…` 也能一次性登录 |
| `GET /healthz` | 200 = 有可用凭证；503 = 缺凭证；**需要 key**，仅容器本机 127.0.0.1 免鉴权 |
| `GET /v1/models` | 全部 13 个模型（8 对话 + 5 多模态，带 `type`）；`?include_media=0` 只要对话模型 |
| `GET /v1/models/meta` | 带上下文长度、能力标记、模态 |
| `GET /v1/media/models` | 多模态能力清单（参数范围、对应端点） |
| `POST /v1/messages/count_tokens` | 粗估 token 数（上游不开放 tokenizer） |

控制台自己的后端（全部要 key，语义见上一节）：

| 端点 | 说明 |
|---|---|
| `GET /admin/summary` | 导航栏轮询用的轻量快照：池状态、24h 用量、签到合计、异常列表 |
| `GET /admin/overview` | 账号池页：每号状态/计数 + 探针结果 + 异常 |
| `GET /admin/usage?hours=24` | 聚合：total / 时序 / 按模型 / 按账号（窗口含重启前的历史） |
| `GET /admin/logs?limit=200&offset=0&q=&outcome=` | 请求日志，倒序分页；返回 `total`（匹配总数）与 `source`（`sqlite` / `memory`） |
| `GET /admin/errors?hours=24&limit=8` | 失败按报错原文聚合：次数、首次/末次时间、状态码 |
| `GET /admin/diagnostics?lines=80` | 服务器自述：版本、运行时长、号池、落盘队列、最近失败、容器告警、判读提示 |
| `GET /admin/capacity?hours=24&days=7` | 容量预测、建议、补号测算、口径说明 |
| `GET /admin/config` | 生效配置，密钥脱敏 |
| `GET /admin/models` | 模型目录（含视频模型清单） |
| `GET /admin/probes?refresh=0` / `POST /admin/probes/refresh` | 签到面板 + 积分批次缓存 / 立刻重采 |
| `POST /admin/signin` | `{"label": "..."}` 签一个号，`{}` 签全部 |
| `POST /admin/accounts/disable` | `{"label": "...", "disabled": true}` 单号停/启用（不删文件） |
| `POST /admin/accounts/import` | `{"text": "邮箱 密码\n...", "mode": "password"}` 批量开通并进池（后台任务，一次一个）；密码不落盘。`mode: "cookie"` 时第二列改为浏览器 cookie，见二点五 |
| `GET /admin/accounts/import` | 当前 / 上次导入任务的分账号进度（控制台轮询这个） |

### 3.4 文生图（Ark / Seedream 协议）

```
POST /v1/images/generations
```

请求与响应都按火山方舟（Volcengine Ark）`POST /api/v3/images/generations` 的形状来：
**只改 `base_url` 和 key**，把 Seedream 客户端指过来就能跑。

```bash
curl -s http://127.0.0.1:8080/v1/images/generations \
  -H "Authorization: Bearer sk-local" -H "Content-Type: application/json" \
  -d '{
    "model": "minimax-h3-image",
    "prompt": "充满活力的特写编辑肖像，工作室灯光效果强烈",
    "size": "2K",
    "output_format": "png",
    "response_format": "url",
    "watermark": true
  }'
```

```json
{
  "model": "minimax-h3-image",
  "created": 1794452319,
  "data": [
    {
      "url": "https://agent-cdn.minimax.io/mcp/u576.../image_tool/output/1794452319_8d06712a.png",
      "output_format": "jpeg",
      "size": "2048x2048"
    }
  ],
  "usage": {
    "generated_images": 1,
    "output_tokens": 16384,
    "total_tokens": 16384
  }
}
```

#### 请求字段

| 字段 | 网关行为 |
|---|---|
| `model` | 只认 `minimax-h3-image` 及其别名（`minimax-image` / `image-01` / `h3-image` 等，大小写与下划线不敏感）；缺省即该值，响应回显规范名；**其它值 → `400 unknown image model`** |
| `prompt` | 必填；缺失或空白 → `400 prompt is required` |
| `image` | 支持 `string` 或 `string[]`，**一次可传多张**（实测 2 / 3 / 4 / 6 张均正常，`usage.input_images` 如实回显；10 张撞过单号 402，换号后带过）。各项可以是任意 http(s) URL、`data:image/...;base64,`、裸 base64，也认 `[{"image_url": {"url": …}}]` 这种 OpenAI 形状。**每一项都会先由网关读入并重新转存到通道 CDN**（≤600 KiB 走内联上传，更大的走签名直传），拿到自己 OSS 的 `cdn_url` 后再作为 `input_urls` 交给上游；单张上限 `MEDIA_MAX_BYTES`（10 MiB），超了回可读 400 |
| `size` | **唯一的几何入参**：档位 `1K` / `1.5K` / `2K` / `3K` / `4K`，或 `宽x高`。比例与档位都由它换算，换算见下。不收 `aspect_ratio` / `resolution`（那是上游参数，传了会被忽略并记一条日志） |
| `response_format` | `url`（默认）或 `b64_json`，都支持；其它值 → `400` |
| `sequential_image_generation` + `sequential_image_generation_options.max_images` | 支持：`auto` 时按 `max_images` 出图，范围 1–15 |
| `n` | OpenAI 兼容保留，1–15（优先级低于上面的 `max_images`） |

以下字段 Ark 客户端默认会带，**网关接受但忽略**（不报错），响应用实际值回答：

| 字段 | 忽略原因 |
|---|---|
| `output_format` | 工具固定产出 JPEG（扩展名与 `Content-Type` 都谎称 png），改不了 |
| `background` | 工具不支持生成透明通道；`transparent` 不会生效 |
| `watermark` | 上游固定写入 AIGC 水印 Exif，关不掉 |
| `stream` | 始终返回非流式 JSON |
| `layer_decomposition` / `layer_decomposition_options` | 工具没有图层拆分能力 |
| `optimize_prompt_options` | 提示词优化由上游内部决定 |
| `tools`（`web_search`） | 工具没有联网搜索入参 |
| `safety_identifier` | 通道没有该透传字段 |

#### `size` 怎么换算

上游只认「宽高比 + 面积档」两样东西：三个档（`1K` / `2K` / `4K`）和九个宽高比
（`21:9` `16:9` `3:2` `4:3` `1:1` `4:5` `3:4` `2:3` `9:16`）。网关对外只收一个 `size`，
在入口一次换算完，调用方不需要知道这两个参数存在：

| 传入 | 处理 |
|---|---|
| `1K` / `2K` / `4K` | 直接用，比例默认 `1:1` |
| `1.5K` | 落到 `2K`（面积更近） |
| `3K` | 落到 `4K`（面积更近） |
| `宽x高` | 先按比例吸附到最近的宽高比（9 种），再按面积选档：≤ `2×1024²`（2.1 MP）→ `1K`；≤ `2×2048²`（8.4 MP）→ `2K`；再大 → `4K` |
| `auto` / 不传 | `1:1 @ 1K` |
| 非法值 | `400 invalid size` |

**为什么只留一个 `size`**：上游其实同时收 `width`/`height` 和 `aspect_ratio`/`resolution`，
以前网关把后者也暴露给调用方，结果同一个请求能有两种答案——`size=1280x720` 旁边多一个
`aspect_ratio=1:1`，出来的就是方图。现在几何只有一个来源，多传的那两个字段会被忽略
（日志里记一条 `ignoring aspect_ratio/resolution`，方便发现残留的旧调用）。

**为什么不一比一透传 `宽x高`**（同一 prompt 实测，2026-11-13）：

| 上游入参 | 实际输出 |
|---|---|
| `width=1280, height=720`（不给比例/档位） | `1408×768` |
| `width=3840, height=2160` + `resolution=1K` + `aspect_ratio=1:1` | `1024×1024` ← 比例/档位**完胜**，WxH 被忽略 |
| `resolution=1K` + `aspect_ratio=16:9` | `1376×768` |
| `resolution=2K` + `aspect_ratio=16:9` | `2752×1536` |
| `resolution=4K` + `aspect_ratio=16:9` | `5504×3072` |

上游确实收 `width`/`height`，但只要有比例/档位它们就不起作用，单独用又会吸附到
它自己的预设尺寸。所以网关统一换算成「比例 + 档位」，同一诉求只有一个答案：
`size=1280x720` 恒等于 `16:9 @ 1K` → `1376×768`，而不是时好时坏的 1408×768。

注意 `3840×2160` 只有 8.29 MP，按面积落在 **2K**。要 4K 就写 `size=4K`，
别指望像素值等于档位。

**返回值才是真相**：`data[].size` 和 `data[].output_format` 由网关读取图片字节得出，不是照抄请求。

`usage.output_tokens` 按 Ark 的口径算：`sum(宽×高) / 256` 取整。

⚠️ **`data[].url` 的后缀是 `.png`、CDN 的 `Content-Type` 也是 `image/png`，但实际字节是 JPEG**
（`ff d8 ff e1`，带 AIGC 水印 Exif）。对比过：传不传 `output_file` 完全一样，不是文件名带偏的。
**按文件头判断格式**，响应里的 `output_format` 就是网关读文件头得到的答案。

**成本：一张 1K 图 = 115 credits**（实测某号 277.4 → 162.4）。4K 是 1K 的 17 倍面积，价格更高；
余额不够时上游直接回 `402`，文案里会出现 `plan balance has run out`。
**图片 / 视频 / 语音这类 MCP 工具的 402 是包在 HTTP 200 里的业务码**：以前它直接抛给调用方、
另外 29 个号闲置；现在与 HTTP 402 一样处理——停用该号的**媒体通道**、换下一个，整池都空才把 402
交给调用方。注意「停媒体」不等于「停号」：115 积分一张图，余额 40 的号照样能聊，只有画不了。
派图前还会按 `MEDIA_MIN_CREDITS`（默认 115）先跳过余额不够的号，省掉一次必然失败的往返。

#### 这里的「模型名」是什么

对外名字叫 **`minimax-h3-image`**，但它是网关自己起的名字——上游这条链路根本没有模型字段：

| 层 | 实际名字 |
|---|---|
| 网关对外（`/v1/models` 的 id、请求里的 `model`） | `minimax-h3-image` |
| 上游 MCP 工具 | `matrix_generate_image`（`endpoint: "image_synthesize"`） |
| 上游入参 | 只有 `prompt` / `input_files` / `input_urls` / `aspect_ratio` / `resolution` /（可选的 `width`/`height`），**没有 `model`** |

上游工具清单里 `matrix_generate_image` 的 `input_schema_json` 是 `additionalProperties: false`，
没有模型字段；出图返回也没有模型标识。所以名字是**网关发给自己客户的**，规则是：

- **认别名**：`minimax-h3-image`、`minimax-image`、`image-01`、`h3-image`、`minimax_h3_image`
  等（大小写、下划线、空格不敏感）都折叠成 `minimax-h3-image`，响应回显规范名；
- **未知名字直接 `400 unknown image model`**。这里以前是"传什么都忽略、原样回显"，
  结果客户以为自己换了个模型其实还是同一后端——这比报错更坑；
- `MiniMax-H3`（不带 `-image`）是**视频**模型，别混用；
- 画质与风格只能靠 `prompt` 和 `size` 控制（`size` 由网关换算成上游的比例 + 档位）。

### 3.5 文生视频 / 图生视频

视频是**异步**的：提交拿 `task_id`，再轮询。上游没有 OpenAI 式的视频协议，这里用 REST 风格自定义。

```bash
# 1) 提交
curl -s http://127.0.0.1:8080/v1/videos/generations \
  -H "Authorization: Bearer sk-local" -H "Content-Type: application/json" \
  -d '{"model":"MiniMax-Hailuo-2.3","prompt":"a cat walking on grass","duration":6,"resolution":"768P"}'
# → 202 {"id":"462436026450282","status":"submitted","model":"MiniMax-Hailuo-2.3", ...}

# 2) 轮询（model 必须和提交时一致）
curl -s "http://127.0.0.1:8080/v1/videos/generations/462436026450282?model=MiniMax-Hailuo-2.3" \
  -H "Authorization: Bearer sk-local"
# → {"status":"running", ...} → {"status":"succeeded","video_url":"https://..."}
```

| 模型 | 时长 | 分辨率 | 计费 | 特点 |
|---|---|---|---|---|
| `MiniMax-H3` | 4–15 秒（整数） | `768P` / `2K`（默认 2K） | 4 秒实测报价 **320 credits** | 质量最好，原生同步音频，支持首尾帧 + 多模态参考（图 1-9、视频 1-3、音频 1-3） |
| `MiniMax-H3-Max` | 5–15 秒（整数） | `480P` / `768P`（**不支持 2K**） | 5 秒 480P 实测报价 **250 credits** | H3 的高速版，约 20 秒出片 |
| `MiniMax-Hailuo-2.3` | 仅 `6` 或 `10` 秒 | `768P` / `1080P`（1080P 只支持 6 秒） | 走 legacy Token Plan 额度 | 只吃一张首帧图，打包账号实际能跑的就是这条（也是默认模型） |

H3 和 H3-Max **不吃 legacy Token Plan 额度**，只从 M Plan 周额度或账号积分扣；不够就回
`402 the remaining M Plan weekly limit and account credits cannot cover this MiniMax-H3 video generation ...
this task costs 250 credits`。

**免费号的签到积分大概率已经跑不了 H3。** `agent.minimax.io` 首页文案写明：「9 月 15 日前，签到积分和
付费积分均可用于生成 MiniMax H3 视频，此后**仅付费积分**支持。」按此说法，免费号手里那 400/天 的签到积分
不被 H3 接受，实际能跑的只剩吃 legacy 额度的 `MiniMax-Hailuo-2.3`（默认模型正是它）。

> **未实测**：手上没有带付费积分的号，且验证一次要花 320 积分，所以没做端到端确认；结论来自上游首页文案
> （2026-11-18 记录）。若日后免费号又能提交 H3，把这段改回「靠签到积分即可」。
> 判别方法：提交时若回 `402 … account credits cannot cover`（而不是 `cannot use this tool (503)`），
> 说明是积分不够而非无权限，两者别混。

请求字段：

| 字段 | 说明 |
|---|---|
| `prompt` | 必填，H3 / H3-Max ≤7000 字符，Hailuo-2.3 ≤3000 字符（H3 系还会驱动原生音轨） |
| `image` | 首帧图。**公网 URL 可直接用**（2026-11-25 实测：第三方 `https://cn.s3ai.cn/files/cat.png` 提交被接受、任务跑到 ready，与生图路径不同——视频上游会自己去下载），`data:` URI / 裸 base64 网关会先转存成 CDN 地址。Hailuo-2.3 只接受一张；H3 系可用 `reference_type: first_frame / last_frame` |
| `last_frame_image` | 尾帧图，**仅 H3 / H3-Max**，且必须先给首帧 |
| `reference_images` / `reference_videos` / `reference_audios` | **仅 H3**，公网 URL 数组（图 1-9、视频 1-3、音频 1-3，合计 ≤12），不能与首尾帧混用 |
| `ratio` | `21:9 16:9 4:3 1:1 3:4 9:16 adaptive`，**仅 H3 / H3-Max**；纯文本模式必须给具体比例，不接受 `adaptive` |
| `resolution` | H3：`768P` / `2K`（默认 2K）；H3-Max：`480P` / `768P`（默认 768P，**无 2K**）；Hailuo：默认 `768P`，`1080P` 仅 6 秒 |

#### 多账号池下的两个坑（网关已处理）

1. **视频权限是按账号给的**，不是按 API key。同一份代码、同一个模型，8 个号里
   只有 1 个能提交成功，其余返回
   `{"code":503,"message":"video generation is temporarily unavailable"}` ——
   这句 "temporarily unavailable" 会让人以为是上游故障，其实是**这个号没有视频能力**。
   网关遇到 `503` 会自动换下一个账号重试（生图 / TTS / 音乐同理，只有
   `query_video_generation` 的 503 才是真的"文件还没备好"，不换号）。
2. **异步任务属于提交它的那个账号**。用别的号去查，即使 `task_id` 完全正确也会回
   `404 task was not found or does not belong to the current caller`。
   网关在进程内记住 `task_id → 账号` 的映射，轮询时钉住原账号。

> 由此带来的限制：`task_id` 的归属只存在内存里，**重启网关后旧任务就查不了了**
> （会回 404 并在 `hint` 里说明）。要长期可查，得把映射落盘。

另外实测这条通道的视频**只渲染不交付**：状态会正常走到 `running` 然后变
`503 the video is ready but could not be prepared for delivery`，连查 5 分钟都拿不到
`video_url`。这不是网关问题，是上游没把文件备到可下载位置 —— 继续查同一个 `task_id`，
**不要重新提交**（会再扣一次 320 credits）。

### 3.6 语音合成 / 音乐

```bash
# 音色列表（332 个）
curl -s http://127.0.0.1:8080/v1/audio/voices -H "Authorization: Bearer sk-local"

# TTS，直接返回 mp3 字节流（OpenAI /v1/audio/speech 同样式）
curl -s http://127.0.0.1:8080/v1/audio/speech \
  -H "Authorization: Bearer sk-local" -H "Content-Type: application/json" \
  -d '{"input":"hello world","voice":"English_expressive_narrator","speed":1.0}' > out.mp3

# 音乐 / BGM（prompt 长度 10–300 字符）
curl -s http://127.0.0.1:8080/v1/music/generations \
  -H "Authorization: Bearer sk-local" -H "Content-Type: application/json" \
  -d '{"prompt":"upbeat lofi hip hop with warm piano, 90 bpm"}'
```

TTS 额外支持 `emotion`（`happy` / `sad` / `angry` / `fearful` / `disgusted` / `surprised` / `neutral`）、
`volume`、`pitch`。**只输出 mp3**：上游不提供其它容器格式，要 `wav` 请自行转码。

### 3.7 多模态的错误语义

上游把业务码塞在 HTTP 200 里，网关把它们翻成真正的 HTTP 状态。**对外只认 16 类 canonical**，
判定顺序是「阶段 → 体内状态 → 产物数量 → status/code/message」，不是只看状态行：

```json
{
  "error": {
    "message": "the prompt or image was rejected by the upstream content policy; changing timing will not help, the request itself must change",
    "type": "invalid_request_error",
    "code": 400,
    "canonical": "content_policy_violation",
    "request_id": "req_9f3c1a2b"
  }
}
```

- `code` / `type` / HTTP 状态**保持原样**，现有调用方不用改（内严外宽）。
- 新增 `canonical`：16 类语义码，用来判 `retry_after` / 是否值得重试。
- 新增 `request_id`：与容器日志里的 `[canonical]` 行对得上。
- `message` 改成模板，**不再透传上游原文** —— 上游那句话里带邮箱、套餐名和签名链接。

| 上游 `code` | 网关 HTTP | `canonical` | 含义 / 该做什么 |
|---|---|---|---|
| `402` | 402 | `insufficient_quota` | 这个号付不起这次生成；换号由网关自己完成，全池都不够时才交给你 |
| `503`（视频查询） | 503 + `status: succeeded` + `retryable: true` | `result_unavailable` | 任务已渲染完成但文件没备好；**继续轮询同一个 `task_id`，不要重新提交** |
| `503`（提交视频） | 503 | `permission_denied` | 这个号没有该工具的权限，网关会换号并停掉它的视频通道 |
| `404`（查询任务） | 404 | `task_not_found` | `task_id` 错或已过期，换号也没用 |
| `401` | 401 | `authentication_error` | token 失效，网关自动刷新一次 |
| `200` + `failed_items` 全是安全过滤 | **400** | `content_policy_violation` | 提示词或参考图被审核拒绝；**改请求本身**，重试必然再失败 |

**唯一改状态的是内容审核**：502 会告诉调用方「上游抽风，稍后重试」，而审核拒绝重试一万次也一样。
2026-11-26 线上一次拒绝由此被客户端重试 10 次、白打 20 次上游调用，就是这么来的。

内部动作由 `retry_policy()` 决定，与对外状态无关：

| canonical | 同号重试 | 换号 | 冷却 | 说明 |
|---|---|---|---|---|
| `content_policy_violation` / `invalid_request_error` / `invalid_image` | ❌ | ❌ | ❌ | 换号绕审核会让整个池被打上风控标记 |
| `insufficient_quota` | ❌ | ✅ | ✅ | 停到签到到账或 TTL |
| `generation_failed` | 仅重编码参考图后 1 次 | ✅ | 0 | 相同字节重发=二次计费；换掉元数据是另一份请求 |
| `result_unavailable` | ❌ | ❌ | 0 | 重下 ≠ 重生成 |
| `partial_success` | — | — | — | **不是错误**：给了几张是几张，按 200 返回 |

参考图重编码重试的准入条件从「HTTP 502」收紧到「`generation_failed` / `unknown_upstream_error`」：
审核、额度、传输 5xx 一律不再触发第二次生成。

视频任务的 `status` 取值：`submitted` / `queued` / `running` / `succeeded` / `failed` / `cancelled`。

> 分类器 `app/gateway_errors.py` + `app/error_map.json` 来自 `image-upstream-error-mapping` 技能，
> 本通道的规则块是 `minimax-mcp`：**以 `code` 为主判据**。探针实测该通道的
> `base_resp.status_code` 恒为 0（连 `{"code":404}` 的响应里也是 0），照抄官方 MiniMax 规则
> 会把每一次业务失败都判成成功。

### 3.8 对话里的图片：单张 ≤ 10 MiB

上游对**单张媒体**有硬上限 **10485760 字节（10 MiB）**，超了回业务码 `2013`
`media exceeds size limit: max 10485760 bytes`。这个上限**按传输字节算，不是按像素**——
一张 4000×3000 的 JPEG 存到 6 MB 没问题，同样的图存成无损 PNG 到 12 MB 就会被拒。

实测边界（2026-11-16，`POST /v1/chat/completions` 带一张图）：

| 单张大小 | 结果 |
|---|---|
| `10485760` 字节 | ✅ 200，模型正常描述图片 |
| `10485761` 字节 | ❌ 400 `media exceeds size limit: max 10485760 bytes (2013)` |
| 11 MB 但通过 CDN URL 传 | ❌ 同样 400 —— **URL 也躲不过**，上游会先把文件下下来再量 |

网关的处理分三种：

| 传入 | 网关行为 |
|---|---|
| 内联 data URI / `source.data`，≤ 10 MiB | 原样透传，一个字节都不动 |
| 内联，> 10 MiB | **自动重编码**：JPEG quality 从 90 逐级降到 42，仍不够就按 0.85 倍缩分辨率，直到塞进 10 MiB。日志记一条 `resized inline image 12.4 MiB -> 8.9 MiB (jpeg)`，请求不会失败 |
| URL，> 10 MiB | 不动（不下载就不知道多大，下载失败比让上游报错更糟），上游的 2013 会被翻成可执行文案（见下） |

两个入口都覆盖：`/v1/chat/completions` 的 `{"type":"image_url","image_url":{"url":"data:..."}}`
和 `/v1/messages` 的 `{"type":"image","source":{"type":"base64",...}}`。

关掉压缩（`MEDIA_COMPRESS=0`，运行配置里也能改）就变成明确拒绝，而不是把上游原文丢给调用方：

```json
{
  "error": {
    "message": "image #1 is 11.5 MiB (12018869 bytes); this channel accepts at most 10 MiB (10485760 bytes) per image — send a smaller image or turn on automatic resizing (MEDIA_COMPRESS=1)",
    "type": "invalid_request_error"
  }
}
```

URL 超限时（网关量不了）文案换成：

```json
{"error": {"message": "a media item in this request is larger than the channel allows (10 MiB per image, counted in bytes); send a smaller image and retry", "type": "upstream_error"}}
```

**压缩是有损的**：一张 12 MiB 的 PNG 会被转成 9 MiB 的 JPEG，细密的文字或线稿会有可见损失。
要求无损就自己先降到 10 MiB 以内再发，或者传一个 ≤ 10 MiB 的 CDN URL。

---

## 四、请求链路

```mermaid
flowchart LR
    C[客户端<br/>OpenAI / Anthropic SDK] -->|Bearer sk-local| G[minimax-code2api]
    G -->|Bearer &lt;OAuth token&gt;<br/>x-api-key: sk-xxx| U[agent.minimax.io<br/>/mavis/api/v1/llm/v1/messages]
    G -->|Bearer &lt;OAuth token&gt;<br/>UA: MiniMaxAgent| M[agent.minimax.io<br/>/mavis/api/v1/mcp/&lt;tool&gt;]
    M --> IMG[image_synthesize]
    M --> VID[submit / query_video_generation]
    M --> TTS[synthesize_speech / batch_text_to_music]
    G -.->|401 时刷新一次| O[account.minimax.io<br/>/oauth2/token]
    G -.->|可选出口| P[UPSTREAM_PROXY]
```

网关本身无状态：凭证只从环境变量 / `token.json` / 显式指定的 `MINIMAX_AUTH_FILE` 读，不落日志、不下发。

---

## 四点五、重试与运行时改配置

### 一次调用最多重试几次

**总尝试次数 = 1 + `RETRY_ATTEMPTS`（默认 3，即最多 4 次）**，两种重试方式合并在这个预算里：

| 上游结果 | 网关动作 |
|---|---|
| 5xx / 连接断开（status 0） | 换下一个号；**池里没有未试过的号时，同一个号退避重试**（0.25→0.5→1→2 秒封顶） |
| 429 / 402 / 403 | 冷却该号并换下一个。**402 只冷出错的那条通道**（图片 402 冷 `media`、视频 402 冷 `video`），**对话** 402 三条都冷（余额没了，图和视频也付不起）；401 / 429 三条都冷。402 在对话上首次 2 小时复核、连续第二次到次日重置，在媒体/视频上固定 900 秒；429 每次翻倍、封顶 10 分钟 |
| 401 | 先就地刷新 token 重试一次，仍失败再换号 |
| 400 `unknown model` / 额度类 400 | 换号；模型名是全局的，连续 3 个号都不认就当调用方写错，直接返回 |
| **其它 4xx（400 参数错、404 路径、422 校验）** | **不重试，原样返回** |
| 全池余额都低于生成成本 | 不空转：直接返回 `402`，日志写差多少积分（见「图片余额不够 ≠ 这个号废了」） |

单号池的意义就在第 1 行：池里只有一个号时没有「换号」可换，原来的实现等于 5xx 不重试；
现在会用同一个号退避重试，次数同样受 `RETRY_ATTEMPTS` 约束。

`RETRY_ATTEMPTS=0` 就是「一次都不重试」，排查上游抖动时很有用。

### 运行配置在线改（不用重建容器）

控制台「配置 → 运行配置」这 13 项可以直接改，保存后**下一条请求就生效**：

| 配置项 | 变量 | 说明 |
|---|---|---|
| 重试次数 | `RETRY_ATTEMPTS` | 0–50 |
| 媒体积分门槛 | `MEDIA_MIN_CREDITS` | 派生成任务前要求的最低积分（一张图按此值 × 张数）；0 = 不预筛 |
| 对话大图压缩 | `MEDIA_COMPRESS` | 内联图片超 10 MiB 时自动重编码，见 §3.8 |
| 上游超时 | `UPSTREAM_TIMEOUT` | 秒；改完会重建 httpx 连接池 |
| 默认 max_tokens | `DEFAULT_MAX_TOKENS` | 客户端没给时兜底 |
| 出站传输 | `UPSTREAM_TRANSPORT` | `auto` / `httpx` / `curl` |
| 号池扫描间隔 | `TOKEN_POOL_WATCH` | 0 = 关闭（仍可在线打开） |
| 探针自动刷新 / 间隔 | `PROBE_AUTO` / `PROBE_INTERVAL` | 开关每轮重读，不必重启 |
| 自动签到 / 间隔 | `SIGNIN_AUTO` / `SIGNIN_INTERVAL_HOURS` | 同上 |
| 历史保留天数 | `METRICS_RETENTION_DAYS` | |
| 展示下线模型 | `EXPOSE_RETIRED_MODELS` | `/v1/models` 是否列已下线型号 |

- 改的值写进 `/data/runtime.json`（`RUNTIME_CONFIG` 可改路径），**重建容器后仍在**；
- 优先级：`runtime.json` > `.env`。在面板点「重置」= 删掉这条覆盖，回到 `.env` 的值；
- 不可在线改的是那些已经烘进客户端或路由的项：`MINIMAX_REGION`、`MINIMAX_BASE_URL`、
  `UPSTREAM_PROXY`、`GATEWAY_API_KEY`、`GATEWAY_PORT`、`REQUEST_BODY_LIMIT`、`TOKEN_POOL`——
  改它们仍然要改 `.env` 并 `docker compose up -d`（面板会标「🔒」）。

命令行等价写法：

```bash
KEY=$GATEWAY_API_KEY
BASE=http://127.0.0.1:39600

# 看可改项与当前值（source=runtime 表示已被覆盖）
curl -s -H "Authorization: Bearer $KEY" "$BASE/admin/config" | jq '.editable'

# 改：重试 5 次、上游超时 900 秒
curl -s -X POST -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
  -d '{"retry_attempts":5,"request_timeout":900}' "$BASE/admin/config"

# 撤销某条覆盖，回到 .env
curl -s -X POST -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
  -d '{"retry_attempts":null}' "$BASE/admin/config"
```

---

## 五、环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `GATEWAY_API_KEY` | 空 | 调用方要带的 key，逗号分隔多个。**公网部署必须设** |
| `MINIMAX_REGION` | `en` | `en`（国际站）或 `cn`（国内站） |
| `UPSTREAM_PROXY` | 空 | 上游出口代理。**国内网络必须设**，见 DEPLOY.md 第一节 |
| `UPSTREAM_TRANSPORT` | `auto` | `auto` / `httpx` / `curl`。出口代理会重置 Python TLS 握手时用 `curl`；`auto` 下退回 curl 只维持 5 分钟，之后自动重试 httpx |
| `TOKEN_POOL` | 空 | **多账号池目录**，一个账号一个 json。设了就优先用它轮询 |
| `TOKEN_POOL_WATCH` | `10` | 号池目录扫描间隔（秒）。新账号自动进池，`0` 关闭热加载 |
| `PROVISION_CONCURRENCY` | `3` | 控制台「＋ 添加账号」同时开通几个号（登录接口会限流，别开大） |
| `SIGNIN_AUTO` | `1` | 有 `TOKEN_POOL` 时每次启动 + 每 6 小时自动签到领积分 |
| `SIGNIN_TIMEZONE` | `Asia/Shanghai` | 签到时区，必须是 IANA 名字，不能是 `480` 这种偏移 |
| `SIGNIN_INTERVAL_HOURS` | `6` | 自动签到的检查间隔（最小 10 分钟） |
| `METRICS_DB` | 空 | 请求历史落盘路径，空 = `/data/metrics.db`（容器内）；`off` = 只在内存 |
| `METRICS_RETENTION_DAYS` | `3` | 请求历史保留天数，超期在启动时和每 6 小时清一次 |
| `TZ` | `Asia/Shanghai` | 容器时区，只影响 `docker compose logs`；控制台时间按 `SIGNIN_TIMEZONE` |
| `MINIMAX_ACCESS_TOKEN` | 空 | 直接给一个 access token（约 12h 失效） |
| `MINIMAX_REFRESH_TOKEN` | 空 | 只给 refresh token，网关自己续期 |
| `TOKEN_STORE` | `/data/token.json` | 网关自己管理的 token 文件，会就地刷新 |
| `MINIMAX_AUTH_FILE` | **空** | 桌面端 `auth.json` 路径。**默认不填 = 不接管**：填了才会加载它，代价是这个号的桌面端会被踢下线（refresh token 单次使用）。写回按桌面端 schema 合并，不会破坏它的格式 |
| `MINIMAX_BASE_URL` | 按区域 | 上游 LLM 地址 |
| `MINIMAX_MCP_BASE` | 由 `MINIMAX_BASE_URL` 推导 | 上游多模态 MCP 代理地址，默认把 `/llm/v1` 换成 `/mcp` |
| `DEFAULT_MAX_TOKENS` | `8192` | 客户端没传 `max_tokens` 时用 |
| `RETRY_ATTEMPTS` | `3` | 一次调用最多重试几次。`0` = 只试一次；单位是「尝试」不是「账号」，详见第八节 |
| `MEDIA_COMPRESS` | `1` | 对话里的内联图片超过 10 MiB 时自动重编码为 JPEG（`0` = 直接拒绝并说明原因） |
| `MEDIA_MAX_BYTES` | `10485760` | 单张图片的字节上限，改小等于收紧、改大没有意义（上游就是 10 MiB） |
| `RUNTIME_CONFIG` | `/data/runtime.json` | 控制台改的运行配置存这里（容器内）；本地是 `data/runtime.json` |
| `UPSTREAM_TIMEOUT` | `600` | 上游超时（秒） |
| `REQUEST_BODY_LIMIT` | 64 MiB | 请求体上限 |
| `EXPOSE_RETIRED_MODELS` | `0` | 设为 1 时把已下线模型也列出来 |

---

## 六、常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `307` 后接 `401 invalid access token` | 出口 IP 被地理重定向到旧的 `agent.minimaxi.com`，重定向会丢掉 `Authorization` | 配 `UPSTREAM_PROXY` 走能直达 `agent.minimax.io` 的出口 |
| `{"code":401,"message":"token is required"}` | `x-api-key` 缺失（必须是占位符 `sk-xxx`） | 用本仓库，别手搓请求 |
| `404 ... no longer available (2069)` | 模型已下线（M2 / M2.1） | 换 M2.5 及以上 |
| `503` on `/healthz` | 没有可用凭证 | 用 `python -m app.login` 登录，或挂载 `auth.json` |
| 流式到一半断 | 反代缓冲或读超时 | nginx 关 `proxy_buffering`，`proxy_read_timeout` 拉长 |
| 生图 / TTS 返回 `402` | 账号额度耗尽，文案里会写 `plan balance has run out` | 桌面端充值；**重试无效**。生图真实成本：**一张 1K 图扣 115 credits**（实测 277.4 → 162.4），4K 更贵；控制台积分归零的号最先报这个 |
| 视频查询 `503` 但 `status: succeeded` | 任务渲染完成，服务端没备好文件交付 | 隔几分钟轮询同一 `task_id`；不要重新提交（会再扣一次） |
| 视频提交 `503 temporarily unavailable` | **该账号没有视频权限**，不是上游故障 | 仓库池里有别的号能提交就行，网关会自动换号；全池都没有就充 M Plan |
| 视频查询 `404 does not belong to the current caller` | 提交和查询用到了不同账号；或网关重启丢了映射 | 用同一个网关实例查；重启后再查只能重新提交 |
| 生图返回的 `.png` 打不开 / 格式不对 | 字节其实是 JPEG，只是名字和 Content-Type 写成了 png | 按文件头（`ff d8`）判断格式 |
| 视频提交 `402` + `this task costs N credits` | 余额不够这一单 | 充值，或换 `MiniMax-Hailuo-2.3`（比 H3 便宜） |
| 带参考图的生图回 `request failed`（无 err_code） | 参考图是上游解不了的容器格式（EXIF / ICC / 非基线 JPEG） | 网关会自动重编码后重试一次；仍失败就换一张图 |
| `image` 报 `input_urls could not be read or decoded` | 旧版本把参考图 URL 原样透传给上游，而上游只解析它自己 staged 的对象 | 升级到含 `get_upload_url` 直传的版本，网关会先把参考图转存再交上去；参考图本身也要能被网关下载到 |
| Credits 用完 | 这是账号额度，不是 API 配额 | 桌面端充值，或换官方开放平台 Key |
| SDK 报 `404` + `{"detail":"Not Found"}`，但 `curl` 同一条 URL 正常 | 环境里有 `HTTP_PROXY`，httpx 连 `127.0.0.1` 也走代理，请求行变成 `POST http://127.0.0.1:8099/v1/...`，框架把整串当路径 | 已内置中间件把它还原成 origin-form；旧版本请给客户端设 `NO_PROXY=127.0.0.1,localhost` |
| 池子里某个号一直不被使用 | 该号没有对应模型的权限，`400 unknown model` 后被自动跳过 | 正常，看 `/healthz` 的 `last_error` |
| 签到报 `1406010011 invalid timezone_id` | `SIGNIN_TIMEZONE` 写成了偏移量 | 改成 IANA 名字，如 `Asia/Shanghai` |
| 签到成功但仍 `402` | 积分 30 天有效、仅限 MiniMax Code，且一天只 400 | 多号分摊或充值；单号靠签到撑不住高并发 |
| 日志里 `ConnectError [WinError 10054]` / `SSL: UNEXPECTED_EOF_WHILE_READING` | 出口代理只放行 Windows schannel 指纹，拒绝 Python/OpenSSL 握手 | 保持 `UPSTREAM_TRANSPORT=auto`，会自动退回 curl（镜像已装 curl） |

---

## 七、测试

```bash
python tests/test_smoke.py          # 无网络，翻译层单元测试（103 项）+ 错误映射契约（56 项），CI 会跑
python tests/test_error_map.py      # 只跑错误映射契约，调试分类器时用

# 只读审计：上游文本出站 / 状态码塌陷 / 体内状态从不读 / 签名 URL 进日志
python ~/.workbuddy/skills/image-upstream-error-mapping/scripts/verify_offline.py .
python tests/test_media.py          # 无网络，多模态参数换算与错误映射
GATEWAY=http://127.0.0.1:8080 GATEWAY_KEY=sk-local \
  python tests/test_sdk_compat.py   # 需要真实凭证，跑官方 openai / anthropic SDK

# 多模态实测：默认只查免费的 models / voices
GATEWAY=http://127.0.0.1:8080 GATEWAY_KEY=sk-local \
  python tests/test_media_live.py
# 加上生图 / TTS / 音乐（会真实扣积分），视频另开（一次 320 credits 起）
MEDIA_LIVE=1 MEDIA_LIVE_VIDEO=1 GATEWAY=... GATEWAY_KEY=... \
  python tests/test_media_live.py
```

---

## 八、边界与风险

- **个人额度通道**，不是商业 API。并发高会撞账号限流，Credits 按量扣。
- **生图 / 视频 / TTS / 音乐各自计费**，和聊天额度是同一条 account credits 池（视频另可能走 M Plan 周额度）。
  一次 H3 4 秒视频实测报价 **320 credits**，比聊天贵得多。
- **生图的参考图由网关转存，视频的没有**。桌面端是先上传本地文件到 OSS 再把签名 URL 传给上游，网关的生图
  路径现在做同一件事：`image` 的每一项（公网 URL / `data:` URI / 裸 base64）先被读入 → ≤600 KiB 走
  `upload_to_cdn` 内联上传，更大的走 `get_upload_url` + PUT 签名直传（`put_url` 有效期 600s）→ 拿自己 OSS 的
  `cdn_url` 作为   `input_urls`。**裸透传行不通**：上游只解析它自己 staged 的对象，第三方 CDN 一律回
  `input_urls could not be read or decoded`。单张上限 `MEDIA_MAX_BYTES`（10 MiB）。
  参考图被上游拒绝时（一律回 `request failed`、不带 err_code），网关会**去掉元数据重编码后重试一次**：实测一张
  1024×1024 JPEG 本地解码完全正常却被拒，同样的像素重编码成基线 JPEG 就通过——失败的是容器（EXIF / ICC /
  非基线 profile），不是画面。转存后的对象是**公网可读**的，与账号无关。
  视频的 `first_frame_image` / `reference_images` 走 `video_submit`，**没有转存环节**，仍然是上游能直接读的 URL。
- **生图/视频结果是 CDN 链接**，不是网关切下来存的字节。链接会过期（H3 签名 URL 约 9 小时），
  需要长期保存请自己转存。
- **非官方接口**，MiniMax 改协议就可能失效。好消息是出错会明确报错，不会静默降级。
- **凭证即账号**：`auth.json` / `token.json` 泄露等于账号被别人用。不要提交进 git。
- 本项目只做协议转换与凭证管理，**不绕过任何计费**。

## License

MIT
