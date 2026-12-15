"""Bohrium HTTP 客户端：门户签 Key → 模型网关转发 → 权益/任务。

## 一句话链路

    brmToken（桌面端登录态）
        └─ POST /portal-api/api-keys            → cpa_…（模型网关 Key，幂等复用）
              └─ Authorization: Bearer cpa_…    → /models /chat/completions
                                                  /responses /messages（三协议原生）
    brmToken 同时用于：权益额度、新手任务、club 每日任务、AK 探针。

## 三协议都**原样透传**

实测（2026-12-15，真号）：

    POST /chat/completions  → OpenAI chat，SSE 真流，带 reasoning_content
    POST /responses         → 原生 Responses（reasoning 摘要、工具）
    POST /messages          → 原生 Anthropic（thinking 块）

所以网关层不做字段翻译，只换主机与凭据。翻译一次丢一次工具/思考信息。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from . import endpoints

logger = logging.getLogger("admin.platform.bohrium.client")

CHAT_TIMEOUT = 600.0
ADMIN_TIMEOUT = 30.0

SENTINEL_KINDS = frozenset({"auth", "quota_exceeded", "network", "rate_limit"})


class UpstreamError(Exception):
    def __init__(self, message: str, *, status: int = 0, code: str = "",
                 kind: str = "http_error", detail: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.kind = kind
        self.detail = detail

    def retryable(self) -> bool:
        if self.kind in ("auth", "quota_exceeded", "rate_limit"):
            return True
        return self.status in (408, 429) or self.status >= 500

    def to_dict(self) -> dict:
        return {"message": self.message, "status": self.status, "code": self.code,
                "kind": self.kind, "detail": str(self.detail)[:300]}


_OPENER = None


def _opener():
    global _OPENER
    if _OPENER is None:
        try:
            from admin.upstream_http import build_opener

            _OPENER = build_opener(False)
        except Exception:  # noqa: BLE001
            _OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return _OPENER


def note_sentinel(account_id: int, kind: str, *, code: str = "", status: int = 0,
                  detail: str = "") -> None:
    if kind not in SENTINEL_KINDS:
        return
    try:
        from admin import sentinel

        sentinel.note_failure("bohrium", int(account_id or 0), kind, code=str(code or ""),
                              status=int(status or 0), detail=str(detail or "")[:200])
    except Exception:  # noqa: BLE001
        logger.debug("哨兵上报失败 kind=%s", kind, exc_info=True)


def _classify(status: int, payload: str) -> UpstreamError:
    text = (payload or "").strip()
    message = code = ""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "")
            code = str(error.get("code") or error.get("type") or "")
        elif isinstance(error, str):
            message = error
        message = message or str(data.get("message") or data.get("msg") or "")
        code = code or str(data.get("code") or "")
    if not message:
        message = "请求被上游拒绝（HTTP %d）" % status

    if status in (401, 403):
        kind = "auth"
    elif status == 402:
        kind = "quota_exceeded"
    elif status == 429:
        kind = "rate_limit"
    elif status >= 500:
        kind = "upstream_error"
    else:
        kind = "bad_request"
    lowered = message.lower()
    if kind == "auth" and ("额度" in message or "quota" in lowered or "余额" in lowered
                           or "photon" in lowered):
        kind = "quota_exceeded"
    return UpstreamError(message, status=status, code=code or str(status), kind=kind,
                         detail=text[:800])


def _read(url: str, *, method: str = "GET", body: dict | None = None,
          headers: dict | None = None, timeout: float = ADMIN_TIMEOUT,
          account_id: int = 0) -> dict:
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method.upper())
    for key, value in (headers or {}).items():
        request.add_header(str(key), str(value))
    try:
        with _opener().open(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        error = _classify(exc.code, detail)
        note_sentinel(account_id, error.kind, code=error.code, status=error.status,
                      detail=error.detail)
        raise error from exc
    except Exception as exc:  # noqa: BLE001
        note_sentinel(account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("网络失败：%s" % str(exc)[:160], kind="network",
                            detail=str(exc)[:200]) from exc
    if not text.strip():
        return {}
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise UpstreamError("返回非 JSON", kind="bad_response", detail=text[:300]) from exc
    return value if isinstance(value, dict) else {"data": value}


# ---------------------------------------------------------------------------
# 本机登录态
# ---------------------------------------------------------------------------
def brm_token_from_client() -> str:
    """从桌面端 `.cookies` 读 brmToken（明文 JSON）。"""
    path = endpoints.cookie_file()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            entries = json.load(handle)
    except (OSError, ValueError):
        return ""
    for entry in entries if isinstance(entries, list) else []:
        raw = str((entry or {}).get("raw_cookie") or "")
        if raw.startswith("brmToken="):
            return raw.split(";")[0][len("brmToken="):].strip()
    return ""


def token_claims(token: str) -> dict:
    """解 JWT payload（只读展示用，不验签）。"""
    try:
        part = str(token).split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


# ---------------------------------------------------------------------------
# 门户：签 / 取回模型网关 Key
# ---------------------------------------------------------------------------
def portal_config() -> dict:
    return _read(endpoints.PORTAL + endpoints.PORTAL_CONFIG_PATH, timeout=ADMIN_TIMEOUT)


def list_keys(token: str) -> list[dict]:
    payload = _read(endpoints.PORTAL + endpoints.PORTAL_KEYS_PATH,
                    headers=endpoints.portal_headers(token), timeout=ADMIN_TIMEOUT)
    rows = payload.get("data") if isinstance(payload.get("data"), list) else []
    return [row for row in rows if isinstance(row, dict) and row.get("id")]


def reveal_key(token: str, key_id: str) -> str:
    payload = _read(endpoints.PORTAL + endpoints.PORTAL_KEYS_PATH + "/%s/reveal"
                    % urllib.parse.quote(key_id, safe=""),
                    method="POST", body={}, headers=endpoints.portal_headers(token),
                    timeout=ADMIN_TIMEOUT)
    return str(payload.get("key") or "")


def create_key(token: str) -> dict:
    config = {}
    try:
        config = portal_config()
    except UpstreamError:
        config = {}
    agreements = []
    for row in config.get("payg_agreements") or []:
        if isinstance(row, dict) and row.get("key"):
            agreements.append({"key": str(row["key"]), "version": str(row.get("version") or "")})
    payload = _read(endpoints.PORTAL + endpoints.PORTAL_KEYS_PATH, method="POST",
                    body={"name": endpoints.KEY_NAME, "payment_method": "photon_only",
                          "agreements": agreements},
                    headers=endpoints.portal_headers(token), timeout=ADMIN_TIMEOUT)
    key = str(payload.get("key") or "")
    if not key.startswith(endpoints.KEY_PREFIX):
        raise UpstreamError("门户没有返回模型网关 Key", kind="bad_response",
                            detail=json.dumps(payload, ensure_ascii=False)[:300])
    return {"id": str(payload.get("id") or ""), "key": key}


def portal_overview(token: str) -> dict:
    return _read(endpoints.PORTAL + endpoints.PORTAL_OVERVIEW_PATH,
                 headers=endpoints.portal_headers(token), timeout=ADMIN_TIMEOUT)


def ensure_gateway_key(token: str, *, account_id: int = 0) -> dict:
    """复用已有 Key（优先同名的），没有就签一把。返回 `{key, key_id, created}`。"""
    keys = list_keys(token)
    named = next((row for row in keys if str(row.get("name") or "") == endpoints.KEY_NAME), None)
    target = named or (keys[0] if keys else None)
    if target is not None:
        key = reveal_key(token, str(target["id"]))
        if key.startswith(endpoints.KEY_PREFIX):
            verify_key(key, account_id=account_id)
            return {"key": key, "key_id": str(target["id"]), "created": False}
    created = create_key(token)
    verify_key(created["key"], account_id=account_id)
    return {"key": created["key"], "key_id": created["id"], "created": True}


# ---------------------------------------------------------------------------
# 探针
# ---------------------------------------------------------------------------
def verify_token(token: str, *, account_id: int = 0) -> bool:
    try:
        data = _read(endpoints.AK_LIST_PATH, headers=endpoints.bohrapi_headers(token),
                     timeout=ADMIN_TIMEOUT, account_id=account_id)
    except UpstreamError:
        return False
    return data.get("code") in (0, 2000) or "data" in data


def verify_key(key: str, *, account_id: int = 0) -> bool:
    if not key:
        return False
    try:
        _read(endpoints.MODELS_PATH, headers=endpoints.gateway_headers(key),
              timeout=ADMIN_TIMEOUT, account_id=account_id)
        return True
    except UpstreamError as exc:
        if exc.status in (401, 403):
            return False
        return exc.kind == "network"


# ---------------------------------------------------------------------------
# 模型目录
# ---------------------------------------------------------------------------
def fetch_models(key: str, *, account_id: int = 0) -> list[dict]:
    data = _read(endpoints.MODELS_PATH, headers=endpoints.gateway_headers(key),
                 timeout=ADMIN_TIMEOUT, account_id=account_id)
    rows = data.get("data") if isinstance(data.get("data"), list) else []
    out = []
    for item in rows:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        out.append(endpoints.normalize_model(item))
    return out


def model_ids(key: str) -> set[str]:
    try:
        return {row["id"] for row in fetch_models(key)}
    except UpstreamError:
        return set()


# ---------------------------------------------------------------------------
# 对话（三协议原样透传）
# ---------------------------------------------------------------------------
def _call(path: str, key: str, body: dict, *, account_id: int = 0) -> dict:
    payload = dict(body)
    payload["stream"] = False
    return _read(path, method="POST", body=payload,
                 headers=endpoints.gateway_headers(key), timeout=CHAT_TIMEOUT,
                 account_id=account_id)


def chat_completions(key: str, body: dict, *, account_id: int = 0) -> dict:
    return _call(endpoints.CHAT_PATH, key, body, account_id=account_id)


def responses(key: str, body: dict, *, account_id: int = 0) -> dict:
    return _call(endpoints.RESPONSES_PATH, key, body, account_id=account_id)


def messages(key: str, body: dict, *, account_id: int = 0) -> dict:
    return _call(endpoints.MESSAGES_PATH, key, body, account_id=account_id)


class _ChunkStream:
    __slots__ = ("_gen", "_response")

    def __init__(self, gen, response):
        self._gen = gen
        self._response = response

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._gen)

    def close(self) -> None:
        try:
            self._gen.close()
        finally:
            try:
                self._response.close()
            except Exception:  # noqa: BLE001
                pass


def open_stream(kind: str, key: str, body: dict, *, account_id: int = 0,
                requested_model: str = "", stats: dict | None = None,
                usage_out: dict | None = None):
    path = {"chat": endpoints.CHAT_PATH, "messages": endpoints.MESSAGES_PATH,
            "responses": endpoints.RESPONSES_PATH}[kind]
    payload = dict(body)
    payload["stream"] = True
    text = json.dumps(payload, ensure_ascii=False)
    accept = "text/event-stream"
    request = urllib.request.Request(path, data=text.encode("utf-8"),
                                     headers=endpoints.gateway_headers(key, accept=accept),
                                     method="POST")
    started = time.perf_counter()
    try:
        response = _opener().open(request, timeout=CHAT_TIMEOUT)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        error = _classify(exc.code, detail)
        note_sentinel(account_id, error.kind, code=error.code, status=error.status,
                      detail=error.detail)
        raise error from exc
    except Exception as exc:  # noqa: BLE001
        note_sentinel(account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("网络失败：%s" % str(exc)[:160], kind="network",
                            detail=str(exc)[:200]) from exc

    def generator():
        first_at = last_at = None
        try:
            for raw in response:
                line = raw.decode("utf-8", "replace")
                stripped = line.strip()
                if not stripped:
                    yield b"\n"
                    continue
                if not stripped.startswith("data:"):
                    yield line.encode("utf-8")
                    continue
                payload_text = stripped[5:].strip()
                if not payload_text:
                    yield line.encode("utf-8")
                    continue
                if payload_text == "[DONE]":
                    yield b"data: [DONE]\n\n"
                    continue
                try:
                    chunk = json.loads(payload_text)
                except ValueError:
                    yield line.encode("utf-8")
                    continue
                if isinstance(chunk, dict):
                    _merge_usage(usage_out, chunk)
                    if requested_model:
                        _rewrite_model(chunk, requested_model)
                    if _has_content(chunk):
                        now = time.perf_counter()
                        if first_at is None:
                            first_at = now
                            if stats is not None:
                                stats["ttfb_ms"] = int((now - started) * 1000)
                        last_at = now
                yield ("data: %s\n\n" % json.dumps(chunk, ensure_ascii=False)).encode("utf-8")
        finally:
            if stats is not None:
                stats.setdefault("ttfb_ms", 0)
                stats["total_ms"] = int(((last_at or time.perf_counter()) - started) * 1000)
            try:
                response.close()
            except Exception:  # noqa: BLE001
                pass

    return _ChunkStream(generator(), response)


def _has_content(chunk: dict) -> bool:
    if chunk.get("choices"):
        for choice in chunk.get("choices") or []:
            delta = (choice or {}).get("delta") or {}
            if delta.get("content") or delta.get("reasoning_content"):
                return True
        return False
    if chunk.get("delta"):
        return True
    return bool(chunk.get("type") and str(chunk.get("type")).endswith("delta"))


def _merge_usage(holder: dict | None, chunk: dict) -> None:
    if holder is None or not isinstance(chunk, dict):
        return
    candidates = []
    if isinstance(chunk.get("usage"), dict):
        candidates.append(chunk["usage"])
    message = chunk.get("message")
    if isinstance(message, dict) and isinstance(message.get("usage"), dict):
        candidates.append(message["usage"])
    payload = chunk.get("response")
    if isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
        candidates.append(payload["usage"])
    for usage in candidates:
        for key, value in usage.items():
            # 嵌套明细（prompt_tokens_details.cached_tokens 等）必须**深合并**：
            # 漏掉这一层，流式请求的缓存命中就永远是 NULL，前端显示成「—」。
            if isinstance(value, dict):
                current = holder.get(key)
                merged = dict(current) if isinstance(current, dict) else {}
                for sub_key, sub_value in value.items():
                    if isinstance(sub_value, (int, float)) and not isinstance(sub_value, bool):
                        if sub_value == 0 and merged.get(sub_key):
                            continue
                        merged[sub_key] = sub_value
                if merged:
                    holder[key] = merged
                continue
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            if value == 0 and holder.get(key):
                continue
            holder[key] = value


def fetch_multipliers(token: str, *, account_id: int = 0) -> dict[str, float]:
    """桌面端目录里的消耗倍率：`{模型显示名: usageMultiplier}`。

    这是**积分口径**的唯一官方来源（模型网关不返回价格）。用显示名对齐
    → 模型网关的 `display_name` 与它同名；匹配不上就按 1.0 估算。
    """
    url = ("https://www.bohrium.com/bohrapi/v1/sigma-search/api/v1/"
           "scix/llm/models?tag=shrimp-brain-v2")
    try:
        payload = _read(url, headers=endpoints.bohrapi_headers(token),
                        timeout=ADMIN_TIMEOUT, account_id=account_id)
    except UpstreamError:
        return {}
    rows = payload.get("data") if isinstance(payload.get("data"), list) else []
    out: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        presentation = row.get("presentation") or {}
        if presentation.get("visible") is False:
            continue
        value = presentation.get("usageMultiplier")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        name = str(row.get("name") or "").strip()
        if name:
            out[name] = float(value)
        model_id = str(row.get("id") or "").strip()
        if model_id:
            out.setdefault(model_id, float(value))
    return out


def _rewrite_model(chunk: dict, model: str) -> None:
    try:
        if isinstance(chunk.get("model"), str) and chunk["model"]:
            chunk["model"] = model
        payload = chunk.get("response")
        if isinstance(payload, dict) and isinstance(payload.get("model"), str):
            payload["model"] = model
    except Exception:  # noqa: BLE001
        logger.debug("model 回显改写失败", exc_info=True)


# ---------------------------------------------------------------------------
# 权益 / 额度
# ---------------------------------------------------------------------------
def fetch_quota(token: str, *, account_id: int = 0) -> dict:
    try:
        payload = _read(endpoints.QUOTA_PATH, headers=endpoints.platform_headers(token),
                        timeout=ADMIN_TIMEOUT, account_id=account_id)
        return payload.get("data") or {}
    except UpstreamError:
        return {}


def fetch_membership(token: str, *, account_id: int = 0) -> dict:
    try:
        payload = _read(endpoints.MEMBERSHIP_PATH, headers=endpoints.platform_headers(token),
                        timeout=ADMIN_TIMEOUT, account_id=account_id)
        return payload.get("data") or {}
    except UpstreamError:
        return {}


def fetch_integral(token: str, *, account_id: int = 0) -> dict:
    payload = _read(endpoints.INTEGRAL_PATH, headers=endpoints.bohrapi_headers(token),
                    timeout=ADMIN_TIMEOUT, account_id=account_id)
    return payload.get("data") or payload.get("result") or {}


def fetch_integral_page(token: str, *, page: int = 1, page_size: int = 50,
                        account_id: int = 0) -> dict:
    payload = _read(endpoints.INTEGRAL_PAGE_PATH, method="POST",
                    body={"page": page, "pageSize": page_size, "productLine": "Bohrium"},
                    headers=endpoints.bohrapi_headers(token), timeout=ADMIN_TIMEOUT,
                    account_id=account_id)
    return payload.get("data") or payload.get("result") or {}


def receive_integral(token: str, params: dict, *, account_id: int = 0) -> dict:
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = endpoints.INTEGRAL_RECEIVE_PATH + ("?" + query if query else "")
    payload = _read(url, headers=endpoints.bohrapi_headers(token), timeout=ADMIN_TIMEOUT,
                    account_id=account_id)
    return payload.get("data") or payload.get("result") or payload


# ---------------------------------------------------------------------------
# 任务
# ---------------------------------------------------------------------------
def novice_tasks(token: str, *, account_id: int = 0) -> dict:
    url = endpoints.NOVICE_LIST_PATH + "?scene=" + endpoints.NOVICE_SCENE
    payload = _read(url, headers=endpoints.platform_headers(token), timeout=ADMIN_TIMEOUT,
                    account_id=account_id)
    return payload.get("data") or payload.get("result") or {}


def complete_novice_task(token: str, task: dict | str, *, account_id: int = 0) -> dict:
    """上报新手任务。上游要的是**整个任务对象**（不是单个 key）。"""
    body = dict(task) if isinstance(task, dict) else {"taskKey": str(task)}
    body.setdefault("scene", endpoints.NOVICE_SCENE)
    payload = _read(endpoints.NOVICE_DONE_PATH, method="POST", body=body,
                    headers=endpoints.platform_headers(token), timeout=ADMIN_TIMEOUT,
                    account_id=account_id)
    return payload.get("data") or payload.get("result") or payload


def club_tasks(token: str, *, account_id: int = 0) -> dict:
    payload = _read(endpoints.CLUB_TASKS_PATH, headers=endpoints.club_headers(token),
                    timeout=ADMIN_TIMEOUT, account_id=account_id)
    body = payload.get("data") or payload.get("result") or payload
    return body if isinstance(body, dict) else {"list": []}


def daily_tasks(token: str, *, account_id: int = 0) -> dict:
    """club 任务中心（官方 daily-task 接口，比 `/api/plaza/tasks` 权威）。"""
    payload = _read(endpoints.DAILY_TASK_PATH + "/list", method="POST",
                    body={"publisher": endpoints.DAILY_PUBLISHER},
                    headers=endpoints.platform_headers(token), timeout=ADMIN_TIMEOUT,
                    account_id=account_id)
    data = payload.get("data") or payload.get("result") or {}
    return data if isinstance(data, dict) else {"list": []}


def claim_daily_tasks(token: str, *, task_key: str = "", account_id: int = 0) -> dict:
    body = {"publisher": endpoints.DAILY_PUBLISHER}
    if task_key:
        body["taskKey"] = task_key
    payload = _read(endpoints.DAILY_TASK_PATH + "/claim", method="POST", body=body,
                    headers=endpoints.platform_headers(token), timeout=ADMIN_TIMEOUT,
                    account_id=account_id)
    return payload.get("data") or payload.get("result") or payload


def claim_club_tasks(token: str, *, task_key: str = "", account_id: int = 0) -> dict:
    body = {"publisher": "bohrium-user-community"}
    if task_key:
        body["taskKey"] = task_key
    payload = _read(endpoints.CLUB_CLAIM_PATH, method="POST", body=body,
                    headers=endpoints.club_headers(token), timeout=ADMIN_TIMEOUT,
                    account_id=account_id)
    return payload.get("data") or payload.get("result") or payload


#: 触发任务完成的提示词（上游按 queryTaskKey 记账）
TASK_PROMPTS = {
    "bohrium_science_space_web": "你好，请用一句话介绍你自己。",
    "bohrium_science_space_client": "你好，请用一句话介绍你自己。",
    "bohrium_science_space_app": "你好，请用一句话介绍你自己。",
    "bohrium_literature_reading": "请推荐一篇适合入门阅读的综述论文，并说明理由。",
    "bohrium_academic_writing": "请给出一个论文引言的写作提纲。",
}


def run_task_turn(token: str, task_key: str, *, account_id: int = 0) -> bool:
    """做一次「任务动作」：带 `queryTaskKey` 打一轮对话，上游据此记完成。"""
    body = {
        "model": "dsflash-high",
        "messages": [{"role": "user", "content": TASK_PROMPTS.get(task_key, "你好。")}],
        "max_tokens": 16,
        "stream": True,
        "queryTaskKey": task_key,
    }
    headers = endpoints.bohrapi_headers(token)
    headers["Accept"] = "text/event-stream"
    request = urllib.request.Request(
        endpoints.SIGMA_CHAT_PATH,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers, method="POST")
    try:
        with _opener().open(request, timeout=CHAT_TIMEOUT) as response:
            response.read()
        return True
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        error = _classify(exc.code, detail)
        note_sentinel(account_id, error.kind, code=error.code, status=error.status,
                      detail=error.detail)
        raise error from exc
    except Exception as exc:  # noqa: BLE001
        raise UpstreamError("任务动作失败：%s" % str(exc)[:160], kind="network",
                            detail=str(exc)[:200]) from exc
