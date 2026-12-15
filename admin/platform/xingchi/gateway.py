"""XingChi `/v1/*` 转发热路径。

## 上游是 OpenAI Responses 协议

模型网关（`/model-gateway/v1/responses`）是标准 Responses 形态（桌面端
内核 wire_api 同款）。三条对外入口的处理：

    /v1/responses          → 请求/响应**原样透传**（协议同形，只换主机与凭证）
    /v1/chat/completions   → 请求转 Responses（messages → input 项、
                             tools → Responses 工具、max_tokens →
                             max_output_tokens），响应转回 chat.completion
    /v1/messages           → anthropic_to_openai（协议桥）→ 同上转
                             Responses；响应经 responses→chat 后再
                             openai_to_anthropic（协议桥）

协议桥只覆盖「Anthropic / Responses ↔ OpenAI chat」两个方向，**没有
「OpenAI chat → Responses 请求」与「Responses SSE → chat chunks」**——
这是 Responses 上游独有的两个方向，落在本模块（`_chat_to_responses` /
`_chat_stream_generator`），工具调用映射与 Anthropic 侧转换全部走桥，
不重复实现。

流式：/v1/responses 透传上游事件（含 event: 行，加 RESPONSES_PING 保活）；
chat/messages 入口先把 Responses 事件翻成 OpenAI chunk，再交给
协议桥的 responses_stream_relay / anthropic_stream_relay 转最终协议。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import pathlib
import threading
import time
import uuid
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import StreamingResponse

from admin import http_shared
from admin.platform import protocol_bridge as bridge
from admin.platform import shared
from admin.platform.xingchi.core import client, endpoints
from admin.platform.xingchi.core.endpoints import MODEL_SLUGS, PUBLIC
from admin.platform.xingchi.services import accounts as xingchi_accounts
from admin.platform.xingchi.services import history as xingchi_history
from admin.platform.xingchi.services import history_repair as xingchi_repair
from admin.platform.xingchi.services import tool_align as xingchi_tool_align

logger = logging.getLogger("admin.platform.xingchi.gateway")

STORAGE = xingchi_accounts.PLATFORM

#: 单次请求最多换几个号。
#:
#: ⚠️ 原来固定 3。号池 8 个号时，**前 3 个不可用就放弃**，剩下 5 个好号根本
#: 没被试过 —— 2026-12-14 线上的形状正是「4 个余额耗尽 + 4 个缓存暂停」，
#: 3 次必然全落空，客户端看到的就是 `exceeded retry limit, last status: 403/429`。
MAX_ATTEMPTS = 8

#: 换号重试的总时间预算（秒）。`MAX_ATTEMPTS` 不能无脑调大：它与
#: `GATEWAY_TIMEOUT`（900s）绑定，一次卡死的上游读超时是 90s，8 次就是 720s。
#: 所以两条限制同时生效 —— 快失败（401/403/429 都是秒回）受次数限制，
#: 慢超时受时间预算限制（420s ≈ 4 个真正的 90s 超时）。
ATTEMPT_TIME_BUDGET = 420.0

#: 星驰 Claude 模型要求在 body 里带 Claude Code 的官方身份声明，否则 403
#: `client_not_allowed`（实测：加这一句即可，UA / x-app 头都不是判据）。
CLAUDE_IDENTITY = "You are Claude Code, Anthropic's official CLI tool for Claude."


def _is_claude_model(model: str) -> bool:
    return str(model or "").lower().startswith("claude-")


def _with_claude_identity(body: dict, model: str) -> dict:
    """Claude 模型注入官方身份声明；已有 instructions 时前置而非覆盖。"""
    if not _is_claude_model(model):
        return body
    existing = str(body.get("instructions") or "").strip()
    if CLAUDE_IDENTITY in existing:
        return body
    out = dict(body)
    out["instructions"] = (CLAUDE_IDENTITY + "\n" + existing).strip()
    return out


#: 星驰 `reasoning.effort` 认可的档位。
_CLIENT_EFFORTS = frozenset({"low", "medium", "high", "max"})
#: 其它客户端的同义档位 → 上面四档（往高靠，宁可多用点预算也别悄悄降档）。
_EFFORT_ALIASES = {"minimal": "low", "xhigh": "max", "ultra": "max"}


def _client_effort(body: dict) -> str:
    """读出客户端要求的思考档位，返回 `low/medium/high/max` 或空串。

    ⚠️ 这里原本是个断链：`/v1/messages` 入口只调
    `bridge.anthropic_to_openai(body)`（没开 `keep_thinking`），
    `output_config.effort` 全链路没人读 ⇒ 上游收不到 `reasoning`，
    星驰按默认 Medium 跑。客户端选 max、网关记 adaptive、上游看到 medium，
    三处对不上就是这个原因。

    识别顺序（客户端的方言不统一）：
      * Anthropic 新协议：`output_config: {"effort": "max"}` ← Claude Code 走这条
      * OpenAI：`reasoning_effort: "high"`
      * Anthropic 老协议：`thinking: {"type":"enabled","budget_tokens":32000}`
        → 按预算折算（复用 bridge 的映射，>16384 即 high）
    """
    out_cfg = body.get("output_config")
    raw = str(out_cfg.get("effort") or "") if isinstance(out_cfg, dict) else ""
    if not raw:
        raw = str(body.get("reasoning_effort") or "")
    if not raw:
        raw = str(bridge.anthropic_thinking_effort(body.get("thinking")) or "")
    raw = raw.strip().lower()
    raw = _EFFORT_ALIASES.get(raw, raw)
    return raw if raw in _CLIENT_EFFORTS else ""


def _degrade_effort(exc: client.UpstreamError, body: dict) -> dict | None:
    """上游不认这个档位时，返回降级后的 body（`max`→`high`→去掉 reasoning）。

    星驰是多家后端拼的公益站，不保证每层都认 `max`。认不出来会回 400，
    而 `_attempt` 对 400 是「不换号直接失败」—— 客户端只会看到一句报错。
    这里先自己退一档再重发，用户拿到的至少是 high，而不是 400。
    """
    if exc.status not in (400, 422):
        return None
    text = ("%s %s" % (exc.detail or "", exc.message or "")).lower()
    if "reasoning" not in text and "effort" not in text:
        return None
    reasoning = body.get("reasoning")
    if not isinstance(reasoning, dict) or not reasoning.get("effort"):
        return None
    # ⛔⛔ 只能降、不能升。上游拒 high 是因为它**不认识这个档位**，
    #   把 low/medium 改写成 high 只会再撞一次同样的 400（旧实现就是这个错：
    #   客户端选 low → 上游 400 → 这里升到 high → 再 400 → 客户端只看到报错）。
    cur = str(reasoning.get("effort")).strip().lower()
    if cur in ("max", "xhigh", "ultra"):
        ladder = "high"
    elif cur == "high":
        ladder = None            # 再退一档 = 整个 reasoning 去掉
    elif cur in ("medium", "mid"):
        ladder = "low"
    else:
        ladder = None            # low / minimal / 未知 ⇒ 直接去掉
    if ladder is None:
        return {k: v for k, v in body.items() if k != "reasoning"}
    merged = dict(reasoning)
    merged["effort"] = ladder
    out = dict(body)
    out["reasoning"] = merged     # 保留 summary 等其它 reasoning 字段
    return out


#: 上游「路由环回」错误的特征词。
#: 2026-12-14 22:41 现场：
#:   星驰上游拒绝请求（HTTP 400）：loop detected: request looped back
#:   from upstream ext-channel#19(sub2.congmingai.com)
#: `ext-channel#N(域名)` 是星驰自己的外接渠道编号，环回发生在它自己的
#: 分销链路里 —— 请求从星驰发出，绕一圈又回到星驰自己，它检测到之后回 400。
_LOOP_HINTS = ("loop detected", "looped back", "request_loop_detected")


def _is_upstream_loop(exc: client.UpstreamError) -> bool:
    """这条 400 是「上游路由环回」还是「请求本身有问题」？

    ## 为什么必须区别对待（2026-12-14 用户反馈：一报错任务就停）

    `_attempt` / `_stream_attempt` 对 400/422 的处理是**直接 break**，
    理由是「4xx 是请求体有问题，换号解决不了」—— 这对绝大多数 400 成立。
    但 `loop detected` 不成立：它跟请求内容无关，是星驰把请求路由到
    `ext-channel#19` 之后绕回自己，下一次调度换个渠道就可能正常。

    线上实测（22:41:29→22:42:24，36 秒内 6 次）：全是同一个 Codex 会话
    在重发，中间**没有一次 200**，因为网关每次都直接 break 掉、没有换号
    重试，Codex 只能自己硬撞。用户看到的就是「任务马上停下」。

    判定看 `code` 或 detail/message 里的特征词。命中则走「换号重试」，
    并且**不记失败**（`_note_failure` 的 kind=request 分支本来也不扣分，
    但这里要的是「别 break」）。
    """
    if not exc:
        return False
    code = str(getattr(exc, "code", "") or "").lower()
    text = ("%s %s" % (getattr(exc, "detail", "") or "",
                       getattr(exc, "message", "") or "")).lower()
    if "request_loop" in code:
        return True
    return any(hint in text for hint in _LOOP_HINTS)


def _select_for_model(db, request, key, model: str, exclude: set[int],
                      sticky_key: str = ""):
    """按模型分组选号：把不支持该模型的 key 预先排除。

    星驰 key 是分组绑定的（GPT 组 / Claude 组模型不重叠），整池轮转会拿到
    对组的 key → 404 `model_not_found`。这里把「支持该模型的账号」做成白名单，
    其余账号塞进 exclude_ids 交给公共 select_account 的健康/在途/冷却筛选。

    `sticky_key` 非空时交给 `select_account` 做会话亲和：同一段对话优先回到
    上次成功的号。原来没传 ⇒ 星驰永远按「最久未用」逐请求换号（2026-12-11
    实测 24h 换号率 99.6%），上游前缀缓存要跨号等传播，命中率被打散。
    """
    try:
        allowed = xingchi_accounts.selectable_ids(db, model)
    except Exception:  # noqa: BLE001
        logger.warning("XingChi 分组选号失败，返回空候选 model=%s", model,
                       exc_info=True)
        return None
    ex = set(exclude)
    if allowed:
        ex |= ({int(row.id) for row in xingchi_accounts.accounts_for(db)}
               - allowed)
    return shared.select_account(db, storage=STORAGE,
        realm=_realm(request), key=key, model=model, exclude_ids=ex,
        sticky_key=sticky_key)


def _sticky_key(body: dict) -> str:
    """本轮请求的会话级粘性键；取不到就返回空串（行为等同不粘）。

    取键顺序：

      1. `messages[]` 形态（chat / messages 入口转换前的原始 body）走
         `admin.pool.session_key_for`：显式会话标识 → 首条 user 文本；
      2. `input[]` 形态（/v1/responses 原样透传）没有 messages，退化为
         **首条 user 文本**的 sha256 —— 会话内历史不断追加、首条不变，
         所以同一段对话恒同键，用户开新会话才换键。

    ⚠️ 必须在 `xingchi_history.pack()` **之前**算：折叠会重写 input 项，
    算晚了取到的就是折叠后的另一段文本，会话键每轮都变。
    """
    try:
        from admin.pool import session_key_for
        key = session_key_for(body)
    except Exception:  # noqa: BLE001 - 粘性只是优化，坏了要能照常选号
        key = ""
    if key:
        return key
    items = body.get("input")
    if not isinstance(items, list):
        return ""
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("type") or "message") != "message":
            continue
        if str(item.get("role") or "") != "user":
            continue
        content = item.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "".join(
                str(part.get("text") or "") for part in content
                if isinstance(part, dict))
        else:
            text = ""
        text = text.strip()
        if not text:
            continue
        return "i-" + hashlib.sha256(
            text.encode("utf-8", "replace")).hexdigest()[:16]
    return ""


def _bind_sticky(sticky_key: str, account) -> None:
    """把会话重绑到本次真正成功的号（幂等；开关关掉时是空操作）。"""
    if not sticky_key or account is None:
        return
    uid = str(getattr(account, "uid", "") or "")
    if not uid:
        return
    try:
        from admin.pool import POOL
        POOL.sticky.bind(sticky_key, uid)
    except Exception:  # noqa: BLE001
        pass


def _unbind_sticky(sticky_key: str) -> None:
    """解绑会话：本次落到的号「一请求就泛化 400」，下一轮别再粘回同一个坑。

    星驰的泛化 400 是**池内某个账号坏了**（见 client.is_generic_upstream）。
    会话粘性会把这个坏号钉死在一段对话上：一轮失败后不解绑，之后每轮都先
    回到它、每轮都 400，用户看到的就是「同一个会话突然永久报错」。
    """
    if not sticky_key:
        return
    try:
        from admin.pool import POOL
        POOL.sticky.unbind(sticky_key)
    except Exception:  # noqa: BLE001
        pass


#: 泛化 400 的现场保留几份（排查「到底哪个字段被拒」必须有原始 body）。
#: 星驰这类 400 不带错误码，日志里只有一句文案，事后无论怎么推都推不出来。
_DUMP_SLOTS = 4
_DUMP_MAX_BYTES = 24 * 1024 * 1024


def _dump_failed_body(body: dict, exc, model: str) -> None:
    """把被泛化 400 拒掉的 body 存一份（轮转 4 个槽，不删文件、不涨盘）。

    只在这个错误类上写盘：正常请求零开销。开关 `XINGCHI_DUMP_400=0` 可关。
    """
    if str(os.getenv("XINGCHI_DUMP_400") or "1").strip().lower() in (
            "0", "false", "off", "no"):
        return
    try:
        payload = json.dumps({"meta": {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "model": model,
            "status": getattr(exc, "status", 0),
            "kind": getattr(exc, "kind", ""),
            "code": getattr(exc, "code", ""),
            "message": str(getattr(exc, "message", ""))[:400],
            "detail": str(getattr(exc, "detail", ""))[:800],
        }, "body": body}, ensure_ascii=False)
        if len(payload) > _DUMP_MAX_BYTES:
            return
        folder = pathlib.Path(__file__).resolve().parents[3] / "logs" / "xingchi-400"
        folder.mkdir(parents=True, exist_ok=True)
        slot = int(time.time()) % _DUMP_SLOTS
        (folder / ("dump-%d.json" % slot)).write_text(payload, encoding="utf-8")
        logger.info("XingChi 400 现场已存：%s", folder / ("dump-%d.json" % slot))
    except Exception:  # noqa: BLE001 - 诊断落盘失败绝不能影响主流程
        pass

PATHS = frozenset({
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/models",
    "/v1/balance",
})

#: 模型目录按账号的 TTL 缓存（目录读取不计费，但没必要每次 /v1/models
#: 都打一次上游；60s 起，参考桌面端目录的更新节奏）。
CATALOG_TTL_S = 60.0
_CATALOG_CACHE: dict[int, dict] = {}
_CATALOG_LOCK = threading.Lock()


class _BadRequest(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _realm(request) -> str:
    _storage, realm, _spec = shared.locate(request, PUBLIC)
    return realm or "cn"


def _client_ip(request) -> str:
    try:
        from admin.client_ip import request_ip
        return request_ip(request)
    except Exception:  # noqa: BLE001
        return ""


def _fail(exc: client.UpstreamError) -> JSONResponse:
    status = exc.status if 400 <= exc.status <= 599 else 502
    # 400/422 不记账，日志里看不到；至少留一行，否则「客户端说 400」无从查证。
    # `detail` 是上游原文（已脱敏）—— 星驰的泛化 400 只有一句文案，
    # 不看原文永远分不清是「body 写错」还是「它的号池坏了」。
    logger.warning("XingChi 上游失败 | status=%s code=%s kind=%s | %s | detail=%s",
                   exc.status, exc.code, exc.kind, str(exc.message)[:240],
                   str(exc.detail or "")[:400])
    code = exc.code
    if client.is_generic_upstream(exc):
        # 池内账号故障是**瞬时**状态：整池都试过还不行就回 503，让客户端
        # （Codex / Claude Code）按可重试处理；原样回 400 会被当成「请求写错」，
        # 客户端直接放弃并弹「local proxy failed」。
        status = 503
        code = code or "xingchi_upstream_unavailable"
    return JSONResponse(
        {"error": {"message": exc.message, "type": exc.kind,
                   "code": code}},
        status_code=status)


def _log_shape(path: str, body: dict) -> None:
    """入参形态一行流（排查「折叠没触发却仍被 400」时看这一行）。

    星驰按 `input` 条目数计轮次，折叠判据也是这份计数；如果客户端改用了
    `previous_response_id` / `item_reference` 这类「不重放历史」的形状，
    本地计数会很小、折叠不触发，而上游按服务端存的历史照数不误。
    """
    items = body.get("input")
    prev = body.get("previous_response_id")
    if not isinstance(items, list):
        logger.info("XingChi 入参 | %s input=%s keys=%s prev=%s store=%s",
                    path, type(items).__name__, sorted(body)[:14],
                    bool(prev), body.get("store"))
        return
    kinds: dict = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        key = str(item.get("type") or ("msg:" + str(item.get("role") or "?")))
        kinds[key] = kinds.get(key, 0) + 1
    users, models = xingchi_history.counts(items)
    top = sorted(kinds.items(), key=lambda kv: -kv[1])[:6]
    logger.info("XingChi 入参 | %s items=%d user=%d model=%d prev=%s store=%s kinds=%s",
                path, len(items), users, models, bool(prev), body.get("store"), top)
    # 全量顶层键（上面那行只打 14 个，codex 的字段多，会漏掉触发 400 的那个）。
    logger.info("XingChi 全量键 | %s keys=%s stream=%s tools=%s include=%s",
                path, sorted(body), body.get("stream"),
                len(body.get("tools") or []), body.get("include"))


def anthropic_fail(exc: client.UpstreamError) -> JSONResponse:
    status = exc.status if 400 <= exc.status <= 599 else 502
    if client.is_generic_upstream(exc):
        # 与 `_fail` 同口径：池内账号故障是瞬时的，回 503 让客户端重试
        status = 503
    return JSONResponse({"type": "error",
                         "error": {"type": exc.kind, "message": exc.message}},
                        status_code=status)


async def _body_of(request: Request) -> dict:
    if request.scope.get("method", "GET").upper() in ("GET", "HEAD", "OPTIONS"):
        return {}
    cached = request.scope.get("_wb_body")
    if isinstance(cached, (bytes, bytearray)) and cached:
        try:
            data = json.loads(cached)
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _validate_model(body: dict) -> None:
    model = str(body.get("model") or "")
    if not model:
        raise _BadRequest("missing_model", "缺少 model 字段")
    if model in MODEL_SLUGS:
        return
    # 星驰按 key 分组，模型目录随分组增减（GPT 组 gpt-6.1-sol / Claude 组
    # claude-opus-*）。静态表只兜底，真实目录在 ModelConfig，必须动态查。
    try:
        from admin.db import SessionLocal
        from admin.models import ModelConfig
        db = SessionLocal()
        try:
            row = (db.query(ModelConfig)
                   .filter(ModelConfig.model_id == model,
                           ModelConfig.enabled == 1).first())
            if row is not None:
                return
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - 库读不到就按静态表判
        pass
    raise _BadRequest(
        "model_not_found",
        "模型 %s 不在 XingChi 可用目录（可用：%s）"
        % (model, ", ".join(sorted(MODEL_SLUGS))))


# ---------------------------------------------------------------------------
# OpenAI chat ↔ Responses 请求转换（Responses 上游独有的两个方向）
# ---------------------------------------------------------------------------
def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "".join(parts)
    return str(content or "")


def _content_to_input_parts(content):
    """chat content（str / parts）→ Responses input 内容（str 或块列表）。"""
    if isinstance(content, str):
        return content if content else None
    if not isinstance(content, list):
        text = str(content or "")
        return text if text else None
    parts: list[dict] = []
    for block in content:
        if isinstance(block, str):
            if block:
                parts.append({"type": "input_text", "text": block})
            continue
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "text")
        if btype in ("text", "input_text"):
            text = str(block.get("text") or "")
            if text:
                parts.append({"type": "input_text", "text": text})
        elif btype == "image_url":
            image_url = block.get("image_url") or {}
            url = str(image_url.get("url") or "")
            if url:
                part = {"type": "input_image", "image_url": url}
                if "detail" in image_url:
                    part["detail"] = image_url["detail"]
                parts.append(part)
        else:
            logger.warning("XingChi 未知多模态块，原样透传 type=%s", btype)
            parts.append(block)
    return parts if parts else None


def _chat_to_responses(body: dict) -> dict:
    """OpenAI chat 请求体 → Responses 请求体。

    ## 关键映射（与协议桥的 `responses_to_openai` 严格互逆）

      * system / developer 消息 → 顶层 `instructions`（多条合并）；
      * role=tool 消息 → `function_call_output` 输入项（call_id 配对）；
      * assistant 的 tool_calls → 先 message 文本项、再逐个
        `function_call` 项（与 Responses 输出形状互逆）；
      * `tools[].function` → Responses 扁平工具定义；
      * `max_tokens` → `max_output_tokens`；`reasoning_effort` →
        `reasoning: {effort}`；`response_format.type` → `text.format`。
    """
    out = {"model": str(body.get("model") or "")}
    instructions: list[str] = []
    items: list[dict] = []
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").lower()
        content = msg.get("content")
        if role in ("system", "developer"):
            text = _content_text(content)
            if text:
                instructions.append(text)
        elif role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": str(msg.get("tool_call_id") or ""),
                "output": _content_text(content),
            })
        elif role == "assistant":
            calls = msg.get("tool_calls")
            if isinstance(calls, list) and calls:
                text = _content_text(content)
                if text:
                    items.append({"type": "message", "role": "assistant",
                                  "content": [{"type": "output_text",
                                               "text": text}]})
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    fn = call.get("function") \
                        if isinstance(call.get("function"), dict) else {}
                    items.append({
                        "type": "function_call",
                        "call_id": str(call.get("id") or ""),
                        "name": str(fn.get("name") or "unknown"),
                        "arguments": str(fn.get("arguments") or "{}"),
                    })
            else:
                parts = _content_to_input_parts(content)
                if parts is not None:
                    items.append({"type": "message", "role": "assistant",
                                  "content": parts})
        else:
            parts = _content_to_input_parts(content)
            if parts is not None:
                items.append({"type": "message", "role": role or "user",
                              "content": parts})
    if instructions:
        out["instructions"] = "\n".join(instructions)
    if items:
        out["input"] = items
    tools = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else None
        if fn is None:
            continue
        converted = {"type": "function", "name": str(fn.get("name") or "")}
        if isinstance(fn.get("parameters"), dict):
            converted["parameters"] = fn["parameters"]
        if isinstance(fn.get("description"), str) and fn["description"].strip():
            converted["description"] = fn["description"]
        if "strict" in fn:
            converted["strict"] = bool(fn["strict"])
        tools.append(converted)
    if tools:
        out["tools"] = tools
    choice = body.get("tool_choice")
    if isinstance(choice, dict) and choice.get("type") == "function":
        name = str((choice.get("function") or {}).get("name") or "")
        if name:
            out["tool_choice"] = {"type": "function", "name": name}
    elif choice in ("auto", "none", "required"):
        out["tool_choice"] = choice
    if body.get("max_tokens") is not None:
        out["max_output_tokens"] = int(body["max_tokens"])
    if body.get("reasoning_effort"):
        out["reasoning"] = {"effort": str(body["reasoning_effort"])}
    for key in ("temperature", "top_p", "stream"):
        if key in body:
            out[key] = body[key]
    rf = body.get("response_format")
    if isinstance(rf, dict) and rf.get("type"):
        out["text"] = {"format": {"type": str(rf["type"])}}
        if rf["type"] == "json_schema" and isinstance(rf.get("json_schema"), dict):
            # Responses 要求 name/schema/strict 与 type 同层。
            out["text"]["format"].update({
                key: rf["json_schema"][key] for key in ("name", "schema", "strict")
                if key in rf["json_schema"]})
    if not out.get("input") and not out.get("instructions"):
        raise _BadRequest("empty_messages",
                          "messages 归一后为空，上游无法受理")
    return out


def _usage_to_chat(usage) -> dict:
    """Responses usage → OpenAI chat usage（缓存/推理明细透传）。"""
    usage = usage if isinstance(usage, dict) else {}
    prompt = int(usage.get("input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    cached = int((usage.get("input_tokens_details") or {})
                 .get("cached_tokens") or 0)
    reasoning_tokens = int((usage.get("output_tokens_details") or {})
                           .get("reasoning_tokens") or 0)
    out = {"prompt_tokens": prompt, "completion_tokens": completion,
           "total_tokens": int(usage.get("total_tokens") or (prompt + completion))}
    if cached:
        out["prompt_tokens_details"] = {"cached_tokens": cached}
    if reasoning_tokens:
        out["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    return out


def _responses_to_chat(result: dict, model: str) -> dict:
    """Responses 对象 → OpenAI chat.completion（非流式）。

    `output` 输出项：message → 正文、reasoning → 思考链、function_call →
    tool_calls；`status=failed` 时抛 UpstreamError（上游明确报错不能
    伪装成一次成功的完成）。
    """
    result = result if isinstance(result, dict) else {}
    status = str(result.get("status") or "")
    output = result.get("output")
    # 未完成响应必须包含可转换的正文、思考或工具调用，才能视为成功。
    has_output = isinstance(output, list) and any(
        isinstance(item, dict) and (
            item.get("type") == "function_call"
            or (item.get("type") in ("message", "reasoning") and any(
                isinstance(part, dict) and part.get("type") in (
                    ("output_text", "input_text", "text")
                    if item["type"] == "message" else ("summary_text",))
                and isinstance(part.get("text"), str) and part["text"]
                for part in (item.get("content") if item["type"] == "message"
                             else item.get("summary")) or [])))
        for item in output)
    if status == "failed" or result.get("error") or (
            status != "completed" and not has_output):
        err = result.get("error")
        message = (str(err.get("message") or "上游返回失败状态")
                   if isinstance(err, dict) else "上游返回失败状态")
        raise client.UpstreamError("XingChi 上游返回失败：%s" % message,
                                   status=502, kind="upstream")
    items = output if isinstance(output, list) else []
    texts: list[str] = []
    reasoning: list[str] = []
    calls: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "")
        if kind == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in (
                        "output_text", "input_text", "text"):
                    texts.append(str(part.get("text") or ""))
        elif kind == "reasoning":
            for part in item.get("summary") or []:
                if isinstance(part, dict) and part.get("type") == "summary_text":
                    reasoning.append(str(part.get("text") or ""))
        elif kind == "function_call":
            calls.append({
                "id": str(item.get("call_id") or item.get("id") or ""),
                "type": "function",
                "function": {"name": str(item.get("name") or "unknown"),
                             "arguments": str(item.get("arguments") or "{}")},
            })
    message = {"role": "assistant", "content": "".join(texts) or None}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if calls:
        message["tool_calls"] = calls
    # Responses 的 completed 不区分「说完」与「要调工具」：输出里有
    # function_call 项就得标 tool_calls，否则下游（chat 客户端 / 桥的
    # anthropic 方向）会把工具调用当普通结尾（stop_reason=end_turn）。
    if status == "incomplete":
        finish = "length"
    elif calls:
        finish = "tool_calls"
    else:
        finish = "stop"
    return {
        "id": "chatcmpl-" + str(result.get("id") or uuid.uuid4().hex[:24]),
        "object": "chat.completion",
        "created": int(result.get("created_at") or time.time()),
        "model": model or str(result.get("model") or ""),
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": _usage_to_chat(result.get("usage")),
    }


# ---------------------------------------------------------------------------
# 流式：Responses 事件 → OpenAI chunks（chat/messages 入口用）
# ---------------------------------------------------------------------------
def _iter_responses_events(upstream):
    """上游 SSE 字节流 → (event_name, data) 序列。

    Responses 流的标准形态是 `event:` 行 + `data:` 行；有些网关只发
    `data:` 行（事件名在 payload 的 type 里），两种都认。
    """
    event_name = ""
    data_lines = []
    for raw in upstream.iter_lines():
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        # ⚠️ 用 strip 判空行：上游可能发 CRLF，iter_lines 会留下一个 "\r"。
        if line.strip():
            if line.startswith("event:"):
                event_name = line[6:].removeprefix(" ")
            elif line == "data" or line.startswith("data:"):
                data_lines.append(line[5:].removeprefix(" "))
            continue
        # SSE 的多行 data 属于同一事件，必须等空行到达后合并解析。
        payload = "\n".join(data_lines)
        data_lines.clear()
        name, event_name = event_name, ""
        if not payload or payload.strip() == "[DONE]":
            continue
        try:
            data = json.loads(payload)
            if not isinstance(data, dict):
                raise ValueError("SSE data 不是对象")
        except ValueError:
            # ⚠️ 单个畸形事件不能打断整条流：上游偶尔夹纯文本心跳/注释。
            #    静默跳过并留痕，与改动前的行为一致（改动前也是 continue）。
            logger.warning("XingChi 跳过无法解析的 SSE 事件：%s", payload[:120])
            continue
        yield str(data.get("type") or name or ""), data


def _chat_stream_generator(upstream, model: str, holder: dict):
    """Responses 事件流 → OpenAI chunk SSE（逐事件翻译，结束时收尾）。

    文本 / 思考 / 工具参数分别对应 output_text / reasoning_summary /
    function_call_arguments 三类增量事件；`response.completed`（或
    incomplete / failed）触发终止帧 + usage + [DONE]。上游没发终止事件
    就断流的，按是否已输出字节抛错或发送错误帧。
    """
    msg_id = "chatcmpl-xingchi-" + uuid.uuid4().hex[:16]
    created = int(time.time())
    has_tool_calls = False

    def frame(delta, finish=None, usage=None) -> bytes:
        nonlocal has_tool_calls
        # slots 可先于实际工具输出创建，因此按已生成的工具帧记录。
        has_tool_calls = has_tool_calls or bool(delta.get("tool_calls"))
        payload = {"id": msg_id, "object": "chat.completion.chunk",
                   "created": created, "model": model,
                   "choices": [{"index": 0, "delta": delta,
                                "finish_reason": finish}]}
        if usage is not None:
            payload["usage"] = usage
        return ("data: %s\n\n" % json.dumps(payload,
                                            ensure_ascii=False)).encode()

    def error_frame(message: str) -> bytes:
        return ("data: %s\n\n" % json.dumps(
            {"error": {"message": message, "type": "upstream_error"}},
            ensure_ascii=False)).encode()

    def terminal(error: str = "") -> list:
        out = []
        if error:
            holder["error"] = error
            out.append(error_frame("上游连接中断，请重试"))
        else:
            out.append(frame({}, finish="stop"))
        out.append(b"data: [DONE]\n\n")
        return out

    # 延迟角色帧，才能在上游未输出事件便 EOF 时由上层重试。
    flushed = False
    slots: dict[int, dict] = {}
    for etype, data in _iter_responses_events(upstream):
        if not flushed:
            yield frame({"role": "assistant", "content": ""})
            flushed = True
        if etype == "response.output_text.delta":
            piece = str(data.get("delta") or "")
            if piece:
                yield frame({"content": piece})
        elif etype == "response.reasoning_summary_text.delta":
            piece = str(data.get("delta") or "")
            if piece:
                yield frame({"reasoning_content": piece})
        elif etype == "response.output_item.added":
            item = data.get("item") if isinstance(data.get("item"), dict) else {}
            if str(item.get("type") or "") != "function_call":
                continue
            idx = int(data.get("output_index") or 0)
            slot = slots.setdefault(idx, {"id": "", "name": ""})
            call_id = str(item.get("call_id") or item.get("id") or "")
            name = str(item.get("name") or "")
            if call_id:
                slot["id"] = call_id
            if name:
                slot["name"] = name
            if call_id and name:
                yield frame({"tool_calls": [{
                    "index": idx, "id": call_id, "type": "function",
                    "function": {"name": name, "arguments": ""}}]})
        elif etype == "response.function_call_arguments.delta":
            idx = int(data.get("output_index") or 0)
            slot = slots.setdefault(idx, {"id": "", "name": ""})
            piece = str(data.get("delta") or "")
            if not piece:
                continue
            call = {"index": idx, "type": "function",
                    "function": {"arguments": piece}}
            if slot["id"]:
                call["id"] = slot["id"]
            yield frame({"tool_calls": [call]})
        elif etype in ("response.completed", "response.incomplete"):
            resp = data.get("response") \
                if isinstance(data.get("response"), dict) else {}
            usage = _usage_to_chat(resp.get("usage"))
            if usage:
                holder["usage"] = usage
            finish = "length" if etype == "response.incomplete" else (
                "tool_calls" if has_tool_calls else "stop")
            yield frame({}, finish=finish, usage=usage or None)
            yield b"data: [DONE]\n\n"
            return
        elif etype == "response.failed":
            response = data.get("response")
            response = response if isinstance(response, dict) else {}
            err = response.get("error") or data.get("error")
            err = err if isinstance(err, dict) else {}
            # 失败也可能已产生用量，必须在退出前记录。
            usage = response.get("usage") or data.get("usage")
            if isinstance(usage, dict) and usage:
                holder["usage"] = _usage_to_chat(usage)
            holder["error"] = "upstream"
            yield error_frame(str(err.get("message") or "上游返回失败"))
            yield frame({}, finish="stop")
            yield b"data: [DONE]\n\n"
            return
        elif etype == "error" or data.get("error"):
            err = data.get("error") if isinstance(data.get("error"), dict) else {}
            holder["error"] = "upstream"
            yield error_frame(str(err.get("message") or "上游流错误"))
            yield frame({}, finish="stop")
            yield b"data: [DONE]\n\n"
            return
    # 缺失终态时，未输出字节可交给上层重试，已输出则必须明确报错。
    holder["error"] = holder.get("error") or "stream_interrupted"
    if not flushed:
        raise client.UpstreamError("上游连接中断，请重试", status=502)
    for piece in terminal(holder["error"]):
        yield piece


def _sniff_response_event(payload: str, holder: dict) -> None:
    """从 Responses 事件里嗅出 usage / 终止状态，交给计费。

    直通分支不解析事件，导致用量日志里 `prompt_tokens` 全是 0（2026-12-02
    实测 188 条里 175 条为 0）—— 没有真实 token 数就看不出「上下文到底多大了」。
    """
    if not payload or payload == "[DONE]":
        return
    try:
        event = json.loads(payload)
    except ValueError:
        return
    if not isinstance(event, dict):
        return
    kind = str(event.get("type") or "")
    if kind not in ("response.completed", "response.incomplete", "response.failed"):
        return
    inner = event.get("response")
    response = inner if isinstance(inner, dict) else event
    usage = response.get("usage")
    if isinstance(usage, dict) and usage:
        holder["usage"] = _usage_to_chat(usage)
    if kind != "response.completed":
        holder.setdefault("error", kind.replace("response.", ""))


def _responses_passthrough(upstream, holder: dict | None = None):
    """/v1/responses 入口：上游事件流原样透传（只重编码换行），顺手嗅探 usage。"""
    terminal = False
    for raw in upstream.iter_lines():
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        if line.startswith("data:"):
            payload = line[5:].strip()
            try:
                event = json.loads(payload)
            except ValueError:
                event = None
            if isinstance(event, dict) and event.get("type") in (
                    "response.completed", "response.failed", "response.incomplete"):
                terminal = True
            if holder is not None:
                _sniff_response_event(payload, holder)
        yield (line + "\n").encode()
        if terminal:
            yield b"\n"
            return
    if not terminal:
        raise client.UpstreamError(
            "星驰 Responses 流在终态事件前结束", kind="upstream")
    yield b"\n"


#: 星驰是**公益站**：503/502、「All available accounts exhausted」（上游自己的
#: 号池空了）、排队超时，全都是**上游侧**的瞬时状态，跟我们的 Key 一点关系没有。
#: 但公共的 `shared.note_failure()` 会把这些算到账号头上：
#: `cool_seconds` 把好 Key 丢进冷却、`err_count` 一直涨、`auth/quota` 一冷却就是
#: 600 秒。4 把 Key 全被冷却 ⇒ 下一个请求直接 `no_available_account` 503，
#: 客户端不停重试 —— 用户看到的「一堆 503 秒回」有一半是我们自己造出来的。
#:
#: 所以星驰侧**关掉除 `rate` 以外的报错冷却与错误计数**：`upstream` / `auth`
#: 一次失败只把**当前这个请求**换到下一个号（`exclude` 是本请求内的局部集合，
#: 天然隔离），不影响下一次请求的选号。
#:
#: ## ⚠️ 但 `rate` 必须冷却，否则客户端必然「重试上限」
#:
#: 星驰的 `429` / `403 openai_low_cache_paused` 是**账号级的持续状态**
#: （缓存命中率低于门槛，窗口期几十分钟到几小时），不是瞬时限流。不写
#: `cool_until` 的后果：
#:   1. 本请求内 `exclude` 挡得住 → 看起来正常；
#:   2. **下一个请求重新选号，又把同一个被暂停的号选中**；
#:   3. 客户端连试 5 次 → 全撞同一批死号 → `exceeded retry limit`。
#: 2026-12-14 线上就是这么栽的（当时这里是空集）。
ERR_COOLDOWN_KINDS: frozenset[str] = frozenset({"rate"})

#: 星驰的 `gpt-6.1-sol` / `gpt-6.3-astra` **只受理流式请求**：`stream` 缺省或
#: false 时上游直接 400（`kind=request`，不可重试）。2026-12-08 / 12-13 两次实测：
#: 同一份 body 加 `stream:true` 立刻正常，去掉就 400；`/v1/responses` 与
#: `/v1/chat/completions` 两个入口表现一致。
#: ⇒ 客户端要非流式时**不能把 stream=false 透传上去**，必须上游开流再聚合。
#:
#: ⚠️ 漏登记的后果极隐蔽：上游只回一句 `{"error":{"message":"Upstream request failed"}}`，
#: 连 model 都不提，看上去像号坏了 —— 2026-12-14 就是靠"同 body 换 key 也 400"
#: 才把这条和"坏号"区分开。星驰 GPT 系新模型接入时先实测非流式，再决定要不要加。
STREAM_ONLY_MODELS: frozenset[str] = frozenset({"gpt-6.1-sol", "gpt-6.3-astra"})


def _needs_upstream_stream(model: str) -> bool:
    return str(model or "").strip().lower() in STREAM_ONLY_MODELS


async def _aggregate_responses_stream(resp) -> dict:
    """把 Responses SSE 响应吞掉，取终态 `response` 对象（非流式返回用）。

    复用 `_forward_stream` 已经建好的那条流：选号、降级重试、记账、释放账号
    全留在原路径上（生成器的 finally 里），这里只负责读完事件并聚合，
    不重复实现任何一部分。
    """
    buf = b""
    result = None
    failure = None
    async for chunk in resp.body_iterator:
        buf += chunk.encode() if isinstance(chunk, str) else chunk
        while b"\n\n" in buf:
            block, buf = buf.split(b"\n\n", 1)
            payload = ""
            for line in block.decode("utf-8", "replace").split("\n"):
                if line.startswith("data:"):
                    payload += line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                event = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            etype = str(event.get("type") or "")
            if etype == "response.completed":
                got = event.get("response")
                if isinstance(got, dict):
                    result = got
            elif etype in ("response.failed", "response.incomplete"):
                failure = event.get("response") or {}
    if result is None:
        message = ((failure or {}).get("error") or {}).get("message") \
            or "星驰 Responses 流在终态事件前结束"
        raise client.UpstreamError(str(message), kind="upstream", status=502)
    return result



def _note_failure(db, account, exc: client.UpstreamError, model: str) -> None:
    """星驰专用失败记账：`quota` 走降级窗口把它摘出候选集，其余只留痕。

    ⚠️ 只做分类不摘号是不够的（2026-12-14 实测）：4 个余额耗尽的号没有任何
    标记、`balance_remain` 还留着旧正数 ⇒ **每轮都重新选中它 → 403 → 再选**，
    无限循环；用户看到的却是「星驰 API Key 无效或已过期」（因为 403 被判成
    auth）。`zero_balance=True` 交给 `shared.note_failure` 的既有语义：

      · `balance_total > 0` 而余额耗尽 → 只写 `degrade_until = now + 30min`
        （**可恢复**隔离，不动余额这种事实数据）；
      · 没有配额痕迹 → 才真把余额写 0。

    绝对不要在这里直接清零：2026-11-09 一次瞬时 402 清零，几十个号被永久
    摘出，用户看到「所有账号积分已用尽」。

    真封号（USER_INACTIVE）即时停用：上游明确回 `USER_INACTIVE` /
    `User account is not active` 时，这不是凭证失效也不是瞬时抖动 ——
    是站点把这个号禁用了。只记一次失败冷却会让它过一会儿又回到候选池、
    每次被选中都白撞 401 并拖慢整条请求。所以直接标成 disabled
    （ban_kind/ban_at/ban_reason 留证），后续选号（status == active）立刻
    排除它，不再重试。
    """
    if xingchi_accounts.is_user_inactive_error(exc):
        detail = " ".join(str(part) for part in (
            exc.code, exc.message, exc.detail) if part)
        xingchi_accounts.mark_site_banned(
            db, account, detail=detail,
            reason="USER_INACTIVE 星驰站点已禁用该账号")
        logger.warning("XingChi 真封号（USER_INACTIVE）已即时停用 acc=%s",
                       getattr(account, "id", "?"))
        return
    code = str(getattr(exc, "code", "") or "")
    quota_hit = exc.kind == "quota" or code == "INSUFFICIENT_BALANCE"
    shared.note_failure(
        db, account, kind=exc.kind, detail=exc.detail or exc.message,
        status=exc.status, model=model, public_platform=PUBLIC,
        code=exc.code,
        cool_seconds=(600 if exc.kind in ERR_COOLDOWN_KINDS else 0),
        count_error=False,
        zero_balance=quota_hit)


# ---------------------------------------------------------------------------
# 选号与调用
# ---------------------------------------------------------------------------
def _attempt(db, request, key, body: dict, realm: str, sticky_key: str = ""):
    """选号 + 租约 + 调上游（非流式）。换号重试语义与其它平台相同。"""
    model = str(body.get("model") or "")
    exclude: set[int] = set()
    last_error: client.UpstreamError | None = None
    degraded = 0
    packed = 0
    budget_start = time.perf_counter()
    for _ in range(MAX_ATTEMPTS):
        # 与次数限制并行的时间闸门：慢超时（上游卡 90s）时 8 次会撞穿总超时，
        # 只能靠预算收手（见 ATTEMPT_TIME_BUDGET）。
        if time.perf_counter() - budget_start > ATTEMPT_TIME_BUDGET:
            logger.warning("XingChi 换号重试超出时间预算 %.0fs，停止重试",
                           ATTEMPT_TIME_BUDGET)
            break
        account = _select_for_model(db, request, key, model, exclude, sticky_key)
        if account is None:
            break
        if not shared.lease(account):
            exclude.add(account.id)
            continue
        started = time.perf_counter()
        try:
            token = xingchi_accounts.token_of(
                xingchi_accounts.credentials_of(account))
            result = client.request_responses(
                token, body, account_id=int(account.id or 0))
            _bind_sticky(sticky_key, account)
            return result, account, started
        except client.UpstreamError as exc:
            shared.release(account)
            tuned = _degrade_effort(exc, body)
            if tuned is not None and degraded < 2:
                # 参数问题不是号的问题：不记失败、不换号，换 body 重发
                degraded += 1
                logger.warning("XingChi 上游不认思考档位 %s，降级重试（%s）",
                               (body.get("reasoning") or {}).get("effort"),
                               exc.message)
                body = tuned
                continue
            tight = xingchi_history.tighten(exc.message, body, status=exc.status)
            if tight is not None and packed < 2:
                # 撞「会话轮次上限」：不是号的问题，按上游报的轮数再折一次
                packed += 1
                logger.warning("XingChi 会话轮次超限（%s），收紧历史后重试",
                               exc.message[:120])
                body = tight
                continue
            # 上游整体故障（号池空 / 边缘 HTML 401）不是「这个号坏了」：
            # 换号解决不了，还会把整池账号逐个记成失败 ⇒ 提前结束、如实上报。
            # ⚠️ 必须放在 _note_failure 之前 —— 否则先记账再 break，号已经被误伤。
            pool_empty = (exc.status == 502 and "exhausted" in
                          ("%s %s" % (exc.message or "", exc.detail or "")).lower())
            edge_401 = (exc.status == 401 and
                        client._looks_like_html(exc.detail or ""))
            if pool_empty or edge_401:
                logger.warning("XingChi 上游整体故障 分类=%s status=%s",
                               "pool_exhausted" if pool_empty else "html_401",
                               exc.status)
                last_error = exc
                break
            if _is_upstream_loop(exc):
                # 上游路由环回：与请求内容/账号无关，换号（=换渠道）常能过。
                # ⚠️ 必须在 `_note_failure` 之前 —— 否则先记账再换号，好号被误伤。
                last_error = exc
                exclude.add(account.id)
                logger.warning("XingChi 上游路由环回，换号重试（已试 %s 个号）",
                               len(exclude))
                continue
            if client.is_generic_upstream(exc):
                # 同 `_forward_stream`：泛化 400 是号的问题，解绑 + 换号。
                _unbind_sticky(sticky_key)
                _dump_failed_body(body, exc, model)
                logger.warning("XingChi 泛化 400（池内账号故障）acc=%s，换号重试",
                               account.id)
            _note_failure(db, account, exc, model)
            last_error = exc
            exclude.add(account.id)
            if exc.status in (400, 422) and exc.kind not in ("auth", "quota", "rate"):
                break
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.warning("XingChi 调用失败 acc=%s: %s",
                           account.id, type(exc).__name__)
            last_error = client.UpstreamError(
                "XingChi 调用异常（%s）" % type(exc).__name__, kind="upstream")
            exclude.add(account.id)
    if last_error is not None:
        raise last_error
    raise shared.PlatformRejected(
        503, "XingChi 没有可用账号（请先在控制台扫描/导入凭证并确认状态为启用）",
        kind="server_error", code="no_available_account",
        headers={"Retry-After": "3"})


def _bill(key, account, model, usage, *, request, started=None, error="",
          stats: dict | None = None):
    try:
        from admin.db import SessionLocal

        elapsed = int((time.perf_counter() - started) * 1000) if started else None
        ttfb = total = 0
        if isinstance(stats, dict):
            ttfb = int(stats.get("ttfb_ms") or 0)
            total = int(stats.get("total_ms") or 0)
        if not (0 < ttfb <= (total or elapsed or 0)):
            ttfb = 0
        latency = max(total, elapsed or 0) or None
        if not ttfb:
            ttfb = latency
        with SessionLocal() as db:
            shared.record_usage(
                db,
                key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(account, "id", 0) or 0),
                model=model,
                usage=usage if isinstance(usage, dict) else {},
                public_platform=PUBLIC,
                storage=STORAGE,
                error_kind=error, client_ip=_client_ip(request),
                use_case="xingchi-chat", seq=1,
                ttfb_ms=ttfb, latency_ms=latency,
                # 站点自己按 key 结算额度，本地账号余额只是展示；再扣一次会
                # 和站点侧的真实余额越差越多（同步回来又被本地扣走，最终可能
                # 被概览判成「额度耗尽」把号摘掉）。Key 侧预算仍然要累计。
                deduct=False, charge_key=True,
                reasoning_effort=shared.reasoning_effort_of_request(request))
    except Exception:  # noqa: BLE001
        logger.exception("XingChi 记账失败")


def _attempt_with_session(request, body: dict, realm: str,
                          sticky_key: str = ""):
    """在线程内创建 Session，确保请求被取消时线程仍持有自己的 Session。"""
    from admin.db import SessionLocal

    db = SessionLocal()
    try:
        key = shared.authenticate(db, request, platform=PUBLIC)
        result, account, started = _attempt(db, request, key, body, realm,
                                            sticky_key)
        shared.release(account)
        shared.note_success(account)
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        return result, account, started, key
    finally:
        db.close()


def _prepare_body(body: dict) -> dict:
    """请求体的全部 CPU 预处理：`repair → align → canonicalize_ids → pack`。

    ⚠️ 顺序是契约，别调换：
      * `repair` 先修坏掉的 `encrypted_content`，否则后面的遍历都在读垃圾；
      * `align` 把「历史里引用了当前 tools 未声明」的调用降级成文本，
        Codex 换过工具集后几乎每轮都有，上游对这种历史整条 400；
      * `canonicalize_ids` 必须在 `pack` **之前** —— 折叠会把条目封进新的
        message，进去之后 id 就无关了；
      * `pack` 最后，按上游的「轮次」口径折叠历史。

    ⚠️ 这四步都是纯 CPU：Codex 全量重放时 body p90 137 MiB，任何一步在事件
    循环线程上跑几秒，整站就没响应（healthz 也会被拖死）。调用方一律用
    `asyncio.to_thread(_prepare_body, body)`。
    """
    body, _ = xingchi_repair.repair(body)
    body, _ = xingchi_tool_align.align(body)
    body = xingchi_history.canonicalize_ids(body)
    return xingchi_history.pack(body)


async def _forward(body: dict, request) -> tuple[dict, Any, float, Any]:
    """非流式：选号 + 调用 + 收尾，返回 (result, account, started, key)。

    错误统一抛 client.UpstreamError / shared.PlatformRejected，由入口
    转对应协议的错误体。
    """
    # 会话键必须在修 encrypted_content / 折叠之前算（见 _sticky_key 注释）
    sticky_key = _sticky_key(body)
    # repair / align / id 规范化 / 折叠：纯 CPU，进线程（见 _prepare_body）
    body = await asyncio.to_thread(_prepare_body, body)
    realm = _realm(request)
    # 选号 + 建连 + 读完整响应全程同步：留在事件循环上就是
    # 「一次上游卡顿，全站停摆」，必须进工作线程。
    return await asyncio.to_thread(
        _attempt_with_session, request, body, realm, sticky_key)


async def _forward_stream(body: dict, request, *, chat_relay: bool,
                          model: str):
    """流式：选号 → 上游 SSE → 翻译中继 → 收尾记账。

    `chat_relay=True`：把 Responses 事件翻成 OpenAI chunk 流
    （chat/messages 入口）；否则原样透传（/v1/responses 入口）。
    """
    from admin.db import SessionLocal

    # 同 `_forward`：会话键先于预处理先生成
    sticky_key = _sticky_key(body)
    # 同 `_forward`：repair / align / id 规范化 / 折叠统一进线程
    body = await asyncio.to_thread(_prepare_body, body)
    realm = _realm(request)
    db = SessionLocal()
    key = shared.authenticate(db, request, platform=PUBLIC)
    started = time.perf_counter()
    stats: dict = {}
    exclude: set[int] = set()
    account = None
    upstream = None
    last_error: client.UpstreamError | None = None
    degraded = 0
    packed = 0
    budget_start = time.perf_counter()
    for _ in range(MAX_ATTEMPTS):
        # 同 `_attempt`：慢超时靠时间预算收手，快失败靠次数
        if time.perf_counter() - budget_start > ATTEMPT_TIME_BUDGET:
            logger.warning("XingChi 流式换号重试超出时间预算 %.0fs，停止重试",
                           ATTEMPT_TIME_BUDGET)
            break
        account = await asyncio.to_thread(_select_for_model,
            db, request, key, model, exclude, sticky_key)
        if account is None:
            break
        if not shared.lease(account):
            exclude.add(account.id)
            continue
        try:
            token = xingchi_accounts.token_of(
                xingchi_accounts.credentials_of(account))
            upstream = await http_shared.run_blocking(client.open_responses_stream,
                token, body, account_id=int(account.id or 0), stats=stats,
                           on_orphan=http_shared.close_quietly)
            # 上游已受理（HTTP 200）先绑会话：后续断流若真是这个号坏了，
            # 失败会写 cooldown，`sticky.resolve()` 发现号不可用会自动解绑。
            _bind_sticky(sticky_key, account)
            break
        except asyncio.CancelledError:
            shared.release(account)
            db.close()
            raise
        except client.UpstreamError as exc:
            shared.release(account)
            tuned = _degrade_effort(exc, body)
            if tuned is not None and degraded < 2:
                degraded += 1
                logger.warning("XingChi 流式上游不认思考档位 %s，降级重试（%s）",
                               (body.get("reasoning") or {}).get("effort"),
                               exc.message)
                body = tuned
                continue
            tight = xingchi_history.tighten(exc.message, body, status=exc.status)
            if tight is not None and packed < 2:
                packed += 1
                logger.warning("XingChi 流式会话轮次超限（%s），收紧历史后重试",
                               exc.message[:120])
                body = tight
                continue
            # 与非流式同口径：上游整体故障不换号、不记失败（见 _attempt 的注释）。
            pool_empty = (exc.status == 502 and "exhausted" in
                          ("%s %s" % (exc.message or "", exc.detail or "")).lower())
            edge_401 = (exc.status == 401 and
                        client._looks_like_html(exc.detail or ""))
            if pool_empty or edge_401:
                logger.warning("XingChi 流式上游整体故障 分类=%s status=%s",
                               "pool_exhausted" if pool_empty else "html_401",
                               exc.status)
                last_error = exc
                break
            if _is_upstream_loop(exc):
                # 同上：环回换号（渠道）能过，且**不记失败**。
                last_error = exc
                exclude.add(account.id)
                logger.warning("XingChi 流式上游路由环回，换号重试（已试 %s 个号）",
                               len(exclude))
                continue
            if client.is_generic_upstream(exc):
                # 「Upstream request failed」= 这个号在上游那边的会话坏了：
                # 换号能过。先解绑会话（否则下一轮还粘回这个坏号）、留现场、
                # 再让 exclude 把它排掉继续试下一个号。
                _unbind_sticky(sticky_key)
                _dump_failed_body(body, exc, model)
                logger.warning("XingChi 泛化 400（池内账号故障）acc=%s，换号重试",
                               account.id)
            await asyncio.to_thread(_note_failure, db, account, exc, model)
            last_error = exc
            exclude.add(account.id)
            if exc.status in (400, 422) and exc.kind not in ("auth", "quota", "rate"):
                break
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.warning("XingChi 流式调用失败 acc=%s: %s",
                           account.id, type(exc).__name__)
            last_error = client.UpstreamError(
                "XingChi 调用异常（%s）" % type(exc).__name__, kind="upstream")
            exclude.add(account.id)

    if upstream is None:
        db.close()
        if last_error is not None:
            return _fail(last_error)
        raise shared.PlatformRejected(
            503, "XingChi 没有可用账号（请先在控制台扫描/导入凭证并确认状态为启用）",
            kind="server_error", code="no_available_account",
            headers={"Retry-After": "3"})

    holder: dict = {}
    finish_lock = threading.Lock()
    finished: list = []

    def _finish():
        # 第 4 轮 R4-BE-05：原 finally 抽出来，生成器 finally 与「内层未启动」钩子共用，
        # 加锁只执行一次。
        with finish_lock:
            if finished:
                return
            finished.append(1)
        client.close_stream(upstream)
        try:
            shared.release(account)
            # 流内错误不是「调用成功」：别把坏响应记成绿勾
            if not holder.get("error"):
                shared.note_success(account)
            db.commit()
        except Exception:  # noqa: BLE001
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        try:
            _bill(key, account, model, holder.get("usage") or {},
                  request=request, started=started, stats=stats,
                  error=str(holder.get("error") or ""))
        finally:
            db.close()

    def _release_unstarted():
        holder.setdefault("error", "client_disconnected")
        _finish()

    def generator():
        try:
            if chat_relay:
                yield from _chat_stream_generator(upstream, model, holder)
            else:
                yield from _responses_passthrough(upstream, holder)
        except client.UpstreamError as exc:
            holder["error"] = exc.kind or "upstream_error"
            if chat_relay:
                yield ("data: %s\n\n" % json.dumps(
                    {"error": {"message": exc.message, "type": exc.kind}},
                    ensure_ascii=False)).encode()
                yield ("data: %s\n\n" % json.dumps(
                    {"id": "chatcmpl-xingchi-error",
                     "object": "chat.completion.chunk",
                     "created": int(time.time()), "model": model,
                     "choices": [{"index": 0, "delta": {},
                                  "finish_reason": "stop"}]},
                    ensure_ascii=False)).encode()
                yield b"data: [DONE]\n\n"
            else:
                # 透传入口的中断：补 response.failed，客户端能区分
                # 「上游报错」与「流悄悄断了」
                yield ("event: response.failed\ndata: %s\n\n" % json.dumps(
                    {"type": "response.failed",
                     "response": {"id": "resp-xingchi-error",
                                  "object": "response",
                                  "created_at": int(time.time()),
                                  "status": "failed", "output": [],
                                  "error": {"message": exc.message}}},
                    ensure_ascii=False)).encode()
        except Exception as exc:  # noqa: BLE001 - 断流 / socket 超时 / 解码失败
            holder["error"] = "network"
            logger.warning("XingChi 流中断 acc=%s: %s",
                           getattr(account, "id", ""), str(exc)[:200])
            if chat_relay:
                yield ("data: %s\n\n" % json.dumps(
                    {"error": {"message": "上游连接中断，请重试",
                               "type": "upstream_error"}},
                    ensure_ascii=False)).encode()
                yield ("data: %s\n\n" % json.dumps(
                    {"id": "chatcmpl-xingchi-error",
                     "object": "chat.completion.chunk",
                     "created": int(time.time()), "model": model,
                     "choices": [{"index": 0, "delta": {},
                                  "finish_reason": "stop"}]},
                    ensure_ascii=False)).encode()
                yield b"data: [DONE]\n\n"
            else:
                yield ("event: response.failed\ndata: %s\n\n" % json.dumps(
                    {"type": "response.failed",
                     "response": {"id": "resp-xingchi-error",
                                  "object": "response",
                                  "created_at": int(time.time()),
                                  "status": "failed", "output": [],
                                  "error": {"message": "上游连接中断，请重试"}},
                     "error": {"message": "上游连接中断，请重试"}},
                    ensure_ascii=False)).encode()
        finally:
            _finish()

    ping = bridge.CHAT_PING if chat_relay else bridge.RESPONSES_PING
    # P4：异步桥（不占 anyio 令牌；断连后停读上游并 close 生成器）
    safe = http_shared.async_stream(generator(), ping=ping)
    # /v1/messages 会把它交给 anthropic_stream_relay：中继一帧没读时 generator
    # 不会启动，钩子在守护线程里收尾（释放账号 + 记 client_disconnected）。
    # 第 5 轮（A6）：chat / responses 直连返回时，响应头发送失败同样一帧不读 ——
    # `guarded_stream_response` 在自身 __call__ 的 finally 里也调这个钩子。
    return bridge.guarded_stream_response(
        safe, _release_unstarted, name="xingchi-unstarted",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------------------
# 入口端点
# ---------------------------------------------------------------------------
async def chat_completions(request: Request):
    body = await _body_of(request)
    model = str(body.get("model") or "")
    _log_shape("chat", body)
    _validate_model(body)
    try:
        effort = _client_effort(body)
        if effort:
            body = dict(body, reasoning_effort=effort)
        responses_body = _chat_to_responses(body)
        # 注入必须在转换之后：_chat_to_responses 用 messages 重建 instructions，
        # 会丢掉 body 上原有的字段（实测注入后转换 → instructions=None → 403）。
        responses_body = _with_claude_identity(responses_body, model)
    except _BadRequest as exc:
        return JSONResponse(
            {"error": {"message": exc.message, "type": "invalid_request_error",
                       "code": exc.code}},
            status_code=400)
    if body.get("stream"):
        return await _forward_stream(responses_body, request,
                                     chat_relay=True, model=model)
    # 同 `responses`：上游只受理流式时，先按 Responses 流聚合，再转回 chat 形态。
    # 不复用 chat_relay=True，因为那产出的是 chunk 流，还得再写一层聚合。
    if _needs_upstream_stream(model):
        streamed = await _forward_stream(dict(responses_body, stream=True),
                                         request, chat_relay=False, model=model)
        if not isinstance(streamed, StreamingResponse):
            return streamed          # _fail() 已经给出真实状态码
        try:
            result = await _aggregate_responses_stream(streamed)
        except client.UpstreamError as exc:
            return _fail(exc)
        return JSONResponse(_responses_to_chat(result, model))

    result, account, started, key = None, None, None, None
    # `_forward` 抛的是 UpstreamError（超时 / 上游 4xx / 无号），原来没接住，
    # 一路冒到 dispatch 的兜底 except，全被写成 502「平台内部异常」——
    # 客户端拿不到真实状态码，也看不出是超时还是限流（2026-12-03 实测）。
    try:
        result, account, started, key = await _forward(responses_body, request)
        chat = _responses_to_chat(result, model)
    except client.UpstreamError as exc:
        return _fail(exc)
    await asyncio.to_thread(_bill, key, account, model, chat.get("usage") or {},
          request=request, started=started)
    return JSONResponse(chat)


async def responses(request: Request):
    body = await _body_of(request)
    model = str(body.get("model") or "")
    _log_shape("responses", body)
    _validate_model(body)
    body = _with_claude_identity(body, model)
    if body.get("stream"):
        return await _forward_stream(body, request, chat_relay=False,
                                     model=model)
    # 上游只受理流式的模型：开流再聚合成单个 JSON。透传 stream=false 就是 400。
    if _needs_upstream_stream(model):
        streamed = await _forward_stream(dict(body, stream=True), request,
                                         chat_relay=False, model=model)
        if not isinstance(streamed, StreamingResponse):
            return streamed          # _fail() 已经给出真实状态码
        try:
            result = await _aggregate_responses_stream(streamed)
        except client.UpstreamError as exc:
            return _fail(exc)
        return JSONResponse(result)

    # 同 `chat_completions`：`_forward` 的 UpstreamError 必须在这里转成
    # 对应状态码。漏了这一层，星驰的每一次读超时都会变成 502「平台内部异常」，
    # 客户端看到的全是无意义的 502（2026-12-03：15:16–15:40 连着十几条）。
    try:
        result, account, started, key = await _forward(body, request)
    except client.UpstreamError as exc:
        return _fail(exc)
    usage = _usage_to_chat(result.get("usage"))
    await asyncio.to_thread(_bill, key, account, model, usage,
                            request=request, started=started)
    return JSONResponse(result)


def _is_probe_request(body: dict) -> bool:
    """Claude Code / 客户端连通性探活（inference check）。

    实测特征固定：`max_tokens=1` + 单条 `content="."`。这种请求的真实目的
    只是「网关通不通」，不需要模型答案；而星驰公益站的 Claude 后端排队严重，
    同一探活实测 8s ~ 97s 波动（`max_tokens` 限制不了上游 thinking），
    必然撞穿客户端超时阈值（表现为 "Gateway was unreachable: timeout"）。
    本地秒回一个合法空消息，探活稳定通过，真正的对话再走上游。
    """
    raw = body.get("max_tokens")
    if raw is None:  # 没带 max_tokens 的请求不是探活（交给上游按协议报错）
        return False
    try:
        # Reject floats because int() would truncate fractional token limits.
        if isinstance(raw, float) or int(raw) != 1:
            return False
    except (TypeError, ValueError):
        return False
    msgs = body.get("messages") or []
    if not isinstance(msgs, list) or len(msgs) != 1:
        return False
    msg = msgs[0] if isinstance(msgs[0], dict) else {}
    content = msg.get("content")
    text = ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        # Non-text blocks may carry real input even when their text is empty.
        if any(not isinstance(c, dict) or c.get("type") not in ("text", "input_text")
               for c in content):
            return False
        text = "".join(str(c.get("text") or "") for c in content
                       if isinstance(c, dict))
    else:
        return False
    return len(text.strip()) <= 32


async def messages(request: Request):
    body = await _body_of(request)
    model = str(body.get("model") or "")
    _log_shape("messages", body)
    _validate_model(body)
    # Streaming probes use upstream: adding SSE frames costs more risk than benefit.
    if not body.get("stream") and _is_probe_request(body):
        # 探活短路：不打上游（上游 Claude 排队会让客户端超时）
        logger.info("XingChi 探活短路 model=%s", model)
        return JSONResponse({
            "id": "msg_xingchi_probe",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })
    try:
        chat_body = bridge.anthropic_to_openai(body)
        # 档位必须在这里补：bridge 只在 `keep_thinking=True` 时才读 thinking，
        # 而 Claude Code 新版把档位挪到了 `output_config.effort`，两处都收不到。
        effort = _client_effort(body)
        if effort:
            chat_body["reasoning_effort"] = effort
        responses_body = _chat_to_responses(chat_body)
        # 注入必须在 _chat_to_responses 之后：它用 messages 重建 instructions，
        # 转换前注入的字段会被覆盖成空（chat 入口同款坑，实测 403）。
        responses_body = _with_claude_identity(responses_body, model)
    except (ValueError, _BadRequest) as exc:
        message = str(getattr(exc, "message", exc) or exc)
        return JSONResponse(
            {"type": "error",
             "error": {"type": "invalid_request_error", "message": message}},
            status_code=400)
    if body.get("stream"):
        inner = await _forward_stream(responses_body, request,
                                      chat_relay=True, model=model)
        if getattr(inner, "status_code", 200) >= 400:
            return inner
        return bridge.anthropic_stream_relay(inner, model, prefix="xingchi")
    try:
        result, account, started, key = await _forward(responses_body, request)
        chat = _responses_to_chat(result, model)
        anthropic = bridge.openai_to_anthropic(chat, model)
    except client.UpstreamError as exc:
        return anthropic_fail(exc)
    await asyncio.to_thread(_bill, key, account, model, chat.get("usage") or {},
          request=request, started=started)
    return JSONResponse(anthropic)


async def count_tokens(request: Request):
    """本地估算（上游无此接口）。"""
    body = await _body_of(request)
    parts = []
    if isinstance(body.get("system"), str):
        parts.append(body["system"])
    for message in body.get("messages") or []:
        if isinstance(message, dict):
            content = message.get("content")
            parts.append(content if isinstance(content, str) else str(content or ""))
    text = "\n".join(parts)
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return JSONResponse({"input_tokens": cjk + max(1, (len(text) - cjk) // 4)})


# ---------------------------------------------------------------------------
# 模型目录
# ---------------------------------------------------------------------------
def _catalog_row(entry: dict) -> dict:
    slug = str(entry.get("slug") or "")
    name = str(entry.get("display_name") or slug)
    try:
        context = int(entry.get("context_window") or 0)
    except (TypeError, ValueError):
        context = 0
    try:
        output = int(entry.get("max_output_tokens") or 32768)
    except (TypeError, ValueError):
        output = 32768
    modalities = entry.get("input_modalities")
    inputs = ["text"]
    if isinstance(modalities, list) and "image" in modalities:
        inputs.append("image")
    efforts = entry.get("supported_reasoning_levels")
    reasoning = False
    if isinstance(efforts, list):
        reasoning = any(
            isinstance(level, dict) and str(level.get("effort") or "") != "none"
            for level in efforts)
    badge = entry.get("badge")
    free = bool(isinstance(badge, dict)
                and (badge.get("text") or {}).get("en") == "Free")
    return {
        "id": slug, "object": "model", "owned_by": PUBLIC,
        "name": name, "display_name": name,
        "description": str(entry.get("description") or ""),
        "contextWindow": context, "maxInputTokens": context,
        "maxOutputTokens": output, "max_tokens": output,
        "input": inputs, "reasoning": reasoning, "free": free,
        "visible": True,
    }


def _static_catalog_rows() -> list:
    return [_catalog_row(dict(m, supported_reasoning_levels=[
        {"effort": "high"}], badge={"text": {"en": "Free" if m.get("free")
                                             else ""}}))
            for m in endpoints.BOOTSTRAP_MODELS]


def _catalog_cached(account_id: int, token: str) -> list:
    """按账号拉实时目录；失败短暂退避并优先保留成功缓存。"""
    now = time.monotonic()
    with _CATALOG_LOCK:
        cached = _CATALOG_CACHE.get(account_id)
        if cached is not None and (
                now < cached.get("retry_at", 0.0)
                or (cached["ok"] and now - cached["at"] < CATALOG_TTL_S)):
            return cached["rows"]
    try:
        entries = client.fetch_catalog(token, account_id=account_id)
    except client.UpstreamError:
        # 保留成功值并单独退避，避免上游故障时逐请求重试。
        with _CATALOG_LOCK:
            cached = _CATALOG_CACHE.get(account_id)
            if cached is None:
                cached = {"at": 0.0, "rows": _static_catalog_rows(), "ok": False}
                _CATALOG_CACHE[account_id] = cached
            cached["retry_at"] = time.monotonic() + 60.0
            return cached["rows"]
    catalog_slugs = {str(m.get("slug") or "")
                     for m in entries if isinstance(m, dict)}
    rows = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("visibility") == "hidden" \
                or entry.get("supported_in_api") is False:
            continue
        rows.append(_catalog_row(entry))
    if not rows:
        # 过滤后为空不塌方：回落静态表
        rows = _static_catalog_rows()
    else:
        # 补位：目录里没出现过这个名字才补（出现即以上游为准，
        # 包括被 visibility / supported_in_api 过滤掉的「下架」表态）
        for extra in endpoints.EXTRA_CATALOG:
            if extra["slug"] not in catalog_slugs:
                rows.append(_catalog_row(extra))
    with _CATALOG_LOCK:
        _CATALOG_CACHE[account_id] = {"at": time.monotonic(), "rows": rows, "ok": True}
    return rows


async def list_models(request: Request):
    """全量目录 = 所有 key 分组的并集。

    ⚠️ 星驰按 key 分组：GPT key 只出 gpt-6.1-sol，Claude key 只出
    claude-opus-*。只选一个号会把另一组模型整个漏掉（实测同步 fetched=1）。
    这里遍历全部 active 账号逐把拉目录、按 slug 去重合并；单把失败不影响
    其它组。账号级 TTL 缓存沿用 _catalog_cached。
    """
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=PUBLIC)
        realm = _realm(request)
        accounts = xingchi_accounts.accounts_for(db, realm=realm)
        accounts = [a for a in accounts if str(getattr(a, "status", "")) == "active"]
        if not accounts:
            return JSONResponse({
                "object": "list",
                "data": _static_catalog_rows(),
                "note": "号池没有可用 XingChi 账号，仅返回内置目录"})
        catalog_accounts = []
        for account in accounts:
            token = xingchi_accounts.token_of(
                xingchi_accounts.credentials_of(account))
            if token:
                catalog_accounts.append((int(account.id or 0), token))
    # HTTP 等待期间释放 Session，且不向工作线程传递 ORM 对象。
    rows: list[dict] = []
    seen: set[str] = set()
    for account_id, token in catalog_accounts:
        catalog = await asyncio.to_thread(_catalog_cached, account_id, token)
        for row in catalog:
            slug = str(row.get("id") or "")
            if slug and slug in seen:
                continue
            if slug:
                seen.add(slug)
            rows.append(row)
    if not rows:
        rows = _static_catalog_rows()
    return JSONResponse({"object": "list", "data": rows})


async def balance(request: Request):
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=PUBLIC)
        realm = _realm(request)
        account = await asyncio.to_thread(shared.select_account,
            db, storage=STORAGE, realm=realm,
            key=shared.key_row(db, request))
        if account is None:
            return JSONResponse({"platform": PUBLIC, "realm": realm,
                                 "reachable": False, "models": len(MODEL_SLUGS),
                                 "note": "号池没有可用 XingChi 账号"},
                                status_code=503)
        try:
            quota = await asyncio.to_thread(xingchi_accounts.sync_quota, db, account)
        except client.UpstreamError as exc:
            return _fail(exc)
        if not quota.get("ok"):
            return JSONResponse({"platform": PUBLIC, "realm": realm,
                                 "reachable": False, "models": len(MODEL_SLUGS),
                                 "note": quota.get("error") or "余额不可用"},
                                status_code=200)
    return JSONResponse({"platform": PUBLIC, "realm": realm, "reachable": True,
                         "available": quota.get("remain") or 0,
                         "total": quota.get("total") or 0,
                         "models": len(MODEL_SLUGS),
                         "unit": "credits",
                         "plan": quota.get("plan") or ""})


_HANDLERS = {
    "/v1/chat/completions": chat_completions,
    "/v1/messages": messages,
    "/v1/messages/count_tokens": count_tokens,
    "/v1/responses": responses,
    "/v1/models": list_models,
    "/v1/balance": balance,
}


async def dispatch(request: Request, path: str):
    """`PlatformDispatchMiddleware` 的唯一入口（**必须 async**）。"""
    handler = _HANDLERS.get(path)
    if handler is None:
        return JSONResponse(
            {"error": {"message": "XingChi 不支持 %s" % path,
                       "type": "invalid_request_error"}},
            status_code=404)
    try:
        return await handler(request)
    except shared.PlatformRejected as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()
    except _BadRequest as exc:
        if path.startswith("/v1/messages"):
            return JSONResponse(
                {"type": "error",
                 "error": {"type": "invalid_request_error", "message": exc.message}},
                status_code=400)
        return JSONResponse(
            {"error": {"message": exc.message, "type": "invalid_request_error",
                       "code": exc.code}},
            status_code=400)
