"""星驰公益站的 `/v1/*` 转发实现。

## 上游能力边界（实测 2026-12-02）

| 端点 | 上游状态 |
|---|---|
| `POST /v1/responses` | 可用（需 Codex CLI 指纹） |
| `POST /v1/chat/completions` | **已停用**，回 400 `chat_completions_disabled` |
| `GET  /v1/models` | 可用（按 key 所属分组返回，GPT公益 组只有 `gpt-6.1-sol`） |

所以这里的核心工作是三件：

1. **协议兜底**：客户端用 chat 协议进来时，把 messages 转成 Responses 的
   `input`，再把 Responses 的 SSE 转回 chat 的 SSE（避免客户端必须会
   Responses 协议）。
2. **选号与换号**：每个请求从池里挑「本轮用量最少」的账号；命中限流/
   额度/鉴权类错误就把它短暂冷却，换下一个号重试，对客户端透明。
3. **指纹**：上游要 Codex CLI 的 UA + originator，见 `core/client.py`。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi.responses import JSONResponse, StreamingResponse

from admin.db import SessionLocal
from admin.platform import shared
from admin.platform.xingchi.core import client
from admin.platform.xingchi.services import accounts as xaccounts
from admin.platform.xingchi.services import history

logger = logging.getLogger("admin.platform.xingchi.gateway")

PLATFORM = "xingchi"
MAX_ATTEMPTS = 3
#: 命中「会话轮次上限」后，最多再折叠这么多次（预算每次都折半，两轮足够收敛）。
MAX_TIGHTEN = 2

PATHS = frozenset({
    "/v1/responses",
    "/v1/chat/completions",
    "/v1/models",
    "/v1/balance",
})

#: 这些上游状态表示「这个号不能用了」，换号重试没有副作用。
_SWITCH_STATUS = frozenset({401, 402, 403, 429})


def _err(status: int, code: str, message: str, *, typ: str = "api_error") -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": typ, "code": code}},
    )


def _client_ip(request) -> str:
    try:
        forwarded = request.headers.get("x-forwarded-for") or ""
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.client.host if request.client else ""
    except Exception:  # noqa: BLE001
        return ""


def _extract_usage(obj) -> dict:
    """从 responses 对象里挑出 usage（上游用 input/output_tokens 命名）。"""
    if not isinstance(obj, dict):
        return {}
    raw = obj.get("usage")
    if not isinstance(raw, dict):
        return {}
    return {
        "prompt_tokens": raw.get("input_tokens") or raw.get("prompt_tokens") or 0,
        "completion_tokens": raw.get("output_tokens") or raw.get("completion_tokens") or 0,
        "total_tokens": raw.get("total_tokens")
        or ((raw.get("input_tokens") or 0) + (raw.get("output_tokens") or 0)),
    }


def _bill(request, acc, model: str, usage: dict, *, started: float | None = None,
          error: str = "", ttfb_ms: int | None = None, latency_ms: int | None = None) -> None:
    """落一条 usage_logs。**绝不抛** —— 记账失败不能影响转发。

    这一行是控制台「请求日志 / 用量统计 / 账号用量」的唯一数据源：
    `request_audits` 只记到了「有这次请求」，token 数、账号归属、耗时都在这里。
    """
    try:
        elapsed = int((time.perf_counter() - started) * 1000) if started else None
        latency = latency_ms or elapsed
        ttfb = ttfb_ms or latency
        if ttfb and latency and ttfb > latency:
            ttfb, latency = latency, ttfb
        with SessionLocal() as db:
            key = shared.key_row(db, request)
            shared.record_usage(
                db,
                key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(acc, "id", 0) or 0),
                model=model,
                usage=usage if isinstance(usage, dict) else {},
                public_platform=PLATFORM,
                storage=xaccounts.PLATFORM,
                error_kind=error,
                client_ip=_client_ip(request),
                use_case="xingchi-chat", seq=1,
                ttfb_ms=ttfb, latency_ms=latency,
                reasoning_effort=shared.reasoning_effort_of_request(request),
            )
    except Exception:  # noqa: BLE001
        logger.exception("星驰记账失败")


async def _body_of(request) -> dict:
    raw = await request.body()
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return {}


def _session_key_of(request, body: dict) -> str:
    """算会话粘性键。

    优先级：`X-Session-Id` / `X-Conversation-Id` / `Idempotency-Key` 头，
    退而在请求体上取稳定指纹 —— `instructions`（Responses 的系统提示）或
    `messages[:2]`（chat 的系统提示 + 首条用户消息）。同一会话的连续请求
    这几段是不变的，所以能把它们钉在同一个号上。
    """
    import hashlib

    try:
        headers = getattr(request, "headers", {}) or {}
        for name in ("x-session-id", "x-conversation-id", "idempotency-key"):
            v = (headers.get(name) or "").strip() if hasattr(headers, "get") else ""
            if v:
                return "sid:" + v
    except Exception:  # noqa: BLE001
        pass

    parts: list[str] = []
    instr = body.get("instructions")
    if isinstance(instr, str) and instr:
        parts.append(instr[:400])
    msgs = body.get("messages") or []
    for m in msgs[:2]:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c[:400])
        else:
            parts.append(json.dumps(c, ensure_ascii=False)[:400])
    if not parts:
        return ""
    return "h:" + hashlib.sha1("\u0000".join(parts).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# chat/completions → responses 的请求体转换
# ---------------------------------------------------------------------------
def chat_to_responses(body: dict) -> dict:
    """把 chat/completions 请求改写成 Responses 请求。

    只转上游真正需要的字段：`input`（消息数组）、`instructions`（system）、
    `max_output_tokens`、`tools`（function 形态两边一致，直接搬）。
    """
    out: dict = {}
    msgs = body.get("messages") or []
    systems: list[str] = []
    items: list[dict] = []
    for m in msgs:
        role = m.get("role")
        content = m.get("content")
        if role in ("system", "developer"):
            if isinstance(content, str):
                systems.append(content)
            elif isinstance(content, list):
                systems.append("".join(p.get("text", "") for p in content if isinstance(p, dict)))
            continue
        if role == "assistant":
            text = content if isinstance(content, str) else "".join(
                p.get("text", "") for p in (content or []) if isinstance(p, dict)
            )
            if text:
                items.append({"type": "message", "role": "assistant",
                              "content": [{"type": "output_text", "text": text}]})
            for tc in (m.get("tool_calls") or []):
                fn = tc.get("function") or {}
                items.append({
                    "type": "function_call",
                    "call_id": tc.get("id") or fn.get("name") or "",
                    "name": fn.get("name") or "",
                    "arguments": fn.get("arguments") or "{}",
                })
            continue
        if role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": m.get("tool_call_id") or "",
                "output": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
            })
            continue
        # user（可能带图）
        if isinstance(content, str):
            items.append({"type": "message", "role": "user",
                          "content": [{"type": "input_text", "text": content}]})
        elif isinstance(content, list):
            parts = []
            for p in content:
                if not isinstance(p, dict):
                    continue
                if p.get("type") == "text":
                    parts.append({"type": "input_text", "text": p.get("text", "")})
                elif p.get("type") == "image_url":
                    url = (p.get("image_url") or {}).get("url") if isinstance(p.get("image_url"), dict) else None
                    if url:
                        parts.append({"type": "input_image", "image_url": url})
            if parts:
                items.append({"type": "message", "role": "user", "content": parts})
    out["input"] = items
    if systems:
        out["instructions"] = "\n\n".join(s for s in systems if s)
    if body.get("model"):
        out["model"] = body["model"]
    if body.get("max_tokens") or body.get("max_completion_tokens"):
        out["max_output_tokens"] = body.get("max_tokens") or body.get("max_completion_tokens")
    if body.get("tools"):
        tools = []
        for t in body["tools"]:
            fn = t.get("function") if isinstance(t, dict) else None
            if fn:
                tools.append({
                    "type": "function",
                    "name": fn.get("name"),
                    "description": fn.get("description") or "",
                    "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
                })
        if tools:
            out["tools"] = tools
    if body.get("tool_choice") is not None:
        out["tool_choice"] = body["tool_choice"]
    if body.get("temperature") is not None:
        out["temperature"] = body["temperature"]
    out["stream"] = bool(body.get("stream"))
    return out


# ---------------------------------------------------------------------------
# Responses SSE → chat/completions SSE 的响应转换
# ---------------------------------------------------------------------------
def _sse(obj) -> bytes:
    if isinstance(obj, (dict, list)):
        return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")
    return ("data: " + str(obj) + "\n\n").encode("utf-8")


class _ChatStreamShim:
    """把 Responses 的事件流翻译成 chat.completion.chunk 流。"""

    def __init__(self, model: str, *, want_reasoning: bool = True):
        self.model = model
        self.want_reasoning = want_reasoning
        self.started = False
        self.tool_index = -1
        self.finish = None
        #: 上游在 response.completed 里给的 usage，流结束后记账用
        self.usage: dict = {}

    def _chunk(self, delta: dict, finish=None) -> dict:
        return {
            "id": "chatcmpl-xingchi",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }

    def feed(self, event: dict) -> list[bytes]:
        out: list[bytes] = []
        etype = event.get("type") or ""
        if not self.started:
            self.started = True
            out.append(_sse(self._chunk({"role": "assistant"})))
        if etype in ("response.output_text.delta", "response.refusal.delta"):
            text = event.get("delta") or ""
            if text:
                out.append(_sse(self._chunk({"content": text})))
        elif etype.startswith("response.reasoning") and etype.endswith(".delta"):
            if self.want_reasoning:
                text = event.get("delta") or ""
                if text:
                    out.append(_sse(self._chunk({"reasoning_content": text})))
        elif etype == "response.output_item.added":
            item = event.get("item") or {}
            if item.get("type") == "function_call":
                self.tool_index += 1
                out.append(_sse(self._chunk({"tool_calls": [{
                    "index": self.tool_index,
                    "id": item.get("call_id") or item.get("id") or "",
                    "type": "function",
                    "function": {"name": item.get("name") or "", "arguments": ""},
                }]})))
        elif etype == "response.function_call_arguments.delta":
            if self.tool_index >= 0:
                out.append(_sse(self._chunk({"tool_calls": [{
                    "index": self.tool_index,
                    "function": {"arguments": event.get("delta") or ""},
                }]})))
        elif etype == "response.completed":
            resp = event.get("response") or {}
            self.usage = _extract_usage(resp)
            if resp.get("status") == "incomplete":
                self.finish = "length"
            else:
                self.finish = "tool_calls" if self.tool_index >= 0 else "stop"
            out.append(_sse(self._chunk({}, self.finish)))
            usage = resp.get("usage") or {}
            if usage:
                out.append(_sse({
                    "id": "chatcmpl-xingchi",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": self.model,
                    "choices": [],
                    "usage": {
                        "prompt_tokens": usage.get("input_tokens") or 0,
                        "completion_tokens": usage.get("output_tokens") or 0,
                        "total_tokens": usage.get("total_tokens")
                        or ((usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)),
                    },
                }))
            out.append(b"data: [DONE]\n\n")
        elif etype == "response.failed":
            err = (event.get("response") or {}).get("error") or {}
            out.append(_sse({"error": {"message": err.get("message") or "upstream failed",
                                       "type": "api_error"}}))
            out.append(b"data: [DONE]\n\n")
        return out


def _drain(resp) -> bytes:
    """在线程里把上游响应读完并关闭（同步 IO，不能占事件循环）。"""
    try:
        return resp.read()
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass


def _aggregate(raw: bytes, body: dict, mode: str, model: str,
               usage_sink: dict | None = None) -> JSONResponse:
    """把整段响应聚合成一条非流式回复。"""
    text = raw.decode("utf-8", "replace")
    if mode == "responses":
        # 上游对 stream:false 直接回 Responses JSON；带 stream:true 时是 SSE
        stripped = text.lstrip()
        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
                if obj.get("id") or obj.get("object") == "response":
                    if usage_sink is not None:
                        usage_sink.update(_extract_usage(obj))
                    return JSONResponse(content=obj)
            except Exception:  # noqa: BLE001
                pass
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("data:"):
                p = s[5:].strip()
                if p and p != "[DONE]":
                    try:
                        ev = json.loads(p)
                    except Exception:  # noqa: BLE001
                        continue
                    if ev.get("type") == "response.completed":
                        if usage_sink is not None:
                            usage_sink.update(_extract_usage(ev.get("response")))
                        return JSONResponse(content=ev.get("response") or {})
        return JSONResponse(content={"raw": text[:4000]})

    # chat 非流式：用 shim 把 SSE 聚合成一条完整回复
    shim = _ChatStreamShim(model)
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_by_index: dict[int, dict] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("data:"):
            continue
        p = s[5:].strip()
        if not p or p == "[DONE]":
            continue
        try:
            ev = json.loads(p)
        except Exception:  # noqa: BLE001
            continue
        for chunk in shim.feed(ev):
            try:
                obj = json.loads(chunk.decode("utf-8")[5:].strip())
            except Exception:  # noqa: BLE001
                continue
            for ch in obj.get("choices") or []:
                d = ch.get("delta") or {}
                if d.get("content"):
                    content_parts.append(d["content"])
                if d.get("reasoning_content"):
                    reasoning_parts.append(d["reasoning_content"])
                for tc in d.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = tool_by_index.setdefault(
                        idx, {"id": tc.get("id") or "", "type": "function",
                              "function": {"name": "", "arguments": ""}})
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]
    if usage_sink is not None and getattr(shim, "usage", None):
        usage_sink.update(shim.usage)
    msg = {"role": "assistant", "content": "".join(content_parts)}
    if reasoning_parts:
        msg["reasoning_content"] = "".join(reasoning_parts)
    if tool_by_index:
        msg["tool_calls"] = [tool_by_index[k] for k in sorted(tool_by_index)]
    return JSONResponse(content={
        "id": "chatcmpl-xingchi",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": shim.finish or "stop"}],
    })


async def _relay(resp, *, mode: str, model: str, on_close=None, usage_sink=None):
    """把上游字节流转成客户端要的流。mode: `responses` 原样 / `chat` 翻译。

    `on_close` 在流真正结束（或异常）时调用一次 —— 用来释放账号并发槽，
    必须等流写完再放，否则同一个号会被下一个请求抢走。
    """
    shim = _ChatStreamShim(model) if mode == "chat" else None
    loop = asyncio.get_running_loop()
    try:
        while True:
            line = await loop.run_in_executor(None, resp.readline)
            if not line:
                break
            text = line.decode("utf-8", "replace")
            if shim is None:
                # responses 原样透传：顺手从 SSE 里捞 usage（只在含 usage 的行上解析）
                if usage_sink is not None and "usage" in text:
                    stripped = text.strip()
                    if stripped.startswith("data:"):
                        payload = stripped[5:].strip()
                        if payload and payload != "[DONE]":
                            try:
                                ev = json.loads(payload)
                            except Exception:  # noqa: BLE001
                                ev = None
                            if isinstance(ev, dict) and ev.get("type") == "response.completed":
                                got = _extract_usage(ev.get("response"))
                                if got:
                                    usage_sink.update(got)
                yield line
                continue
            stripped = text.strip()
            if not stripped.startswith("data:"):
                continue
            payload = stripped[5:].strip()
            if payload in ("", "[DONE]"):
                continue
            try:
                event = json.loads(payload)
            except Exception:  # noqa: BLE001
                continue
            for chunk in shim.feed(event):
                yield chunk
    finally:
        try:
            await loop.run_in_executor(None, resp.close)
        except Exception:  # noqa: BLE001
            pass
        if shim is not None and usage_sink is not None and getattr(shim, "usage", None):
            usage_sink.update(shim.usage)
        if on_close is not None:
            try:
                on_close()
            except Exception:  # noqa: BLE001
                pass


async def _open_upstream(key: str, body: dict):
    """打开上游流；被「会话轮次上限」拒绝时折叠历史后重开。

    星驰的 `/v1/responses` 没有服务端会话（`previous_response_id` 不可用），
    它按**本次请求体里的条目数**现数轮次：一条工具密集的任务，`user` 消息只有
    1 条，但 `function_call` 条目早就破百，client 看到的就是「当前会话已回复
    100 轮」——跑到一半突然不能调工具，只能文字回复。

    这里做两件事（细节见 `services/history.py`）：

    1. 发之前先按预算折叠（默认 90 条），把较早的历史原样封进一条 user 消息；
    2. 万一仍被拒，从上游报错里读出它数的数字，把预算折半再发一次。

    返回 `(resp, 实际发送的 body)` —— 后者可能已被折叠，排障时对得上账。
    """
    packed = history.pack(body)
    for attempt in range(MAX_TIGHTEN + 1):
        try:
            resp = await asyncio.to_thread(
                client.open_stream, "/v1/responses", packed, key
            )
            return resp, packed
        except client.UpstreamError as exc:
            # 只有 400 且错误里确实有轮次数字时才值得折；其余照原样抛给上层
            stricter = (history.tighten(exc.body, packed)
                        if exc.status == 400 and attempt < MAX_TIGHTEN else None)
            if stricter is None:
                raise
            packed = stricter
    raise RuntimeError("unreachable")


async def _forward(request, path: str, body: dict, *, mode: str) -> object:
    db = SessionLocal()
    tried: set[int] = set()
    last_error = None
    started = time.perf_counter()
    session_key = _session_key_of(request, body)
    try:
        for _ in range(MAX_ATTEMPTS):
            acc = xaccounts.pick(db, exclude=tried, session_key=session_key)
            if acc is None:
                if last_error:
                    return _err(503, "no_account", f"星驰号池无可用账号：{last_error}")
                return _err(503, "no_account",
                            "星驰号池为空、全部在冷却、或并发槽已满（每号同时只接 "
                            f"{xaccounts.account_inflight_limit()} 个请求）")
            tried.add(acc.id)
            info = xaccounts.export_record(acc)
            key = info.get("key")
            if not key:
                continue
            # 占住这个号的并发槽：请求结束（含异常）才释放
            xaccounts.hold(acc.id)
            model = body.get("model") or "gpt-6.1-sol"
            upstream_body = dict(body)
            if mode == "chat":
                upstream_body = chat_to_responses(body)
                upstream_body["model"] = model
                # 强制上游走流式：chat 侧要按事件翻译，非 SSE 的整段 JSON 没法转。
                # 客户端要非流式时在下面聚合，不把这条约束外泄。
                upstream_body["stream"] = True
            try:
                resp, upstream_body = await _open_upstream(key, upstream_body)
            except client.UpstreamError as exc:
                last_error = f"{exc.status} {exc.body[:120]}"
                if exc.status in _SWITCH_STATUS:
                    xaccounts.cooldown(db, acc, 10, last_error)
                    xaccounts.release(acc.id)
                    continue
                xaccounts.release(acc.id)
                if exc.status == 400 and "client_not_allowed" in exc.body:
                    return _err(403, "client_not_allowed", "上游要求 Codex 客户端指纹")
                return _err(exc.status if exc.status >= 400 else 502,
                            "upstream_error", exc.body[:400] or "upstream error")
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)[:160]
                xaccounts.cooldown(db, acc, 3, last_error)
                xaccounts.release(acc.id)
                continue

            xaccounts.mark_used(db, acc)
            xaccounts.sticky_set(session_key, acc.id)
            usage_sink: dict = {}
            if not body.get("stream"):
                try:
                    raw = await asyncio.to_thread(_drain, resp)
                    out = _aggregate(raw, body, mode, model, usage_sink)
                    # 非流式也要回执「这次用的哪个号」，否则并发验证与排障都看不见
                    out.headers["X-Xingchi-Account"] = str(acc.id)
                    out.headers["X-Xingchi-Round"] = str(xaccounts.export_record(acc).get("round_used") or 0)
                    out.headers["X-Xingchi-Inflight"] = str(xaccounts.inflight_of(acc.id))
                    _bill(request, acc, model, usage_sink, started=started)
                    return out
                finally:
                    xaccounts.release(acc.id)

            def _finish(_acc_id: int = acc.id, _acc=acc, _usage=usage_sink) -> None:
                # 流真正结束才记账 + 放槽：中途断开也要落一行，否则额度消耗看不见
                try:
                    _bill(request, _acc, model, _usage, started=started,
                          latency_ms=int((time.perf_counter() - started) * 1000))
                finally:
                    xaccounts.release(_acc_id)

            return StreamingResponse(
                _relay(resp, mode=mode, model=model, usage_sink=usage_sink,
                       on_close=_finish),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-store",
                         "X-Xingchi-Account": str(acc.id),
                         "X-Xingchi-Inflight": str(xaccounts.inflight_of(acc.id))})
    finally:
        db.close()


async def dispatch(request, path: str):
    """平台网关入口：由 `admin/platform/dispatch.py` 在命中 PATHS 时调用。"""
    if path == "/v1/models":
        db = SessionLocal()
        try:
            acc = xaccounts.pick(db)
            if acc is None:
                return _err(503, "no_account", "星驰号池为空或全部在冷却中")
            info = xaccounts.export_record(acc)
            try:
                models = await asyncio.to_thread(client.list_models, info["key"])
            except client.UpstreamError as exc:
                return _err(exc.status, "upstream_error", exc.body[:300])
            return JSONResponse(content={"object": "list", "data": models})
        finally:
            db.close()

    if path == "/v1/balance":
        db = SessionLocal()
        try:
            rows = []
            for acc in xaccounts.list_accounts(db):
                rec = xaccounts.export_record(acc)
                rows.append({"account": rec["email"], "balance": rec.get("balance"),
                             "round_used": rec.get("round_used"), "status": rec.get("status")})
            return JSONResponse(content={"object": "balance", "accounts": rows})
        finally:
            db.close()

    body = await _body_of(request)
    if not body.get("input") and not body.get("messages"):
        return _err(400, "invalid_request", "empty input", typ="invalid_request_error")

    if path == "/v1/responses":
        return await _forward(request, path, body, mode="responses")
    if path == "/v1/chat/completions":
        return await _forward(request, path, body, mode="chat")
    return _err(404, "not_found", f"unsupported path {path}")
