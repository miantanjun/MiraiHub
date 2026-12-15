"""星驰 API（api.xingchiapi.com）上游 HTTP 客户端。

## 鉴权与协议

模型面（Bearer API Key，OpenAI **Responses** 协议）：
    Authorization: Bearer <sk-key>  +  User-Agent: <白名单 UA>
    POST /v1/responses    模型调用；GET /v1/models  目录

⚠️ 星驰按 UA 白名单放行：直连 curl / 默认 SDK UA 返回 403
`client_not_allowed`。`_gateway_headers()` 带的是 `current_ua()` ——
候选池见 `endpoints.UPSTREAM_UA_POOL`，被拒时自动轮转（`rotate_ua()`）。
`/v1/chat/completions` 已停用（400 `chat_completions_disabled`），
所以对外 chat/messages 必须走协议桥转 Responses（见 gateway.py）。

## message / detail 分工（安全约束）

`message` 给人看、不带上游原文；`detail` 给日志、已脱敏。上游错误体
可能回显 Bearer，拼进 message 就是凭证外泄。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time

import httpx

from admin.platform.xingchi.core import endpoints
from admin.platform.xingchi.core.endpoints import (
    MODEL_MANAGER_URL, PUBLIC, UPSTREAM_UA)

logger = logging.getLogger("admin.platform.xingchi.client")


# ---------------------------------------------------------------------------
# UA 白名单轮转
# ---------------------------------------------------------------------------
#: 星驰的白名单是**逐个 UA 字符串**放行的，而且会突然抽换（见
#: `core/endpoints.py` 的 2026-12-14 20:44 实测记录）：写死一个 UA，
#: 上游翻脸时整站立刻 403 `client_not_allowed`，只能改代码重启。
#:
#: 这里改成「撞 403 就换下一个候选，进程内粘住」：
#:   * 换完的索引是**全局**的，后续请求直接用新值，不会每个请求都探一遍；
#:   * 候选全废时再转一圈（宁可慢一次，也别整站哑火）。
_UA_LOCK = threading.Lock()
_UA_INDEX = 0
#: 单个请求内最多试几个候选 UA（只影响首次失效时那一个请求的延迟）。
_UA_ATTEMPTS = 3


def _ua_pool() -> tuple[str, ...]:
    pool = tuple(getattr(endpoints, "UPSTREAM_UA_POOL", ()) or ())
    return pool or (UPSTREAM_UA,)


def current_ua() -> str:
    """当前生效的上游 UA（轮转后的值）。"""
    pool = _ua_pool()
    with _UA_LOCK:
        return pool[_UA_INDEX % len(pool)]


def rotate_ua(reason: str = "") -> str:
    """换下一个候选 UA 并返回它。索引变化是进程级粘住的。"""
    global _UA_INDEX
    pool = _ua_pool()
    with _UA_LOCK:
        _UA_INDEX = (_UA_INDEX + 1) % len(pool)
        head = pool[_UA_INDEX]
    logger.warning("星驰 UA 被上游拒绝（%s），改用 %s（候选 %d 个）",
                   reason or "-", head, len(pool))
    return head


def _is_ua_rejection(status: int, text: str) -> bool:
    """403 + `client_not_allowed` 才算 UA 问题（别的 403 换 UA 没用）。"""
    return status == 403 and "client_not_allowed" in str(text or "").lower()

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
    s = str(text or "")
    s = re.sub(r"sk-[A-Za-z0-9_\-]{12,}", "sk-***", s)
    s = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9_\-.]{12,}", r"\1***", s)
    return s[:limit]


#: 星驰**自家号池**出故障时的泛化 400 文案（不是请求体写错）。
#:
#: 2026-12-14 复盘 12-07 / 12-08 / 12-14 三次 400 现场：正文全是这句
#: `Upstream request failed`，**顶层没有 error.code**，而且连
#: `max_tokens=1` 的探活、4 条消息的小请求都会撞上——说明不是「这个 body 有
#: 毛病」，而是「这次落到的那个池内账号坏了」。同一个 body 换一把 key 就 200。
#: 旧逻辑把它按 `request`（不可重试）处理，`_forward*` 里还会
#: `if status in (400,422): break` 直接放弃 ⇒ 一次坏号就整轮失败，
#: Codex 看到的是 `HTTP 400 Upstream request failed`（12-14 11:04 就是这样）。
_GENERIC_UPSTREAM_RE = re.compile(
    r"(upstream\s+request\s+failed|upstream\s+failed|upstream\s+error|"
    r"upstream\s+unavailable|failed\s+to\s+fetch|bad\s+gateway|"
    r"internal\s+server\s+error|上游异常|上游服务异常)", re.I)


def is_generic_upstream(exc: "UpstreamError") -> bool:
    """这个错误是不是「星驰自己的号池抖了」，换号就能过的那一类。"""
    return (exc is not None and exc.kind == "upstream"
            and exc.status in (400, 422))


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
    """把上游状态码+正文翻成网关的动作分类。

    ## ⚠️⚠️ 星驰用 403 表达至少四种不同语义，一刀切换号会带偏排查方向

    | 上游 body | 真实含义 | 分类 | 正确处置 |
    |---|---|---|---|
    | `{"code":"INSUFFICIENT_BALANCE"}` | 余额耗尽 | `quota` | 摘出候选集（降级窗口），**不是** Key 失效 |
    | `{"code":"openai_low_cache_paused"}` | 缓存命中率低被暂停 | `rate` | 冷却，等窗口期 |
    | `{"code":"client_not_allowed"}` | UA 配置错 | `upstream` | **改配置**，换号无意义 |
    | 无 code / token invalid | 真 Key 失效 | `auth` | 换号 |

    ⚠️ **顺序陷阱**：额度判断必须在 `return "auth"` **之前**。旧实现把它写在
    403 分支后面，成了死代码 —— `403 INSUFFICIENT_BALANCE` 依然被判成 auth，
    客户端看到「星驰 API Key 无效或已过期」，排查方向被完全带偏（2026-12-14）。
    """
    low = str(text or "").lower()
    if status in (401, 403):
        if "client_not_allowed" in low:
            # UA 没带对：配置问题，不是账号失效，别判 auth 解绑
            return "upstream"
        if "low_cache_paused" in low:
            # 账号级持续状态（窗口期几十分钟到几小时），**必须冷却**：
            # 不写 cool_until 就会每轮重新选中它，客户端连撞 5 次直接
            # `exceeded retry limit`。归到 `rate` 是为了复用同一条冷却路径。
            return "rate"
        if _looks_like_html(text):
            # 中间层的 HTML 401/403：上游网关故障，不是这个号的问题
            return "upstream"
        if _mentions_quota(low):
            # ← 必须在 auth 之前：余额耗尽不是凭证失效
            return "quota"
        return "auth"
    if status == 429:
        return "rate"
    if status == 402:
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
    # 泛化 400 ⇒ 改判 upstream（可重试 / 可换号），否则会在 `_forward*` 里
    # 400 直接 break，把一次坏号放大成整轮失败。判据要**同时**满足：
    # 400/422、顶层没有 error.code、文案是星驰自己的泛化措辞。
    # 有 code 的 400（chat_completions_disabled / invalid_encrypted_content /
    # 上下文超限 / 轮次超限）一律不动，它们换号也过不了。
    if (status in (400, 422) and kind == "request" and not code
            and _GENERIC_UPSTREAM_RE.search(message or text or "")):
        kind = "upstream"
    if code == "chat_completions_disabled":
        shown = "星驰已停用 /v1/chat/completions，请改用 Responses 协议"
    elif code == "client_not_allowed":
        shown = "星驰拒绝了客户端标识（UA 白名单），请检查网关 UA 配置"
    elif "low_cache_paused" in low or "low_cache_paused" in str(text or "").lower():
        # 必须单独给文案：这个号没有失效、也没欠费，是上游按「缓存命中率低于
        # 门槛」把它暂停了。报成「Key 无效」会把人引去重登账号（2026-12-14）。
        shown = ("星驰暂停了该账号调度（缓存命中率低于上游门槛，窗口期后自动恢复；"
                 "HTTP %d）" % status)
    elif code == "INSUFFICIENT_BALANCE" or _mentions_quota(low):
        # ⛔ 必须排在 `kind == "auth"` 之前：上游把余额耗尽发成 403，
        # 只按 kind 分流会把真实原因（没钱了）报成「Key 无效或已过期」。
        shown = "星驰账号余额不足（HTTP %d）：%s" % (
            status, _redact(message, 120) or "上游判定额度耗尽")
    elif kind == "auth":
        if code == "USER_INACTIVE" or "user_inactive" in low or "not active" in low:
            # 2026-12-14 22:57 现场：星驰故障期间 5 个号同时回
            # `401 {"code":"USER_INACTIVE","message":"User account is not active"}`。
            # 这**不是 Key 失效** —— 凭证本身是好的，是星驰把账号禁用了
            # （站点侧标记）。按 auth 分支报「Key 无效或已过期」会让人去
            # 重新登录/换 Key，方向完全错。
            #
            # 处置也不是换 Key：`services/site.py:diagnose_bans` 会打
            # `/api/v1/auth/me` 复核，把确认被禁的号标成 `disabled`。
            shown = ("星驰账号已被站点禁用（USER_INACTIVE，HTTP %d）；"
                     "不是 Key 失效，请到控制台核对账号状态" % status)
        else:
            shown = "星驰 API Key 无效或已过期（HTTP %d）" % status
    elif kind == "quota" or _mentions_quota(low):
        shown = "星驰额度不足（HTTP %d）" % status
    elif kind == "rate":
        shown = "星驰限流（HTTP %d）" % status
    elif message:
        shown = "星驰上游拒绝请求（HTTP %d）：%s" % (status, _redact(message, 160))
    else:
        shown = "星驰上游错误（HTTP %d）" % status
    return UpstreamError(shown, status=status, kind=kind, code=code,
                         detail=_redact(text))


def _request_json(url: str, *, headers: dict, json_body=None, params=None,
                  timeout: httpx.Timeout, tag: str, follow_redirects: bool = False):
    """发一次 JSON 请求，返回 (status, text)。网络错误转 UpstreamError。

    UA 被拒（403 `client_not_allowed`）时自动换候选 UA 重试 —— 上游按 UA
    字符串逐个放行且随时抽换，写死一个值就是整站哑火的定时炸弹。
    """
    method = "POST" if json_body is not None else "GET"
    attempts = max(1, min(_UA_ATTEMPTS, len(_ua_pool())))
    for attempt in range(attempts):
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
        text = resp.text or ""
        if (_is_ua_rejection(resp.status_code, text) and attempt + 1 < attempts):
            headers = dict(headers)
            headers["User-Agent"] = rotate_ua("%s HTTP %d" % (tag, resp.status_code))
            continue
        return resp.status_code, text


# ---------------------------------------------------------------------------
# 模型网关
# ---------------------------------------------------------------------------
def _gateway_headers(token: str, *, stream: bool = False) -> dict:
    headers = {
        "Authorization": "Bearer " + str(token or ""),
        # ⚠️ 星驰 UA 白名单：不带名单内的 UA 直接 403 client_not_allowed。
        # 取的是轮转后的当前值（见 `current_ua()`），不是写死的常量。
        "User-Agent": current_ua(),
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
    """打开 Responses SSE 流；HTTP 错误立即抛 UpstreamError。

    UA 被拒（403 `client_not_allowed`）时换候选 UA 重开一次流 —— 上游按 UA
    字符串逐个放行，写死一个值会在它抽换时让整站 403（2026-12-14 20:44 事故）。
    """
    url = endpoints.responses_url()
    tag = "%s#%s" % (PUBLIC, account_id if account_id is not None else "-")
    started = time.perf_counter()
    from admin import http_shared
    attempts = max(1, min(_UA_ATTEMPTS, len(_ua_pool())))
    for attempt in range(attempts):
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
        if resp.status_code < 400:
            break
        try:
            resp.read()
        except Exception:  # noqa: BLE001
            pass
        text = resp.text or ""
        rejected = _is_ua_rejection(resp.status_code, text)
        # ⚠️ 必须用 try/finally 关连接：旧写法在 `resp.text` 上抛（流已被标记读完、
        #    或编码解码失败）时会跳过下面两行 close —— httpx.Client 与底层 socket
        #    一起泄漏，高频重试时会堆到句柄耗尽。
        try:
            error = _gateway_error(resp.status_code, text, tag)
        finally:
            try:
                resp.close()
            finally:
                client.close()
        if rejected and attempt + 1 < attempts:
            rotate_ua("%s HTTP %d" % (tag, resp.status_code))
            continue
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
        "User-Agent": current_ua(),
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
