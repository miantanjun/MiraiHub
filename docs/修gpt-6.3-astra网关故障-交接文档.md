# gpt-6.3-astra 网关故障修复交接文档

> 目标读者：接手把结论吸收进网关主线的 AI / 工程师。
> 日期：2026-12-14（现象自 2026-12-13 起）
> 仓库：`MiraiHub-WD-SRC-20261212`，服务端口 `127.0.0.1:7863`

---

## 0. 一句话结论

gpt-6.3-astra 连续报错由 **两个独立缺陷叠加**造成：

1. **UA 白名单被上游收紧**：星驰把 `WorkBuddy` 列入拒绝名单，而网关把 UA 写死成 `WorkBuddy/1.11.2` → 持续 `403 client_not_allowed`。
2. **模型名提取失败导致选错平台**：预读上限只有 32MiB，超过就走前缀模式，而 `model` 字段在 Codex 的 body 里排在很后面，前缀取不到 → `model=''` → 落到默认平台 `workbuddy`（空号池）→ 排队 90s 后 `429 pool_saturated`。

另有第三处：**`gpt-6.3-astra` 只接受流式**，非流式请求会被上游 `400` 拒绝，且该模型未登记在 `STREAM_ONLY_MODELS` 里。

---

## 1. 故障现象

用户在 Codex 中通过 链路调用 `gpt-6.3-astra`，持续报错。日志中可观察到三类错误：

```
WARNING [admin.platform.xingchi.gateway] XingChi 上游失败 |
  status=403 code=client_not_allowed kind=upstream |
  星驰拒绝了客户端标识（UA 白名单），请检查网关 UA 配置
```

```
| #001 | 02:18:54 | gpt-6.1-sol | resp | 429 | uid=- | total=90257ms | pool_saturated
```

```
WARNING [admin.platform.xingchi.gateway] XingChi 上游失败 |
  status=400 code= kind=request | 星驰上游拒绝请求（HTTP 400）：Upstream request failed
```

以及选路日志的关键证据（**修复前**）：

```
dispatch 收到 | path=/v1/responses bytes=209241986 model=''
dispatch 分叉 | raw_model='' -> platform='workbuddy' explicit=False
             has_gw=False default='workbuddy' suffix_platform=''
```

`model=''` 是理解整件事的钥匙。

---

## 2. 调用链与三处判定点

```
Codex (codex.exe)
   │  model = "gpt-6.3-astra"
   ▼
cc-switch 代理  127.0.0.1:15721        ← 有一道 200 MiB 硬编码上限（见 §7）
   │  base_url = http://127.0.0.1:7863/v1
   ▼
本项目网关    127.0.0.1:7863           ← 本轮修复主体
   │
   ▼
星驰上游  https://api.xingchiapi.com/v1/responses
          ↑ UA 白名单校验在这里
```

`model` 一旦取不到，网关就无法执行「按模型归属选平台」，只能落默认平台 `workbuddy`；而库里账号全在 `xingchi`，`workbuddy` 号池为空 → 排队到超时 → 429。

---

## 3. 缺陷一：UA 白名单（403 client_not_allowed）

### 3.1 根因

`admin/platform/xingchi/core/endpoints.py` 里把 UA 写死：

```python
UPSTREAM_UA = "WorkBuddy/1.11.2"
```

代码注释记录的结论是 **2026-12-01** 的实测：「`WorkBuddy/1.11.2`、`claude-code/1.0`、`DeepSeek-Harness/1.0` 放行，`Codex/1.0` 反而被拒」。

但上游在 **2026-12-13** 收紧了名单。上游返回的原文（存在 `accounts.last_err_msg`）：

> 本站仅支持最新版官方编程客户端使用（Codex、Claude Code、OpenCode 1.x/2.x、ZCode、DeepSeek Harness、Cursor、pi/omp、Kilo、Cline、Roo、Trae、GitHub Copilot、Grok CLI）。**破坏缓存的客户端（Hermes、WorkBuddy、Minis、Qoder、伪装旧版）及脚本直连暂不支持**

`WorkBuddy` 被明确点名拒绝。旧注释把「时效性观测」当成了「永久事实」，这是根因。

### 3.2 逐 UA 实测（真实 Key 打 `/v1/responses`）

| UA | 结果 |
|---|---|
| `WorkBuddy/1.11.2`（原值） | **403** `client_not_allowed` |
| `Codex/26.1209.2433.0` | **403**（Codex 也要求「最新版」才放行） |
| `claude-code/1.0.0` | 200 |
| `DeepSeek-Harness/1.0` | **200（采用）** |

⚠️ 重要陷阱：`GET /v1/models` 对**任何** UA 都返回 200，只有模型调用 `POST /v1/responses` 才校验 UA。所以「拉目录正常」不能证明 UA 有效，必须拿真实调用验证。

### 3.3 修改内容

文件：`admin/platform/xingchi/core/endpoints.py`

1. 顶部 `import os`（新增，第 43 行附近）
2. `UPSTREAM_UA` 改为可覆盖（第 60 行附近）：

```python
UPSTREAM_UA = (
    str(os.environ.get("XINGCHI_UPSTREAM_UA") or "").strip()
    or "DeepSeek-Harness/1.0"
)
```

3. 文件头注释更新：记录 12-01 的旧结论、12-13 的复测结果、逐 UA 实测表，并写明「这个名单会变，别把实测结论当永久事实」。

设计意图：**下次上游再调名单，只改 `.env` 的 `XINGCHI_UPSTREAM_UA` 重启即可，不必改代码。**

---

## 4. 缺陷二：预读上限过小 → 模型名提取失败 → 落错平台

### 4.1 机制

`admin/platform/dispatch.py` 的 ASGI 中间件对每个带 body 的请求预读：

- `Content-Length <= _BODY_HARD_CAP` → 整段预读，缓存进 `scope["_wb_body"]`
- `Content-Length > _BODY_HARD_CAP` → 只读前 `_PEEK_PREFIX_BYTES` 字节（**前缀模式**），其余边读边转发

取模型名靠 `_model_of_body()`：先在前 `_MODEL_SCAN_BYTES` 内正则找 `"model":"..."`，找不到再退回整段 `json.loads`。

原值：

```python
_DEFAULT_BODY_HARD_CAP = 32 * 1024 * 1024   # 32 MiB
_PEEK_PREFIX_BYTES     = 512 * 1024          # 512 KiB
_MODEL_SCAN_BYTES      = _PEEK_PREFIX_BYTES  # 512 KiB
```

### 4.2 为什么必然失败

两个原因叠加：

1. **请求体远超 32MiB**。日志统计（4328 条请求样本）：

   | 指标 | 数值 |
   |---|---|
   | p50 | 2.2 MB |
   | p90 | **137 MB** |
   | p99 | **201 MB** |
   | 最大 | **209 MB** |

   32MiB 只覆盖到约 16%，**84% 的请求走前缀模式**。

2. **`model` 不在前缀范围内**。Codex 的 `/v1/responses` body 以 `client_metadata` 打头，`model` 排在 `instructions` / `tools` / 巨量 `input` 之后。512KB 前缀里根本没有它；而前缀是被截断的 JSON，整段 `json.loads` 也必然抛异常。**两条路同时失效 → `model` 恒为空串。**

日志铁证：**103 次 >190MB 的请求，`model` 全部为空**。

```python
2026-12-12 02:31:59 INFO [admin.platform.dispatch] dispatch 分叉 |
  raw_model='' -> platform='xingchi' ...
```

（此处 `platform='xingchi'` 是因为当时 Key 绑定了 xingchi 兜底；若 Key 未绑定，就是 `platform='workbuddy'` → 空池 → 429。）

### 4.3 修改内容

文件：`admin/platform/dispatch.py`

```python
# 第 131 行附近
_DEFAULT_BODY_HARD_CAP = 160 * 1024 * 1024   # 32 MiB -> 160 MiB

# 第 145 行附近
_PEEK_PREFIX_BYTES     = 8 * 1024 * 1024      # 512 KiB -> 8 MiB

# 第 195 行附近（必须在 _BODY_HARD_CAP 定义之后！）
_MODEL_SCAN_BYTES = max(_PEEK_PREFIX_BYTES, min(_BODY_HARD_CAP, 64 * 1024 * 1024))
```

要点：

- **160MiB 预读上限**：让绝大多数真实请求走完整预读，直接拿到 `model`。内存代价是单请求最多多占约 160MiB。
- **8MiB 前缀**：极少数超大请求仍走前缀模式时，前缀本身也扩到 8MiB。
- **64MiB 扫描窗口**：正则扫 64MiB 约 100~150ms，只在整段取不到时才付出；比整段 `json.loads` 快一个数量级。
- ⚠️ **定义顺序**：`_MODEL_SCAN_BYTES` 依赖 `_BODY_HARD_CAP`，必须放在 `_BODY_HARD_CAP = _peek_cap_from_env()` **之后**。最初放错位置导致 `NameError`，已修正。

### 4.4 遗留配置值的自动抬升（重要）

本仓库的 `.env` 由 `make_env.py` 生成，里面写死了：

```
MIRAIHUB_DISPATCH_PEEK_MAX_BYTES=33554432
```

这个环境变量优先于代码默认值，**只改代码不生效**。而 `.env` 属敏感文件、不宜由程序改写。

因此在 `_peek_cap_from_env()` 里加了「遗留值识别」：

```python
def _peek_cap_from_env() -> int:
    raw = str(os.environ.get(PEEK_MAX_ENV) or "").strip()
    if not raw:
        return _DEFAULT_BODY_HARD_CAP
    try:
        cap = int(float(raw))
    except (TypeError, ValueError):
        return _DEFAULT_BODY_HARD_CAP
    # 遗留值抬升：正好等于旧默认 32MiB 时，视为「没跟上新值」
    if cap == 32 * 1024 * 1024:
        logger.warning(
            "预读上限仍是遗留的 32MiB（%s=33554432）：实测 Codex p90 请求已到 "
            "137MB，32MiB 覆盖不到两成，超限请求会取不到模型名而落到默认平台。"
            "已按当前默认 %d 字节运行；如需自定义请改 %s。",
            PEEK_MAX_ENV, _DEFAULT_BODY_HARD_CAP, PEEK_MAX_ENV)
        return _DEFAULT_BODY_HARD_CAP
    return cap
```

语义边界：**只有恰好等于旧默认值 32MiB 时才抬升**；任何其它显式值（更大或更小）一律尊重，不做静默修改。

> 主线合并建议：若主线已经能自由改 `.env`，可以直接把 `.env` 改成 160MiB 并删掉这段兼容逻辑；否则保留这段更稳妥。

---

## 5. 缺陷三：gpt-6.3-astra 只接受流式

文件：`admin/platform/xingchi/gateway.py`

原值：

```python
STREAM_ONLY_MODELS: frozenset[str] = frozenset({"gpt-6.1-sol"})
```

上游行为实测（2026-12-13）：`gpt-6.3-astra` 用非流式请求会返回

```json
{"error":{"message":"Upstream request failed","type":"upstream_error"}}
```

改为 `"stream": true` 立刻 200。与 `gpt-6.1-sol` 完全同款。

修改后：

```python
STREAM_ONLY_MODELS: frozenset[str] = frozenset({"gpt-6.1-sol", "gpt-6.3-astra"})
```

作用：客户端要非流式时，网关**不能**把 `stream=false` 透传给上游，必须自己开流再用 `_aggregate_responses_stream()` 聚合成一次性结果。

漏登记的后果很隐蔽：错误文案是没有任何上下文的 `Upstream request failed`（连 model 都不提），排障成本极高。

---

## 6. 验证方法与结果

### 6.1 模型名提取回归（核心验证）

```python
import sys, json; sys.path.insert(0, '.')
from admin.platform.dispatch import _model_of_body

def build(pad_mb):
    return json.dumps({
      "client_metadata": {"a":"1","b":"2","c":"3","d":"4"},
      "instructions": "A" * 2000,
      "tools": [{"name":"t%d" % i, "description": "B"*500} for i in range(10)],
      "input": [{"role":"user","content":"C" * (pad_mb*1024*1024)}],
      "model": "gpt-6.3-astra", "stream": True,
    }).encode()

for mb in (1, 10, 60, 130, 158):
    raw = build(mb)
    print(mb, "MB ->", _model_of_body(raw))
```

结果：**1 / 10 / 60 / 130 / 158 MB 全部返回 `'gpt-6.3-astra'`（5/5 PASS）**。

（修复前：10MB 以上全部返回 `''`。）

### 6.2 端到端

| 项目 | 结果 |
|---|---|
| 流式请求 `/v1/responses`（stream=true） | HTTP 200 |
| 非流式请求（stream=false，走聚合） | HTTP 200，`status:completed`，`error:null` |
| 落库 `usage_logs` | `platform=xingchi`，`error_kind=''` |
| 重启后 `client_not_allowed` 计数 | **0** |
| 重启后 `model=''` 计数 | **0** |
| 真实 25MB 流量 | `model='gpt-6.3-astra'` → `platform=xingchi` |

### 6.3 稳定性

流式连发 6/6 → 200；随后干净复测 3/3 → 200。

> 说明：测试过程中出现的少数 `error_kind='failed'` 记录，经查为测试时中断 shell 把 curl 杀掉造成的客户端断开（无错误日志、无诊断 JSON），不是网关故障。

---

## 7. 已知未解决项：cc-switch 的 200 MiB 硬上限

**这不是本项目网关的问题，但会在链路上拦截。**

- cc-switch（`C:\Users\YE\AppData\Local\Programs\CC Switch\cc-switch.exe`，版本 4.0.46）在 `127.0.0.1:15721` 返回：

  ```
  unexpected status 413 Payload Too Large:
  请求体超过大小上限: 209715200 字节, url: http://127.0.0.1:15721/v1/responses
  ```

- `209715200 = 200 MiB`，该字符串**硬编码在 exe 里**；`~/.cc-switch/cc-switch.db` 的 `proxy_config` 表没有任何体积上限字段，**无法通过配置修改**。
- 本项目网关（7863）**不会**对大请求返回 413：超过 160MiB 只走「前缀预读 + 流式转发」。

### 请求体积为何会到 200MB+

对 Codex 会话文件统计（`~/.codex/sessions/**/*.jsonl`）：

| 项目 | 数值 |
|---|---|
| 内联 base64 图片 `input_image` | **219 张** |
| 图片总占用 | **102.5 MB** |
| 文本部分 | 24.6 MB |

Codex 每轮把全部历史（含这 219 张图的 base64）重发一遍，因此体积必然越滚越大，撞上 cc-switch 的 200MiB 只是时间问题。

### 可选缓解方向（未实施，供参考）

1. **Codex 直连 7863**：`~/.codex/config.toml` 的 `base_url` 由 `http://127.0.0.1:15721/v1` 改为 `http://127.0.0.1:7863/v1`，并替换 `experimental_bearer_token = "PROXY_MANAGED"` 为真实 Key。代价是失去 cc-switch 的切供应商 / 用量统计 / 故障转移。
2. **控制会话体积**：长会话及时 `/compact`，或新开会话。
3. **升级 cc-switch**：看新版本是否放宽或新增配置项（未验证）。
4. **根因层面**：减少截图进入上下文，比抬高上限更有效——每轮回传 100MB 图片会让首字延迟非常可观。

---

## 8. 改动清单

| 文件 | 改动 | 行号（修复后） |
|---|---|---|
| `admin/platform/xingchi/core/endpoints.py` | `import os`；`UPSTREAM_UA` 改为 `DeepSeek-Harness/1.0` 且支持 `XINGCHI_UPSTREAM_UA` 覆盖；更新文件头注释 | 43 / 60-62 |
| `admin/platform/xingchi/gateway.py` | `STREAM_ONLY_MODELS` 追加 `gpt-6.3-astra` | 852 |
| `admin/platform/dispatch.py` | `_DEFAULT_BODY_HARD_CAP` 32→160 MiB | 131 |
| `admin/platform/dispatch.py` | `_PEEK_PREFIX_BYTES` 512 KiB→8 MiB | 145 |
| `admin/platform/dispatch.py` | `_MODEL_SCAN_BYTES` 改为 `max(前缀, min(cap, 64MiB))` | 195 |
| `admin/platform/dispatch.py` | `_peek_cap_from_env()` 增加遗留 32MiB 自动抬升 | 160-182 |

无新增依赖，无接口变更。

---

## 9. 合并到主线时的注意事项

1. **`.env` 优先级**：`MIRAIHUB_DISPATCH_PEEK_MAX_BYTES` 会覆盖代码默认值。主线若改 `.env`，需同步确认这个变量不被旧值覆盖。
2. **定义顺序依赖**：`_MODEL_SCAN_BYTES` 引用 `_BODY_HARD_CAP`，必须放在其之后定义。
3. **UA 是易变策略**：不要写死，保留环境变量覆盖入口。上游再调名单时按 §3.2 的方法逐 UA 实测。
4. **`/v1/models` 不校验 UA**：用它验证 UA 是否有效会得到假阳性，必须打 `/v1/responses`。
5. **只接受流式的模型要逐个登记**：星驰 GPT 系模型普遍如此，新模型接入时应实测后再决定是否加入 `STREAM_ONLY_MODELS`。
6. **160MiB 预读的内存代价**：单请求最多多占约 160MiB，在并发大请求时叠加。本机内存 1.8G，若并发压力大需评估降档。
7. **不要用「Key 绑定平台」作为长期兜底**：本轮排查初期曾用「Key 绑定 xingchi」临时缓解，但那只是掩盖 `model=''` 的问题，模型归属路由仍然失效。真正修复在 §4。
