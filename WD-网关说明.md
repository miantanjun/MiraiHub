# MiraiHub WD 版 · 网关说明（源码运行版）

> 这份文件是给"接手的 AI / 人"看的。读完这一份就能跑起来、看懂请求怎么走、遇到报错知道往哪查。
> 版本：**MiraiHub 1.2.1（WorkDaddy 定制版）**，桌面/源码双形态，同一套 Python 代码。

---

## 1. 这是什么

一个**多账号反向代理网关**：把多个上游平台的账号（WorkBuddy、星驰、Loomy、Qoder、Trae……共 17 个平台）
聚合成一套 OpenAI / Anthropic 兼容接口，对客户端只暴露一个 `base_url` + 一个 `API Key`。

```
客户端(Codex / CC Switch / Claude Code / dsh)
        │  OpenAI 或 Anthropic 协议
        ▼
   ┌─────────────────────────────────────┐
   │ dispatch 中间件  ← 按 model 选平台   │  admin/platform/dispatch.py
   ├─────────────────────────────────────┤
   │ 平台网关 (xingchi / workbuddy / …)   │  admin/platform/<平台>/gateway.py
   ├─────────────────────────────────────┤
   │ 号池：选号 / 粘性 / 在途 / 冷却      │  admin/platform/shared.py
   └─────────────────────────────────────┘
        │
        ▼
   上游账号（每个号一份凭证，存 data/miraihub.db 的 accounts 表）
```

对外端口：`http://127.0.0.1:7863`
- `/v1/chat/completions`、`/v1/messages`、`/v1/responses` —— 三个协议入口
- `/v1/models` —— 聚合模型清单（带 `?detail=1` 才有能力/倍率）
- `/healthz` —— 只有 4 个键：`{healthy, total, service, realm_servable}`
- `/admin/` —— 网页后台（已内置构建好的前端，无需 npm）

---

## 2. 三分钟跑起来

前提：Windows + **Python 3.11+**（3.13 实测可用）。

```bat
:: 1) 双击 SETUP.cmd —— 建 .venv、装依赖、生成 .env（会打印后台密码，记下来）
:: 2) 双击 START.cmd —— 起服务并自动打开 http://127.0.0.1:7863/admin/
```

首次进后台：用户名 `admin`，密码在 `SETUP.cmd` 那次输出里（也在 `.env` 的 `ADMIN_PASSWORD`）。

要沿用家里那份旧数据，把旧的 `data\miraihub.db` 覆盖到本目录 `data\` 下即可，
账号 / Key / 统计全在里面，不用重新导入。

手动起停（等价于 START.cmd）：

```bat
.venv\Scripts\python.exe main.py --host 127.0.0.1 --port 7863
.venv\Scripts\python.exe main.py --status            :: 看实例状态
.venv\Scripts\python.exe main.py --restart --port 7863 --wait-timeout 150
```

> ⚠️ 重启卡在 `正在退出` 超过 150s：说明某个 worker 不响应停止信号。
> 此时直接按 PID 杀掉那个 worker（`Stop-Process -Id <pid> -Force`），
> 不要用 `main.py --stop`，owner 会自动拉起新一代。

---

## 3. 目录速查

| 路径 | 作用 |
|---|---|
| `main.py` | 启动入口（uvicorn + owner/worker 生命周期） |
| `admin/platform/dispatch.py` | **热路径总闸**：预读 body → 取 model → 选平台 → 转发 |
| `admin/platform/<平台>/gateway.py` | 各平台协议适配（星驰、workbuddy、loomy…） |
| `admin/platform/shared.py` | 号池：选号、会话粘性、在途租约、冷却、记账 |
| `admin/routers/proxy.py` | `/v1/chat/completions`、`/v1/responses`、`/v1/messages` 主实现 |
| `admin/routers/*.py` | 后台 API（账号、模型、Key、统计、日志） |
| `admin/ui/dist/` | 已构建的前端（改前端才需要 `admin/ui` 里跑 npm） |
| `admin/platform/xingchi/services/history.py` | 星驰历史折叠（缓存命中的关键） |
| `data/miraihub.db` | SQLite：账号、Key、模型配置、用量 |
| `logs/admin.log` | **主日志**，排障第一现场 |
| `.env` | 全部配置项（源码模式会加载；EXE 桌面模式不加载 `.env`） |

---

## 4. 关键配置（`.env`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `ADMIN_DATABASE_URL` | 见 `.env` | SQLite 用 `sqlite:///./data/miraihub.db` |
| `ADMIN_POOL_MAX_IN_FLIGHT` | `3` | **单号并发上限**，号池背压靠它。号少就调大，但上游会 429 |
| `ADMIN_SESSION_STICKY` | `1` | 会话粘性：同一会话固定同一号（前缀缓存不碎） |
| `ADMIN_SESSION_STICKY_TTL` | `7200` | 粘性保留时长（秒） |
| `ADMIN_GATEWAY_QUEUE_TIMEOUT` | `90` | 号池排队上限，超时 → `429 pool_saturated` |
| `ADMIN_GATEWAY_REQUEST_TIMEOUT` | `300` | 单次上游请求总超时（秒） |
| `MIRAIHUB_DISPATCH_PEEK_MAX_BYTES` | `33554432` | 预读上限（32MiB）。**超过只读前缀**，见 §5 |

改完 `.env` 必须重启（网关只在启动时读）。

---

## 5. 请求是怎么走的（重点）

`dispatch.py` 的中间件对每个带 body 的请求依次做：

1. **预读 body**（`_should_peek` / `_read_body` / `_read_prefix`）
   - `Content-Length ≤ 32MiB` → 整段预读，缓存到 `scope["_wb_body"]`
   - `Content-Length > 32MiB` → **只读前 512KB 前缀**（`_PEEK_PREFIX_BYTES`），
     剩余 body 边读边转发；此时 `_wb_body` 不写，也**不做 body 改写**
   - 无 `Content-Length`（chunked）→ 边读边判，超 32MiB 回 `413 body_too_large`
2. **取模型名**（`_model_of_body`：只扫前 8KB 正则，找不到才整段 `json.loads`）
3. **选平台**：模型名后缀 → 平台目录反查 → `scope["_wb_requested_model"]`
4. **改写 body**：把可读名换成目标平台认的上游 id（字节级拼接，不做 `loads/dumps`）
5. **进平台网关** → 平台网关自己做号池选号、折叠、转发、计费

> **历史坑（2026-12-12 已修）**：超 32MiB 原来直接放弃预读 → 拿不到 model →
> 落到默认平台 `workbuddy` → 它的白名单里没有别的平台模型 →
> `400 模型 'gpt-6.1-sol' 不存在或已被禁用`（0.2s 拒，根本没发上游）。
> 现在超限走前缀预读，34MB 带图请求实测 200。

### 平台选择优先级

1. 显式选择器（`X-Platform` 头 / Key 绑定平台）
2. 模型名后缀（`deepseek-v4.1-flash-workbuddy`）
3. 模型归属唯一 → 直接用（`gpt-6.1-sol` 只属于 `xingchi`）
4. 多平台都有 → 按 `gateway_router` 的策略 + 24h 健康度排序

---

## 6. 错误码字典（照着查）

| HTTP | code / 文案 | 真正原因 | 怎么处理 |
|---|---|---|---|
| 400 | `模型 'X' 不存在或已被禁用` | dispatch 没拿到 model（超限/客户端把 model 放太靠后），或落到默认平台后白名单拒绝 | 先看 `logs/admin.log` 的 `dispatch 收到 ... model=` 是不是空；empty ⇒ body 结构问题 |
| 400 | `模型 'X' 不在该 API Key 绑定的分组内` | Key 绑了分组，组内没这个模型 | 后台 Key 分组去掉或加模型 |
| 404 | `model_not_found`（带 `available_platforms`） | 没有任何平台登记这个模型名 | 对照 `/v1/models?detail=1` |
| 413 | `body_too_large` | chunked 请求超预读上限 | 客户端 `compact` 或提高 `MIRAIHUB_DISPATCH_PEEK_MAX_BYTES` |
| 429 | `pool_saturated` | **号都在，但在途占满**，排队等到超时 | 客户端等 2–5s 重试；或加号；或调大 `ADMIN_POOL_MAX_IN_FLIGHT` |
| 503 | `no_account` | 真的没号（余额/状态/冷却都不满足） | 去后台看账号状态 |
| 502 | `exhausted`（星驰） | **上游自己**号池空，不是我们的问题 | 换号无意义，等上游恢复 |
| 401 | HTML 页面 | 上游边缘层（openresty/APISIX）拦了，非 JSON 信封 | 属于出口 IP / 风控问题 |
| 400 | `session_turn_limit_exceeded` / `…100 轮…` | 上游会话轮次上限 | 网关会 `history.tighten()` 自动收紧后重试一次；还失败就新开会话 |

**`429 pool_saturated` 与"折叠 100/105 轮"没有关系**：
`pool_saturated` 只有一处产生点 —— `_select_account_with_wait()` 里 `sat_box['hit']` 为真
（号池排队超时）。折叠计数（`100` / `105` 轮）走的是 `history.tighten()`，
它只重写请求体并重发一次，报的是 400，不产生 429。

---

## 7. 排障速查

```bat
:: 活着吗
curl http://127.0.0.1:7863/healthz

:: 模型清单（带 detail 才有倍率/能力）
curl "http://127.0.0.1:7863/v1/models?detail=1" -H "Authorization: Bearer <API_KEY>"

:: 真跑一次（Responses）
curl -X POST http://127.0.0.1:7863/v1/responses ^
  -H "Authorization: Bearer <API_KEY>" -H "Content-Type: application/json" ^
  -d "{\"model\":\"gpt-6.1-sol\",\"input\":[{\"role\":\"user\",\"content\":[{\"type\":\"input_text\",\"text\":\"只回复OK\"}]}],\"max_output_tokens\":32}"
```

日志里最有用的三行：

```bat
findstr /C:"dispatch 收到" logs\admin.log
findstr /C:"按模型归属选平台" logs\admin.log
findstr /C:"上游失败" logs\admin.log
```

- `dispatch 收到 ... model=''` → body 里取不到模型（结构或体积问题）
- `按模型归属选平台：X -> Y` → 路由到了哪个平台
- `上游失败 | status=... code=... kind=...` → 上游原始错误分类

`logs/admin.log` 会一直长（无轮转），排查时用 `tail -c 4000000` 只看尾部。

---

## 8. 本版相对官方上游改了什么

| 模块 | 改动 |
|---|---|
| `dispatch.py` | 1.2.0 热路径重写：body 改写走字节拼接（7.6MB 34ms→2.5ms）；模型目录后台刷新 + 代次缓存；**超 32MiB 改前缀预读**（本次） |
| `db.py` | 三方合并：上游三连接池（scheduler 3+2 / stats 2 / 主池 8+8）+ 本地 SQLite 调参 |
| `xingchi/` | **精简自研重写**（约 1650 行，上游 3500 行）：去掉 `fit_context` / `compaction` / `stateful`；Responses 直通；折叠五个坑全修；探活短路；会话粘性；`balance_remain=-1` 视为"未知"而非"耗尽" |
| `auth_locks.py` | 新增：64 片按 uid 分片，防同一 refresh token 并发刷新撞 `12153` 失效 |
| `history_repair.py` | 新增：把被塞进 `encrypted_content` 的纯文本还原成 `input_text`（幂等） |
| 其他 | `capacity_queue` / `model_alias` / `request_payload` / `credit_journal` / `ratelimit` 吸纳上游；去掉了 WorkDaddy 上游更新链路 |

---

## 9. 已知待办 / 别踩

1. **折叠策略**（`xingchi/services/history.py` 的 `_fold`）仍是"按预算重折"，
   前缀一变缓存就掉。终极解法是"冻结分块"，工时较大，未做。
2. **`data/miraihub.db` 不要提交到 git**（含凭证）。桌面包里已排除。
3. EXE 桌面模式（`WORKBUDDY_DESKTOP=1`）**不读 `.env`**，改配置要用系统环境变量。
   源码模式（本目录）读 `.env`，这是源码版最大的好处。
4. 别对 `pythonw.exe` 用 `taskkill /IM`，会连带杀掉同名的其它 Python 服务。
5. 后台"有新版本"提示**不要点升级**，会拉官方原版覆盖定制补丁。

---

## 10. 家里最小验收清单

```bat
SETUP.cmd                      :: 一次
START.cmd                      :: 每次
:: 后台 http://127.0.0.1:7863/admin/ 能登录
:: 账号页能看到旧库里的星驰号
:: 模型页有 gpt-6.1-sol
:: 发一条 /v1/responses 能出字
```

四项都过，就可以把 CC Switch / Codex 指到 `http://127.0.0.1:7863/v1`，模型名 `gpt-6.1-sol`。
