"""Trae `/v1/*` 分发入口。

多端点协议转换是这次接入**必须复刻**的能力，也是 trae 目录存在的理由：

    /v1/chat/completions        OpenAI Chat Completions（流式 / 非流式）
    /v1/responses               OpenAI Responses（Codex / Claude Code）
    /v1/messages                Anthropic Messages（Claude Code / SDK）
    /v1/messages/count_tokens   Anthropic token 计数
    /v1/models                  模型清单
    /v1/balance                 额度

上游只有一种协议（`llm_raw_chat` 的 SSE 信封流），四套客户端协议在
`core/protocol.py` 里双向转换，因此任意端点之间不需要两两实现。

**复用系统能力的部分**（不重复实现）：
    Key 校验与配额   admin.security.get_key_row / check_quota
    号池与选号       admin.pool + services/pool.select
    在途租约/粘性    admin.pool.POOL
    用量与积分       usage_logs + api_keys.credit_used
    请求指标         admin.request_metrics

**首片段交接**：`_run()` 会消费渲染器的第一个片段，用来判断「这次尝试到底
成不成功」——上游的鉴权/风控/额度错误都是在**流内部**以 `event: error` 出现
的，不先读一帧就无法区分「成功」与「HTTP 200 + 业务错误」。因此响应对象
留在 holder 里，交给 `_tail()` 继续读完，而不是重新发一次请求。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session

from admin import http_shared
from admin.client_ip import request_ip
from admin.db import SessionLocal
from admin.platform import registry
from admin.platform import protocol_bridge as bridge
from admin.platform.registry import get as get_platform
from admin.pool import POOL
from admin.security import check_quota, get_key_row
from admin.platform.trae.core import catalog, client, protocol
from admin.platform.trae.services import pool as trae_pool

logger = logging.getLogger("admin.platform.trae.gateway")

#: 落库平台（两个区共用）
PLATFORM = "trae"
#: 对外平台 id（国内版 / 国际版各自算一个平台）
CN_ID = "trae-cn"
INTL_ID = "trae-intl"
#: 存储层的区域键
REALM_KEYS = ("cn", "intl")

#: 本网关负责的路径。
PATHS = frozenset({
    "/v1/chat/completions", "/v1/responses", "/v1/messages",
    "/v1/messages/count_tokens", "/v1/models", "/v1/balance",
})

#: 端点 -> usage_logs.use_case
USE_CASE = {
    "/v1/chat/completions": "trae-chat",
    "/v1/responses": "trae-responses",
    "/v1/messages": "trae-messages",
    "/v1/models": "trae-models",
    "/v1/balance": "trae-balance",
}

#: 单请求最多换几个号。Trae 的失败判定很快（不像 WorkBuddy 要等静默超时），
#: 因此允许比全局更多次尝试；仍有上限，避免把一次请求放大成风暴。
MAX_ATTEMPTS = 4


class GatewayError(Exception):
    """本层的拒绝（鉴权 / 参数 / 无可用账号），统一转成对应协议的错误体。"""

    def __init__(self, status: int, message: str, *, kind="invalid_request_error",
                 code: str = "", headers: dict | None = None):
        self.status = status
        self.message = message
        self.kind = kind
        self.code = code
        self.headers = headers or {}
        super().__init__(message)

    def openai(self) -> JSONResponse:
        body = {"error": {"message": self.message, "type": self.kind}}
        if self.code:
            body["error"]["code"] = self.code
        return JSONResponse(status_code=self.status, content=body,
                            headers=self.headers)

    def anthropic(self) -> JSONResponse:
        return JSONResponse(
            status_code=self.status,
            content={"type": "error",
                     "error": {"type": self.kind, "message": self.message}},
            headers=self.headers)


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def resolve_target(request: Request, payload: dict | None, key) -> tuple[str, str]:
    """解析 `(realm, model)`。

    区域优先级：中间件解析结果（`X-Platform: trae-cn`）> 显式
    `X-Realm` / `?realm=` > 模型名自带区域 > 目录归属 > Key 绑定 > 默认区。

    注意现在**国内版与国际版是两个平台**（`trae-cn` / `trae-intl`），
    中间件已经按平台把 `realm` 定下来了，这里通常只是把它取出来用。
    """
    spec = get_platform(PLATFORM)
    model = ""
    if isinstance(payload, dict):
        model = str(payload.get("model") or "")
    if not model:
        model = str(request.query_params.get("model") or "")

    realm = ""
    # 最优先：中间件按平台选择器解析出的区域（`trae-cn` -> cn）。
    state_realm = getattr(getattr(request, "state", None), "realm", "") or ""
    if state_realm and state_realm in REALM_KEYS:
        realm = state_realm
    if not realm:
        for candidate in (request.headers.get("x-realm"),
                          request.query_params.get("realm")):
            if candidate:
                normalized = registry.normalize_realm(spec, candidate) if spec else ""
                if normalized:
                    realm = normalized
                    break

    # 模型名可以写成 `trae:cn/deepseek-V3`（老写法）或 `trae-cn/deepseek-V3`
    if "/" in model:
        head, _, tail = model.partition("/")
        head = head.strip().lower()
        if head in (PLATFORM, CN_ID, INTL_ID) or ":" in head:
            prefix_platform, _, prefix_realm = head.partition(":")
            if prefix_platform == PLATFORM and prefix_realm and not realm:
                realm = registry.normalize_realm(spec, prefix_realm) if spec else ""
            elif prefix_platform == CN_ID:
                realm = realm or "cn"
            elif prefix_platform == INTL_ID:
                realm = realm or "intl"
            if realm:
                model = tail.strip()

    if not realm:
        realm = catalog.realm_for(model)
    if not realm and key is not None:
        bound = str(getattr(key, "platform", "") or "")
        parsed_platform, parsed_realm = registry.resolve(bound) if bound else ("", "")
        if parsed_realm:
            realm = parsed_realm
    if not realm:
        # 两个平台都固定了区域，取当前请求实际来自哪个平台
        active = getattr(getattr(request, "state", None), "platform", "") or ""
        active_spec = get_platform(active) if active else None
        if active_spec and active_spec.realm:
            realm = active_spec.realm
    if not realm:
        realm = "cn"
    return realm, model


def _auth(db: Session, request: Request):
    # 进程内自发的调用（「同步模型」经 models._catalog_of 复用本平台的
    # list_models）：不验 Key，返回 None。调用方对 key 的用法都是
    # `getattr(key, …, default)` / 判空，None 安全；`resolve_target` 会
    # 退回到读 `x-platform` 头，与带 Key 时选到的平台一致。
    #
    # 不加这一段，Trae 的模型同步永远 401，表现为「同步模型后
    # Trae 一条模型都进不来」（实测 2026-10-31）。
    from admin.platform import shared

    if shared.internal(request):
        return None
    api_key = request.headers.get("x-api-key")
    if not api_key:
        authorization = request.headers.get("authorization") or ""
        if authorization.startswith("Bearer "):
            api_key = authorization[7:].strip()
    if not api_key:
        raise GatewayError(401, "缺少 API Key", kind="auth_error")
    key = get_key_row(db, api_key)
    if key is None:
        raise GatewayError(401, "无效 API Key", kind="auth_error")
    try:
        check_quota(key)
    except Exception as exc:  # HTTPException(402/403)
        detail = getattr(exc, "detail", {}) or {}
        error = detail.get("error") if isinstance(detail, dict) else None
        raise GatewayError(getattr(exc, "status_code", 403),
                           (error or {}).get("message") or "Key 不可用",
                           code=(error or {}).get("code", "")) from None

    # 风控哨兵熔断：平台被暂停时**直接拒绝，不打上游、不消耗额度**。
    # 这是「及时止损」的落点 —— 上游连坐封号时，继续送请求只会扩大损失。
    try:
        from admin.platform import sentinel_router
        active = getattr(getattr(request, "state", None), "platform", "") or ""
        hold = sentinel_router.paused(active or PLATFORM)
        if hold:
            raise GatewayError(
                503, "该平台已被风控哨兵暂停：%s" % (hold.get("reason") or "疑似连坐封控"),
                kind="server_error", code="upstream_paused",
                headers={"Retry-After": "60",
                         "X-Sentinel-Paused": "1"})
    except GatewayError:
        raise
    except Exception:  # noqa: BLE001 - 哨兵故障不能阻断转发
        pass
    return key


def _client_ip(request: Request) -> str:
    try:
        return request_ip(request)
    except Exception:  # noqa: BLE001
        return ""


#: SOLO 通道**首包**最长等待（秒）。上游正常 1~3 秒就有事件，
#: 超过这个时间基本是排队或卡死，早点换号比干等划算。
_SOLO_FIRST_BYTE_S = 45.0
#: SOLO 通道**两次实质输出之间**的最大间隔（秒）。
#: 上游会零散发 timing/metadata 心跳，socket 读超时抓不到它，
#: 只能靠这个看门狗判「卡住」。
_SOLO_CONTENT_GAP_S = 60.0


def _timeout() -> float:
    from admin.config import settings
    # 静默空闲上限：**不是总时长**。上游深度思考（静默 3~4 分钟）期间
    # 只要还没有实质输出，也不允许在这里被掐断 —— 看门狗只在
    # 「首包之后长时间无任何实质输出」时介入，且思考链也算进展。
    try:
        return float(getattr(settings, "STREAM_IDLE_TIMEOUT", 600) or 600)
    except Exception:  # noqa: BLE001
        return 600.0


def _tool_names(tools) -> set[str] | None:
    names = set()
    for tool in tools or ():
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(fn.get("name") or "").strip()
        if name:
            names.add(name)
    return names or None


def _tool_system_prompt(tools) -> str:
    """把工具清单渲染成提示词，让上游按约定格式吐 tool_calls。

    Trae raw chat 没有结构化工具协议，只能用文本约定；`core/protocol` 负责
    把约定格式解析回真正的 tool_calls。
    """
    specs = []
    for tool in tools or ():
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        specs.append({"name": name,
                      "description": str(fn.get("description") or ""),
                      "parameters": fn.get("parameters")
                      or {"type": "object", "properties": {}}})
    if not specs:
        return ""
    return (
        "你可以调用工具。需要调用工具时，**只**输出下面这一种格式，"
        "不要输出任何解释、前后缀或 markdown 代码块：\n"
        "%s[{\"name\":\"工具名\",\"parameters\":{...}}]%s\n"
        "可以一次输出多个调用（JSON 数组）。不需要调用工具时正常回答。\n"
        "可用工具（JSON Schema）：\n%s"
    ) % (protocol.TOOL_BEGIN, protocol.TOOL_END,
         json.dumps(specs, ensure_ascii=False))


# ---------------------------------------------------------------------------
# 上游调用（含换号重试）
# ---------------------------------------------------------------------------
def _run(db: Session, *, realm: str, model: str, body: dict, key,
         render, sticky_key: str, use_case: str):
    """选号 -> 请求 -> 渲染首个片段，失败按 Trae 错误码换号重试。

    `render(resp, holder)` 必须是**生成器函数**：返回一个迭代器，首个片段
    用来判定成功与否。响应对象与渲染器都留在 holder 里，成功时交给调用方
    继续消费（`_tail`），失败时由这里关闭。

    返回 `(account, holder, first_chunk, attempted, ttfb_ms)`。
    """
    exclude: set[int] = set()
    last_error: client.UpstreamError | None = None
    attempted = 0
    started = time.perf_counter()

    for _ in range(MAX_ATTEMPTS):
        account = trae_pool.select(
            db, realm=realm, model=model, exclude_ids=exclude, sticky_key=sticky_key,
            account_id=getattr(key, "account_id", None),
            key_id=getattr(key, "id", None), key=key)
        if account is None:
            break
        if not POOL.acquire_account(account):
            exclude.add(account.id)
            continue
        attempted += 1
        try:
            creds = trae_pool.credentials(db, account)
            resp = client.open_chat(creds, realm, body, timeout=_timeout())
        except client.UpstreamError as exc:
            POOL.release(account)
            outcome = trae_pool.note_failure(db, account, exc, model=model)
            last_error = exc
            exclude.add(account.id)
            logger.info("trae 换号 acc=%s kind=%s detail=%s", account.id, exc.kind,
                        exc.detail[:120])
            if not outcome.get("retry", True):
                break
            continue
        except Exception as exc:  # noqa: BLE001 - 传输层意外
            POOL.release(account)
            last_error = client.UpstreamError("network", str(exc), None, kind="network")
            exclude.add(account.id)
            continue

        holder = {"requested_model": model, "idle_timeout": _timeout(),
                  "account_id": account.id, "uid": account.uid,
                  # 租约键必须与 POOL.acquire_account 用的键一致：空 UID 账号是
                  # "id:<id>"，只存 uid 的话 _release() 会在空串上释放，名额只借不还。
                  "key": POOL.key_for(account), "realm": realm,
                  "credentials": creds, "_resp": resp}
        iterator = render(resp, holder)
        try:
            first = next(iterator, None)
        except client.UpstreamError as exc:
            POOL.release(account)
            _close(resp)
            outcome = trae_pool.note_failure(db, account, exc, model=model)
            last_error = exc
            exclude.add(account.id)
            if not outcome.get("retry", True):
                break
            continue
        except Exception as exc:  # noqa: BLE001
            POOL.release(account)
            _close(resp)
            logger.exception("trae 渲染异常 acc=%s: %s", account.id, exc)
            last_error = client.UpstreamError("render", str(exc), None, kind="network")
            exclude.add(account.id)
            continue

        # 首个片段已产出：本次尝试成功，后续不再换号（否则客户端会看到重复正文）。
        trae_pool.note_success(db, account)
        holder["_iterator"] = iterator
        ttfb_ms = int((time.perf_counter() - started) * 1000)
        return account, holder, first, attempted, ttfb_ms

    message = (last_error.message if last_error
               else "号池里没有可用的 Trae 账号（请先在控制台导入并确认状态为启用）")
    status = (last_error.status if last_error and last_error.status else 503)
    raise GatewayError(status if status >= 400 else 502, message,
                       kind="upstream_error" if last_error else "server_error",
                       code=str(last_error.code) if last_error else "no_account",
                       headers={"Retry-After": "3"} if status >= 500 else {})


def _close(resp) -> None:
    try:
        resp.close()
    except Exception:  # noqa: BLE001
        pass


def _tail(holder, first, *, stream: bool):
    """把「首片段 + 剩余片段」接起来，结束时释放租约并记账。"""
    try:
        if first is not None:
            yield first
        for chunk in holder.get("_iterator") or ():
            if chunk is not None:
                yield chunk
    finally:
        _close(holder.get("_resp"))
        holder["_iterator"] = None


def _abandon_run(result) -> None:
    """`_run` 的等待方已被取消时的收尾（交给 `http_shared.run_blocking(on_orphan=)`）。

    `_run` 放进线程后，请求可以在它返回前被取消（断连检测、超时、进程排空）；
    线程照样跑完、拿到账号租约并打开上游连接，却没人接手 —— 这里关掉上游、还租约。
    """
    try:
        _account, holder, _first, _attempted, _ttfb = result
    except Exception:  # noqa: BLE001
        return
    _close(holder.get("_iterator"))
    _close(holder.get("_resp"))
    _release(holder)


def _release(holder) -> None:
    # 优先用 acquire 时记下的租约键（空 UID 账号 = "id:<id>"），
    # 老 holder（没有 key）才回落 uid。
    try:
        POOL.release(holder.get("key") or holder.get("uid") or "")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------
async def _solo_chat(request, db, key, payload, realm, model, messages,
                      wants_stream, allowed, target="chat"):
    """SOLO / Agent 通道（`/api/agent/v3/llm_utils_chat`）。

    只有这条通道能调 `deepseek-v4.1-flash` 这类 Agent 模型 —— v1 的
    `llm_raw_chat` 对它们一律 4023。上游 SSE 的事件格式也不同：
    `event:output` + `data:{"response":..., "reasoning_content":...}`，
    这里翻译成 OpenAI 的 `choices[].delta`。

    `target` 指定**对外协议**：
      · `chat`      OpenAI `chat.completion.chunk`
      · `responses` OpenAI Responses 事件（`response.output_text.delta`）
      · `messages`  Anthropic（`content_block_delta` / `message_start`）

    不做这层转换的话，`/v1/messages` 会吐 OpenAI 帧，Anthropic 客户端
    解析不了（实测拿到 200 但正文是空的）。
    """
    import json as _json

    from admin.platform.trae.core import solo as trae_solo
    from fastapi.responses import JSONResponse, StreamingResponse

    # P1：选号 / 取凭证都是同步 DB（取凭证可能还要续签打上游），放进线程。
    account = await asyncio.to_thread(
        trae_pool.select, db, realm=realm, key_id=getattr(key, "id", None),
        account_id=getattr(key, "account_id", None))
    if account is None:
        raise GatewayError(503, "号池里没有可用的 Trae 账号（请先导入并确认状态为启用）",
                           kind="server_error", code="no_account")
    creds = await asyncio.to_thread(trae_pool.credentials, db, account)
    started = time.perf_counter()

    msg_id = "msg_solo_" + str(int(time.time() * 1000))
    anthropic_started = {"done": False}
    # ---- SOLO 工具调用的分片缓冲（按上游 index 分槽）----
    # messages/responses 目标必须等 id+name 齐了才能开块（参数是
    # 多帧拼接的）；约束与 `protocol_bridge` 对 OpenAI 流的处理一致。
    # 此前 SOLO 路径把工具调用拼成 JSON 文本塞给客户端（「协议差异
    # 太大，客户端自己解析」）—— Claude Code / Codex 根本不认，
    # 表现就是 SOLO 模型跑任务时工具一轮直接断。
    solo_tool_buf: dict = {}
    solo_next_block = [1]      # 0 号块留给正文
    solo_text_open = [False]
    solo_text_block = [0]
    solo_any_tool = [False]

    def _solo_args_delta(slot) -> str:
        """把缓冲里还没发出去的参数片段发成增量帧。"""
        piece = slot.get("buf", "")[slot.get("flushed", 0):]
        slot["flushed"] = len(slot.get("buf", ""))
        if target == "messages":
            return "data: %s\n\n" % _json.dumps(
                {"type": "content_block_delta", "index": slot["block"],
                 "delta": {"type": "input_json_delta", "partial_json": piece}},
                ensure_ascii=False)
        return "data: %s\n\n" % _json.dumps(
            {"type": "response.function_call_arguments.delta",
             "item_id": slot["item_id"], "output_index": slot["out_index"],
             "delta": piece}, ensure_ascii=False)

    def _solo_flush_tool(slot) -> list[str]:
        """冲刷一个还没开块的工具槽（流结束前 id/name 一直没凑齐的兜底）。"""
        out = _solo_open_tool(slot)
        if slot["buf"]:
            out.append(_solo_args_delta(slot))
        if target == "messages":
            out.append("data: %s\n\n" % _json.dumps(
                {"type": "content_block_stop", "index": slot.get("block", -1)},
                ensure_ascii=False))
        else:
            out.append("data: %s\n\n" % _json.dumps(
                {"type": "response.output_item.done",
                 "output_index": slot.get("out_index", 1),
                 "item": {"type": "function_call", "id": slot.get("item_id", ""),
                          "call_id": slot.get("id", ""),
                          "name": slot.get("name", "") or "unknown",
                          "arguments": slot.get("buf", ""), "status": "completed"}},
                ensure_ascii=False))
        return out

    def _solo_open_tool(slot) -> list[str]:
        """id+name 齐了：开工具块 / 加输出项，并把已缓冲的参数发出去。"""
        out = []
        if target == "messages":
            if solo_text_open[0]:
                out.append("data: %s\n\n" % _json.dumps(
                    {"type": "content_block_stop", "index": solo_text_block[0]},
                    ensure_ascii=False))
                solo_text_open[0] = False
            slot["block"] = solo_next_block[0]
            solo_next_block[0] += 1
            out.append("data: %s\n\n" % _json.dumps(
                {"type": "content_block_start", "index": slot["block"],
                 "content_block": {"type": "tool_use",
                                   "id": slot["id"] or ("call_%d" % slot.get("_n", 0)),
                                   "name": slot["name"] or "unknown",
                                   "input": {}}},
                ensure_ascii=False))
        else:
            slot["item_id"] = "fc_solo_%d_%d" % (int(time.time() * 1000),
                                                 slot.get("_n", 0))
            slot["out_index"] = 1
            out.append("data: %s\n\n" % _json.dumps(
                {"type": "response.output_item.added",
                 "output_index": slot["out_index"],
                 "item": {"type": "function_call", "id": slot["item_id"],
                          "call_id": slot["id"] or ("call_%d" % slot.get("_n", 0)),
                          "name": slot["name"] or "unknown",
                          "arguments": "", "status": "in_progress"}},
                ensure_ascii=False))
        slot["added"] = True
        # 开块时只补发**已缓冲**的参数；stop / output_item.done 必须等
        # 流结束（finish 段统一关闭）—— SOLO 的参数是多帧增量，
        # 这里提前关闭会让后续 input_json_delta / arguments.delta
        # 落在已关闭的块上，收尾还会重复发一次关闭（协议违例）。
        if slot.get("buf"):
            out.append(_solo_args_delta(slot))
        return out
        return out

    def render_event(event) -> str:
        """把 SOLO 事件翻成**目标协议**的 SSE 帧。

        三种出口格式差异很大，不能只发 OpenAI 帧：
          · chat      -> `choices[].delta`
          · responses -> `response.output_text.delta`
          · messages  -> `content_block_delta`（Anthropic）
        """
        reasoning = str(event.get("reasoning_content") or "")
        text = str(event.get("response") or "")
        # **SOLO 的 tool_calls 是 `function_call` 子对象**，与 OpenAI 的
        # `function` 不同；而且参数是分片增量（`arguments` 多帧拼接）。
        # 不转换的话客户端拿到的是未知形状，只能忽略 → 任务不执行。
        raw_tc = event.get("tool_calls")
        if isinstance(raw_tc, list) and raw_tc:
            converted = []
            for item in raw_tc:
                if not isinstance(item, dict):
                    continue
                fc = item.get("function_call")
                if not isinstance(fc, dict):
                    fc = item.get("function") if isinstance(item.get("function"), dict) else {}
                piece = {
                    "index": int(item.get("index") or 0),
                    "type": "function",
                    "function": {
                        "name": str(fc.get("name") or ""),
                        "arguments": str(fc.get("arguments") or ""),
                    },
                }
                if item.get("id"):
                    piece["id"] = str(item["id"])
                converted.append(piece)
            if converted:
                # 走 chat 协议时直接塞进 delta；其它协议下面各自处理
                if target == "chat":
                    chunk = {"id": "chatcmpl-solo",
                             "object": "chat.completion.chunk",
                             "created": int(time.time()), "model": model,
                             "choices": [{"index": 0,
                                          "delta": {"tool_calls": converted},
                                          "finish_reason": None}]}
                    return "data: %s\n\n" % _json.dumps(chunk, ensure_ascii=False)
                # anthropic / responses 协议：分片缓冲 → tool_use 块 /
                # function_call 输出项。原来拼成 JSON 文本塞给客户端，
                # Claude Code / Codex 都不认 —— 工具一轮直接断。
                solo_any_tool[0] = True
                frames_out: list[str] = []
                for n, call in enumerate(converted):
                    # ⚠️ 槽位字段必须**一次给全**：原来只放 {"_n": n}，其余字段
                    # 靠惰性赋值 —— `_solo_args_delta` 直接读 `slot["flushed"]`、
                    # `_solo_flush_tool` 直接读 `slot["buf"]`，带参工具的第二片
                    # 增量（或零参工具的收尾）当场 KeyError，SOLO 工具调用
                    # 100% 中途断流（冒烟套件 test_platform_smoke 抓出来的）。
                    slot = solo_tool_buf.setdefault(int(call.get("index") or n), {
                        "_n": n, "id": "", "name": "", "buf": "",
                        "flushed": 0, "added": False, "block": -1,
                        "item_id": "", "out_index": 0})
                    if call.get("id"):
                        slot["id"] = str(call["id"])
                    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                    if fn.get("name"):
                        slot["name"] = slot.get("name", "") + str(fn["name"])
                    piece = str(fn.get("arguments") or "")
                    if piece:
                        slot["buf"] = slot.get("buf", "") + piece
                    if not slot.get("added"):
                        if slot.get("id") and slot.get("name"):
                            frames_out.extend(_solo_open_tool(slot))
                        # id/name 未齐：继续等下一片
                    elif len(slot.get("buf", "")) > slot.get("flushed", 0):
                        frames_out.append(_solo_args_delta(slot))
                return "".join(frames_out)

        if not reasoning and not text:
            return ""

        # ---- Anthropic `messages` ----
        if target == "messages":
            frames = []
            if not anthropic_started["done"]:
                anthropic_started["done"] = True
                frames.append({
                    "type": "message_start",
                    "message": {"id": msg_id, "type": "message",
                                "role": "assistant", "model": model,
                                "content": [], "stop_reason": None,
                                "usage": {"input_tokens": 0, "output_tokens": 0}},
                })
                frames.append({"type": "content_block_start", "index": 0,
                               "content_block": {"type": "text", "text": ""}})
                solo_text_open[0] = True
                solo_text_block[0] = 0
            elif solo_any_tool[0] and not solo_text_open[0]:
                # 工具块之后再来的正文：0 号块已关，开新 text 块
                solo_text_open[0] = True
                solo_text_block[0] = solo_next_block[0]
                solo_next_block[0] += 1
                frames.append({"type": "content_block_start",
                               "index": solo_text_block[0],
                               "content_block": {"type": "text", "text": ""}})
            piece = text or reasoning
            frames.append({"type": "content_block_delta", "index": solo_text_block[0],
                           "delta": {"type": "text_delta", "text": piece}})
            return "".join("data: %s\n\n" % _json.dumps(f, ensure_ascii=False)
                           for f in frames)

        # ---- OpenAI `responses` ----
        if target == "responses":
            chunks = []
            if not anthropic_started["done"]:
                anthropic_started["done"] = True
                chunks.append({"type": "response.created",
                               "response": {"id": msg_id, "object": "response",
                                            "status": "in_progress",
                                            "model": model, "output": []}})
            piece = text or reasoning
            chunks.append({"type": "response.output_text.delta",
                           "item_id": msg_id, "output_index": 0,
                           "content_index": 0, "delta": piece})
            return "".join("data: %s\n\n" % _json.dumps(c, ensure_ascii=False)
                           for c in chunks)

        # ---- OpenAI `chat`（原生）----
        delta = {}
        if reasoning:
            delta["reasoning_content"] = reasoning
        if text:
            delta["content"] = text
        chunk = {"id": "chatcmpl-solo", "object": "chat.completion.chunk",
                 "created": int(time.time()), "model": model,
                 "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
        return "data: %s\n\n" % _json.dumps(chunk, ensure_ascii=False)

    def _open_solo():
        try:
            return trae_solo.open_stream(creds, model, messages,
                                         max_tokens=payload.get("max_tokens") or 0,
                                         tools=payload.get("tools") or None,
                                         timeout=_timeout())
        except Exception as exc:  # noqa: BLE001
            trae_pool.note_failure(db, account, exc, model=model)
            raise GatewayError(502, "SOLO 通道调用失败：%s" % str(exc)[:200],
                               kind="upstream_error") from exc

    # P1：建连 + 等响应头是同步 urllib（超时 600s），不能占着事件循环。
    resp = await http_shared.run_blocking(_open_solo, on_orphan=_close)

    if wants_stream:
        def generator():
            finish = "stop"
            saw_tool = False
            usage: dict = {}
            # 首包时间：**第一个上游事件到达**。
            first_event_at = None
            # **首个正文/工具**到达时刻 —— 这才是 TTFT 的正确定义。
            #
            # SOLO 会先吐 `reasoning_content`（思考链），正文要晚得多。
            # 实测同一个请求：首个思考事件 1.3 秒，首个正文 **22 秒**。
            # 用首个事件当 TTFT，等于说「1.3 秒就出字了」，跟客户端看到的
            # 完全不一致，而且解码段被算成 22 秒，TPS 只有 73（真实约 1000）。
            first_content_at = None
            last_content_at = None
            # ---- 看门狗：**首包之后长时间没有实质输出就判卡死** ----
            #
            # 实测有这种病态请求：`ttfb=2473ms`（首包正常），
            # 但之后 **296 秒一个正文 token 都没出**，一直挂到 300 秒总时限
            # 才断（`out=0`）。上游会零星发 timing/metadata 事件，
            # 所以 socket 读超时永远不会触发 —— 必须自己看门狗。
            #
            # 判据是「实质输出」：正文 / 思考链 / 工具调用都算有进展，
            # 只有这些都没有才认为卡住。
            watchdog: list = [None]

            def _arm_watchdog(seconds: float):
                """重置看门狗：`seconds` 内没有实质输出就关掉上游连接。"""
                if watchdog[0] is not None:
                    try:
                        watchdog[0].cancel()
                    except Exception:  # noqa: BLE001
                        pass
                timer = threading.Timer(seconds, _kill_stalled)
                timer.daemon = True
                watchdog[0] = timer
                timer.start()

            def _kill_stalled():
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass

            def _disarm_watchdog():
                if watchdog[0] is not None:
                    try:
                        watchdog[0].cancel()
                    except Exception:  # noqa: BLE001
                        pass
                    watchdog[0] = None

            try:
                # 首包最多等 FIRST_BYTE_S 秒；拿到首包后按 CONTENT_GAP_S 计。
                _arm_watchdog(_SOLO_FIRST_BYTE_S)
                for event in trae_solo.iter_events(resp):
                    if first_event_at is None:
                        first_event_at = time.perf_counter()
                    code = event.get("code")
                    # 同上：code 可能是 dict，不能用 `in`
                    if code is not None and code is not False and not (
                            isinstance(code, (int, float)) and code == 0) and not (
                            isinstance(code, str) and not code.strip()) and not (
                            isinstance(code, (dict, list)) and not code):
                        yield ("data: %s\n\n" % _json.dumps(
                            {"error": {"message": event.get("message") or "upstream error",
                                       "type": "upstream_error"}},
                            ensure_ascii=False))
                        break
                    if event.get("finish_reason"):
                        finish = str(event["finish_reason"])
                    # 收到工具调用就把收尾语义改成 `tool_calls`：
                    # 客户端据此知道「该执行工具了」，而不是「说完了」。
                    if isinstance(event.get("tool_calls"), list) and event["tool_calls"]:
                        saw_tool = True
                    if "prompt_tokens" in event:
                        # 保留上游给的缓存命中等字段（只抄三个键会把它们丢掉）
                        usage = {k: v for k, v in event.items()
                                 if k.endswith("_tokens") or k in (
                                     "cached_tokens", "prompt_tokens_details",
                                     "completion_tokens_details",
                                     "cache_read_input_tokens",
                                     "cache_creation_input_tokens",
                                     "prompt_cache_hit_tokens",
                                     "credit", "credits", "cost")}
                        usage["prompt_tokens"] = int(event.get("prompt_tokens") or 0)
                        usage["completion_tokens"] = int(event.get("completion_tokens") or 0)
                        usage["total_tokens"] = int(event.get("total_tokens") or 0)
                        try:
                            from upstream_compat import normalize_usage_cache

                            normalize_usage_cache(usage)
                        except Exception:  # noqa: BLE001
                            pass
                    # 有实质输出就重置看门狗（正文/思考/工具都算进展）
                    if (event.get("response") or event.get("reasoning_content")
                            or event.get("tool_calls")):
                        _arm_watchdog(_SOLO_CONTENT_GAP_S)
                    # TTFT 认**首个 token（正文/思考/工具）**：思考链也是
                    # 用户能看到的输出流，且 completion_tokens 里包含
                    # reasoning_tokens —— 分母必须同口径，否则思考模型的
                    # 解码段只剩末尾几百毫秒，TPS 直接被判「量不出来」。
                    if (event.get("response") or event.get("tool_calls")
                            or event.get("reasoning_content")):
                        _now_c = time.perf_counter()
                        if first_content_at is None:
                            first_content_at = _now_c
                        last_content_at = _now_c
                    frame = render_event(event)
                    if frame:
                        yield frame
                if saw_tool and finish in ("", "stop"):
                    finish = "tool_calls"
                # 估算积分：客户端底部「消耗 N 积分」读 credit/credits/cost。
                # 上游 SOLO 事件里没有积分类字段，按倍率补一个。
                credit = 0.0
                try:
                    from admin.db import SessionLocal
                    from admin.platform.shared import credits_for

                    _toks = int((usage or {}).get("total_tokens")
                                or (usage or {}).get("completion_tokens") or 0)
                    if _toks:
                        with SessionLocal() as _db:
                            credit = credits_for(_db, "trae", model, _toks)
                except Exception:  # noqa: BLE001
                    credit = 0.0
                if target == "messages":
                    # 工具块收尾：已开块的补 stop，没开块的整槽冲刷
                    # （原来这里无条件关 0 号块、工具块永远不关，
                    #  stop_reason 还把 "tool_calls" 原样塞给 Anthropic 客户端
                    #  —— 它只认 "tool_use"）
                    for _i in sorted(solo_tool_buf):
                        _slot = solo_tool_buf[_i]
                        if _slot.get("added"):
                            yield "data: %s\n\n" % _json.dumps(
                                {"type": "content_block_stop",
                                 "index": _slot["block"]},
                                ensure_ascii=False)
                        else:
                            for _f in _solo_flush_tool(_slot):
                                yield _f
                    if solo_text_open[0]:
                        yield "data: %s\n\n" % _json.dumps(
                            {"type": "content_block_stop",
                             "index": solo_text_block[0]},
                            ensure_ascii=False)
                        solo_text_open[0] = False
                    # Anthropic 的 usage 要把缓存命中单列（cache_read_input_tokens），
                    # 漏了它客户端的命中率恒为 0，而平台侧账目是对的。
                    _a_u = None
                    try:
                        from upstream_compat import anthropic_usage_from

                        _a_u = anthropic_usage_from(usage)
                    except Exception:  # noqa: BLE001
                        _a_u = None
                    if _a_u is None:
                        _a_u = {"input_tokens":
                                int((usage or {}).get("prompt_tokens") or 0),
                                "output_tokens":
                                int((usage or {}).get("completion_tokens") or 0),
                                "cache_read_input_tokens": 0,
                                "cache_creation_input_tokens": 0}
                    if credit:
                        _a_u.update({"credit": credit, "credits": credit,
                                     "cost": credit})
                    yield "data: %s\n\n" % _json.dumps(
                        {"type": "message_delta",
                         "delta": {"stop_reason":
                                   {"tool_calls": "tool_use",
                                    "length": "max_tokens"}.get(
                                       finish or "", "end_turn")},
                         "usage": _a_u},
                        ensure_ascii=False)
                    yield "data: %s\n\n" % _json.dumps(
                        {"type": "message_stop"}, ensure_ascii=False)
                elif target == "responses":
                    # 工具项收尾：已加项的补 output_item.done（含完整参数），
                    # 没加项的整槽冲刷。原来这里直接 response.completed，
                    # Codex 拿不到 function_call 的最终参数。
                    for _i in sorted(solo_tool_buf):
                        _slot = solo_tool_buf[_i]
                        if _slot.get("added"):
                            yield "data: %s\n\n" % _json.dumps(
                                {"type": "response.output_item.done",
                                 "output_index": _slot.get("out_index", 1),
                                 "item": {"type": "function_call",
                                          "id": _slot.get("item_id", ""),
                                          "call_id": _slot.get("id", ""),
                                          "name": _slot.get("name", ""),
                                          "arguments": _slot.get("buf", ""),
                                          "status": "completed"}},
                                ensure_ascii=False)
                        else:
                            for _f in _solo_flush_tool(_slot):
                                yield _f
                    _r_status = "completed"
                    _r_incomplete = None
                    if (finish or "stop") == "length":
                        # 截断不能谎报 completed —— Codex 靠它决定要不要续写
                        _r_status = "incomplete"
                        _r_incomplete = {"reason": "max_output_tokens"}
                    yield "data: %s\n\n" % _json.dumps(
                        {"type": "response.completed",
                         "response": {"id": msg_id, "object": "response",
                                      "status": _r_status, "model": model,
                                      "incomplete_details": _r_incomplete,
                                      "usage": {**(usage or {}),
                                                **({"credit": credit,
                                                    "credits": credit,
                                                    "cost": credit}
                                                   if credit else {})}}},
                        ensure_ascii=False)
                else:
                    tail = {"id": "chatcmpl-solo",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()), "model": model,
                            "choices": [{"index": 0, "delta": {},
                                         "finish_reason": finish}]}
                    _u = dict(usage or {})
                    if credit:
                        _u.update({"credit": credit, "credits": credit,
                                   "cost": credit})
                    if _u:
                        tail["usage"] = _u
                    yield "data: %s\n\n" % _json.dumps(tail, ensure_ascii=False)
                    yield "data: [DONE]\n\n"
            finally:
                _disarm_watchdog()
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
                # TTFT 优先用首个正文；整段没有任何正文时才退回首个事件
                _ttft_at = first_content_at or first_event_at
                _last_at = last_content_at or _ttft_at
                _bill_solo(db, key, account, model, usage, started,
                           request, error="",
                           ttfb_ms=(int((_ttft_at - started) * 1000)
                                    if _ttft_at else None),
                           end_ms=(int((_last_at - started) * 1000)
                                   if _last_at else None))

        # 空闲心跳：SOLO 上游排队/慢思考时整条流可能几十秒无字节；
        # Anthropic 目标发官方 ping 事件，其余发空增量 data 帧
        # （真实事件，能重置客户端 idle 计时器；开关可回退注释帧）
        return StreamingResponse(
            # P4：异步桥 —— 不占 anyio 线程令牌；客户端断开后停止读上游并关闭
            http_shared.async_stream(
                generator(),
                ping=bridge.ANTHROPIC_PING if target == "messages" else bridge.CHAT_PING),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # 非流式要在这里读完整段生成：放进线程（P1，原来在事件循环上等完整个回答）
    result = await http_shared.run_blocking(trae_solo.collect, resp,
                                            on_orphan=lambda _r: _close(resp))
    try:
        resp.close()
    except Exception:  # noqa: BLE001
        pass
    content = result.get("content") or ""
    if not content and not result.get("reasoning"):
        raise GatewayError(502, "SOLO 返回空内容", kind="upstream_error")

    def _finish_nonstream():
        _bill_solo(db, key, account, model, result.get("usage") or {}, started,
                   request, error="", stream=False)
        trae_pool.note_success(db, account)

    await asyncio.to_thread(_finish_nonstream)
    finish = result.get("finish_reason") or "stop"
    usage = result.get("usage") or {}

    # ---- Anthropic `messages` 非流式 ----
    if target == "messages":
        return JSONResponse({
            "id": msg_id, "type": "message", "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": content}],
            "stop_reason": ("end_turn" if finish == "stop" else finish),
            "usage": {
                "input_tokens": int(usage.get("prompt_tokens") or 0),
                "output_tokens": int(usage.get("completion_tokens") or 0),
            },
        })

    # ---- OpenAI `responses` 非流式 ----
    if target == "responses":
        return JSONResponse({
            "id": msg_id, "object": "response", "status": "completed",
            "model": model,
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": content}]}],
            "usage": {
                "input_tokens": int(usage.get("prompt_tokens") or 0),
                "output_tokens": int(usage.get("completion_tokens") or 0),
            },
        })

    # ---- OpenAI `chat` 非流式 ----
    message = {"role": "assistant", "content": content}
    if result.get("reasoning"):
        message["reasoning_content"] = result["reasoning"]
    return JSONResponse({
        "id": "chatcmpl-solo", "object": "chat.completion",
        "created": int(time.time()), "model": model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": finish}],
        "usage": usage,
    })


def _bill_solo(db, key, account, model, usage, started, request, error="",
               ttfb_ms=None, end_ms=None, stream=True):
    """记账（SOLO 通道）。

    `ttfb_ms` 是**首个正文**到达时间，`end_ms` 是**最后一个正文**时间。
    两者相减才是纯解码耗时。

    为什么必须分开：SOLO 会先吐很长的思考链，再用几百毫秒把正文一次性
    爆发出来。实测同一个请求 —— 首包 1.3 秒（那是思考）、首个正文 22 秒、
    全部输出在最后 1.5 秒内完成。若 `latency` 取「读完整个响应」，
    解码段被算成 22 秒，TPS 只有 73（真实约 1000，差一个量级）。
    """
    try:
        from admin.platform import shared

        elapsed = int((time.perf_counter() - started) * 1000)
        # 非流式没有「首字」：存 NULL，不拿总耗时冒充（N2）
        ttfb = (int(ttfb_ms) if ttfb_ms else elapsed) if stream else None
        # **latency 取最后一个正文的时刻**，而不是「读完响应」——
        # 后者含有收尾帧、usage 帧与闲聊事件的传输时间。
        latency = int(end_ms) if end_ms else elapsed
        if ttfb is not None and ttfb > latency:
            ttfb, latency = latency, ttfb
        shared.record_usage(
            db,
            key_id=int(getattr(key, "id", 0) or 0),
            account_id=int(getattr(account, "id", 0) or 0),
            model=model, usage=usage,
            public_platform=shared.public_platform_of(request, "trae"),
            storage="trae", error_kind=error,
            client_ip=_client_ip(request),
            use_case="trae-solo-chat",
            ttfb_ms=ttfb, latency_ms=latency,
            reasoning_effort=shared.reasoning_effort_of_request(request))
    except Exception:  # noqa: BLE001
        logger.exception("SOLO 记账失败")


async def chat_completions(request: Request) -> StreamingResponse | JSONResponse:
    started = time.perf_counter()   # _bill 用它算总耗时
    db = SessionLocal()
    holder_box: dict = {}
    try:
        key = await asyncio.to_thread(_auth, db, request)
        payload = await _json_body(request)
        realm, model = resolve_target(request, payload, key)
        messages = payload.get("messages")
        if not messages:
            raise GatewayError(400, "messages 不能为空")

        tools = payload.get("tools") or []
        allowed = _tool_names(tools)
        wants_stream = bool(payload.get("stream"))

        # SOLO / Agent 类模型（deepseek-v4.1-flash、glm-5.3-flash、kimi-k3 …）
        # 必须走 /api/agent/v3/llm_utils_chat，走 llm_raw_chat 会被上游
        # 回 4023「模型不存在」—— 那个错误码是端点级的，不是模型级的。
        from admin.platform.trae.core import solo as trae_solo

        if trae_solo.is_solo_model(model, realm):
            return await _solo_chat(request, db, key, payload, realm, model,
                                    messages, wants_stream, allowed,
                                    target="chat")

        body = client.build_chat_body(
            catalog.upstream_name(model, realm), messages,
            temperature=payload.get("temperature"),
            top_p=payload.get("top_p"),
            max_tokens=payload.get("max_tokens") or payload.get("max_completion_tokens"),
            stop=payload.get("stop"),
            presence_penalty=payload.get("presence_penalty"),
            frequency_penalty=payload.get("frequency_penalty"),
        )
        prompt = _tool_system_prompt(tools)
        if prompt:
            body["messages"].insert(0, {"role": "system",
                                        "content": [{"type": "text", "text": prompt}]})
        sticky = trae_pool.session_key(payload)
        ip = _client_ip(request)

        if not wants_stream:
            def render(resp, hold):
                yield protocol.aggregate_openai(resp, hold, allowed)

            # P1：选号 + 建连 + 等首帧全是同步阻塞（urllib，超时 600s），
            # 必须离开事件循环，否则一个 Trae 请求就让全站冻结。
            account, holder, result, attempted, ttfb = await http_shared.run_blocking(
                _run, db, on_orphan=_abandon_run, realm=realm, model=model, body=body, key=key,
                render=render, sticky_key=sticky, use_case=USE_CASE["/v1/chat/completions"])
            _release(holder)
            if isinstance(result, dict):
                # 上游会在流内回真名（例如客户端写 `DeepSeek-V3`、上游认
                # `deepseek-V3`）。展示成真名更利于排障，也便于客户端复制。
                result["model"] = (holder.get("meta") or {}).get("model") or model
            # 非流式没有「首字」：ttfb 存 NULL（N2），记账（同步 DB）放进线程
            await asyncio.to_thread(_bill, key, account, model, holder, ip, None, attempted,
                                    "/v1/chat/completions", started=started, request=request)
            return JSONResponse(result or {})

        def render_stream(resp, hold):
            yield from protocol.stream_openai(resp, hold, allowed)

        account, holder, first, attempted, ttfb = await http_shared.run_blocking(
            _run, db, on_orphan=_abandon_run, realm=realm, model=model, body=body, key=key,
            render=render_stream, sticky_key=sticky,
            use_case=USE_CASE["/v1/chat/completions"])
        holder_box["h"] = holder

        def generator():
            try:
                yield from _tail(holder, first, stream=True)
            finally:
                _release(holder)
                _bill(key, account, model, holder, ip, ttfb, attempted,
                      "/v1/chat/completions", started=started, request=request)

        return StreamingResponse(
            http_shared.async_stream(generator(), ping=bridge.CHAT_PING),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    finally:
        db.close()


async def responses(request: Request) -> StreamingResponse | JSONResponse:
    started = time.perf_counter()   # _bill 用它算总耗时
    db = SessionLocal()
    try:
        key = await asyncio.to_thread(_auth, db, request)
        payload = await _json_body(request)
        chat = protocol.responses_to_chat(payload)
        realm, model = resolve_target(request, chat, key)
        chat["model"] = model
        messages = chat.get("messages")
        if not messages:
            raise GatewayError(400, "input 不能为空")

        tools = chat.get("tools") or []
        allowed = _tool_names(tools)
        wants_stream = bool(payload.get("stream"))

        # SOLO / Agent 类模型必须走 `/api/agent/v3/llm_utils_chat`。
        # `responses` 之前漏了这段分发，于是 deepseek-v4.1-flash 还是
        # 打老端点、被上游回 4023「模型不存在」，再被记成 model_block
        # 负缓存 6 小时 → 后续所有请求都 503「没有可用账号」。
        from admin.platform.trae.core import solo as trae_solo

        if trae_solo.is_solo_model(model, realm):
            return await _solo_chat(request, db, key, payload, realm, model,
                                    messages, wants_stream, allowed,
                                    target="responses")

        body = client.build_chat_body(
            catalog.upstream_name(model, realm), messages,
            temperature=chat.get("temperature"), top_p=chat.get("top_p"),
            max_tokens=chat.get("max_tokens"), stop=chat.get("stop"),
        )
        prompt = _tool_system_prompt(tools)
        if prompt:
            body["messages"].insert(0, {"role": "system",
                                        "content": [{"type": "text", "text": prompt}]})
        sticky = trae_pool.session_key(chat)
        ip = _client_ip(request)

        if not wants_stream:
            def render(resp, hold):
                yield protocol.aggregate_openai(resp, hold, allowed)

            # P1：选号 + 建连 + 等首帧全是同步阻塞（urllib，超时 600s），
            # 必须离开事件循环，否则一个 Trae 请求就让全站冻结。
            account, holder, result, attempted, ttfb = await http_shared.run_blocking(
                _run, db, on_orphan=_abandon_run, realm=realm, model=model, body=body, key=key,
                render=render, sticky_key=sticky, use_case=USE_CASE["/v1/responses"])
            _release(holder)
            # 非流式没有「首字」：ttfb 存 NULL（N2），记账（同步 DB）放进线程
            await asyncio.to_thread(_bill, key, account, model, holder, ip, None, attempted,
                                    "/v1/responses", started=started, request=request)
            return JSONResponse(protocol.chat_to_responses(result or {}, model))

        def render_stream(resp, hold):
            yield from protocol.stream_responses(resp, model, hold, allowed)

        account, holder, first, attempted, ttfb = await http_shared.run_blocking(
            _run, db, on_orphan=_abandon_run, realm=realm, model=model, body=body, key=key,
            render=render_stream, sticky_key=sticky, use_case=USE_CASE["/v1/responses"])

        def generator():
            try:
                yield from _tail(holder, first, stream=True)
            finally:
                _release(holder)
                _bill(key, account, model, holder, ip, ttfb, attempted,
                      "/v1/responses", started=started, request=request)

        return StreamingResponse(
            http_shared.async_stream(generator(), ping=bridge.CHAT_PING),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    finally:
        db.close()


async def messages(request: Request) -> StreamingResponse | JSONResponse:
    started = time.perf_counter()   # _bill 用它算总耗时
    db = SessionLocal()
    try:
        key = await asyncio.to_thread(_auth, db, request)
        payload = await _json_body(request)
        chat = protocol.messages_to_chat(payload)
        realm, model = resolve_target(request, chat, key)
        chat["model"] = model
        messages_list = chat.get("messages")
        if not messages_list:
            raise GatewayError(400, "messages 不能为空")

        tools = chat.get("tools") or []
        allowed = _tool_names(tools)
        wants_stream = bool(payload.get("stream"))

        # 同 `responses`：SOLO 类模型必须走 Agent 端点，
        # 否则老端点回 4023「模型不存在」并污染 model_block 负缓存。
        from admin.platform.trae.core import solo as trae_solo

        if trae_solo.is_solo_model(model, realm):
            return await _solo_chat(request, db, key, payload, realm, model,
                                    messages_list, wants_stream, allowed,
                                    target="messages")

        body = client.build_chat_body(
            catalog.upstream_name(model, realm), messages_list,
            temperature=chat.get("temperature"), top_p=chat.get("top_p"),
            max_tokens=chat.get("max_tokens"), stop=chat.get("stop"),
        )
        prompt = _tool_system_prompt(tools)
        if prompt:
            body["messages"].insert(0, {"role": "system",
                                        "content": [{"type": "text", "text": prompt}]})
        sticky = trae_pool.session_key(chat)
        ip = _client_ip(request)

        if not wants_stream:
            def render(resp, hold):
                yield protocol.aggregate_openai(resp, hold, allowed)

            # P1：选号 + 建连 + 等首帧全是同步阻塞（urllib，超时 600s），
            # 必须离开事件循环，否则一个 Trae 请求就让全站冻结。
            account, holder, result, attempted, ttfb = await http_shared.run_blocking(
                _run, db, on_orphan=_abandon_run, realm=realm, model=model, body=body, key=key,
                render=render, sticky_key=sticky, use_case=USE_CASE["/v1/messages"])
            _release(holder)
            # 非流式没有「首字」：ttfb 存 NULL（N2），记账（同步 DB）放进线程
            await asyncio.to_thread(_bill, key, account, model, holder, ip, None, attempted,
                                    "/v1/messages", started=started, request=request)
            return JSONResponse(protocol.chat_to_messages(result or {}, model))

        def render_stream(resp, hold):
            yield from protocol.stream_anthropic(resp, model, hold, allowed)

        account, holder, first, attempted, ttfb = await http_shared.run_blocking(
            _run, db, on_orphan=_abandon_run, realm=realm, model=model, body=body, key=key,
            render=render_stream, sticky_key=sticky, use_case=USE_CASE["/v1/messages"])

        def generator():
            try:
                yield from _tail(holder, first, stream=True)
            finally:
                _release(holder)
                _bill(key, account, model, holder, ip, ttfb, attempted,
                      "/v1/messages", started=started, request=request)

        return StreamingResponse(
            http_shared.async_stream(generator(), ping=bridge.ANTHROPIC_PING),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    finally:
        db.close()


async def count_tokens(request: Request) -> JSONResponse:
    """Anthropic `/v1/messages/count_tokens`。

    上游没有对应接口，按字符数估算（中文按 1 token / 字，其余按 4 字符 / token）。
    宁可估高一点：客户端用它做预算判断，低估更容易炸上下文。
    """
    db = SessionLocal()
    try:
        await asyncio.to_thread(_auth, db, request)
        payload = await _json_body(request)
        text_parts: list[str] = []
        system = payload.get("system")
        for item in _as_list(system):
            text_parts.append(str(item.get("text") if isinstance(item, dict) else item))
        for item in _as_list(payload.get("messages")):
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if isinstance(content, str):
                text_parts.append(content)
            for part in _as_list(content):
                if isinstance(part, dict) and part.get("type") == "text":
                    text_parts.append(str(part.get("text") or ""))
        return JSONResponse({"input_tokens": _estimate_tokens("".join(text_parts))})
    finally:
        db.close()


def _as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _estimate_tokens(text: str) -> int:
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    rest = len(text) - cjk
    return max(1, cjk + (rest // 4) + 1)


async def list_models(request: Request) -> JSONResponse:
    """`/v1/models`：客户端目录 + 上游真实清单合并去重。

    上游 `model_list` 只有当前账号可用的 6~9 个**旧**模型（实测 2026-10：
    国内 6 个、国际 9 个），而客户端 `state.vscdb` 里有几十个当前在用的新
    模型。只回上游会让新模型「消失」—— 这正是「上游发了新模型但面板里
    看不到」的根因；只回快照会让客户端点到调不通的模型。

    因此顺序是：**客户端目录（权威全量）> 上游 model_list（兜底）> 快照**，
    快照补在后面并标 `available=false`。
    """
    db = SessionLocal()
    try:
        key = await asyncio.to_thread(_auth, db, request)
        realm, _model = resolve_target(request, None, key)

        def _probe_live():
            """返回 `(可用名单, 说明, 来源)`。

            **先读客户端目录**：它才是当前全量；读不到（本机没装 Trae /
            库被锁 / 从未登录）才回上游 `model_list`。反过来的话，上游那
            6~9 个旧模型会把新模型全盖掉，面板上就是「同步不到」。
            """
            live: set[str] = set()
            notes: list[str] = []
            try:
                from admin.platform.trae.services import desktop_catalog

                desktop = desktop_catalog.read_models(realm)
                if desktop["models"]:
                    catalog.note_live_rows(
                        realm, [{**row, "source": "desktop"}
                                for row in desktop["models"]])
                    live = {str(row.get("name") or "") for row in desktop["models"]}
                    return live, "", "desktop"
                if desktop.get("error"):
                    notes.append(desktop["error"])
            except Exception as exc:  # noqa: BLE001 - 目录只是加分项
                notes.append("客户端目录读取失败：%s" % exc)
            try:
                account = trae_pool.select(db, realm=realm, key_id=getattr(key, "id", None),
                                           account_id=getattr(key, "account_id", None),
                                           key=key, mark_picked=False)
                if account is None:
                    notes.append("号池里没有可用的 Trae 账号，仅返回目录")
                    return live, "；".join(notes), "snapshot"
                creds = trae_pool.credentials(db, account)
                rows = client.fetch_model_list(creds, realm)
                catalog.note_live_rows(
                    realm, [{**r, "source": "upstream"} for r in rows])
                live = {str(r.get("name") or "") for r in rows}
                _release({"uid": account.uid})
                return live, "；".join(notes), "upstream"
            except client.UpstreamError as exc:
                notes.append("上游模型清单获取失败（%s），仅返回目录" % exc.message)
                return live, "；".join(notes), "snapshot"
            except Exception as exc:  # noqa: BLE001
                notes.append("上游模型清单获取失败：%s" % exc)
                return live, "；".join(notes), "snapshot"

        # P1：读客户端 sqlite / 拉上游模型清单都是同步阻塞，放进线程
        live_names, note, source = await asyncio.to_thread(_probe_live)

        entries = []
        for item in catalog.realm_models(realm):
            upstream = str(item.get("upstream") or item.get("key") or "")
            # 同一模型可能在两个区都存在，这里必须按**本次请求的区**上报，
            # 否则国际版的清单里会混进国内版条目（客户端按 realm 过滤会失效）。
            if item.get("realm") and item.get("realm") != realm:
                continue
            # **不返回会员专属模型**：本系统的号几乎全是 free，列出来只会
            # 让客户端选到调不通的模型、白拿一轮 4xx。
            # `free` 来自客户端 identity_list（见 desktop_catalog）；
            # `None` 表示无法识别，保守保留而不是藏起来。
            if item.get("free") is False:
                continue
            entries.append({
                "id": upstream,
                "object": "model",
                "created": 0,
                "owned_by": "trae",
                "name": item.get("display_name") or upstream,
                "display_name": item.get("display_name") or upstream,
                "realm": item.get("realm") or realm,
                "context_window": item.get("context_window") or 0,
                "max_tokens": item.get("max_tokens") or 0,
                "model_type": item.get("model_type") or "chat_model",
                # 模型走哪条通道由目录分组决定（`chat_v3` = 老端点，
                # `solo_agent` = Agent 通道）。给出来排障时不用再猜。
                "groups": item.get("groups") or [],
                "available": (upstream in live_names) if live_names else True,
            })
        payload = {"object": "list", "data": entries, "realm": realm,
                   "source": source}
        if note:
            payload["note"] = note
        return JSONResponse(payload)
    finally:
        db.close()


async def balance(request: Request) -> JSONResponse:
    db = SessionLocal()
    try:
        key = await asyncio.to_thread(_auth, db, request)
        realm, _ = resolve_target(request, None, key)
        rows = await asyncio.to_thread(trae_pool.accounts_for, db, realm)
        total = sum(int(a.balance_total or 0) for a in rows if a.status == "active")
        remain = sum(int(a.balance_remain or 0) for a in rows if a.status == "active")
        return JSONResponse({
            "object": "balance",
            "platform": PLATFORM,
            "realm": realm,
            "accounts": len(rows),
            "active": sum(1 for a in rows if a.status == "active"),
            "total_credits": total,
            "remain_credits": remain,
            "key_credit_used": float(getattr(key, "credit_used", 0) or 0),
            "key_credit_limit": (None if getattr(key, "unlimited", 0)
                                 else float(getattr(key, "credit_limit", 0) or 0)),
        })
    finally:
        db.close()


async def _json_body(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        raise GatewayError(400, "bad json") from None
    if not isinstance(payload, dict):
        raise GatewayError(400, "请求体必须是 JSON 对象")
    return payload


def _bill(key, account, model, holder, ip, ttfb_ms, attempted, path,
          started=None, request=None) -> None:
    """记一条用量（独立 session，绝不影响已返回的响应）。

    `started` 是请求开始时的 `time.perf_counter()`。用它算**总耗时**，
    和 `ttfb_ms` 分开记 —— 两者相等的话 `latency - ttfb = 0`，
    TPS 只能退回整段计算，真实 200+ tok/s 会被算成 40 多。

    `ttfb_ms=None`（非流式）时首字存 NULL，不再用总耗时冒充（N2）。

    2026-11-24 修：原来这里引用了未定义的 `request` 与 `shared`（NameError 被下面的
    except 吞掉），**Trae raw chat 通道的用量一条都没落库**。
    """
    try:
        from admin.platform import shared

        usage = holder.get("usage") or {}
        # 总耗时：流式消费完再记账，此刻的时间才是真正的完成时间
        total_ms = (int((time.perf_counter() - started) * 1000)
                    if started else None)
        ttfb = int(ttfb_ms) if ttfb_ms else None
        # 数据自洽性：总耗时不能小于首包时间
        if total_ms is not None and ttfb is not None and total_ms < ttfb:
            total_ms = ttfb
        effort = ""
        if request is not None:
            try:
                effort = shared.reasoning_effort_of_request(request)
            except Exception:  # noqa: BLE001
                effort = ""
        with SessionLocal() as session:
            trae_pool.record_usage(
                session,
                key_id=getattr(key, "id", 0) or 0,
                account_id=getattr(account, "id", 0) or 0,
                model=model or str((holder.get("meta") or {}).get("model") or ""),
                usage=usage,
                client_ip=ip,
                use_case=USE_CASE.get(path, ""),
                seq=attempted,
                ttfb_ms=ttfb,
                latency_ms=total_ms or ttfb,
                realm=str(holder.get("realm") or ""),
                reasoning_effort=effort,
            )
    except Exception:  # noqa: BLE001
        logger.exception("trae 记账失败 path=%s", path)


# ---------------------------------------------------------------------------
# 分发入口（由 admin.routers.proxy 调用）
# ---------------------------------------------------------------------------
HANDLERS = {
    "/v1/chat/completions": chat_completions,
    "/v1/responses": responses,
    "/v1/messages": messages,
    "/v1/messages/count_tokens": count_tokens,
    "/v1/models": list_models,
    "/v1/balance": balance,
}


async def dispatch(request: Request, path: str):
    """按路径分发；未知路径返回 404。"""
    handler = HANDLERS.get(path)
    if handler is None:
        return JSONResponse(status_code=404,
                            content={"error": {"message": "Not Found",
                                               "type": "invalid_request_error"}})
    try:
        return await handler(request)
    except GatewayError as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()