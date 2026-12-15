"""Bohrium /v1/* 转发（供 dispatch.py 调用）。

## 上游是 OpenAI 原生网关，三协议都**不翻译**

    模型网关 https://open.bohrium.com/openapi/model-gateway/v1

    /v1/chat/completions →  POST /chat/completions    OpenAI chat（真 SSE）
    /v1/messages         →  POST /messages            原生 Anthropic（thinking 块）
    /v1/responses        →  POST /responses           原生 Responses（reasoning 摘要）
    /v1/models           →  GET  /models              46 个模型，动态

所以这里只做四件事：选号 → 取 `cpa_` Key → 原样转发 → 记账。
不做字段翻译（翻一次丢一次工具调用/思考块，skill 里点过这个坑）。

## 选号 / 记账

统一走 `admin.platform.shared`：`authenticate()` 校验 Key+配额，
`select_account()` 过滤健康/归属/冷却/在途，`record_usage()` 写带 platform 的账。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from starlette.responses import JSONResponse, StreamingResponse

from admin import http_shared
from admin.platform import protocol_bridge as bridge
from admin.platform import shared
from admin.platform.bohrium.core import client, endpoints
from admin.platform.bohrium.services import accounts as ba

logger = logging.getLogger("admin.platform.bohrium.gateway")

PUBLIC = endpoints.PLATFORM
MAX_ATTEMPTS = 3

PATHS = ("/v1/chat/completions", "/v1/messages", "/v1/messages/count_tokens",
         "/v1/responses", "/v1/models", "/v1/balance")


async def _body_of(request) -> dict:
    if request.scope.get("method", "GET").upper() in ("GET", "HEAD", "OPTIONS"):
        return {}
    cached = request.scope.get("_wb_body")
    if isinstance(cached, bytes) and cached:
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


def _realm(request) -> str:
    _storage, realm, _spec = shared.locate(request, PUBLIC)
    return realm or ""


def _client_ip(request) -> str:
    try:
        from admin.client_ip import request_ip

        return request_ip(request)
    except Exception:  # noqa: BLE001
        return ""


def _echo_model(request, body: dict) -> str:
    return str(request.scope.get("_wb_requested_model") or body.get("model") or "")


def _fail(exc: client.UpstreamError) -> JSONResponse:
    try:
        logger.warning("Bohrium 上游失败 kind=%s status=%s msg=%s detail=%s",
                       exc.kind, exc.status, str(exc.message)[:200], str(exc.detail)[:400])
    except Exception:  # noqa: BLE001
        pass
    status = exc.status or 502
    if status < 400 or status > 599:
        status = 502
    return JSONResponse({"error": {"type": exc.kind, "code": exc.code or "upstream_error",
                                   "message": exc.message}}, status_code=status)


def _cool_seconds(kind: str) -> int:
    if kind in ("auth", "quota_exceeded"):
        return 900
    if kind == "rate_limit":
        return 60
    return 0


def _attempt(db, request, key, body: dict, realm: str, kind: str):
    model = str(body.get("model") or "")
    exclude: set[int] = set()
    last_error: client.UpstreamError | None = None
    for _ in range(MAX_ATTEMPTS):
        account = shared.select_account(db, storage=PUBLIC, realm=realm, key=key,
                                        model=model, exclude_ids=exclude, min_balance=0)
        if account is None:
            break
        if not shared.lease(account):
            exclude.add(int(account.id or 0))
            continue
        started = time.perf_counter()
        try:
            gateway_key = ba.ensure_key(db, account)
            if kind == "messages":
                payload = client.messages(gateway_key, body,
                                          account_id=int(account.id or 0))
            elif kind == "responses":
                payload = client.responses(gateway_key, body,
                                           account_id=int(account.id or 0))
            else:
                payload = client.chat_completions(gateway_key, body,
                                                  account_id=int(account.id or 0))
            shared.note_success(account)
            return payload, account, started
        except client.UpstreamError as exc:
            shared.release(account)
            shared.note_failure(db, account, kind=exc.kind,
                                detail=exc.detail or exc.message, status=exc.status,
                                model=model, public_platform=PUBLIC,
                                cool_seconds=_cool_seconds(exc.kind))
            last_error = exc
            if not exc.retryable():
                break
            exclude.add(int(account.id or 0))
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("Bohrium 调用失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(int(account.id or 0))
    if last_error is not None:
        raise last_error
    raise shared.PlatformRejected(503, "Bohrium 没有可用账号（先扫描/导入登录态）",
                                  kind="server_error", code="no_available_account",
                                  headers={"Retry-After": "3"})


def _bill(key, account, model: str, usage: dict | None, *, request, started=None,
          error: str = "", stats: dict | None = None, body: dict | None = None,
          stream: bool = False) -> None:
    try:
        from admin.db import SessionLocal

        usage = usage if isinstance(usage, dict) else {}
        # 上游没回 usage（客户端中途断开 / 上游空回）时不写一条「成功且 0 token」
        # 的假账：那会让「缓存命中 / 积分」两列永远是空，且看不出发生过异常。
        if not usage and not error:
            error = "empty_stream" if stream else "usage_missing"
        diagnostic = {"stream": bool(stream),
                      "usage_missing": not bool(usage)}
        elapsed = int((time.perf_counter() - started) * 1000) if started else None
        ttfb = int((stats or {}).get("ttfb_ms") or 0)
        total = int((stats or {}).get("total_ms") or 0)
        latency = total or elapsed
        if latency and not ttfb:
            ttfb = latency
        if ttfb and latency and ttfb > latency:
            ttfb = latency
        with SessionLocal() as db:
            shared.record_usage(
                db, key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(account, "id", 0) or 0), model=model,
                usage=usage, public_platform=PUBLIC, storage=PUBLIC,
                error_kind=error, client_ip=_client_ip(request), use_case="bohrium-chat",
                seq=1, ttfb_ms=ttfb or None, latency_ms=latency,
                reasoning_effort=shared.reasoning_effort_of(body or {}),
                # 上游自己扣光子（我们按小时读回真实余额），本地账号余额
                # 再扣一次会双重记账；Key 的预算仍按估算累加，方便限流。
                deduct=False, charge_key=True,
                diagnostic=diagnostic)
    except Exception:  # noqa: BLE001
        logger.exception("Bohrium 记账失败")


async def _forward(body: dict, request, kind: str) -> JSONResponse:
    from admin.db import SessionLocal

    realm = _realm(request)
    db = SessionLocal()
    try:
        key = shared.authenticate(db, request, platform=PUBLIC)
        try:
            payload, account, started = await asyncio.to_thread(
                _attempt, db, request, key, body, realm, kind)
        except client.UpstreamError as exc:
            return _fail(exc)
        shared.release(account)
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        usage = payload.get("usage") if isinstance(payload, dict) else None
        await asyncio.to_thread(_bill, key, account, str(body.get("model") or ""), usage,
                                request=request, started=started, body=body)
        echoed = _echo_model(request, body)
        if isinstance(payload, dict) and echoed and isinstance(payload.get("model"), str):
            payload["model"] = echoed
        return JSONResponse(payload)
    finally:
        db.close()


async def _forward_stream(body: dict, request, kind: str):
    from admin.db import SessionLocal

    realm = _realm(request)
    db = SessionLocal()
    key = shared.authenticate(db, request, platform=PUBLIC)
    model = str(body.get("model") or "")
    echo = _echo_model(request, body)
    stats: dict = {}
    usage: dict = {}
    exclude: set[int] = set()
    account = None
    chunks = None
    last_error: client.UpstreamError | None = None
    started = time.perf_counter()

    for _ in range(MAX_ATTEMPTS):
        account = await asyncio.to_thread(shared.select_account, db, storage=PUBLIC,
                                          realm=realm, key=key, model=model,
                                          exclude_ids=exclude, min_balance=0)
        if account is None:
            break
        if not shared.lease(account):
            exclude.add(int(account.id or 0))
            await asyncio.sleep(0.2)
            continue
        try:
            gateway_key = await asyncio.to_thread(ba.ensure_key, db, account)
            chunks = client.open_stream(kind, gateway_key, body,
                                        account_id=int(account.id or 0),
                                        requested_model=echo, stats=stats,
                                        usage_out=usage)
            break
        except client.UpstreamError as exc:
            shared.release(account)
            await asyncio.to_thread(shared.note_failure, db, account, kind=exc.kind,
                                    detail=exc.detail or exc.message, status=exc.status,
                                    model=model, public_platform=PUBLIC,
                                    cool_seconds=_cool_seconds(exc.kind))
            last_error = exc
            exclude.add(int(account.id or 0))
            if not exc.retryable():
                break
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("Bohrium 流式建连失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(int(account.id or 0))

    if chunks is None:
        db.close()
        if last_error is not None:
            return _fail(last_error)
        raise shared.PlatformRejected(503, "Bohrium 没有可用账号（先扫描/导入登录态）",
                                      kind="server_error", code="no_available_account",
                                      headers={"Retry-After": "3"})

    holder: dict = {"error": ""}

    def generator():
        try:
            yield from chunks
        except client.UpstreamError as exc:
            holder["error"] = exc.kind or "upstream_error"
            logger.warning("Bohrium 流内失败 kind=%s msg=%s", exc.kind,
                           str(exc.message)[:200])
            if kind == "chat":
                yield b"data: [DONE]\n\n"
        except Exception:  # noqa: BLE001
            holder["error"] = holder["error"] or "stream_aborted"
            logger.debug("Bohrium 流出错", exc_info=True)
        finally:
            _finish()

    def _finish():
        try:
            shared.release(account)
            if not holder.get("error"):
                shared.note_success(account)
            db.commit()
        except Exception:  # noqa: BLE001
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        _bill(key, account, model, usage or holder.get("usage"), request=request,
              started=started, stats=stats, body=body,
              error=str(holder.get("error") or ""), stream=True)
        db.close()

    def _release_unstarted():
        holder.setdefault("error", "client_disconnected")
        try:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()
        finally:
            _finish()

    ping = bridge.ANTHROPIC_PING if kind == "messages" else bridge.CHAT_PING
    safe = http_shared.async_stream(generator(), ping=ping)
    response = StreamingResponse(safe, media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})
    return bridge.guard_unstarted(response, _release_unstarted)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
async def chat_completions(request):
    body = await _body_of(request)
    if not body.get("stream"):
        return await _forward(body, request, "chat")
    return await _forward_stream(body, request, "chat")


async def messages(request):
    body = await _body_of(request)
    if not body.get("stream"):
        return await _forward(body, request, "messages")
    return await _forward_stream(body, request, "messages")


async def responses(request):
    body = await _body_of(request)
    if not body.get("stream"):
        return await _forward(body, request, "responses")
    return await _forward_stream(body, request, "responses")


async def count_tokens(request):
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


async def list_models(request):
    """/v1/models：从模型网关动态取（46 个），失败时回配置目录。"""
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=PUBLIC)
        realm = _realm(request)
        account = await asyncio.to_thread(
            shared.select_account, db, storage=PUBLIC, realm=realm,
            key=shared.key_row(db, request))
        if account is None:
            return JSONResponse({"object": "list",
                                 "data": shared.catalog_from_db(db, PUBLIC),
                                 "note": "号池没有可用 Bohrium 账号，仅返回配置目录"})
        try:
            gateway_key = await asyncio.to_thread(ba.ensure_key, db, account)
            models = await asyncio.to_thread(client.fetch_models, gateway_key,
                                             account_id=int(account.id or 0))
            # 把**官方倍率**并进目录条目：模型网关 `/models` 不带价格，
            # 官方口径在桌面端目录（`presentation.usageMultiplier`）。
            # 不带这一步，「同步模型」就会把 Bohrium 的倍率刷成「无倍率」(-1)，
            # 记账随即全变 0。
            data = ba.credentials_of(account)
            multipliers = await asyncio.to_thread(
                client.fetch_multipliers, ba.token_of(data),
                account_id=int(account.id or 0))
            if multipliers:
                for model in models:
                    rate = (multipliers.get(str(model.get("name") or ""))
                            or multipliers.get(str(model.get("id") or "")))
                    if rate:
                        model["x_bohrium"] = {"usageMultiplier": float(rate)}
        except client.UpstreamError as exc:
            return _fail(exc)
    return JSONResponse({"object": "list", "data": models})


async def balance(request):
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=PUBLIC)
        realm = _realm(request)
        account = await asyncio.to_thread(
            shared.select_account, db, storage=PUBLIC, realm=realm,
            key=shared.key_row(db, request))
        if account is None:
            return JSONResponse({"platform": PUBLIC, "reachable": False, "balance": 0,
                                 "note": "号池没有可用账号"}, status_code=503)
        try:
            data = await asyncio.to_thread(ba.ensure_token, db, account)
            token = ba.token_of(data)
            integral = await asyncio.to_thread(client.fetch_integral, token,
                                               account_id=int(account.id or 0))
            quota = await asyncio.to_thread(client.fetch_quota, token,
                                            account_id=int(account.id or 0))
        except client.UpstreamError as exc:
            return _fail(exc)
    points = int(integral.get("balance") or 0)
    total = int(quota.get("total") or points)
    return JSONResponse({"platform": PUBLIC, "realm": realm, "reachable": True,
                         "balance": points, "available": points, "total": total,
                         "used": max(0, total - points), "unit": "photon",
                         "points": points,
                         "quota_total": int(quota.get("quotaTotal") or 0),
                         "quota_available": int(quota.get("quotaAvailable") or 0),
                         "extra_total": int(quota.get("extraTotal") or 0)})


_HANDLERS = {
    "/v1/chat/completions": chat_completions,
    "/v1/messages": messages,
    "/v1/messages/count_tokens": count_tokens,
    "/v1/responses": responses,
    "/v1/models": list_models,
    "/v1/balance": balance,
}


async def dispatch(request, path: str):
    handler = _HANDLERS.get(path)
    if handler is None:
        return JSONResponse({"error": {"message": "Bohrium 不支持 %s" % path,
                                       "type": "invalid_request_error"}}, status_code=404)
    try:
        return await handler(request)
    except shared.PlatformRejected as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()
