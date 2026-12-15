"""星驰 API（api.xingchiapi.com）上游 HTTP 客户端。

## 鉴权与协议

模型面（Bearer API Key，OpenAI **Responses** 协议）：
    Authorization: Bearer <sk-key>  +  User-Agent: <白名单 UA>
    POST /v1/responses    模型调用；GET /v1/models  目录

⚠️ 星驰按 UA 白名单放行：直连 curl / 默认 SDK UA 返回 403
`client_not_allowed`。`_gateway_headers()` 固定带 `endpoints.UPSTREAM_UA`。
`/v1/chat/completions` 已停用（400 `chat_completions_disabled`），
所以对外 chat/messages 必须走协议桥转 Responses（见 gateway.py）。

## message / detail 分工（安全约束）

`message` 给人看、不带上游原文；`detail` 给日志、已脱敏。上游错误体
可能回显 Bearer，拼进 message 就是凭证外泄。
"""
from __future__ import annotations

import json
import logging
import time

import httpx

from admin.platform.xingchi.core import endpoints
from admin.platform.xingchi.core.endpoints import (
    MODEL_MANAGER_URL, PUBLIC, UPSTREAM_UA)

logger = logging.getLogger("admin.platform.xingchi.client")

#: 非流式模型调用：read=90s。
#:
#: 这里必须小于「网关总超时 ÷ 重试次数」：ADMIN_GATEWAY_REQUEST_TIMEOUT=900，
#: MAX_ATTEMPTS=3 ⇒ 90s×3=270s < 900s，能在网关掐断前把整池试完并返回
#: **明确的上游错误**。原值 600s 比网关总超时还长，后果是上游一卡死，
#: 请求必然先撞网关总时限吃一个 504，而这 5 分钟里既没换号也没重试
#: —— 客户端只看到「超时」，不知道是上游挂了。
GATEWAY_TIMEOUT = httpx.Timeout(connect=15.0, read=90.0, write=60.0, pool=15.0)

#: 流式：read 是**帧间隔**上限（相邻两次读数之间），不是总时长 ——
#: 上游 thinking 的静默期不能被当超时掐掉。流式一旦发出响应头就不再受
#: 网关端到端总时限约束，改由 `STREAM_IDLE_TIMEOUT`（默认 600s）判静默
#: —— 2026-12-04 之前这只是注释里的承诺，`GatewayAdmissionMiddleware`
#: 实际仍在 300s 硬掐（agent 长任务因此天天报「300-second gateway limit」），
#: 当天两处一起修好：实现改为分段计时 + 总时限调到 900s。
#: 所以这里比非流式宽松，但也不能无限：180s 无任何字节基本可判死。
STREAM_TIMEOUT = httpx.Timeout(connect=15.0, read=180.0, write=60.0, pool=15.0)
CATALOG_TIMEOUT = httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=15.0)


class UpstreamError(Exception):
    """上游业务/传输错误（带分类，供冷却与哨兵使用）。"""

    def __init__(self, message: str, *, status: int = 0, kind: str = "upstream",
                 code=None, payload=None, detail: str = ""):
        super().__init__(message)
        self.message = message
        self.status = int(status or 0)
        self.kind = kind
        self.code = code
        self.payload = payload
        self.detail = detail

    @property
    def retryable(self) -> bool:
        return self.kind in ("rate", "upstream")


def _redact(text: str, limit: int = 400) -> str:
    """脱敏：抹掉 sk- key 与 Bearer 后的 token，避免写进日志。"""
    import re
    s = str(text or "")
    s = re.sub(r"sk-[A-Za-z0-9_\-]{12,}", "sk-***", s)
    s = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9_\-.]{12,}", r"\1***", s)
    return s[:limit]


def _mentions_quota(low: str) -> bool:
    return any(k in low for k in ("quota", "credit", "余额", "积分", "额度", "insufficient"))


def _looks_like_html(text: str) -> bool:
    """响应体是不是中间层（CDN / WAF / 反代）回的 HTML 页面。

    ⚠️⚠️ 为什么必须区分：openresty / APISIX 这类网关在**源站不可用**时会直接
    回一个 HTML 401/403 页面，body 里没有 JSON 信封。旧逻辑对 401/403 只看
    有没有 `client_not_allowed`，其余一律判 `auth`（账号凭证失效）——
    于是上游网关抖动被记成「号坏了」：哨兵报登录失效、日志把人引向重登账号，
    实际账号完全健康（WD-005 口径：**没有 JSON 信封的 401/403 不算凭证问题**）。
    """
    low = str(text or "").lstrip()[:512].lower()
    if not low:
        return False
    return low.startswith("<") or "<html" in low or "<!doctype" in low


def _classify(status: int, text: str) -> str:
    if status in (401, 403):
        low = str(text or "").lower()
        if "client_not_allowed" in low:
            # UA 没带对：配置问题，不是账号失效，别判 auth 解绑
            return "upstream"
        if "low_cache_paused" in low:
            # 2026-12-14 实测：星驰对缓存命中率过低的号发
            # 403 {"code":"openai_low_cache_paused","type":"permission_error"}。
            # 这不是 Key 失效（凭证是好的、窗口期结束会自动恢复），
            # 判 auth 会让客户端以为要去换 Key，方向又错一次。
            return "upstream"
        if _looks_like_html(text):
            # 中间层的 HTML 401/403：上游网关故障，不是这个号的问题
            return "upstream"
        # 2026-12-14 线上：402/403 的「余额耗尽」被判成 auth，
        # 客户端只看到「星驰 API Key 无效或已过期」，排查方向被完全带偏。
        # 星驰把余额耗尽发成 **403 + {"code":"INSUFFICIENT_BALANCE"}**，
        # 而下面那条 `status == 402 or (status == 403 and _mentions_quota)` 永远
        # 到不了 —— 上面已经 `return "auth"` 了。额度类必须先判。
        if _mentions_quota(low):
            return "quota"
        return "auth"
    if status == 429:
        return "rate"
    if status == 402 or (status == 403 and _mentions_quota(str(text or "").lower())):
        return "quota"
    if 400 <= status < 500:
        return "request"
    return "upstream"


def _gateway_error(status: int, text: str, tag: str) -> UpstreamError:
    """把上游错误体翻成 (给人看的 message, 分类)。"""
    code = ""
    message = ""
    try:
        payload = json.loads(text)
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                code = str(err.get("code") or "")
                message = str(err.get("message") or "")
            elif isinstance(err, str):
                message = err
            else:
                message = str(payload.get("message") or "")
            # 星驰站点自己的信封是顶层 `code`（如 `USER_INACTIVE` /
            # `INSUFFICIENT_BALANCE`），不在 `error` 里；读出来让封号与
            # 额度判定能拿到确切业务码，而不是只看 message 文本。
            if not code:
                code = str(payload.get("code") or "")
    except (ValueError, TypeError):
        pass
    kind = _classify(status, text)
    low = message.lower()
    if code == "chat_completions_disabled":
        shown = "星驰已停用 /v1/chat/completions，请改用 Responses 协议"
    elif code == "client_not_allowed":
        shown = "星驰拒绝了客户端标识（UA 白名单），请检查网关 UA 配置"
    elif code == "openai_low_cache_paused" or "low_cache_paused" in low:
        shown = ("星驰暂停该号调度：近期 GPT 缓存命中率过低（HTTP %d），"
                 "请用官方最新版交互式 Codex / OpenCode / Claude Code 做多轮对话，"
                 "窗口期后自动恢复" % status)
    elif code == "INSUFFICIENT_BALANCE" or _mentions_quota(low):
        # 必须排在 `kind == "auth"` 之前：上游把余额耗尽发成 403，只按 kind
        # 分流会把真实原因（没钱了）报成「Key 无效或已过期」，2026-12-14
        # 线上就是这么把排查带偏的。
        shown = "星驰账号余额不足（HTTP %d）：%s" % (
            status, _redact(message, 120) or "上游判定额度耗尽")
    elif kind == "auth":
        if "user_inactive" in low or "not active" in low:
            # 2026-12-14 22:57 现场：星驰故障期间 5 个号同时回
            # `401 {"code":"USER_INACTIVE","message":"User account is not active"}`。
            # 这**不是 Key 失效** —— 凭证本身是好的，是星驰把账号禁用了
            # （站点侧标记）。按 auth 的分支直接报「API Key 无效或已过期」
            # 会让人去重新登录/换 Key，方向完全错。
            #
            # 处置也不是换 Key：`services/site.py:diagnose_bans` 会打
            # `/api/v1/auth/me` 复核，把确认被禁的号标成 `disabled`。
            # 所以这里把话说清楚，让人知道该去查站点状态而不是改配置。
            shown = ("星驰账号已被站点禁用（USER_INACTIVE，HTTP %d）；"
                     "不是 Key 失效，请到控制台核对账号状态" % status)
        else:
            shown = "星驰 API Key 无效或已过期（HTTP %d）" % status
    elif kind == "quota" or _mentions_quota(low):
        shown = "星驰额度不足（HTTP %d）" % status
    elif kind == "rate":
        shown = "星驰限流（HTTP 429）"
    elif message:
        shown = "星驰上游拒绝请求（HTTP %d）：%s" % (status, _redact(message, 160))
    else:
        shown = "星驰上游错误（HTTP %d）" % status
    return UpstreamError(shown, status=status, kind=kind, code=code,
                         detail=_redact(text))


def _request_json(url: str, *, headers: dict, json_body=None, params=None,
                  timeout: httpx.Timeout, tag: str, follow_redirects: bool = False):
    """发一次 JSON 请求，返回 (status, text)。网络错误转 UpstreamError。"""
    method = "POST" if json_body is not None else "GET"
    try:
        from admin import http_shared
        with httpx.Client(follow_redirects=follow_redirects,
                          **http_shared.client_kwargs("xingchi", timeout=timeout)) as client:
            resp = client.request(method, url, headers=headers,
                                  json=json_body, params=params)
    except httpx.HTTPError as exc:
        # 超时必须报 504：原来统一 status=0 → 网关层补 502，客户端看到的
        # 是「平台内部异常」，根本分不清是「上游慢」还是「我们代码炸了」。
        raise UpstreamError(
            "%s 网络错误（%s）" % (tag, type(exc).__name__),
            status=504 if isinstance(exc, httpx.TimeoutException) else 502,
            kind="upstream", detail=_redact(str(exc))) from exc
    return resp.status_code, resp.text or ""


# ---------------------------------------------------------------------------
# 模型网关
# ---------------------------------------------------------------------------
def _gateway_headers(token: str, *, stream: bool = False) -> dict:
    headers = {
        "Authorization": "Bearer " + str(token or ""),
        # ⚠️ 星驰 UA 白名单：不带这个 UA 直接 403 client_not_allowed
        "User-Agent": UPSTREAM_UA,
        "Accept": "text/event-stream" if stream else "application/json",
        "Content-Type": "application/json",
    }
    if stream:
        # 禁用压缩保证真流式（上游压缩会把整段 SSE 压成一个 member）
        headers["Accept-Encoding"] = "identity"
    return headers


def request_responses(token: str, body: dict, *, account_id=None) -> dict:
    """非流式模型调用：POST /v1/responses → Responses 对象。"""
    url = endpoints.responses_url()
    tag = "%s#%s" % (PUBLIC, account_id if account_id is not None else "-")
    status, text = _request_json(
        url, headers=_gateway_headers(token), json_body=body,
        timeout=GATEWAY_TIMEOUT, tag=tag)
    if status >= 400:
        raise _gateway_error(status, text, tag)
    if not text.strip():
        raise UpstreamError("%s 返回空响应（HTTP %d）" % (tag, status),
                            kind="upstream")
    try:
        payload = json.loads(text)
    except ValueError:
        raise UpstreamError("%s 返回非 JSON（HTTP %d）" % (tag, status),
                            kind="upstream", detail=_redact(text)) from None
    if not isinstance(payload, dict):
        raise UpstreamError("%s 响应不是对象" % tag, kind="upstream")
    return payload


def open_responses_stream(token: str, body: dict, *, account_id=None,
                          stats: dict | None = None):
    """打开 Responses SSE 流；HTTP 错误立即抛 UpstreamError。"""
    url = endpoints.responses_url()
    tag = "%s#%s" % (PUBLIC, account_id if account_id is not None else "-")
    started = time.perf_counter()
    from admin import http_shared
    client = httpx.Client(**http_shared.client_kwargs("xingchi", timeout=STREAM_TIMEOUT))
    try:
        resp = client.send(client.build_request(
            "POST", url, headers=_gateway_headers(token, stream=True),
            json=body), stream=True)
    except httpx.HTTPError as exc:
        client.close()
        raise UpstreamError(
            "%s 网络错误（%s）" % (tag, type(exc).__name__),
            status=504 if isinstance(exc, httpx.TimeoutException) else 502,
            kind="upstream", detail=_redact(str(exc))) from exc
    if resp.status_code >= 400:
        try:
            resp.read()
        except Exception:  # noqa: BLE001
            pass
        # ⚠️ 必须用 try/finally 关连接：旧写法在 `resp.text` 上抛（流已被标记读完、
        #    或编码解码失败）时会跳过下面两行 close —— httpx.Client 与底层 socket
        #    一起泄漏，高频重试时会堆到句柄耗尽。
        try:
            error = _gateway_error(resp.status_code, resp.text or "", tag)
        finally:
            try:
                resp.close()
            finally:
                client.close()
        raise error
    if stats is not None:
        try:
            stats["ttfb_ms"] = int((time.perf_counter() - started) * 1000)
        except Exception:  # noqa: BLE001
            pass
    resp._xingchi_client = client  # type: ignore[attr-defined]
    return resp


def close_stream(resp) -> None:
    try:
        resp.close()
    except Exception:  # noqa: BLE001
        pass
    client = getattr(resp, "_xingchi_client", None)
    if client is not None:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# 模型目录
# ---------------------------------------------------------------------------
def fetch_catalog(token: str, *, account_id=None) -> list:
    """GET /v1/models → 目录条目列表。

    星驰形状：`{"data":[{"id":"gpt-6.1-sol","display_name":...}, ...]}`。
    归一成 astudio 同款 `{"slug":..., "display_name":...}` 供 gateway 复用。
    """
    tag = "%s#%s" % (PUBLIC, account_id if account_id is not None else "-")
    headers = {
        "Authorization": "Bearer " + str(token or ""),
        "User-Agent": UPSTREAM_UA,
        "Accept": "application/json",
    }
    try:
        from admin import http_shared
        with httpx.Client(**http_shared.client_kwargs("xingchi", timeout=CATALOG_TIMEOUT)) as c:
            resp = c.get(MODEL_MANAGER_URL, headers=headers)
    except httpx.HTTPError as exc:
        raise UpstreamError("%s 目录读取网络错误（%s）" % (tag, type(exc).__name__),
                            kind="upstream", detail=_redact(str(exc))) from exc
    if resp.status_code in (401, 403):
        # ⚠️ 不能无条件判 auth：源站不可用时 openresty / APISIX 会回 HTML 401/403，
        # 那是「上游网关坏了」，把号标成失效会让整池轮转 + 报 503。
        # 统一走 _classify（JSON 无信封的 401 ⇒ auth，HTML / client_not_allowed ⇒ upstream）。
        kind = _classify(resp.status_code, resp.text or "")
        if kind == "auth":
            raise UpstreamError("星驰拒绝了这份 API Key（HTTP %d）" % resp.status_code,
                                status=resp.status_code, kind="auth",
                                detail=_redact(resp.text or ""))
        raise UpstreamError("星驰目录接口被上游网关拒绝（HTTP %d，非凭证问题）"
                            % resp.status_code,
                            status=resp.status_code, kind="upstream",
                            detail=_redact(resp.text or ""))
    if resp.status_code >= 400:
        # 复用状态分类，避免确定性请求失败被重试，并保留限流退避信号。
        raise UpstreamError("星驰模型目录读取失败（HTTP %d）" % resp.status_code,
                            status=resp.status_code, kind=_classify(resp.status_code, resp.text or ""),
                            detail=_redact(resp.text or ""))
    try:
        payload = json.loads(resp.text or "")
    except ValueError:
        raise UpstreamError("星驰模型目录不是有效 JSON", kind="upstream")
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise UpstreamError("星驰模型目录格式异常（没有 data 数组）", kind="upstream")
    out: list[dict] = []
    for raw in payload["data"]:
        if not isinstance(raw, dict):
            continue
        slug = str(raw.get("id") or raw.get("slug") or "").strip()
        if not slug:
            continue
        out.append({
            "slug": slug,
            "display_name": str(raw.get("display_name") or slug),
            "context_window": 262144,
            "max_output_tokens": 32768,
            "input_modalities": ["text"],
            "supported_in_api": True,
            "visibility": "list",
        })
    if not out:
        raise UpstreamError("星驰模型目录为空", kind="upstream")
    return out
