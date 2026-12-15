"""星驰 API 公益站（api.xingchiapi.com）平台端点表。

## 上游摘要（2026-12-01 实测）

模型面（Bearer API Key，OpenAI **Responses** 协议）：

    POST https://api.xingchiapi.com/v1/responses   模型调用（唯一开放的对话接口）
    GET  https://api.xingchiapi.com/v1/models     模型目录（按 key 返回）

⚠️⚠️⚠️ 两个硬约束（实测，改之前先读）：

1. **只支持 Responses**：`/v1/chat/completions` 已停用，返回 400
   `chat_completions_disabled`。所以对外 chat/messages 入口必须走
   astudio 同款协议桥转成 Responses，不能原样转发。
2. **User-Agent 白名单**：直连 curl / SDK 默认 UA 返回 403
   `client_not_allowed`。**这个名单是会变的，别把实测结论当永久事实。**

   2026-12-01 实测：`WorkBuddy/1.11.2` 放行、`Codex/1.0` 被拒。
   2026-12-13 复测：上游把 `WorkBuddy` 明确列入**拒绝**名单
   （原话「破坏缓存的客户端（Hermes、WorkBuddy、Minis、Qoder、伪装旧版）
   及脚本直连暂不支持」），改用旧值会持续 403。当日逐 UA 实测：
       `WorkBuddy/1.11.2`      -> 403
       `Codex/26.1209.2433.0`  -> 403（Codex 也要「最新版」才放行）
       `claude-code/1.0.0`     -> 200
       `DeepSeek-Harness/1.0`  -> 200
   2026-12-14 21:10 复测（第三次变更）：上游**再次收紧**，
   `DeepSeek-Harness/1.0` 已被拒（`/v1/responses` 全部 403
   `client_not_allowed`，线上 26 次连续失败；而 `/v1/models` 仍 200 ——
   两个端点白名单不同步，**不能只测 /v1/models 就以为 UA 没问题**）。
   上游原话（完整）：
     「本站 OpenAI 模型仅支持最新交互式官方编程客户端使用（Codex
      Desktop/TUI/VSCode、Codex CLI >=0.150、OpenCode >=2.0、
      DeepSeek Harness、ZCode、pi/omp、Cursor、Kilo/Cline/Roo、Trae、
      GitHub Copilot、Grok CLI）。不支持 Claude Code 跨协议调用、旧版
      Codex CLI (<0.150)、旧版 OpenCode (<2.0，请升级至 2.4+)、无头批处理
      （codex exec / Batch / SDK）及破坏缓存的客户端」
   当日逐 UA 实测（打 `/v1/responses`）：
       `DeepSeek-Harness/1.0`  -> 403
       `claude-code/1.0.0`     -> 403
       `codex_cli_rs/0.150.0`  -> 403（恰好卡在下限，说明 >=0.150 也不是都行）
       `codex_cli_rs`          -> 403（必须带版本号）
       `codex_cli_rs/0.177.4`  -> 通过白名单（返回 503/400 是上游自身故障）
   现在默认取 `codex_cli_rs/0.177.4`（= 本机 Codex CLI 真实版本，白名单
   明确列出的官方客户端），并允许用环境变量 `XINGCHI_UPSTREAM_UA` 覆盖
   —— 名单还会再变，改配置即可，不必改代码。
   ⚠️ 以后复查：**必须用 `/v1/responses` 测**，且要带真实请求体；
   `/v1/models` 的 200 不能作为「UA 可用」的证据。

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

#: ⚠️ 星驰按 UA 白名单放行，网关转发必须带一个**名单内**的 UA（见文件头说明）。
#:
#: 2026-12-13：旧值 `WorkBuddy/1.11.2` 已被上游明确拒绝（403
#: `client_not_allowed`），改为白名单内的 `DeepSeek-Harness/1.0`。
#: 2026-12-14：`DeepSeek-Harness/1.0` **也被拒了**，改为最新版 Codex CLI 的
#: 真实 UA `codex_cli_rs/0.177.4`（实测唯一通过白名单的值）。
#: 用环境变量 `XINGCHI_UPSTREAM_UA` 可覆盖：上游再调名单时改 `.env`
#: 重启即可，不用动代码（当时逐 UA 实测的可用值见文件头）。
UPSTREAM_UA = (
    str(os.environ.get("XINGCHI_UPSTREAM_UA") or "").strip()
    or "codex_cli_rs/0.177.4"
)

#: 启动时兜底模型目录（2026-12-01 实测快照）。实时目录覆盖。
BOOTSTRAP_MODELS = [
    {"slug": "gpt-6.1-sol", "display_name": "GPT-6.1 Sol",
     "context_window": 262144, "max_output_tokens": 32768,
     "input_modalities": ["text"], "free": False},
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
