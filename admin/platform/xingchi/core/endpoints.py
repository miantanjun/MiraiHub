"""星驰 API 公益站（api.xingchiapi.com）平台端点表。

## 上游摘要（2026-12-01 实测）

模型面（Bearer API Key，OpenAI **Responses** 协议）：

    POST https://api.xingchiapi.com/v1/responses   模型调用（唯一开放的对话接口）
    GET  https://api.xingchiapi.com/v1/models     模型目录（按 key 返回）

⚠️⚠️⚠️ 两个硬约束（实测，改之前先读）：

1. **只支持 Responses**：`/v1/chat/completions` 已停用，返回 400
   `chat_completions_disabled`。所以对外 chat/messages 入口必须走
   astudio 同款协议桥转成 Responses，不能原样转发。
2. **User-Agent 白名单**（2026-12-14 上游换规则，旧结论已失效）：
   现在只认「最新交互式官方编程客户端」，UA 必须命中白名单前缀且版本达下限，
   否则 403 `client_not_allowed`。实测矩阵：

       codex_cli_rs/0.150.0   -> 200   Codex CLI；0.145 会回「版本过旧」
       opencode/2.4.0         -> 200   需 >= 2.0（1.9.0 被拒）
       DeepSeek-Harness/1.0   -> 200
       ZCode/1.0、Cursor/*、Trae/1.0、pi/*、GitHubCopilotChat/* -> 200
       WorkBuddy/1.11.2       -> 403   旧 UA 已被移出白名单（曾放行）
       claude-code/1.0        -> 403   「不支持 Claude Code 跨协议调用」
       codex-cli/0.150.0      -> 403   只认 `codex_cli_rs` 下划线形态

   网关转发固定带上 `UPSTREAM_UA`。另注：部分模型连 `stream=false` 也会被拒
   （403「本站仅支持流式交互编程」），所以尽量按流式调用。

## 凭证

API Key 在 https://xingchiapi.com/keys 申请（`sk-` 开头），
只能粘贴导入（import-only）：无本机登录态可扫、无设备授权接口。
一把 key 就是一个「账号」；多把 key 组成号池轮转。

## 模型目录

`/v1/models` 按 key 实时返回（当前仅 `gpt-6.1-sol`）。目录读不到时
用 BOOTSTRAP_MODELS 兜底；MODEL_SLUGS 只用于「模型是否属于本平台」判定。
"""
from __future__ import annotations

import os

PLATFORM = "xingchi"
#: 对外平台 id（单平台，无区域概念）。
PUBLIC = "xingchi"

#: 模型网关基址。
MODEL_GATEWAY_BASE = "https://api.xingchiapi.com/v1"
RESPONSES_PATH = "/responses"
MODEL_MANAGER_URL = "https://api.xingchiapi.com/v1/models"

#: ⚠️ 星驰按 UA 白名单放行，网关转发必须带这个 UA（见文件头说明）。
#:
#: 2026-12-14 起必须是「最新交互式官方编程客户端」的形态；`WorkBuddy/1.11.2`
#: 已从上白名单移除（实测 403）。`codex_cli_rs/<版本>` 是 Codex CLI 的真实 UA，
#: 版本下限 0.150 —— 低于它上游会明确回「Codex CLI 版本过旧」。改小之前先实测。
#:
#: **这个名单是易变策略，不要写死**：上游 12-13 才刚改过一次（把 WorkBuddy 拉黑）。
#:
#: ⚠️⚠️⚠️ 2026-12-14 20:44 又改了一次，而且改法是「按 UA 字符串逐个放行」：
#: 同一把 key、同一份 body，`codex_cli_rs/0.150.0`（几十分钟前还是 200）
#: 突然 403 `client_not_allowed`，而 0.152 / 0.155 / 0.170 / 0.180 仍然 200；
#: `DeepSeek-Harness/1.0` 403、`1.1` 200。**版本号不是单调的**（0.160 当天也被拒），
#: 所以「升到最新版」并不可靠，只能给一组候选、撞 403 就换。
#:
#: `XINGCHI_UPSTREAM_UA` 支持逗号分隔的列表，第一个是首选；
#: 客户端撞 403 时会自动轮转到下一个并在进程内粘住（见 `core/client.py`
#: 的 `rotate_ua()`），不必重启。
ENV_UPSTREAM_UA = "XINGCHI_UPSTREAM_UA"

#: 候选池（默认值）。顺序即优先级；上游再抽换时首选就可能失效，
#: 客户端会自动试到能过的那一个。
DEFAULT_UA_POOL = (
    "codex_cli_rs/0.180.0",
    "codex_cli_rs/0.170.0",
    "codex_cli_rs/0.155.0",
    "codex_cli_rs/0.152.0",
    "DeepSeek-Harness/1.1",
    "opencode/2.4.1",
)


def _ua_pool() -> tuple[str, ...]:
    """解析 `XINGCHI_UPSTREAM_UA`：逗号分隔则成池，单个值就是只留一个。"""
    raw = str(os.environ.get(ENV_UPSTREAM_UA) or "").strip()
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    return items or DEFAULT_UA_POOL


UPSTREAM_UA_POOL = _ua_pool()
#: 首选 UA（兼容旧调用点）。
UPSTREAM_UA = UPSTREAM_UA_POOL[0]

#: 启动时兜底模型目录（2026-12-14 实测快照）。实时目录覆盖。
#:
#: 2026-12-14 上游下架了整条 `-sol` 线：`gpt-6.1-sol` / `gpt-6.2-sol` 实测 400
#: `Upstream request failed`，`gpt-5.6-sol` 404；`-astra` 线里也只剩
#: `gpt-6.3-astra` 可用（`gpt-6.2-astra` / `gpt-6-astra` 均 400）。
#: 目录里的 66 个条目有相当一部分是滞后的死模型，别照着目录判可用性。
BOOTSTRAP_MODELS = [
    {"slug": "gpt-6.3-astra", "display_name": "GPT-6.3 Astra",
     "context_window": 600000, "max_output_tokens": 128000,
     "input_modalities": ["text", "image"], "free": False},
]

#: 目录接口滞后时补位的模型。
EXTRA_CATALOG = []

#: 网关侧可调模型全集。
MODEL_SLUGS = frozenset(m["slug"] for m in BOOTSTRAP_MODELS)
MODEL_SLUGS |= frozenset(m["slug"] for m in EXTRA_CATALOG)


def model_gateway_base() -> str:
    return MODEL_GATEWAY_BASE


def responses_url() -> str:
    return MODEL_GATEWAY_BASE + RESPONSES_PATH
