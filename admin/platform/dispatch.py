"""多平台转发中间件：网关层的唯一分叉点。

为什么是中间件而不是在每个端点里加 if：`/v1/*` 现有 4 个端点（chat /
responses / messages / models）各有自己的流式状态机，往每个里塞平台判断
会让「默认平台」的路径也背上风险。中间件只在**命中非默认平台**时才接管，
workbuddy 的请求原样穿过，行为零变化。

平台判定顺序（任一命中即可）：

    1. `X-Platform: trae:cn`      显式头，最高优先级
    2. `api_keys.platform`        绑定到某个平台的 Key（管理后台设置）
    3. 按模型名选平台              Key 开聚合时，模型在哪个平台有号就走哪
    4. 网关策略（仅 spread_unbound）随机/额度/轮转…
    5. 默认                        `workbuddy`，与改造前完全一致

## 本次修复的三个真实故障

1. **GET 请求卡死**：`_should_peek()` 对没有 `content-length` 的请求也返回
   True，于是 `_read_body()` 把空 body 读掉，下游再读 body 时永久等待
   （实测 `GET /v1/models` 在 Qoder 上 60s 无响应）。现在只对
   带 body 的 POST/PUT/PATCH 预读。

2. **跨平台选到没有号的平台**：聚合只看 `model_configs.platform`，
   不检查该平台有没有可用账号（`qoder-intl` 有模型没号 → 503）。
   现在候选平台必须同时满足「有该模型」+「有可用账号」。

3. **一次 503 就失败**：聚合转发只试一个平台。现在按策略顺序尝试
   多个候选平台（只对 404/502/503 这类「这个平台做不了」的状态换），
   并把每次尝试写进请求指标，便于排查。

中间件注册在最内层（紧随 app），因此 IP 封禁、准入控制、限流、计时与安全
响应头对**所有平台**一视同仁 —— Trae 的请求同样受配额与限流约束。
"""
from __future__ import annotations

import os

import asyncio
import contextlib
import json as _json
import logging
import re
import threading
import time

from starlette.requests import Request
from starlette.responses import JSONResponse

from admin.platform import registry
from admin.platform import shared

logger = logging.getLogger("admin.platform.dispatch")

#: 交给平台网关处理的路径（平台网关模块自己再细分）。
GATEWAY_PATHS = frozenset({
    "/v1/chat/completions", "/v1/responses", "/v1/messages",
    "/v1/messages/count_tokens", "/v1/models", "/v1/balance",
})

#: 客户端「控制通道」。2026-11-28 起偶发出现（11-28 / 11-30 / 12-03 共 4 次），
#: 它不在 `GATEWAY_PATHS` 里 ⇒ 中间件放行 ⇒ 主应用没有这个路由 ⇒ 404。
#: 已知规律只有一条：每次都在一个 `/v1/chat/completions` 200 之后紧跟一发，
#: 语义未明（怀疑是「停止生成」或能力探测）。不猜语义，先落 body 再回 200，
#: 既消掉面板上的噪音，又能等下次复现时从日志里看清它要什么。
CONTROL_PATH = "/v1/chat/completions/control"


async def _answer_control(scope, receive, send):
    """记录一次控制请求并回 200 `{"ok": true}`。"""
    raw = b""
    try:
        raw = await Request(scope, receive).body()
    except Exception:  # noqa: BLE001
        pass
    picked = {}
    try:
        for key, value in scope.get("headers") or ():
            name = key.decode("latin-1").lower()
            if name in ("user-agent", "x-request-id", "x-session-id"):
                picked[name] = value.decode("latin-1", "replace")[:120]
    except Exception:  # noqa: BLE001
        pass
    logger.info("客户端控制请求 %s | %s | body=%s", scope.get("path"), picked,
                raw[:600].decode("utf-8", "replace"))
    await JSONResponse({"ok": True})(scope, receive, send)


def dedupe_v1_prefix(path: str) -> str:
    """折叠重复的 `/v1` 前缀：`/v1/v1/messages` → `/v1/messages`。

    ## 为什么必须有这一层

    几乎所有 OpenAI 客户端都按 `base_url + "/v1/chat/completions"` 拼地址。
    用户把 base_url 填成 `http://host:8790/v1` 时，实际请求就是
    **`/v1/v1/messages`** —— 它不在 `GATEWAY_PATHS` 里，中间件直接放行，
    请求落到主应用（默认平台 WorkBuddy），那边没有这个路由 → 404。

    症状非常容易误判：日志里平台列写着 `WorkBuddy`，看起来像「平台选错了」，
    实际是**路径不对，压根没进平台分派**。这条归一化把「base_url 多写一层
    `/v1`」这种配置错误挡在网关里，而不是让用户去猜。

    只折叠开头的连续 `/v1` 段，其它路径一个字节都不动。
    """
    text = str(path or "")
    while text.startswith("/v1/v1/"):
        text = "/v1" + text[len("/v1/v1"):]
    return text

#: 需要预读 body 的方法（GET/HEAD 永远不读 —— 读了会卡住下游）。
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})

#: 预读上限：超过这个体积**不参与**跨平台选路（避免单个请求把内存打爆）。
#:
#: 原来是 256KB，长上下文 / 带图 / 多轮工具调用的请求很容易越线，
#: 越线就静默丢掉平台后缀 → 落到主应用 → 400 模型不存在。
#: 提到 32MB 后，正常对话不会触发这条降级。
#:
#: 2026-12-14 再提到 **160MiB**：家里 Codex 实测 p90 请求 137MB、p99 201MB、
#: 最大 209MB，32MiB 只覆盖约 16%，剩下 84% 走前缀模式；而 Codex 的
#: `/v1/responses` body 以 `client_metadata` 打头，`model` 排在 `instructions` /
#: `tools` / 巨量 `input` **之后**，512KB 前缀里根本没有它 → `raw_model=''`
#: → 落默认平台 workbuddy（号池为空）→ 排队 90s 后 `429 pool_saturated`。
#: 代价是单请求最多多占约 160MiB 内存，并发大请求时叠加，按机器余量调。
_BODY_LIMIT = 262144  # 保留旧名，供外部引用
#: 环境变量 `MIRAIHUB_DISPATCH_PEEK_MAX_BYTES`：未设置 / 非法 → 160 MiB；
#: **0 或负数 = 不设上限**（任何体积都预读、做后缀路由，chunked 也不 413）。
PEEK_MAX_ENV = "MIRAIHUB_DISPATCH_PEEK_MAX_BYTES"
_DEFAULT_BODY_HARD_CAP = 160 * 1024 * 1024
#: 旧默认值：`.env` 里可能还留着 `33554432`，见 `_peek_cap_from_env()`。
_LEGACY_BODY_HARD_CAP = 32 * 1024 * 1024

#: 超上限请求体的**前缀预读**字节数。
#:
#: 2026-12-12 线上事故：越线原来直接放弃预读，代价比注释写的「不做后缀路由」
#: 重得多 —— 拿不到 model 就走不了「按模型归属选平台」，请求落到默认平台
#: workbuddy，而 workbuddy 白名单里没有别的平台的模型，于是 34MB 的 codex
#: 请求一律 `400 模型 'gpt-6.1-sol' 不存在或已被禁用`（实测 0.2s 拒、没发上游）。
#: 2026-12-14 512KB → 8MiB：Codex 的 model 在 body 后段，前缀太小照样取不到。
#: 剩余 body 仍是边读边转发，内存不被整段吃掉。
_PEEK_PREFIX_BYTES = 8 * 1024 * 1024


def _peek_cap_from_env() -> int:
    raw = str(os.environ.get(PEEK_MAX_ENV) or "").strip()
    if not raw:
        return _DEFAULT_BODY_HARD_CAP
    try:
        cap = int(float(raw))
    except (TypeError, ValueError):
        return _DEFAULT_BODY_HARD_CAP
    # 遗留值抬升：`.env` 由旧版 `make_env.py` 生成时写死 32MiB，而它优先于
    # 代码默认值 —— 只改代码不生效。恰好等于旧默认时视为「没跟上新值」，
    # 抬到当前默认并留一行日志（不静默改其它显式值）。
    if cap == _LEGACY_BODY_HARD_CAP:
        logger.warning(
            "预读上限仍是遗留的 32MiB（%s=33554432）：实测 Codex p90 请求已到 "
            "137MB，32MiB 覆盖不到两成，超限请求会取不到模型名而落到默认平台。"
            "已按当前默认 %d 字节运行；如需自定义请改 %s。",
            PEEK_MAX_ENV, _DEFAULT_BODY_HARD_CAP, PEEK_MAX_ENV)
        return _DEFAULT_BODY_HARD_CAP
    return cap


_BODY_HARD_CAP = _peek_cap_from_env()

#: 取模型名时的正则扫描窗口上界：扫 64MiB 约 100~150ms，只在前面几枪都没命中
#: 时才付出（见 `_model_of_body` 的四段递进）。**必须定义在 `_BODY_HARD_CAP` 之后。**
_MODEL_SCAN_MAX = 64 * 1024 * 1024
_MODEL_SCAN_BYTES = (
    _PEEK_PREFIX_BYTES if _BODY_HARD_CAP <= 0
    else max(_PEEK_PREFIX_BYTES, min(_BODY_HARD_CAP, _MODEL_SCAN_MAX))
)

#: 启动时把生效值打进日志。这三个数决定「大请求能不能取到模型名」，
#: 出问题时第一件事就是对账它们（`.env` 里的旧值会静默覆盖代码默认）。
logger.info(
    "dispatch 预读配置 | 上限=%s 前缀=%s 模型扫描窗口=%s | 来源=%s",
    "不限" if _BODY_HARD_CAP <= 0 else "%d MiB" % (_BODY_HARD_CAP // (1024 * 1024)),
    "%d MiB" % (_PEEK_PREFIX_BYTES // (1024 * 1024)),
    "%d MiB" % (_MODEL_SCAN_BYTES // (1024 * 1024)),
    "env:%s" % PEEK_MAX_ENV if str(os.environ.get(PEEK_MAX_ENV) or "").strip()
    else "代码默认",
)

#: 这些状态表示「这个平台做不了」，值得换下一个平台再试。
_RETRYABLE_STATUS = frozenset({404, 502, 503})

#: 「平台内部异常、这次请求结果不确定」的私有标记（只挂在 Response 对象上）。
#:
#: 为什么不能只看状态码：`_run_platform` 把普通异常也转成 502，而 502 恰好
#: 在 `_RETRYABLE_STATUS` 里 —— 候选循环于是把**同一个请求**再交给下一个平台。
#: 但异常发生时第一个平台可能已经向上游发出了请求（副作用已产生：双倍计费、
#: 群里收到两条消息）。平台**明确**返回的 502/503/404 说明它自己有把握没做成，
#: 换平台是安全的；异常的语义恰恰相反。所以标记只打在异常分支上。
_UNCERTAIN_ATTR = "_wb_platform_result_uncertain"


def _mark_uncertain(response):
    """标记「这次平台调用的结果不确定」（异常路径专用）。"""
    try:
        setattr(response, _UNCERTAIN_ATTR, True)
    except Exception:  # noqa: BLE001 - 标记失败不能影响响应本身
        pass
    return response


def _is_uncertain(response) -> bool:
    """该响应是否来自「平台内部异常」（结果不确定，不许换平台重放）。"""
    return bool(getattr(response, _UNCERTAIN_ATTR, False))

#: 通用路由名：任何平台都可能自己实现，跨平台拒绝时要放行
_GENERIC_MODEL_NAMES = frozenset({
    "auto", "default", "chat", "best", "smart", "fast", "router", "auto-model",
})

#: **已整体下线**的平台 → 模型名前缀。
#:
#: 用途只有一个：认出「客户端配置里还留着的旧模型名」，直接回 404 讲清楚，
#: 绝不让它落到默认平台去打真上游（见 `_retired_platform_of`）。
#: 豆包网关 2026-11-15 删除；以后删平台在这里补一行即可。
RETIRED_PLATFORM_PREFIXES = {
    "doubao-": "doubao",
    # Amazon Quick（quickwork）2026-11-25 整体下线：它的对话走双向 WebSocket，
    # 且会话记录留在 AWS 侧，不是模型直连，接了也没意义。
    # 客户端配置里可能还留着 `quick-fast` 这类名字，这里挡住，
    # 免得它们落到默认平台去打真上游。
    "quick-": "awsquick",
}

#: 平台顺序缓存（秒）。热路径每次请求都算一遍健康度太贵。
_ORDER_TTL = 3.0
_order_cache: dict = {"at": 0.0, "value": None, "signature": ""}


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def _key_of(request):
    """本次请求的 Key 行（缓存到 scope，热路径只查一次库）。"""
    try:
        from admin.db import SessionLocal

        with SessionLocal() as db:
            return shared.key_row(db, request)
    except Exception:  # noqa: BLE001 - 查库失败按未鉴权处理
        logger.debug("API Key 查询失败", exc_info=True)
        return None


def _explicit_selector(request) -> str:
    value = request.headers.get("x-platform") or request.query_params.get("platform") or ""
    realm = request.query_params.get("realm") or ""
    value = str(value).strip()
    if value and realm and ":" not in value:
        value = "%s:%s" % (value, realm)
    return value


def _disabled_platforms() -> set[str]:
    """当前被用户禁用的平台集合（带 3 秒缓存）。

    **禁用是硬约束**：显式头、Key 绑定、按模型选路、策略兜底，
    每一条路径都必须先过这一关，否则就是「禁用了还在用」。
    """
    now = time.time()
    cache = _disabled_cache
    if cache["value"] is not None and now - cache["at"] < _ORDER_TTL:
        return set(cache["value"])
    result: set[str] = set()
    try:
        from admin.platform import gateway_router

        with _db() as db:
            result = set(gateway_router.disabled_map(db) or {})
    except Exception:  # noqa: BLE001 - 读不到就当作没有禁用
        logger.debug("读取禁用平台失败", exc_info=True)
    cache.update({"at": now, "value": set(result)})
    return result


def resolve(request: Request) -> tuple[str, str]:
    """解析本次请求的目标 `(platform, realm)`。

    **顺序不可调换**：显式头 > Key 绑定 > 按模型选路 > 策略 > 默认。

    每条路径都要过 `_disabled_platforms()`：被禁用的平台**一个都不许用**，
    包括用户显式指定的那个 —— 用户禁用它的意思就是「别用它」。
    显式指定被禁用的平台时抛 403，而不是偷偷换一个平台，
    否则用户会以为「我禁用了但它还在跑」。
    """
    disabled = _disabled_platforms()

    explicit = _explicit_selector(request)
    if explicit:
        picked = registry.resolve(explicit)
        if _is_disabled(picked[0], disabled):
            raise PlatformDisabled(picked[0])
        return picked

    key = _key_of(request)
    bound = str(getattr(key, "platform", "") or "").strip() if key else ""
    if bound:
        picked = registry.resolve(bound)
        if _is_disabled(picked[0], disabled):
            # Key 绑定的平台被禁用：这是配置冲突，明确报出来而不是静默改道
            raise PlatformDisabled(picked[0])
        return picked

    # ---- 3) 按模型归属选平台（**与 Key 是否开聚合无关**）----
    #
    # 2026-11-19 事故：裸名 `deepseek-v4.1-flash` 被分到积分耗尽的 raccoon，
    # 而上游错误码 1000007 直接冒到客户端（换 `X-Platform: marvis` 就 200）。
    # 根因就是这一步只在 `aggregate=1` 时才做：
    #
    #     key.platform='' + key.aggregate=0
    #       -> 跳过「按模型选路」-> 落「无头分摊」-> 策略按"可用号数"选中 raccoon
    #          （raccoon 27 个号 > marvis 8 个号，throughput 策略必然先选它）
    #
    # 现在只要「没有 X-Platform 且 Key 没有平台绑定」（上面两个分支都没返回）
    # 就先做一次成员校验：哪些平台**声明**了这个模型。
    #
    # ⚠️ 这一层只解决**选择阶段**的归属问题，选中后平台钉死：
    # 不存在「P 平台失败就改走 Q 平台」的运行期改道（用户明确禁止过）。
    model = _model_of(request)
    if model:
        picked = _route_by_model_ownership(model, key, disabled)
        if picked is not None:
            return picked[0], picked[1]

    # 通用路由名（`auto` 等）不走「无头分摊」：它没有模型归属，
    # 分摊到哪个平台就等于让那个平台自己解释 `auto` —— 有的平台认、
    # 有的平台直接 404。这类请求固定落默认平台，由主应用的自动选模型
    # 接住，行为才可预期（issue #38）。
    if _spread_unbound() and not (model and model.strip().lower() in _GENERIC_MODEL_NAMES):
        picked = _strategy_pick()
        if picked and not _is_disabled(picked[0], disabled):
            return picked

    # 兜底：默认平台。它也可能被用户禁用 —— 那就退到「第一个没被禁用的平台」，
    # 而不是硬塞回默认平台（那等于禁用没生效）。
    if not _is_disabled(registry.DEFAULT_PLATFORM, disabled):
        return registry.DEFAULT_PLATFORM, ""
    for pid in registry.ids():
        if not _is_disabled(pid, disabled):
            spec = registry.get(pid)
            return pid, (spec.realm if spec else "")
    return registry.DEFAULT_PLATFORM, ""


class PlatformDisabled(Exception):
    """请求的目标平台被用户禁用。"""

    def __init__(self, platform: str):
        self.platform = platform
        super().__init__(platform)


_disabled_cache: dict = {"at": 0.0, "value": None}


def invalidate_platform_cache() -> None:
    """平台禁用集合 / 平台顺序缓存立刻失效。

    禁用开关一变就必须清：留着 3 秒旧值会出现「刚禁用还在用」，
    取消禁用又会「还是 403」—— 两个方向都踩过。
    """
    _disabled_cache.update({"at": 0.0, "value": None})
    _order_cache.update({"at": 0.0, "value": None, "signature": None})
    # 候选表里带着「这个平台有没有可用号」，平台可用性一变它立刻过期。
    _invalidate_candidates()


def _is_disabled(platform_id: str, disabled: set[str]) -> bool:
    """平台是否被禁用。

    既要认同名 id，也要认同 storage（`trae` 禁用应覆盖 `trae-cn`/`trae-intl`），
    否则用户禁用「Trae」后国际版还在跑。
    """
    if not disabled:
        return False
    pid = str(platform_id or "").lower()
    if pid in disabled:
        return True
    spec = registry.get(pid)
    storage = str(getattr(spec, "storage", lambda: "")() or "").lower() if spec else ""
    return bool(storage) and storage in disabled


def _storage_of(platform_id: str) -> str:
    """平台 id -> 落库平台（`trae-cn` -> `trae`，`workbuddy` -> `workbuddy`）。

    判断「这是不是同一个平台」必须比落库平台：`trae-cn` 与 `trae-intl` 是
    两个对外 id、一份账号池，拿 id 比会把「绑了 trae 的 Key」误判成不匹配。
    """
    spec = registry.get(str(platform_id or "").lower())
    if spec is not None:
        return str(spec.storage()).lower()
    return str(platform_id or "").strip().lower()


class _KeyView:
    """判「改道可行性」用的 Key 视图：**去掉独占平台约束**，其余照旧。

    ## 为什么要脱掉 platform

    `scope_accounts` 在 Key 绑了平台时会再加一条 `Account.platform = 该平台`，
    于是「判断 loomy 能不能服务这个模型」永远得到 False —— 改道判断就此失去
    意义，Key 绑了 workbuddy 就连 loomy 专属模型也调不动了（线上在用）。

    `account_id` / `account_ids` **保留**：独占账号是用户对「用哪些号」的
    硬约束，改道也不能借用别的号。
    """

    __slots__ = ("id", "account_id", "account_ids", "platform", "group_id", "aggregate")

    def __init__(self, key):
        self.id = int(getattr(key, "id", 0) or 0)
        self.account_id = getattr(key, "account_id", None)
        self.account_ids = getattr(key, "account_ids", "") or ""
        self.platform = ""
        self.group_id = int(getattr(key, "group_id", 0) or 0)
        self.aggregate = bool(getattr(key, "aggregate", True))


class _ReroutedKey:
    """改道**执行**时的 Key 视图：只脱掉 `platform`，其余属性全部委托。

    ## 为什么只有判可行还不够

    `_KeyView` 只影响改道前的候选判断。改道确认后，请求由**目标平台网关**
    执行，而网关选号（`shared.select_account` -> `scope_accounts`）拿的是
    **真实 Key**：Key 绑了 workbuddy，就再加一条 `Account.platform='workbuddy'`，
    与目标平台的 `Account.platform='loomy'` 交集为空 —— 必然选不到号，
    改道 100% 落成 503「没有可用账号」。

    改道本身就是「用户想要的平台做不了这个模型」的兜底，平台绑定约束在
    改道场景下必须豁免；**独占账号 / 分组 / 额度 / 状态照旧**，网关里其余
    读 Key 的地方（配额、日志归属、trae 的 realm 推断）拿到的值不变。
    """

    __slots__ = ("_key", "platform")

    def __init__(self, key):
        self._key = key
        self.platform = ""

    def __getattr__(self, name):
        # 只在 `_key` 上缺属性时才走到这里（platform 在 __slots__ 里）。
        return getattr(self._key, name)


def _aggregate_enabled(key) -> bool:
    return bool(getattr(key, "aggregate", True)) if key is not None else False


def _model_of(request) -> str:
    """从**已经预读并缓存在 scope** 的 body 里取模型名。"""
    body = request.scope.get("_wb_body")
    if isinstance(body, bytes) and body:
        return _model_of_body(body)
    return ""


#: 热路径单次操作超过这个秒数就写 WARNING：`loop_watch` 只在整条循环被按住
#: 3 秒时抓到**一个**采样点，攒不出「到底是哪几次调用一起把循环拖住了」。
#: 这里补上明细，下次再卡可以按毫秒级对账。
_SLOW_HOTPATH_SEC = 0.05

#: 「刚解析过的那份 body」的记忆：`(body, model)`。
#:
#: 一次请求里 `_model_of_body` 会被调用 8~9 次（后缀解析 / 反查 / 改道判定 /
#: 退役判定 / 分叉日志 / 选路 …）。前 8KB 正则那条路是几十微秒，无所谓；
#: 但必要时会有分块扫描甚至**整段 JSON 解析**，几 MB 的 body 就是几百毫秒 × 9 次
#: —— 这是 2026-12-08 事件循环被按住的主要原因之一。
#: 这里记住每一份结果（`is` 比对，不是 `==`），明面上的代价是最多钉住一个
#: body 对象，下一次请求就被替换掉。
_model_memo: tuple[bytes, str] | None = None

#: 取模型名用的正则（`_model_of_body` 的四段递进共用）。
_MODEL_RE = re.compile(rb'"model"\s*:\s*"([^"\\]{1,200})"')
#: 第一段：绝大多数客户端（OpenAI SDK / CC Switch / curl）把 model 放第一个键。
_HEAD_SCAN_BYTES = 8192
#: 第二段：**尾部**。Codex 的 `/v1/responses` body 以 `client_metadata` 打头，
#: `model` 排在 `instructions` / `tools` / 巨量 `input` 之后 —— 尾部命中率最高，
#: 而扫 64KB 的代价可以忽略（比顺序扫几十 MB 便宜三个数量级）。
_TAIL_SCAN_BYTES = 64 * 1024
#: 第三段：分块顺序扫的块大小与重叠（防止匹配跨块边界）。
_SCAN_CHUNK_BYTES = 1024 * 1024
_SCAN_OVERLAP = 256
#: 第四段 `json.loads` 兜底的最大体积：再大会把 CPU / 内存烧穿，
#: 而且走到这一步基本说明 body 里压根没有顶层 model。
_JSON_PARSE_LIMIT = 16 * 1024 * 1024


def _match_model(blob: bytes) -> str:
    """在一段字节里找第一个 `"model":"..."`，不做 JSON 解析。"""
    if not blob:
        return ""
    match = _MODEL_RE.search(blob)
    if not match:
        return ""
    try:
        return match.group(1).decode("utf-8").strip()
    except UnicodeDecodeError:
        return match.group(1).decode("utf-8", "replace").strip()


def _model_of_body(body: bytes) -> str:
    """从 body 里取顶层 `model` 名。**尽量不解析整段 JSON，也不扫全部字节。**"""
    global _model_memo
    if not body:
        return ""
    memo = _model_memo
    if memo is not None and memo[0] is body:
        return memo[1]
    # 四段递进，先便宜后贵：
    # 1) 前 8KB —— 常规客户端命中率最高。
    value = _match_model(body[:_HEAD_SCAN_BYTES])
    # 2) 尾部 64KB —— Codex 把 model 排在 input 之后，这一枪几乎零成本。
    if not value and len(body) > _HEAD_SCAN_BYTES:
        value = _match_model(body[-_TAIL_SCAN_BYTES:])
    # 3) 窗口内分块顺序扫（上界 `_MODEL_SCAN_BYTES`，默认 64MiB）。
    if not value:
        window = min(len(body), _MODEL_SCAN_BYTES)
        pos = _HEAD_SCAN_BYTES
        while pos < window:
            end = min(pos + _SCAN_CHUNK_BYTES, window)
            value = _match_model(body[max(0, pos - _SCAN_OVERLAP):end])
            if value:
                break
            pos = end
    # 4) 整段解析兜底（有体积闸：几十 MB 的 JSON 解析会按住事件循环）。
    cost = 0.0
    if not value and len(body) <= _JSON_PARSE_LIMIT:
        t0 = time.monotonic()
        try:
            payload = _json.loads(body)
            value = str(payload.get("model") or "").strip() if isinstance(
                payload, dict) else ""
        except (ValueError, UnicodeDecodeError):
            value = ""
        cost = time.monotonic() - t0
    _model_memo = (body, value)
    if cost >= _SLOW_HOTPATH_SEC:
        logger.warning(
            "dispatch 取模型名走了整段解析：%.0f ms / %d 字节（前 8KB 里没有 "
            "顶层 model，请让客户端把 model 放在第一个键）", cost * 1000, len(body))
    if not value and len(body) > _MODEL_SCAN_BYTES:
        # 前缀模式（body 超过预读上限）且窗口内没找到：只能按默认平台兜底，
        # 一定会落错平台。留一行带体积的日志，下次看日志就能一眼认出。
        logger.warning(
            "dispatch 取不到模型名：%d 字节超过扫描窗口 %d（前缀模式），"
            "本次按默认平台兜底；请让客户端把顶层 model 放到 body 前部。",
            len(body), _MODEL_SCAN_BYTES)
    return value


def _should_peek(request) -> bool:
    """只对**带 body 的写请求**预读；GET/HEAD 读了会让下游卡死。

    预读只做两件事：读模型名做后缀路由、本进程内存保护。契约（不对称是故意的，
    `_BODY_HARD_CAP` 是预读/选路上限，不是全局请求体上限）：

      * 已声明 Content-Length 但 > cap -> True，并置 `scope["_wb_peek_prefix"]`：
        只读前 `_PEEK_PREFIX_BYTES` 取模型名，剩余 body 流式转发。**不能**返回
        False —— 那等于丢掉「按模型选平台」，请求落到默认平台后必然 400。
      * 没有 Content-Length（chunked）-> True：边读边判，读至 cap 由
        `_read_body` 抛 `BodyTooLarge`，中间件回 413（chunked 拿不到总长度，
        只能靠边读边停；这里不做前缀模式，否则大 chunked 请求会绕过 413）。
      * 无长度也要读：只认 Content-Length ≤ 上限会让 chunked 和长上下文静默
        退化成「不做后缀路由」（带平台后缀的名字落到默认平台 → 400）。
    """
    try:
        if request.scope.get("method", "").upper() not in _BODY_METHODS:
            return False
        for name, value in request.scope.get("headers") or []:
            if name.lower() == b"content-length":
                raw = value.decode("latin-1")
                if not raw.isdigit():
                    return True          # 长度不可信：照样读，读完再看
                size = int(raw)
                # 超大请求体不再整段预读（避免把内存打爆），但也不能放弃读模型名。
                if _BODY_HARD_CAP > 0 and size > _BODY_HARD_CAP:
                    request.scope["_wb_peek_prefix"] = True
                    logger.info(
                        "请求体 %d 字节超过预读上限 %d，改读前缀 %d 字节取模型名"
                        "（剩余部分流式转发，不做 body 改写）",
                        size, _BODY_HARD_CAP, _PEEK_PREFIX_BYTES)
                    return True
                return size > 0
        # 没有 Content-Length（chunked）：以前直接 return False，
        # 现在照样预读 —— `_read_body` 会把整段读完并回放给下游。
        return True
    except Exception:  # noqa: BLE001
        return False


class BodyTooLarge(Exception):
    """请求体在**读取过程中**就越过了上限（未知长度 / chunked 路径）。

    抛异常而不是返回空串：receive 已被消费，越线后既不能回放完整 body 也不该
    继续读，唯一正确的处理是让中间件直接回 413。
    """

    def __init__(self, total: int, limit: int):
        self.total = int(total)
        self.limit = int(limit)
        super().__init__("请求体超过上限 %d 字节（已读 %d）" % (self.limit, self.total))


class BodyReadError(Exception):
    """预读请求体失败。receive 已被消费，已读到的部分不能再交给下游。"""


class ClientDisconnected(BodyReadError):
    """预读阶段客户端断开：body 可能为空，也可能只有半截。"""


async def _read_body(receive, limit: int = _BODY_HARD_CAP) -> bytes:
    """把请求体整段读出来（最多 `limit` 字节），供回放给下游。

    ⚠️ **消费** receive：只要调用了就必须用 `_replay_receive` 还给下游，
    否则下游拿到空 body 直接 400「bad json」。

    异常：越线抛 `BodyTooLarge`；预读期断开抛 `ClientDisconnected`
    （断开**不是** EOF，返回值会被当成完整 body 回放）；其它读失败原样抛出。

    上限必须边读边判：先整段缓存再比大小等于没有上限。越线即停、不再调用
    receive，由中间件回 413。声明长度超 cap 的请求不会走到这里
    （`_should_peek` 返回 False，交给下游的体积检查）。
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        message = await receive()
        kind = message.get("type")
        if kind == "http.disconnect":
            # 断开不是 EOF：已收的 chunk 可能少于 Content-Length / 半截 JSON。
            raise ClientDisconnected("客户端在请求体读完前断开")
        if kind != "http.request":
            continue
        chunk = message.get("body") or b""
        if chunk:
            chunks.append(chunk)
            total += len(chunk)
            if limit > 0 and total > limit:
                # 越线即停：剩余 body 一个字节都不再读。（limit <= 0 = 不设上限）
                raise BodyTooLarge(total, limit)
        if not message.get("more_body"):
            break
    return b"".join(chunks)


async def _read_prefix(receive, limit: int) -> tuple[bytes, bool]:
    """只读到 `limit` 字节（按 chunk 边界），返回 `(prefix, more_body)`。

    与 `_read_body` 的唯一区别：**不把整段 body 拼进内存**。够 `limit` 就停，
    剩下的交给原始 receive（回放时作为 `tail`），下游边读边转发。prefix 可能
    略大于 `limit`（ASGI 的 chunk 边界，通常 64KB~1MB），可接受。

    用途只有一处：已知 Content-Length 超 `_BODY_HARD_CAP` 时取顶层 `model`。
    `more_body` 必须原样带回 `_replay_receive(more=...)`，否则下游会把前缀
    当成完整 body（半截 JSON → 400），或者反过来一直等不到 EOF。

    异常语义与 `_read_body` 一致：预读期断开抛 `ClientDisconnected`。
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        message = await receive()
        kind = message.get("type")
        if kind == "http.disconnect":
            raise ClientDisconnected("客户端在请求体读完前断开")
        if kind != "http.request":
            continue
        chunk = message.get("body") or b""
        if chunk:
            chunks.append(chunk)
            total += len(chunk)
        more = bool(message.get("more_body"))
        if not more:
            return b"".join(chunks), False
        if total >= limit:
            return b"".join(chunks), True


def _replay_receive(body: bytes, tail=None, more: bool = False):
    """构造一个回放 `body` 的 receive：首调给 body，之后委托 `tail`。

    预读消费掉了原始 receive，回放完必须回到它：`StreamingResponse` 的
    `listen_for_disconnect` 靠 `tail` 拿到真实的 `http.disconnect`，否则
    生成器跑满全程，上游连接 / 在途租约 / 断开统计都被拖住。

    `tail is None`（单测直调）才兜底等待：不能立刻回 `http.disconnect`
    （下游「No response returned」），也不能立刻回空 `http.request`
    （`listen_for_disconnect` 忙循环，流式请求 0 字节）。

    `more=True`：`body` 只是**前缀**（超限请求的 `_read_prefix` 结果），回放后
    还要继续从 `tail` 送剩余 body。默认 False 表示 body 就是全部。
    """
    state = {"sent": False}

    async def receive():
        if not state["sent"]:
            state["sent"] = True
            return {"type": "http.request", "body": body, "more_body": bool(more)}
        # 回放完成：把后续读取**原样交给原始 receive**（真实断连由此透传）。
        if tail is not None:
            return await tail()
        import asyncio

        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    return receive


# ---------------------------------------------------------------------------
# 按模型选平台
# ---------------------------------------------------------------------------
def _platform_order() -> list[str]:
    """当前策略下的平台顺序（带 3 秒缓存，避免每请求算健康度）。"""
    now = time.time()
    try:
        from admin.platform import gateway_router

        with _db() as db:
            cfg = gateway_router.routing_config(db)
            # **签名必须包含禁用集合与优先级**：只放 strategy 的话，
            # 用户刚禁用某个平台，3 秒内缓存仍把它排在前面 ——
            # 表现就是「禁用了还在用」，实测 auto 路由 6/6 全打到已禁用平台。
            signature = "|".join((
                str(cfg.get("strategy") or ""),
                ",".join(sorted(str(k) for k in (cfg.get("disabled") or {}))),
                ",".join("%s=%s" % (k, v)
                         for k, v in sorted((cfg.get("priority") or {}).items())),
                "1" if cfg.get("spread_unbound") else "0",
            ))
    except Exception:  # noqa: BLE001
        signature = ""
    if (_order_cache["value"] is not None
            and _order_cache["signature"] == signature
            and now - _order_cache["at"] < _ORDER_TTL):
        return list(_order_cache["value"])
    order: list[str] = []
    try:
        from admin.platform import gateway_router

        with _db() as db:
            order = [item["platform"] for item in gateway_router.order(db)]
    except Exception:  # noqa: BLE001 - 策略失败回落登记顺序
        logger.debug("平台顺序计算失败", exc_info=True)
    if not order:
        order = list(registry.ids())
    _order_cache.update({"at": now, "value": list(order), "signature": signature})
    return order


def _db():
    from admin.db import SessionLocal

    return SessionLocal()


async def _run_db(fn, /, *args, **kwargs):
    """在线程里跑一段**同步 DB** 逻辑（自动开/关会话）并等它回来。

    ## 为什么必须有它

    `admin.server` 是单进程单事件循环。任何在循环线程上直接执行的同步 DB
    动作（拿连接 + `pool_pre_ping` 的 SSL 往返 + SQL）都会把**整个进程**
    钉住 —— 2026-12-10 的现场是 15~27 秒全站无响应，栈顶停在
    `pymysql.do_ping` 的 `sendall` 和 `re._compile` 上。

    所有「请求路径上的查库」都必须走这里：`asyncio.to_thread` 把阻塞丢到
    线程池，循环线程继续服务别的请求。
    """
    def job():
        with _db() as db:
            return fn(db, *args, **kwargs)

    return await asyncio.to_thread(job)


# ---------------------------------------------------------------------------
# 模型目录缓存（热路径）
# ---------------------------------------------------------------------------
#: 缓存有效期（秒）。模型表只在「同步模型 / 手动改配置」时变化，
#: 10 秒的滞后完全可接受；而没有它，**每个 /v1 请求**都要把
#: `model_configs` 全表拉一遍（130+ 行、带 TEXT 字段）——
#: 多平台一多，这就是最容易被忽略的固定开销。
_MODEL_TTL = 10.0
_model_cache: dict = {"at": 0.0, "rows": [], "by_storage": {}, "by_key": {},
                      "dirty": True}

#: 目录刷新线程（daemon）。**查库只发生在这里**。
#:
#: 2026-12-10 现场：事件循环被 `_catalog_maps -> _model_catalog -> db.query`
#: 卡了 15~27 秒，栈里还夹着 `pymysql.ping` 的 SSL `sendall` —— 也就是
#: 「拿连接池 + 健康检查」这一整套同步 DB 动作跑在了事件循环线程上。
#: 一次 DB 抖动就是全站无响应（同一个进程里所有请求一起排队）。
#:
#: 现在循环线程**只读缓存**：过期了就返回旧值并叫后台线程补。缓存最坏
#: 滞后一个刷新周期（2 秒），换来的是 DB 再慢也卡不住转发路径。
_CATALOG_REFRESH_SECONDS = 2.0
_catalog_lock = threading.Lock()
_catalog_thread: threading.Thread | None = None


def _in_event_loop() -> bool:
    """当前线程是不是事件循环线程（纯判定，不查库）。"""
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _rebuild_model_catalog(db=None) -> list[dict]:
    """真正查库重建缓存。**只能在非事件循环线程里调用**（见模块内说明）。"""
    own_session = db is None
    if own_session:
        from admin.db import SessionLocal

        db = SessionLocal()
    try:
        return _rebuild_model_catalog_with(db)
    finally:
        if own_session and db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def _refresh_loop() -> None:
    """后台刷新循环：到期或脏了就重建一次。"""
    while True:
        try:
            now = time.time()
            stale = (_model_cache["dirty"] or not _model_cache["rows"]
                     or now - _model_cache["at"] >= _MODEL_TTL)
            if stale:
                _rebuild_model_catalog()
        except Exception:  # noqa: BLE001 - 刷新失败不能把线程弄死
            logger.warning("模型目录后台刷新失败（沿用旧缓存）", exc_info=True)
        time.sleep(_CATALOG_REFRESH_SECONDS)


def _ensure_catalog_thread() -> None:
    """确保后台刷新线程在跑（幂等）。"""
    global _catalog_thread
    if _catalog_thread is not None and _catalog_thread.is_alive():
        return
    with _catalog_lock:
        if _catalog_thread is not None and _catalog_thread.is_alive():
            return
        thread = threading.Thread(target=_refresh_loop, name="dispatch-catalog",
                                  daemon=True)
        _catalog_thread = thread
        thread.start()


def invalidate_model_cache() -> None:
    """模型配置变了就调它（同步 / 保存后），让新模型很快可路由。

    只**标脏**：真正的重建交给后台线程。同步保存路径（在 threadpool 里）
    会顺手重建一次，所以保存完刷新控制台就已经是新数据了。
    """
    _model_cache["dirty"] = True
    _model_cache["at"] = 0.0
    # 候选表是「按归一 key 算出来的平台列表」—— 模型清单变了还留着旧候选，
    # 就是「刚上架的模型怎么都路由不过去」「刚下架的还在往那儿打」。
    _invalidate_candidates()
    _ensure_catalog_thread()
    if not _in_event_loop():
        try:
            _rebuild_model_catalog()
        except Exception:  # noqa: BLE001 - 重建失败留给后台线程重试
            logger.warning("模型目录重建失败（后台会重试）", exc_info=True)


def _model_catalog(db=None) -> list[dict]:
    """`[{platform, model_id, display, key, multiplier}]`（读缓存，不查库）。

    `key` 是归一 key：**优先用官方展示名**算（Qoder 的 `dfmodel`
    展示名是 `DeepSeek-Flash`），否则内部代号模型永远匹配不上聚合名。

    事件循环里**永远**只读缓存：过期就返回旧值 + 叫醒后台线程。
    """
    now = time.time()
    rows = _model_cache["rows"]
    fresh = (bool(rows) and not _model_cache["dirty"]
             and now - _model_cache["at"] < _MODEL_TTL)
    if fresh:
        return rows
    if _in_event_loop():
        if not rows:
            # 冷启动（缓存还空）：宁可阻塞这一次，也不能拿「空目录」去路由 ——
            # 那会把所有模型都当成「不属于任何平台」丢给默认平台。
            # 一个进程只会走到这里一次；稳态下永远直接返回缓存。
            return _rebuild_model_catalog(db)
        _ensure_catalog_thread()
        return rows
    _ensure_catalog_thread()
    return _rebuild_model_catalog(db)


def _rebuild_model_catalog_with(db) -> list[dict]:
    """用给定会话重建缓存并返回行（原 `_model_catalog` 的实现）。"""
    now = time.time()
    from admin.model_alias import canonical_key, model_display
    from admin.models import ModelConfig
    from admin.platform import models_router as _mr

    raw = (db.query(ModelConfig.platform, ModelConfig.model_id,
                    ModelConfig.credit_multiplier, ModelConfig.upstream_metadata)
           .filter(ModelConfig.enabled == 1).all())
    rows: list[dict] = []
    by_storage: dict[str, list[dict]] = {}
    by_key: dict[str, list[dict]] = {}
    for platform, model_id, multiplier, metadata in raw:
        storage = str(platform or "").lower()
        model_id = str(model_id or "")
        if not storage or not model_id:
            continue
        display = model_display(metadata)
        # **归一 key 用「可读名」算**（2026-11-15）：
        # 腾讯 Marvis 的 model_configs 里存的是上游槽位名（`main-auto`），
        # 它的归一 key 是 `mainauto` —— 与客户端发的 `deepseek-v4.1-flash`
        # （key `deepseekv41flash`）永远对不上，于是 dispatch 认为
        # 「Marvis 没有这个模型」，直接回
        # 「模型不属于平台 marvis（该模型在：workbuddy、loomy…）」。
        # 用 `readable_model_id()` 把槽位换成真实模型名后再算 key，
        # 聚合视图与自动选路才认得它；转发时仍用原始 model_id（上游只认槽位）。
        readable = _mr.readable_model_id(storage, model_id)
        key = canonical_key(readable or model_id, display)
        entry = {
            "platform": storage,
            "model_id": model_id,
            "readable": readable,
            "display": display,
            "key": key,
            "multiplier": multiplier,
        }
        rows.append(entry)
        by_storage.setdefault(storage, []).append(entry)
        # **同一条配置可能对应多个 key**（2026-11-18）：
        #
        # 上面算出的 `key` 用的是「可读名」（Marvis 的槽位 `main-auto` ->
        # `deepseek-v4.1-flash`）。客户端**直接发上游原生 id / 槽位名**
        # （`main-auto`，早期文档与老客户端配置里的写法）时归一 key 是
        # `mainauto`，与清单里的 `deepseekv41flash` 永远对不上 ——
        # `_model_platforms()` 拿不到候选，`resolve()` 于是掉进「无头分摊」
        # 策略（线上是 raccoon），那个平台的清单里没有该模型就 404。
        #
        # 所以再按**库里原始 model_id 自己的 key** 登记一次。这里故意不带
        # 展示名：`canonical_key(model_id, display)` 会优先采用展示名命中的
        # 人工别名，槽位名又会被收敛回可读名，等于什么都没加。
        #
        # 重复登记不会让候选变多：`_model_platforms()` 按 (platform, realm)
        # 归并，同一平台只会出现一次。
        raw_key = canonical_key(model_id)
        if raw_key and raw_key != key:
            by_key.setdefault(raw_key, []).append(entry)
        if key:
            by_key.setdefault(key, []).append(entry)
        # 还有第三种写法：**平台自报的规范名**。Marvis 的清单同步后只存
        # 可读名（`deepseek-v4.1-flash`），而它的规范名是槽位 `main-auto`
        # —— 客户端裸写槽位名时，只有这一条能把请求领回 marvis。
        # 没有 `canonical_model_id()` 钩子的平台这里恒为空，行为不变。
        canonical_id = _platform_canonical(storage, model_id)
        canonical_norm = canonical_key(canonical_id) if canonical_id else ""
        if canonical_norm and canonical_norm not in (key, raw_key):
            by_key.setdefault(canonical_norm, []).append(entry)
    # `dirty` 必须一起清掉：否则「过期判定」永远为真，每次调用都重建一次
    # （2026-12-10 实测：忘了清它，2000 次缓存读变成 2000 次查库、70 秒）。
    _model_cache.update({"at": now, "rows": rows, "by_storage": by_storage,
                         "by_key": by_key, "dirty": False})
    return rows


def _catalog_maps(db) -> tuple[dict, dict]:
    _model_catalog(db)
    return _model_cache["by_storage"], _model_cache["by_key"]


def _has_account(db, spec, key, model: str = "") -> bool:
    """该平台（区域）在**本 Key 的归属范围内**是否有可用账号。

    `model` 非空时还要排除「账号×模型」冷却：模型在配置里存在、但所有账号
    都被上游按模型限流（6004/11102）时，这个平台**不能**算可用 ——
    否则请求会留在原平台排队 90 秒，而不是改走别的平台。
    """
    from admin.account_binding import scope_accounts
    from admin.models import Account, AccountModelCooldown
    from sqlalchemy import or_
    from datetime import datetime

    now = datetime.utcnow()
    account_id, key_id = shared.key_scope(key)
    query = (db.query(Account.id)
             .filter(Account.platform == spec.storage(),
                     Account.status == "active"))
    query = scope_accounts(query, account_id, key_id, key=key)
    realm_cond = shared.realm_domain_cond(spec.realm)
    if realm_cond is not None:
        query = query.filter(realm_cond)
    query = query.filter(or_(Account.cool_until.is_(None), Account.cool_until <= now))
    query = query.filter(or_(Account.breaker_until.is_(None), Account.breaker_until <= now))
    query = query.filter(or_(Account.degrade_until.is_(None), Account.degrade_until <= now))
    if model:
        cooled = {row.account_id for row in
                  db.query(AccountModelCooldown.account_id)
                  .filter(AccountModelCooldown.model == model,
                          AccountModelCooldown.until > now).all()}
        if cooled:
            query = query.filter(~Account.id.in_(cooled))
    return query.first() is not None


def _model_platforms(db, model: str) -> list[tuple[str, str]]:
    """该模型在哪些**落库平台 + 区域**上存在（按倍率升序）。

    返回 `[(storage, realm_hint)]`。`realm_hint` 来自模型配置 id 的后缀
    （Trae 用 `:intl` 表示国际版）：同一个 `trae` 存储平台下有两个区，
    只看 storage 会把「只有国际版有的模型」送去国内版，必然 4023。
    """
    from admin.model_alias import canonical_key

    alias = canonical_key(model)
    if not alias:
        return []
    _, by_key = _catalog_maps(db)
    hits: dict[tuple[str, str], float] = {}
    for row in by_key.get(alias) or []:
        platform = row["platform"]
        model_id = str(row["model_id"] or "")
        realm = ""
        if ":" in model_id:
            suffix = model_id.rsplit(":", 1)[-1].lower()
            if suffix in ("intl", "cn"):
                realm = suffix
        multiplier = row["multiplier"]
        if not isinstance(multiplier, (int, float)) or multiplier < 0:
            multiplier = 999
        key = (platform, realm)
        if key not in hits or multiplier < hits[key]:
            hits[key] = multiplier
    return [key for key, _ in sorted(hits.items(), key=lambda kv: (kv[1], kv[0]))]


def _retired_platform_of(model: str) -> str:
    """模型名指向一个**已整体下线**的平台时，返回那个平台 id。

    2026-11-15 豆包网关整体删除后，客户端配置里还留着
    `doubao-office-xxx` / `xxx-doubao` 这类名字。它们既不在任何平台
    模型清单里、也不在主应用白名单里 —— 如果不拦，请求会落到默认平台
    （WorkBuddy），拿一个不认识的模型去打真上游：表现是长时间挂起或
    上游报错，还白占默认平台的账号额度。
    """
    name = str(model or "").strip().lower()
    if not name:
        return ""
    for prefix, platform in RETIRED_PLATFORM_PREFIXES.items():
        if name.startswith(prefix) or name.endswith("-" + platform):
            return platform
    return ""


def _model_id_for(db, storage: str, model: str) -> str:
    """把请求里的模型名映射成**目标平台自己的 model_id**。

    同一模型在不同平台叫不同名字（`deepseek-v4.1-flash` / `dfmodel` /
    `DeepSeek-V4.1-Flash`）。按归一 key 选到平台后，如果继续把原名字转发过去，
    目标平台只会回「模型不存在」—— 这正是「聚合转发看起来通了，实际全 404」
    的原因。这里按 `model_configs` 找该平台对应的 model_id。

    Trae 的配置里带 `:intl` 区后缀，转发前要剥掉（上游认裸名）。
    """
    from admin.model_alias import canonical_key

    alias = canonical_key(model)
    if not alias:
        return model
    by_storage, _ = _catalog_maps(db)
    rows = by_storage.get(storage) or []
    lowered = str(model or "").strip().lower()

    # 1) 精确 id
    for row in rows:
        if row["model_id"] == model:
            exact = row["model_id"]
            break
    else:
        exact = None

    # 2) 归一 key
    if not exact:
        for row in rows:
            if row["key"] == alias:
                exact = row["model_id"]
                break

    # 3) **大小写不敏感兜底**。
    #    上游对模型名大小写敏感：发 `DeepSeek-V4.1-Flash` 会回
    #    11102「service info not found」，还被负缓存 6 小时。
    #    客户端从 `/v1/models` 拿到的是小写 slug，但历史配置 / 手动输入
    #    可能是别的大小写形态，这里统一纠回库里登记的那个写法。
    if not exact:
        for row in rows:
            if str(row["model_id"] or "").strip().lower() == lowered:
                exact = row["model_id"]
                break

    # 4) **平台自己的归一钩子**（2026-11-15）。
    #    有些平台的上游 id 与对外名完全不同（Marvis：槽位 `main-auto` ↔
    #    真实 `deepseek-v4-1-flash-261017` ↔ 可读 `deepseek-v4.1-flash`），
    #    `model_configs` 只存槽位名，按 id/key 都查不到另外两种写法。
    #    平台若在自己模块里提供了 `canonical_model_id()`，就交它兜底 ——
    #    这样新增平台不必改 dispatch。
    if not exact:
        normalized = _platform_canonical(storage, model)
        if normalized and normalized != model:
            exact = normalized

    # 5) **槽位名 → 可读名**（2026-11-15 向后兼容）。
    #
    # Marvis 早期对外发的是槽位名（`main-auto`），不少客户端配置里留的就是它；
    # 后来目录改成可读名后 `model_configs` 只存 `deepseek-v4.1-flash`，
    # 槽位名就查不到了 —— 老配置会突然全 404。
    #
    # 这里按平台的「槽位 → 可读名」映射反查一次：映射结果确实是该平台的原生
    # id 才改（`readable_model_id` 对别的平台是恒等，不会误伤）。
    if not exact:
        try:
            from admin.platform import models_router as _mr

            readable = _mr.readable_model_id(storage, model)
            if readable and readable != model and _mr.is_native_model_id(storage, readable):
                exact = readable
        except Exception:  # noqa: BLE001 - 兜底失败就按原样
            pass

    if not exact:
        return model
    return exact.split(":", 1)[0] if storage == "trae" else exact


def _platform_canonical(storage: str, model: str) -> str:
    """问平台「这个名字对应你的哪个上游 id」（没有钩子就返回空串）。

    约定：平台包可提供 `core.endpoints.canonical_model_id(str) -> str`。
    异常一律吞掉 —— 兜底逻辑坏掉不能影响正常转发。
    """
    storage = str(storage or "").lower()
    if not storage or not model:
        return ""
    try:
        mod = __import__("admin.platform.%s.core.endpoints" % storage,
                         fromlist=["canonical_model_id"])
        fn = getattr(mod, "canonical_model_id", None)
        if callable(fn):
            value = str(fn(model) or "")
            return value if value and value != model else ""
    except Exception:  # noqa: BLE001 - 平台没有这个钩子 / 导入失败
        return ""
    return ""


def _platform_owns_model(storage: str, model: str) -> bool:
    """问平台「这个名字是不是你自己的模型名」（没有钩子一律 False）。

    约定：平台包可提供 `claims_model(name) -> bool`。用于**通用路由名**的归属
    判定 —— `fast` / `smart` / `auto` 这类名字默认交给默认平台解释，但如果
    唯一一个平台明确认领了它（例如某个平台的档位名恰好叫 `fast`），
    就应该路由过去，而不是让默认平台回「模型不存在」。
    """
    storage = str(storage or "").lower()
    if not storage or not model:
        return False
    try:
        mod = __import__("admin.platform.%s.core.endpoints" % storage,
                         fromlist=["claims_model"])
        fn = getattr(mod, "claims_model", None)
        return bool(fn(model)) if callable(fn) else False
    except Exception:  # noqa: BLE001
        return False


def _generic_owner_platform(model: str, key, disabled: set[str]):
    """通用路由名被**恰好一个**平台认领时，返回 `(platform, realm)`。

    ## 为什么需要它

    `fast` / `smart` 在 `_GENERIC_MODEL_NAMES` 里（本意是「交给平台自己解释」）。
    但有的平台的档位名**就叫** `fast` / `smart` —— 客户端发
    `model:"smart"` 时不带 `X-Platform`，请求会被判成通用名、不按归属路由，
    落到默认平台（WorkBuddy），那边回「模型 smart 不存在」。

    这里只认「平台主动声明」的情况（`claims_model` 钩子）：没有钩子的平台
    一个都不参与，所以既有平台的行为逐字节不变 —— `auto` 依然交给默认平台。
    """
    text = str(model or "").strip()
    if not text:
        return None
    owners: list[tuple[str, str]] = []
    for pid in registry.ids():
        if _is_disabled(pid, disabled):
            continue
        spec = registry.get(pid)
        if spec is None or not spec.enabled:
            continue
        if not _platform_owns_model(spec.storage(), text):
            continue
        try:
            if getattr(_module_of(spec), "dispatch", None) is None:
                continue
        except Exception:  # noqa: BLE001
            continue
        owners.append((pid, str(getattr(spec, "realm", "") or "")))
        if len(owners) > 1:
            return None      # 多个平台都认领 → 有歧义，交默认平台
    if len(owners) != 1:
        return None
    pid, realm = owners[0]
    logger.info("通用名被平台认领：%s -> %s", text, pid)
    return pid, realm


def _disabled_model_id(db, storage: str, model: str) -> str:
    """该模型在这个平台上是否**已被禁用**；命中返回它的 model_id。

    只看 `enabled == 0` 的行，且要同时认归一 key 与原生 id：
    用户禁用 `spark-x2.6` 后，请求里写 `Spark-X2.6` 或聚合名都得挡住。
    """
    from admin.model_alias import canonical_key, model_display
    from admin.models import ModelConfig

    text = str(model or "").strip()
    if not text:
        return ""
    alias = canonical_key(text)
    rows = (db.query(ModelConfig.model_id, ModelConfig.upstream_metadata)
            .filter(ModelConfig.platform == storage,
                    ModelConfig.enabled == 0).all())
    for model_id, metadata in rows:
        model_id = str(model_id or "")
        if model_id == text:
            return model_id
        if alias and canonical_key(model_id, model_display(metadata)) == alias:
            return model_id
    return ""


def _model_for_platform(db, storage: str, model: str) -> tuple[str, dict | None]:
    """显式指定平台时，把聚合名映射成该平台的 model_id；跨平台误用直接拒绝。

    为什么必须在**显式指定平台**时也映射：

        X-Platform: loomy  +  model: deepseek-flash

    Loomy 不认识 `deepseek-flash`，但它**不会报错**，而是悄悄用默认模型
    （实测 `spark-x2.6`）回包。会看到 200 + 有内容，以为调通了，
    实际模型、计费、倍率全是错的 —— 这类"成功"比 404 更难排查。

    因此：
      · 能按归一 key 映射到该平台自己的 id  -> 改写后转发；
      · 映射不到、但这个模型在**别的平台**有配置 -> 404 明确说清楚；
      · 谁都查不到（如 `auto`）-> 原样转发，交给上游判断。
    """
    from admin.model_alias import canonical_key

    # **被禁用的模型一律拒绝**，不管走哪条路径。
    # 之前这里只看「能不能映射」，于是 `X-Platform: loomy` + 已禁用的
    # `spark-x2.6` 会掉进「谁都查不到 -> 原样放行」的兜底分支，直接转发出去。
    disabled_hit = _disabled_model_id(db, storage, model)
    if disabled_hit:
        return model, {
            "message": "模型 %s 已被禁用（在模型配置里可以重新启用）" % disabled_hit,
            "code": "model_disabled",
            "status": 403,
        }

    mapped = _model_id_for(db, storage, model)
    if mapped != model:
        return mapped, None
    # 通用路由名：每个平台都可能自己实现（Loomy 的 auto 就是让上游挑），
    # 不能因为「别的平台也登记了 auto」就把它拒掉。
    if str(model or "").strip().lower() in _GENERIC_MODEL_NAMES:
        return model, None
    alias = canonical_key(model)
    if not alias:
        return model, None
    by_storage, by_key = _catalog_maps(db)
    # 直接用平台自己的原生 id 调（`X-Platform: qoder` + `dfmodel`）必须放行：
    # 这种 id 的归一 key 可能是展示名算出来的（dfmodel -> deepseekv41flash），
    # 单看 key 会误判成「不属于该平台」，把本来正确的调用打成 404。
    if any(row["model_id"] == model for row in (by_storage.get(storage) or [])):
        return model, None
    # **可读名也是原生 id**（2026-11-15）：Marvis 的 model_configs 存槽位名
    # （`main-auto`），但 `/v1/models` 对外发的是可读名（`deepseek-v4.1-flash`）。
    # 客户端拿着可读名回来时必须按同平台命中，否则会被判成「属于别的平台」。
    if any(str(row.get("readable") or "").lower() == str(model or "").strip().lower()
           for row in (by_storage.get(storage) or [])):
        return model, None
    owners: list[str] = []
    for row in by_key.get(alias) or []:
        if row["platform"] not in owners:
            owners.append(row["platform"])
    if owners and storage not in owners:
        return model, {
            "message": "模型 %s 不属于平台 %s（该模型在：%s）。"
                       "请改用该平台自己的模型名，或去掉 X-Platform 让网关按模型选平台。"
                       % (model, storage, "、".join(owners)),
            "type": "invalid_request_error",
            "code": "model_not_on_platform",
        }
    if not owners:
        # 谁的清单里都没有：上游对未知模型**不一定报错**（Loomy 会退回默认模型），
        # 那等于用错误的模型、错误的倍率给用户回包。这里直接 404，
        # 并在消息里指出「可能只是没同步清单」，避免用户以为功能坏了。
        if by_storage.get(storage):
            return model, {
                "message": "模型 %s 在平台 %s 的清单里不存在。"
                           "可用 X-Platform 指定平台，或先在控制台"
                           "「模型配置」为 %s 同步该模型。"
                           % (model, storage, storage),
                "type": "invalid_request_error",
                "code": "model_not_found",
            }
    return model, None


def _json_string_bytes(value: str) -> bytes:
    """把字符串编码成 JSON 字符串字面量的**内容**（不含两侧引号）。"""
    return _json.dumps(value, ensure_ascii=False)[1:-1].encode("utf-8")


#: 顶层 `model` 定位扫描上限。真实客户端（OpenAI / Anthropic / DSH / Cherry）
#: 都把 `model` 放在第一个键，命中成本是三四十字节；扫到 64 KiB 还没见到，
#: 或者先撞上了容器值（`{` / `[`），就交给整段解析，不在这里瞎猜。
_MODEL_SPAN_LIMIT = 65536
_WS_BYTES = frozenset(b" \t\r\n")
_SCALAR_STOP = frozenset(b' \t\r\n,:}]')


def _skip_ws(buf: bytes, index: int, end: int) -> int:
    while index < end and buf[index] in _WS_BYTES:
        index += 1
    return index


def _skip_string(buf: bytes, index: int, end: int) -> int:
    """`buf[index]` 是开引号；返回**闭引号之后**的下标。"""
    index += 1
    while index < end:
        byte = buf[index]
        if byte == 0x5C:      # `\`：跳过被转义的字节（含 `\uXXXX` 的 u）
            index += 2
            continue
        if byte == 0x22:      # `"`
            return index + 1
        index += 1
    raise ValueError("字符串未闭合")


def _skip_scalar(buf: bytes, index: int, end: int) -> int:
    if buf[index] == 0x22:
        return _skip_string(buf, index, end)
    while index < end and buf[index] not in _SCALAR_STOP:
        index += 1
    return index


def _model_span(body: bytes) -> tuple[int, int] | None:
    """定位**顶层** `model` 字符串值在 body 里的 `[开引号, 闭引号之后)`。

    返回 None 表示「拿不准」——调用方退回整段解析。拿不准只有两种情况：
    `model` 不在可扫描前缀里，或者它前面的值是容器（要跳过几 MB 的
    `messages` 数组，Python 层字节循环比直接 parse 还慢）。

    为什么不能像 `_model_of_body` 那样直接正则搜 body：用户消息正文里
    完全可能出现 `"model": "..."` 这种字样（本仓库的排障日志就是例子），
    按字节位置盲搜会改到**用户内容**里。这里从 `{` 起按 `"key":value` 走，
    所以改到的必然是顶层那个键。
    """
    end = min(len(body), _MODEL_SPAN_LIMIT)
    index = _skip_ws(body, 0, end)
    if index >= end or body[index] != 0x7B:      # `{`
        return None
    index += 1
    while True:
        index = _skip_ws(body, index, end)
        if index >= end or body[index] in (0x7D, 0x5D):   # `}` / `]`
            return None
        if body[index] != 0x22:
            return None
        key_start = index
        try:
            key_end = _skip_string(body, index, end)
        except ValueError:
            return None
        index = _skip_ws(body, key_end, end)
        if index >= end or body[index] != 0x3A:          # `:`
            return None
        index = _skip_ws(body, index + 1, end)
        if index >= end:
            return None
        if body[index] == 0x22 and body[key_start + 1:key_end - 1] == b"model":
            try:
                return index, _skip_string(body, index, end)
            except ValueError:
                return None
        if body[index] in (0x7B, 0x5B):                  # `{` / `[`
            return None          # 容器值：不在这儿硬跳，交给整段解析
        try:
            index = _skip_scalar(body, index, end)
        except ValueError:
            return None
        index = _skip_ws(body, index, end)
        if index >= end:
            return None
        if body[index] == 0x2C:                          # `,`
            index += 1
            continue
        return None


#: 改写结果的单槽缓存：`(输入 body, 目标名, 输出 body)`。
#:
#: 一次聚合请求里会**连续多次**用同一对 `(body, 目标模型)` 改写
#: （`_model_id_for` 得到的结果在候选构造里又被用一遍）。没有这层缓存，
#: 同一个目标名要被重新拼一遍 —— 拼接本身是 memcpy，几 MB 就是 10 ms 起，
#: 重复 3 次就是 30 ms 压在事件循环上。
#: 只留一格：`is` 比对输入对象，天然在下一个请求到来时失效。
_rewrite_memo: tuple[bytes, str, bytes] | None = None


def _replace_model(body: bytes, mapped: str) -> bytes:
    """把 JSON body 里的 `model` 换成目标平台的 id（保留其余字节原样）。

    ## 为什么不再 `loads` + `dumps`

    原来是整段解析再整段序列化，只为改一个字符串字段。这条路径在一次请求里
    会被走 **3~5 次**（后缀还原 / slug 还原 / 平台内还原 / 选路每个候选一次），
    而几 MB 的长对话（带图、长 system、多轮工具调用）单次 `loads`+`dumps`
    就是几百毫秒到一两秒。

    2026-12-08 17:11 的现场就是这么炸的：`loop_watch` 抓到主线程卡在
    `dispatch.py:2167 -> _replace_model -> json.loads` 上，全站 3.4 秒无响应。

    现在改成**字节级拼接**：定位顶层 `model` 值的区间，只替换那几个字节。
    成本是一次前缀扫描 + 一次 memcpy，几 MB 的 body 也在毫秒级。
    """
    global _rewrite_memo
    if not body or not mapped:
        return body
    memo = _rewrite_memo
    if memo is not None and memo[0] is body and memo[1] == mapped:
        return memo[2]                       # 同一个 body 同一目标：直接命中
    t0 = time.monotonic()
    escaped = _json_string_bytes(mapped)
    old = b""
    span = _model_span(body)
    if span is not None:
        start, stop = span
        old = body[start + 1:stop - 1]
        if old == escaped:
            return body                      # 已经是目标名：一个字节都不动
        out = body[:start] + b'"' + escaped + b'"' + body[stop:]
    else:
        # `model` 在 64 KiB 之后（少见）。正确性优先，整段解析；
        # 大 body 由 `_replace_model_async` 丢到线程里做。
        try:
            payload = _json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return body
        if not isinstance(payload, dict) or payload.get("model") == mapped:
            return body
        old = str(payload.get("model") or "").encode("utf-8", "replace")
        payload["model"] = mapped
        out = _json.dumps(payload, ensure_ascii=False).encode()
    _rewrite_memo = (body, mapped, out)
    cost = time.monotonic() - t0
    if cost >= _SLOW_HOTPATH_SEC:
        logger.warning(
            "dispatch 改写 model 耗时 %.0f ms | %d 字节 %r -> %r splice=%s",
            cost * 1000, len(body), old[:64], mapped, span is not None)
    return out


#: 超过这个体积、且 `model` 不在可扫描前缀里时，整段解析**必须**离开事件循环。
_OFFLOAD_MIN_BYTES = 1 << 20


async def _replace_model_async(body: bytes, mapped: str) -> bytes:
    """`_replace_model` 的异步包装：大 body 的兜底解析丢到线程池。

    字节拼接那条路（99% 的流量）留在原地执行 —— 它只花几十微秒，
    换来一次 `to_thread` 反而更贵。
    """
    if not body or not mapped:
        return body
    if len(body) < _OFFLOAD_MIN_BYTES or _model_span(body) is not None:
        return _replace_model(body, mapped)
    return await asyncio.to_thread(_replace_model, body, mapped)


#: 「模型健康度」缓存：自动选路时每个候选平台都要查一次 24h 失败率，
#: 而它一分钟内基本不变。没有这层缓存，一次聚合请求 = N 次分组统计。
_HEALTH_TTL = 60.0
_health_cache: dict[tuple[str, str], tuple[float, bool]] = {}


def _model_health_ok(db, storage: str, model: str) -> bool:
    """该平台最近 24h 对这个模型是否「只有失败」。

    配置里有模型 ≠ 上游真的允许调：WorkBuddy 会列出 `deepseek-flash` 却回 403
    （模型权益不包含）。这类平台不该继续霸占「按模型选平台」的结果 ——
    否则永远 403，而别的平台明明能跑。

    结果按 `(平台, 模型)` 缓存 60 秒：这是「选路时多一次统计」的地方，
    不缓存等于每个请求都在做分组聚合。
    """
    from datetime import datetime, timedelta
    from sqlalchemy import func
    from admin.models import UsageLog

    if not model:
        return True
    cache_key = (storage, model)
    now = time.time()
    cached = _health_cache.get(cache_key)
    if cached and now - cached[0] < _HEALTH_TTL:
        return cached[1]
    values = {storage}
    for spec in registry.all_platforms():
        if spec.storage() == storage:
            values.add(spec.id)
    since = datetime.utcnow() - timedelta(hours=24)
    try:
        rows = (db.query(UsageLog.error_kind, func.count(UsageLog.id))
                .filter(UsageLog.model == model,
                        UsageLog.platform.in_(values),
                        UsageLog.created_at >= since)
                .group_by(UsageLog.error_kind).all())
    except Exception:  # noqa: BLE001 - 统计失败按可用处理
        return True
    ok = sum(int(count) for kind, count in rows if (kind or "") in ("", "success"))
    failed = sum(int(count) for kind, count in rows if (kind or "") not in ("", "success"))
    verdict = not (ok == 0 and failed >= 2)
    if len(_health_cache) > 512:  # 平台 × 模型组合有限，防极端增长
        _health_cache.clear()
    _health_cache[cache_key] = (now, verdict)
    return verdict


#: 选路候选的缓存：`{(模型, Key 归属) -> (时间, 候选表)}`。
#:
#: ## 为什么必须缓存
#:
#: 一个候选 = 「这个平台有没有可用号」+「这个模型在这个平台有没有冷却」+
#: 「这个平台对这个模型最近是不是只有失败」。每个平台 3 次查询，7 个平台
#: 就是 **20 多次 MySQL 往返**（实测 90~150 ms）。这些查询是**同步**的，
#: 跑在事件循环里，而选路一次请求要问两遍（改道判定 + 候选构造）。
#:
#: ## 为什么还要单飞（2026-12-09）
#:
#: 只有缓存挡不住**冷启动惊群**：进程重启 / 配置刚失效时，同一模型的 8 个并发
#: 请求会各算一遍（8 × 100 ms，其中 7 份结果完全相同）。现在第一个算，
#: 其余等它填好缓存再读 —— 实测 8 并发从 408 ms 降到 ~19 ms。
#:
#: ## 为什么要有代次
#:
#: 缓存 TTL 30 秒，但「平台被禁用 / 模型被下架 / Key 换了绑定」是**立刻**生效
#: 的配置变更。填表时先读代次 `g`，`_invalidate_candidates()` 在锁内令
#: `G := G + 1`，发布时要求 `g == G`：任何在失效前开始、失效后才落地的填充
#: 都不会把旧映射写回缓存。这与 `request_payload` 的代次是同一套做法。
_CAND_TTL = 30.0
#: 等别人算完的上限。候选计算正常 100 ms 内（这里**可能**跑在事件循环上，
#: 所以不能等太久）；超时就自己算 —— 宁可多算一次，也不能把请求挂在这里。
_CAND_WAIT = 1.5
_cand_cache: dict[tuple, tuple[float, tuple]] = {}
_cand_lock = threading.Lock()
_cand_inflight: dict[tuple, threading.Event] = {}
_cand_generation = 0


def _invalidate_candidates() -> None:
    """配置变更后立刻让候选表失效（并作废所有在途填充）。"""
    global _cand_generation
    with _cand_lock:
        _cand_generation += 1
        _cand_cache.clear()


def _publish_candidates(cache_key: tuple, generation: int, out: list) -> None:
    with _cand_lock:
        if generation != _cand_generation:
            return                       # 算的时候配置变了：这批结果不许进缓存
        if len(_cand_cache) > 512:       # 模型 × Key 组合有限，防极端增长
            _cand_cache.clear()
        _cand_cache[cache_key] = (time.time(), tuple(out))


def _cand_fresh(cache_key: tuple) -> list | None:
    cached = _cand_cache.get(cache_key)
    if cached is not None and time.time() - cached[0] < _CAND_TTL:
        return list(cached[1])
    return None


def _cand_key(model: str, key) -> tuple:
    """把 Key 上与选号有关的字段抽成可哈希的元组（不缓存 ORM 对象）。"""
    if key is None:
        return (str(model or "").strip().lower(), 0, "", "", 0, "", True)
    return (
        str(model or "").strip().lower(),
        int(getattr(key, "id", 0) or 0),
        str(getattr(key, "account_id", "") or ""),
        str(getattr(key, "account_ids", "") or ""),
        int(getattr(key, "group_id", 0) or 0),
        str(getattr(key, "platform", "") or ""),
        bool(getattr(key, "aggregate", True)),
    )


def _candidates_for_model(db, model: str, key) -> list[tuple[str, str, str]]:
    """按策略顺序返回可服务该模型的 `(public_platform, realm, target_model)`。

    结果按 `(模型, Key 归属)` 缓存 `_CAND_TTL` 秒，并在冷启动时单飞：
    同一份候选只让一个线程算，其余线程等它发布（见 `_cand_cache` 的注释）。
    """
    cache_key = _cand_key(model, key)
    fresh = _cand_fresh(cache_key)
    if fresh is not None:
        return fresh                    # 快路径不加锁：命中是绝对多数

    with _cand_lock:
        fresh = _cand_fresh(cache_key)   # 等锁期间别人可能已经填好
        if fresh is not None:
            return fresh
        event = _cand_inflight.get(cache_key)
        owner = event is None
        if owner:
            event = _cand_inflight[cache_key] = threading.Event()
            generation = _cand_generation

    if not owner:
        event.wait(_CAND_WAIT)
        fresh = _cand_fresh(cache_key)
        if fresh is not None:
            return fresh
        # 算的人失败了 / 超时了：自己补算一次，别把请求挂死
        out = _candidates_uncached(db, model, key)
        _publish_candidates(cache_key, _cand_generation, out)
        return out

    try:
        out = _candidates_uncached(db, model, key)
        _publish_candidates(cache_key, generation, out)
        return out
    finally:
        with _cand_lock:
            _cand_inflight.pop(cache_key, None)
        event.set()


def _candidates_uncached(db, model: str, key) -> list[tuple[str, str, str]]:
    """真正的选路计算：每个平台 2~3 次查询，**别在事件循环里频繁调用**。"""
    platforms = _model_platforms(db, model)
    if not platforms:
        return []
    specs = []
    for storage, realm_hint in platforms:
        matches = [spec for spec in registry.all_platforms()
                   if spec.storage() == storage
                   and (not realm_hint or spec.realm == realm_hint)]
        if not matches:
            matches = [spec for spec in registry.all_platforms()
                       if spec.storage() == storage]
        for spec in matches:
            if spec not in specs:
                specs.append(spec)
    if not specs:
        return []
    ranked = [pid for pid in _platform_order()
              if pid in {spec.id for spec in specs}]
    ranked += [spec.id for spec in specs if spec.id not in ranked]
    out: list[tuple[str, str, str]] = []
    unhealthy: list[tuple[str, str, str]] = []
    for pid in ranked:
        spec = registry.get(pid)
        if spec is None or not spec.enabled:
            continue
        if _platform_paused(pid):
            continue
        mapped = _model_id_for(db, spec.storage(), model)
        if not _has_account(db, spec, key, mapped):
            continue
        if not _model_health_ok(db, spec.storage(), mapped):
            unhealthy.append((pid, spec.realm, mapped))
            continue
        out.append((pid, spec.realm, mapped))
    # 所有候选都「只有失败记录」时不能直接放弃：仍按顺序试一遍，
    # 因为负缓存可能来自一次配置错误，现在可能已经修好。
    return out or unhealthy


def _platform_paused(platform: str) -> bool:
    try:
        from admin.platform import sentinel_router

        return sentinel_router.paused(platform) is not None
    except Exception:  # noqa: BLE001
        return False


def _storage_has_model(db, storage: str, model: str) -> bool:
    """该落库平台的**已启用**清单里有没有这个模型（认原生 id 与归一 key）。"""
    from admin.model_alias import canonical_key, model_display
    from admin.models import ModelConfig

    text = str(model or "").strip().lower()
    if not text:
        return False
    alias = canonical_key(text)
    rows = (db.query(ModelConfig.model_id, ModelConfig.upstream_metadata)
            .filter(ModelConfig.platform == storage,
                    ModelConfig.enabled == 1).all())
    for model_id, metadata in rows:
        mid = str(model_id or "")
        if mid.lower() == text:
            return True
        if alias and canonical_key(mid, model_display(metadata)) == alias:
            return True
    return False


def _reroute_target(db, model: str, key, disabled: set[str] | None = None) -> tuple[str, str, str] | None:
    """模型不属于「用户想要的平台」时，返回该改道到的 `(平台id, realm, 依据)`。

    返回 `None` = **不该改道**，保持当前选路结果（默认平台 / Key 绑定平台）。

    ## 为什么不是「查归属，查到就改道」（旧实现，线上事故）

    `platform_of_model()` **只取第一条**同名 `model_configs`：
    `deepseek-v4.1-flash` 在 trae(id=9) / workbuddy(57) / loomy(72) 都登记了，
    第一条是 trae，于是每条请求都被它抢去 trae —— Key 绑定的平台、显式
    `X-Platform`、平台禁用开关全部形同虚设（实测独占 workbuddy 的 Key
    两天内 trae 785 次 / workbuddy 52 次）。

    现在的判定顺序：

        1. 想要的平台（Key 绑定平台，否则默认平台）在这个模型的候选里
           -> 不改道（候选 = 有号 + 未冷却 + 健康）；
        2. 不在候选里、但有别的平台能做 -> 改道到该平台；
        3. 归一 key 匹配不上（如 raccoon 的 `sn-xxx-1017` 展示名与 id 不同）
           -> 退回按归属反查，**但仍然只在想要的平台根本没有这个模型时**才改道。

    禁用与网关实现由调用方/本函数最后一道 `_spec_with_gateway` 保证。
    """
    text = str(model or "").strip()
    if not text:
        return None
    # **通用路由名没有「归属平台」**（2026-11-16，issue #38）。
    # `auto` / `default` / `chat` 这类名字是「让网关自己挑模型」，
    # 每个平台都可以各自实现，`model_configs` 里谁登记了它纯属偶然。
    # 旧逻辑按 `platform_of_model()` 做归属反查，于是 `auto` 被抢到唯一
    # 登记了 auto 行的平台（线上是 Qoder），而上游并不认这个词 —— 表现
    # 就是「开聚合 + 用 auto → 恒 HTTP 404」，且用户完全看不出落在哪。
    if text.lower() in _GENERIC_MODEL_NAMES:
        return None
    bound = str(getattr(key, "platform", "") or "").strip() if key is not None else ""
    want = _storage_of(bound or registry.DEFAULT_PLATFORM)
    disabled = disabled or set()

    candidates = _candidates_for_model(db, text, _KeyView(key) if key is not None else None)
    if candidates:
        if any(_storage_of(pid) == want for pid, _realm, _mapped in candidates):
            return None
        for pid, realm, _mapped in candidates:
            if _is_disabled(pid, disabled):
                continue
            spec = _spec_with_gateway(pid, realm)
            if spec is None:
                continue
            try:
                if getattr(_module_of(spec), "dispatch", None) is None:
                    continue
            except Exception:  # noqa: BLE001
                continue
            return str(getattr(spec, "id", "") or pid), realm, "候选里没有想要的平台"
        return None

    # 归一 key 对不上：先确认想要的平台确实没有这个模型，再按归属反查。
    if _storage_has_model(db, want, text):
        return None
    from admin.platform import models_router

    owner = models_router.platform_of_model(text, db)
    if not owner or _storage_of(owner) == want:
        return None
    if _is_disabled(owner, disabled):
        return None
    spec = _spec_with_gateway(owner, "")
    if spec is None:
        return None
    try:
        if getattr(_module_of(spec), "dispatch", None) is None:
            return None
    except Exception:  # noqa: BLE001
        return None
    return str(getattr(spec, "id", "") or owner), str(getattr(spec, "realm", "") or ""), "归属反查"


def _platform_for_model(model: str, key) -> tuple[str, str, str] | None:
    # 通用路由名不参与「按模型选平台」：`auto` 落在谁身上都该由那个平台
    # 自己解释（默认平台由主应用的自动选模型接住）。见 `_reroute_target`。
    if str(model or "").strip().lower() in _GENERIC_MODEL_NAMES:
        return None
    try:
        with _db() as db:
            candidates = _candidates_for_model(db, model, key)
    except Exception:  # noqa: BLE001
        logger.debug("按模型选平台失败", exc_info=True)
        return None
    if not candidates:
        return None
    # 过滤掉被禁用的平台：候选列表来自模型目录，不含禁用信息
    disabled = _disabled_platforms()
    if disabled:
        candidates = [c for c in candidates
                      if not _is_disabled(c[0], disabled)]
        if not candidates:
            return None
    current = registry.DEFAULT_PLATFORM
    # 默认平台自己就能服务这个模型 -> 保持原行为（老客户端不受影响）。
    if any(pid == current for pid, _realm, _mapped in candidates):
        return None
    picked = candidates[0]
    logger.info("按模型选平台：%s -> %s (%d 个候选)", model, picked[0], len(candidates))
    return picked


# ---------------------------------------------------------------------------
# 选择阶段：按模型归属选平台（与 Key 的 aggregate 开关无关）
# ---------------------------------------------------------------------------
class ModelUnknownOnAnyPlatform(Exception):
    """模型在**任何平台**的清单里都不存在（选择阶段就拒绝）。

    以前这种情况会掉进「无头分摊」，被分到一个**根本没有这个模型**的平台，
    由那个平台先跑一轮（选号 / 建连 / 甚至打真上游）再回 400 —— 用户看到的
    是「模型不存在」，但落点不明，控制台也看不出是路由选错了平台。

    platforms  本次「模型存在于哪些平台」的结论（零命中时为空）；
    available  当时可选的平台 id，供错误体直接讲清楚能选什么。
    """

    def __init__(self, model: str, platforms, available):
        self.model = str(model or "")
        self.platforms = list(platforms or [])
        self.available = list(available or [])
        super().__init__(self.model)


def _exact_declarers(db, model: str) -> set[str]:
    """model_id 字段**就是**这个模型名的落库平台（大小写不敏感）。

    ## 为什么要区分「精确登记」与「别名归一」

    _model_platforms() 走归一 key，把 raccoon 的私有槽位
    sn-deepseek-v4-1-flash-1017 也算成「声明了 deepseek-v4.1-flash」。
    它确实能服务这个名字，但那是一次**平台内部改名**：上游对裸名另有
    预检（实测 deepseek-v4-pro / v4-flash / hy3 在 raccoon 直接
    404 model_not_on_platform，只有 v4.1-flash 因为槽位映射漏过预检，
    结果把「积分余额不足」冒到了客户端）。

    所以「同一个模型名同时被精确登记和别名登记」时，优先精确登记的平台 ——
    客户端写什么名字，就先交给**同样用这个名字**的平台。别名登记只在
    没有精确登记者时才兜底（否则像 main-auto 这种只有槽位名的模型会被误杀）。

    ⚠️ 2026-12-15：`model_id` 是平台**内部槽位名**、而平台对外（`/v1/models` /
    目录 `id`）用的却是可读名时（Marvis：槽位 `main-auto`，对外
    `deepseek-v4.1-flash`），只看原始 `model_id` 会把它判成「别名登记」——
    只要另有平台用同名原生 id（workbuddy 的 `deepseek-v4.1-flash`），
    `exact_pool` 就把 Marvis 整个排除，调度优先级（priority marvis=10）
    永远轮不到它，流量全打在 workbuddy 上。平台自己已把 `readable` 当对外
    名字发布，同样算「精确登记」。raccoon 那种私有槽位没有可读名映射
    （`readable == model_id`），仍保持「别名兜底」，不会被带回 exact_pool。
    """
    name = str(model or "").strip().lower()
    if not name:
        return set()
    by_storage, _unused = _catalog_maps(db)
    out: set[str] = set()
    for storage, rows in (by_storage or {}).items():
        for row in rows or ():
            if str(row.get("model_id") or "").strip().lower() == name:
                out.add(str(storage))
                break
            if str(row.get("readable") or "").strip().lower() == name:
                out.add(str(storage))
                break
    return out


def _model_membership(db, model: str) -> list[tuple[str, str, str]]:
    """**声明**了这个模型的平台：[(public_platform_id, realm, storage)]。

    口径 = model_configs 里有一行能把这个模型名归一过去（即 _model_platforms()），
    **与有没有可用账号无关** —— 那是下一步 _candidates_for_model() 的事。

    返回顺序沿用 _model_platforms()（倍率升序），同一平台只出现一次。
    """
    platforms = _model_platforms(db, model)
    if not platforms:
        return []
    specs: list = []
    for storage, realm_hint in platforms:
        matches = [spec for spec in registry.all_platforms()
                   if spec.storage() == storage
                   and (not realm_hint or spec.realm == realm_hint)]
        if not matches:
            matches = [spec for spec in registry.all_platforms()
                       if spec.storage() == storage]
        for spec in matches:
            if not spec.enabled or spec in specs:
                continue
            specs.append(spec)
    return [(str(spec.id), str(getattr(spec, "realm", "") or ""),
             str(spec.storage()).lower()) for spec in specs]


def model_not_found_payload(exc) -> dict:
    """`ModelUnknownOnAnyPlatform` -> 404 错误体（独立出来给单测直接用）。

    错误体里必须能看出两件事：
      * `platforms`：这个模型到底在哪些平台存在（零命中时为空）——
        用户照这个列表去改名字/改平台，而不是反复猜；
      * `available_platforms`：当时可选的平台（未禁用/未停用）。

    模型名属于**已下线平台**时给专门的说明：那类名字（`quick-fast`）没有任何
    平台会认领，只说「不在清单里」会让用户以为是自己写错了。
    """
    model = str(getattr(exc, "model", "") or "")
    retired = _retired_platform_of(model)
    if retired:
        return {"error": {
            "message": "模型 %s 所属的平台（%s）已下线，请改用其它平台的模型"
                       % (model, retired),
            "type": "invalid_request_error",
            "code": "model_not_found",
            "retired_platform": retired,
        }}
    declared = list(getattr(exc, "platforms", []) or [])
    available = list(getattr(exc, "available", []) or [])
    where = "、".join(declared) if declared else "没有任何平台登记这个模型"
    avail = "、".join(available) if available else "（无）"
    return {"error": {
        "message": "模型 %s 不在任何平台的模型清单里（%s）；当前可用平台：%s"
                   % (model, where, avail),
        "type": "invalid_request_error",
        "code": "model_not_found",
        "model": model,
        "platforms": declared,
        "available_platforms": available,
    }}


def _available_platforms(disabled: set[str]) -> list[str]:
    """当时**可选**的平台 id（未停用、未禁用），用于 404 错误体。"""
    out = []
    for pid in registry.ids():
        spec = registry.get(pid)
        if spec is not None and not spec.enabled:
            continue
        if _is_disabled(pid, disabled):
            continue
        out.append(pid)
    return out


def _strategy_pick_within(platform_ids) -> tuple[str, str] | None:
    """在**给定集合内**按网关策略挑一个平台（集合外的平台不参与）。

    gateway_router.pick() 内部是 order(db, platform_ids)：先按策略排序再取第一个，
    并且会跳过「已禁用」与「没有可用账号」的平台 —— 所以命中集合里那些
    「只有模型、没号」的平台不会被选中。
    """
    ids = [str(pid) for pid in (platform_ids or []) if str(pid or "").strip()]
    if not ids:
        return None
    try:
        from admin.platform import gateway_router

        with _db() as db:
            best = gateway_router.pick(db, ids)
    except Exception:  # noqa: BLE001 - 策略坏了不能挡住转发
        logger.debug("集合内策略选平台失败", exc_info=True)
        return None
    if not best:
        return None
    pid = str(best.get("platform") or "")
    if not pid:
        return None
    spec = registry.get(pid)
    return pid, (str(getattr(spec, "realm", "") or "") if spec is not None else "")


def _route_by_model_ownership(model: str, key, disabled: set[str]):
    """按「哪些平台声明了这个模型」选平台（**选择阶段**，不存在运行期改道）。

    分支（严格按顺序）：

      1. **一个平台都没声明** -> 抛 ModelUnknownOnAnyPlatform（上层回 404，
         错误体给出「模型存在于哪些平台」= 空，以及当时可选的平台）；
      2. 命中集合里**只剩一个可用** -> 直接路由过去；
      3. **多个可用** -> 只在命中集合内按既有策略（优先级 / 额度 / 轮转…）
         分摊，集合外的平台一个都不许进；
      4. 命中集合里有精确登记者 -> 只在精确登记者内分摊；没有才退回别名登记者
         （main-auto 这类只有槽位名的模型靠这条活下来）。

    返回 None = 不接管（通用路由名 auto / default … 交给默认平台自己解释）。
    """
    text = str(model or "").strip()
    if not text:
        return None
    if text.lower() in _GENERIC_MODEL_NAMES:
        # 通用名默认不按归属路由（issue #38）；但如果**恰好一个平台认领**它
        # （Amazon Quick 的档位就叫 fast/smart），就走那个平台。
        return _generic_owner_platform(text, key, disabled)
    try:
        with _db() as db:
            declared = _model_membership(db, text)
            exact = _exact_declarers(db, text)
            candidates = _candidates_for_model(db, text, key)
    except Exception:  # noqa: BLE001 - 归属查询失败不接管，走既有路径
        logger.debug("按模型归属选平台失败 model=%s", text, exc_info=True)
        return None
    if not declared:
        raise ModelUnknownOnAnyPlatform(text, [], _available_platforms(disabled))

    live = [item for item in declared if not _is_disabled(item[0], disabled)]
    if not live:
        # 声明者全被用户禁用：明确报 403，而不是偷偷换一个平台。
        raise PlatformDisabled(declared[0][0])

    # 命中集合再收窄到「当前真能服务这个模型」的平台（有号 + 未按模型冷却 + 健康）。
    # 全都不可用时仍回到声明集合：让那个平台自己给出它的错误，比在这里
    # 编一个 503 更可诊断（也不会把「没号」说成「没这个模型」）。
    servable = {str(pid) for pid, _realm, _mapped in candidates}
    pool = [item for item in live if item[0] in servable] or live
    exact_pool = [item for item in pool if item[2] in exact]
    if exact_pool:
        pool = exact_pool
    if len(pool) == 1:
        logger.info("按模型归属选平台：%s -> %s（命中集合唯一）", text, pool[0][0])
        return pool[0][0], pool[0][1]
    picked = _strategy_pick_within([item[0] for item in pool])
    if picked is not None:
        logger.info("按模型归属选平台：%s -> %s（在 %d 个命中平台内按策略分摊）",
                    text, picked[0], len(pool))
        return picked[0], picked[1]
    first = pool[0]
    logger.info("按模型归属选平台：%s -> %s（策略无可用，退回首个命中平台）",
                text, first[0])
    return first[0], first[1]


# ---------------------------------------------------------------------------
# 网关策略（无头请求分摊）
# ---------------------------------------------------------------------------
def _spread_unbound() -> bool:
    try:
        from admin.platform import gateway_router

        with _db() as db:
            return bool(gateway_router.routing_config(db).get("spread_unbound"))
    except Exception:  # noqa: BLE001
        return False


def _strategy_pick() -> tuple[str, str] | None:
    try:
        from admin.platform import gateway_router

        return gateway_router.cached_pick()
    except Exception:  # noqa: BLE001 - 策略失败降级
        logger.debug("平台网关策略解析失败，回落默认平台", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# 转发
# ---------------------------------------------------------------------------
async def _run_platform(dispatch, request, path: str, platform_id: str):
    """在某平台上执行一次请求（异常转成 JSONResponse，绝不返回 None）。"""
    try:
        response = await dispatch(request, path)
    except Exception as exc:  # noqa: BLE001 - 平台内部异常不该变成 500 裸奔
        logger.exception("平台 %s 处理 %s 失败", platform_id, path)
        # **打上"结果不确定"标记**：异常可能发生在已经打过上游之后，
        # 候选循环看到它就直接返回，不再把同一请求重放到下一个平台。
        return _mark_uncertain(JSONResponse(
            status_code=502,
            content={"error": {"message": f"上游平台异常：{exc}",
                               "type": "server_error",
                               "code": "platform_error"}}))
    if response is None:
        return JSONResponse(
            status_code=503,
            content={"error": {"message": f"平台 {platform_id} 未返回响应",
                               "type": "server_error",
                               "code": "platform_empty"}})
    # 用响应头告诉客户端「这次实际落在哪个平台」。
    # 带后缀的模型名会被剥成裸 id 转发给上游，回包里 `<model>` 就只剩
    # `deepseek-v4.1-flash`，用户分不清是 Loomy 还是 WorkBuddy 回的；
    # 这两个头把落点补回来，客户端/日志都能直接用。
    try:
        response.headers["X-Gateway-Platform"] = str(platform_id)
        requested = request.scope.get("_wb_requested_model")
        if requested:
            response.headers["X-Gateway-Model"] = str(requested)
    except Exception:  # noqa: BLE001 - 流式响应可能不允许改头
        pass
    return response


def _spec_with_gateway(platform_id: str, realm: str):
    """取「真正有网关实现」的平台 spec。

    ## 为什么需要这一层

    `registry.resolve("trae:cn")` 按契约返回 `("trae", "cn")` —— `trae`
    是**存储层**平台（两个区共用 `accounts.platform='trae'`），
    而注册表里并没有一个叫 `trae` 的 PlatformSpec（只有 `trae-cn` /
    `trae-intl`）。直接 `registry.get("trae")` 会拿到 None，于是
    「Key 绑定 trae-cn 后不带模型后缀调用」会撞上 503
    「平台 trae 未装配网关实现」。

    这里按 `平台-realm` 再找一次（`trae` + `cn` -> `trae-cn`）。
    找不到才返回 None，让上层照常报错。
    """
    spec = registry.get(platform_id)
    if spec is not None and registry.load_gateway(spec) is not None:
        return spec
    if realm:
        alt = registry.get("%s-%s" % (platform_id, realm))
        if alt is not None and registry.load_gateway(alt) is not None:
            return alt
    # 兜底：同一 storage 平台下任意一个有网关的区域
    for pid in registry.ids():
        cand = registry.get(pid)
        if cand is None:
            continue
        same_storage = (getattr(cand, "storage_platform", "") or cand.id) == platform_id
        if same_storage and registry.load_gateway(cand) is not None:
            return cand
    return spec


def _module_of(spec):
    module = registry.load_gateway(spec) if spec is not None else None
    return module


def _set_state(scope, platform_id: str, realm: str) -> None:
    state = scope.setdefault("state", {})
    state["platform"] = platform_id
    state["realm"] = realm
    # 平台选定 = 已经过了选路阶段，把实时面板的阶段推到 upstream。
    # **不影响请求本身**：mark_stage 出错也不该中断转发。
    try:
        from admin import traffic_stats

        rid = scope.get("_wb_traffic_rid")
        if rid:
            # 平台定下来了：把 running 行里那个「选路中」换成真实平台。
            # 只改平台字段，不新建记录（一条请求只有一条 running）。
            traffic_stats.annotate(rid, platform=platform_id or "")
            traffic_stats.mark_stage(rid, "upstream")
    except Exception:  # noqa: BLE001
        pass


def _mark_waiting(scope) -> None:
    """把此次请求标成「排队中」（选号 / 等可用账号 / 等并发名额）。

    为什么需要它：面板的阶段枚举里一直有 `waiting`，但**从来没人写过** ——
    请求刚进来时是「已接收」，`_set_state()` 一被调用就直接跳到「转发上游」。
    于是「在号池里等一个可用账号」这段时间在面板上完全看不出来，
    用户只看到一条「已接收」的请求挂在那儿几十秒（Trae 排队时尤其明显）。

    真正的排队点有三处：
      · 选号（可能因为冷却/在途全满而 wait）
      · 平台网关里等上游连接建立
      · 上游已连接但还没吐出第一帧（这个属于 upstream/streaming 之间，
        由 `request_metrics` 在收到首个数据块时推进到 streaming）

    这里只处理第一处：进入选号之前先标 `waiting`。
    """
    try:
        from admin import traffic_stats

        rid = scope.get("_wb_traffic_rid")
        if rid:
            traffic_stats.mark_stage(rid, "waiting")
    except Exception:  # noqa: BLE001
        pass


class PlatformDispatchMiddleware:
    """把非默认平台的 `/v1/*` 请求转交给该平台的网关实现。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        raw_path = scope.get("path") or ""
        path = dedupe_v1_prefix(raw_path)
        if path == CONTROL_PATH:
            await _answer_control(scope, receive, send)
            return
        if path not in GATEWAY_PATHS:
            return await self.app(scope, receive, send)
        if path != raw_path:
            # 兼容「base_url 多写了一层 /v1」：接管之后把 scope 里的路径
            # 也换成归一值，下游平台网关 / 日志 / 指标看到的是同一个路径。
            logger.info("dispatch 兼容重复 /v1 前缀：%s -> %s", raw_path, path)
            scope = dict(scope)
            scope["path"] = path
            raw_path_field = scope.get("raw_path")
            if isinstance(raw_path_field, (bytes, bytearray)):
                scope["raw_path"] = path.encode()

        request = Request(scope, receive)
        tail = receive

        # ---- 1) 有界预读 body（只对带 body 的写请求）----
        body = b""
        # 前缀模式：已知 Content-Length 超 cap（`_should_peek` 置位）。
        # `body` 只装前缀，**不能**当完整 body 用 —— 平台网关与记账都假定
        # `scope["_wb_body"]` 是完整 JSON，前缀进去就是半截 JSON。
        prefix_only = False
        body_more = False
        if _should_peek(request):
            prefix_only = bool(scope.get("_wb_peek_prefix"))
            try:
                if prefix_only:
                    body, body_more = await _read_prefix(receive, _PEEK_PREFIX_BYTES)
                else:
                    # 显式传上限：`_read_body` 的默认参数在定义时就绑定死了，
                    # 显式传才能让上限成为可观测/可测试的单一来源。
                    body = await _read_body(receive, _BODY_HARD_CAP)
            except BodyTooLarge as exc:
                # 未知长度（chunked）请求体已经越线：立刻停读并回 413。
                # **不能**降级成空 body 继续转发 —— 那会让下游收到残缺请求，
                # 也等于把"超限"变成了一次正常的平台调用。
                logger.warning("dispatch 请求体超过上限已拒绝 bytes=%d limit=%d",
                               exc.total, exc.limit)
                return await JSONResponse(
                    status_code=413,
                    content={"error": {
                        "message": "请求体超过网关预读上限（%d 字节），"
                                   "本次请求未被转发" % exc.limit,
                        "type": "invalid_request_error",
                        "code": "body_too_large",
                    }})(scope, receive, send)
            except ClientDisconnected:
                # 预读期断开：body 可能空、可能半截。既不能当 EOF 回放，也不能
                # 转发；客户端多半已经走了，回复尽力而为。
                logger.info("dispatch 预读前客户端断开，放弃本次请求 path=%s", path)
                with contextlib.suppress(Exception):
                    await JSONResponse(status_code=400, content={"error": {
                        "message": "客户端在请求体发送完成前断开，本次请求未被转发",
                        "type": "invalid_request_error",
                        "code": "client_disconnected",
                    }})(scope, receive, send)
                return
            except Exception:  # noqa: BLE001
                # 普通读失败：receive 已被消费掉一部分，交回下游等于转发半截
                # 请求（下游可能把残缺 JSON 当完整 body）。
                logger.warning("dispatch 预读请求体失败，请求不转发 path=%s", path,
                               exc_info=True)
                return await JSONResponse(status_code=400, content={"error": {
                    "message": "读取请求体失败，本次请求未被转发",
                    "type": "invalid_request_error",
                    "code": "body_read_failed",
                }})(scope, receive, send)
            # 预读成功就必须回放（**包括空 body**）：receive 已被消费，不回放
            # 下游就等不到 http.request。CancelledError 不在此列，照常上抛。
            # 前缀模式不写 `_wb_body`：它的契约是「完整 body」，前缀进去会让
            # `_body_of` / 记账 / 模型改写拿到半截 JSON（见 2310 附近）。
            if not prefix_only:
                scope["_wb_body"] = body
            receive = _replay_receive(body, tail, more=body_more)
            request = Request(scope, receive)
            if body:
                # 指标 / 实时流量只在**有 body** 时记（空 body 没有模型可记）。
                # 让请求指标 / 实时流量知道这次请求的模型（平台网关不会
                # 经过 WorkBuddy 的 `_request_json`，否则面板上模型一栏是空的）。
                try:
                    from admin import request_metrics

                    record = request_metrics.current.get()
                    model_name = _model_of_body(body)
                    if record is not None and model_name:
                        record["requested_model"] = model_name[:120]
                    # 记原始请求体里的 model，用于定位「客户端到底发了什么名字」。
                    # `bytes` 一定要记：`loop_watch` 抓到卡死在 json 解析时，
                    # 只有知道这次 body 有多大才能判断「是不是几 MB 的长对话」。
                    # 前缀模式的 len(body) 只是前缀，真实体积取声明长度。
                    _declared = 0
                    if prefix_only:
                        for _hn, _hv in (scope.get("headers") or []):
                            if _hn.lower() == b"content-length":
                                try:
                                    _declared = int(_hv.decode("latin-1"))
                                except ValueError:
                                    _declared = 0
                                break
                    logger.info("dispatch 收到 | path=%s bytes=%d model=%r body_head=%r",
                                path, (len(body) if not prefix_only else _declared),
                                model_name,
                                (body[:220].decode("utf-8", "replace")
                                 if body else ""))
                    # **请求一开始就在实时面板里出现一行 running**：
                    # 否则一个跑 30 秒的任务，前 28 秒面板什么都看不到。
                    #
                    # 平台名此刻还取不到（选路在下面才做），用**模型名后缀**
                    # 先猜一个：`deepseek-v4.1-flash-trae-cn` -> `trae`。
                    # 猜不到就留空，`record()` 会写正确平台，不影响统计 ——
                    # 之前这里直接取 `scope["state"]["platform"]` 拿到空串，
                    # 全部记成 `unknown`，面板上按平台过滤时看不见。
                    try:
                        from admin import traffic_stats

                        _guess = ""
                        try:
                            from admin.platform import model_suffix as _ms

                            _plat, _, _has = _ms.resolve(str(model_name or ""))
                            _guess = (_plat or "") if _has else ""
                        except Exception:  # noqa: BLE001
                            _guess = ""
                        # Key 展示名与客户端 IP：日志页的实时区要显示
                        # 「谁在用、从哪来」，之前这两列是空的。
                        #
                        # `_key_of()` 走 scope 缓存，**首次调用才查库**。
                        # 有些路径（聚合 /models、非聚合 Key 的预读分支）
                        # 不会提前调用它，于是这里拿到 None —— 表现为
                        # 「有的行有 Key 名、有的行是空的」。
                        # 所以缓存没命中时直接查一次库兜底（结果仍进 scope，
                        # 后续同一请求不会重复查）。
                        _key_label = ""
                        try:
                            _k = _key_of(request)
                            if _k is not None:
                                _key_label = str(getattr(_k, "label", "")
                                                 or getattr(_k, "name", "")
                                                 or "")[:64]
                            else:
                                # 兜底：从 Authorization 头取原始 Key 再查一次
                                _raw = ""
                                try:
                                    for _hk, _hv in (scope.get("headers") or []):
                                        if _hk == b"authorization":
                                            _txt = _hv.decode("latin-1", "replace")
                                            _raw = _txt.split(" ", 1)[-1].strip()
                                            break
                                        if _hk == b"x-api-key":
                                            _raw = _hv.decode("latin-1",
                                                              "replace").strip()
                                            break
                                except Exception:  # noqa: BLE001
                                    _raw = ""
                                if _raw:
                                    from admin.security import get_key_row

                                    _row = await _run_db(get_key_row, _raw)
                                    if _row is not None:
                                        _key_label = str(getattr(_row, "name", "")
                                                         or "")[:64]
                        except Exception:  # noqa: BLE001
                            _key_label = ""
                        _client_ip = ""
                        try:
                            from admin.client_ip import request_ip

                            _client_ip = str(request_ip(request) or "")[:64]
                        except Exception:  # noqa: BLE001
                            _client_ip = ""
                        # **不要在这里再建一条 running 记录**。
                        #
                        # TimingMiddleware 在 dispatch **外层**（`add_middleware`
                        # 是前插，越晚注册越靠外），它已经为这条请求建过 rid 了。
                        # 以前这里无条件 `start()` 又建一条并覆盖
                        # `scope["_wb_traffic_rid"]` —— 外层那条就再也没人收尾，
                        # 永久留在 RUNNING_KEY 里。表现就是面板上堆积一堆
                        # 「已接收 / 选路中」的历史请求，看上去像排队不回收
                        # （实测一次排障里堆了 59 条，最早的是 1 小时前）。
                        #
                        # 现在只复用外层的 rid 补信息（平台猜测 / Key / IP），
                        # 一条请求从头到尾只有一条记录。
                        _rid = scope.get("_wb_traffic_rid")
                        if _rid:
                            traffic_stats.annotate(
                                _rid, platform=_guess or "", model=model_name or "",
                                key_label=_key_label, client_ip=_client_ip)
                        else:
                            # 极少见：没有外层埋点（例如直接调用中间件栈），
                            # 这时才自己建。
                            scope["_wb_traffic_rid"] = traffic_stats.start(
                                _guess, model=model_name or "", path=path,
                                key_label=_key_label, client_ip=_client_ip)
                        # 存进 scope，`request_metrics` 结束时好写进 record()
                        scope["_wb_traffic_key"] = _key_label
                    except Exception:  # noqa: BLE001
                        pass
                except Exception:  # noqa: BLE001
                    pass

        async def _rewrite_model(raw: bytes, mapped: str) -> bytes:
            """按目标平台改写 body 里的 model 名；**前缀模式下原样返回**。

            前缀模式里 `raw` 只有前 `_PEEK_PREFIX_BYTES`，字节级替换会改坏 JSON，
            而且紧接着的 `_replay_receive` 会把完整流换成这段前缀。所以这里
            一个字节都不动：调用点统一写成 `body = await _rewrite_model(...)`，
            前缀模式拿到同一个对象，回放继续走 `more=body_more` 的流式路径。
            """
            if prefix_only or not raw or not mapped:
                return raw
            return await _replace_model_async(raw, mapped)

        # ---- 1.5) `/v1/models` 不走单平台：直接聚合全平台返回 ----
        # 之前它只返回默认平台的模型（17 个），其它平台的模型在客户端
        # 里根本看不到。聚合后带平台后缀（`xxx-workbuddy`），
        # 用户在客户端里挑一个就能固定落点，不需要改 header。
        if path == "/v1/models" and not _explicit_selector(request):
            # **必须先鉴权**：聚合清单是全平台的模型目录，
            # 不加检查等于把整张表公开给任何访问者。
            # 鉴权通过才返回聚合结果；失败一律走回原路径，
            # 让主应用照常给出它自己的 401，错误体保持不变。
            key = _key_of(request)
            if key is not None:
                try:
                    from admin.platform import models_router

                    # Key 开了聚合 -> 只给「同模型一条」的清单，
                    # 落点由网关调度；没开聚合 -> 给全量（带平台后缀），
                    # 让用户自己指定平台。
                    aggregate_only = bool(getattr(key, "aggregate", True))
                    # **分组限制**：绑了分组的 Key 只能看到组内模型。
                    # 不传这个参数就会返回全量 —— 客户端能选、调用时又被
                    # `model_not_in_group` 拦掉，用户完全不知道能用哪些。
                    _gid = int(getattr(key, "group_id", 0) or 0)
                    payload = await _run_db(
                        models_router.build_payload,
                        aggregate_only=aggregate_only, group_id=_gid)
                    # **默认输出严格 OpenAI 形状**：`platform` / `platforms`
                    # 这些扩展字段会让严格解析的客户端（Rust serde / Go struct）
                    # 直接报 `error decoding response body`。
                    # 需要完整信息时加 `?detail=1`（控制台/调试用）。
                    raw_q = request.scope.get("query_string") or b""
                    wants_detail = b"detail=1" in raw_q
                    if not wants_detail:
                        payload = models_router.to_openai_strict(payload)
                    return await JSONResponse(payload)(scope, receive, send)
                except Exception:  # noqa: BLE001 - 聚合失败退回原路径
                    logger.debug("聚合 /v1/models 失败，回退单平台", exc_info=True)

        # 接下来这段（后缀解析 / 平台反查 / 选号）就是用户眼里的「排队」：
        # 先把阶段推到 waiting，面板才不会一直停在「已接收」。
        _mark_waiting(scope)

        # ---- 2) 解析目标平台 ----
        # 模型名自带平台后缀时（`deepseek-v4.1-flash-workbuddy`），
        # 后缀直接决定平台，并且转发前要剥掉 —— 上游只认裸 id。
        suffix_platform, bare_model, has_suffix = "", "", False
        if body:
            raw_model = _model_of_body(body)
            if raw_model:
                from admin.platform import model_suffix

                suffix_platform, bare_model, has_suffix = model_suffix.resolve(raw_model)
                # **可读名还原**：`deepseek-flash-qoder` 的上游 id 是 `dfmodel`。
                # 看到的是可读名，转发前必须换回上游认的 id，否则 400。
                alias_storage, alias_upstream = model_suffix.alias_to_upstream(raw_model)
                if alias_upstream and alias_storage:
                    bare_model = alias_upstream
                    has_suffix = has_suffix or bool(suffix_platform)
                    scope["_wb_requested_model"] = raw_model
                    body = await _rewrite_model(body, bare_model)
                    receive = _replay_receive(body, tail, more=body_more)
                    request = Request(scope, receive)
                elif not has_suffix:
                    # **slug 还原**：`/v1/models` 对外给的是规范 id
                    # （`deepseek-v4-flash`），上游只认自己的写法
                    # （`DeepSeek-V4-Flash`）。这里做一次反查，
                    # 命中就换回上游 id，没命中按原样转发（让上游自己报错）。
                    try:
                        from admin.platform import models_router

                        real = await _run_db(models_router.upstream_of, raw_model)
                        if real and real != raw_model:
                            body = await _rewrite_model(body, real)
                            receive = _replay_receive(body, tail, more=body_more)
                            request = Request(scope, receive)
                            scope["_wb_requested_model"] = raw_model
                    except Exception:  # noqa: BLE001
                        logger.debug("slug 还原失败 model=%s", raw_model, exc_info=True)
                if has_suffix:
                    # 响应里要把**用户请求的那个名字**回显出来，
                    # 否则 `xxx-loomy` 调完只剩 `xxx`，客户端分不清落点。
                    scope["_wb_requested_model"] = raw_model
                    if bare_model != raw_model:
                        body = await _rewrite_model(body, bare_model)
                        receive = _replay_receive(body, tail, more=body_more)
                        request = Request(scope, receive)

        try:
            if suffix_platform:
                platform_id, realm = registry.resolve(suffix_platform)
            else:
                # **必须走线程**：`resolve()` 里有 Key 绑定查询、候选表可用性查询
                # （`_has_account` 会查 accounts），全是同步 DB。直接在这里调用
                # 等于把「拿连接池 + 健康检查 + SQL」压到事件循环线程上 ——
                # DB 一抖就是全站 15~27 秒无响应（2026-12-10 的卡死现场）。
                platform_id, realm = await asyncio.to_thread(resolve, request)
        except PlatformDisabled as exc:
            # 禁用了这个平台：拒绝，而不是偷偷换一个。
            # 静默改道会让用户以为「禁用了它还在跑」，也让排障无从下手。
            return await JSONResponse(
                status_code=403,
                content={"error": {
                    "message": "平台 %s 已被禁用（平台网关里可以重新启用）"
                               % exc.platform,
                    "type": "platform_disabled",
                    "code": "platform_disabled",
                    "platform": exc.platform,
                }})(scope, receive, send)
        except ModelUnknownOnAnyPlatform as exc:
            # 选择阶段就判定「谁都没有这个模型」：给 404，并把
            # 「模型在哪些平台存在」与当时可选平台写进错误体，
            # 免得客户端以为是自己拼错了名字却查不到该用哪个平台。
            logger.info("模型不属于任何平台 | model=%r declared=%s available=%s",
                        exc.model, exc.platforms, exc.available)
            return await JSONResponse(
                status_code=404,
                content=model_not_found_payload(exc))(scope, receive, send)
        except Exception:  # noqa: BLE001
            logger.warning("平台解析失败，回落默认平台", exc_info=True)
            platform_id, realm = registry.DEFAULT_PLATFORM, ""
        if suffix_platform:
            # 禁用集合是 3 秒缓存，但**过期那一拍**要查库；放在循环里就是
            # 每 3 秒一次同步 DB 抖动。同样丢线程。
            _disabled_now = await asyncio.to_thread(_disabled_platforms)
            if _is_disabled(platform_id, _disabled_now):
                return await JSONResponse(
                    status_code=403,
                    content={"error": {
                        "message": "模型名指定的平台 %s 已被禁用" % suffix_platform,
                        "type": "platform_disabled", "code": "platform_disabled",
                        "platform": suffix_platform,
                    }})(scope, receive, send)

        _set_state(scope, platform_id, realm)

        # ---- 2.5) 模型名对到**目标平台自己的**真实 id ----
        #
        # 同一个模型在不同平台的写法不同：
        #     GLM-5.3-Flash   WorkBuddy: glm-5.3-flash | Loomy: GLM-5.3-Flash
        # `/v1/models` 为了跨平台一致，对外统一发小写 slug（可加平台后缀）。
        # 上游只认自己的写法，直接把 slug 转过去就是「模型不存在」400；
        # 而全局的 `upstream_of()` 在**同名冲突**时可能返回别家的拼法。
        # 所以平台定下来之后，按 (platform, model) 收窄还原一次。
        if body:
            try:
                from admin.platform import models_router as _mr

                _spec_mp = registry.get(platform_id)
                _storage_mp = (str(_spec_mp.storage()).lower()
                               if _spec_mp is not None else "")
                _cur_mp = _model_of_body(body)
                if _cur_mp and _storage_mp:
                    _real_mp = await _run_db(
                        _mr.upstream_of_in_platform, _cur_mp, _storage_mp)
                    if _real_mp and _real_mp != _cur_mp:
                        body = await _rewrite_model(body, _real_mp)
                        receive = _replay_receive(body, tail, more=body_more)
                        request = Request(scope, receive)
                        logger.debug("模型名按平台还原 | %s -> %s (%s)",
                                     _cur_mp, _real_mp, _storage_mp)
            except Exception:  # noqa: BLE001 - 还原失败就按原样转发
                logger.debug("平台内模型还原失败 model=%s", _model_of_body(body),
                             exc_info=True)

        # **带平台后缀的请求永远走平台网关**，哪怕它指向默认平台。
        # 理由：后缀是的「我要这个平台的实现」，交给主应用等于
        # 用错实现（主应用没有平台侧的账号池 / 倍率 / 风控）。
        # 过「当前平台只是看账号积分用的，跟对话接口有啥关系」——
        # 这里就把这个耦合切断。
        explicit_platform = bool(suffix_platform)

        # **兜底 1（收敛版）：模型确实不属于「用户想要的平台」时才改道。**
        #
        # 场景：客户端发 `deepseek-flash-qoder`，但后缀解析失败
        # （名字拼错平台、或用了不含后缀的可读名如 `deepseek-flash`），
        # 于是落到当前平台 → 主应用白名单里没有 → 400。
        # 这里反查一次：确实做不了才改道，不让主应用插手。
        #
        # ## 旧实现为什么让「独占 workbuddy 的 Key」全部打到 trae
        #
        # 它用 `platform_of_model()` 判断归属，而那个函数**只取第一条**同名
        # `model_configs`。`deepseek-v4.1-flash` 在 trae(id=9) / workbuddy(57) /
        # loomy(72) 都有登记，第一条是 trae —— 于是每条请求都被改道到 trae：
        # Key 绑定的平台、显式 `X-Platform` 头、平台禁用开关全部被绕过。
        # 实测：独占 workbuddy 的 Key 两天内 trae 785 次 / workbuddy 52 次；
        # trae-cn 已在「平台网关」里禁用，却仍在承载全部流量。
        #
        # 现在改成和「按模型选路」同一套候选判断（有号 + 健康 + 未暂停），
        # 并加三道闸门：
        #   1. 显式 `X-Platform` 头：用户已表态，一个字节都不改；
        #   2. 用户想要的平台（Key 绑定平台，否则默认平台）**能服务**这个模型
        #      -> 不动。这就是「绑了 workbuddy 就该走 workbuddy」；
        #   3. 改道目标必须**没被禁用**且**有网关实现**。
        if not explicit_platform and body and not _explicit_selector(request):
            try:
                _m = _model_of_body(body)
                if _m:
                    _dis0 = await asyncio.to_thread(_disabled_platforms)
                    _key0 = await asyncio.to_thread(_key_of, request)
                    _target = await _run_db(_reroute_target, _m, _key0, _dis0)
                    if _target is not None:
                        platform_id, realm = _target[0], _target[1] or realm
                        explicit_platform = True
                        suffix_platform = platform_id
                        # **改道后换掉 scope 里的 Key 缓存**：目标平台网关
                        # 选号走 `shared.key_row`（读 `_wb_api_key`），换成
                        # platform 已脱空的 `_ReroutedKey`，否则 `scope_accounts`
                        # 的 `Account.platform = Key绑定平台` 会把账号池锁回
                        # 原平台 —— 改道判定成功、执行必然 503。
                        # 独占账号 / 分组 / 额度全部保留（见 _ReroutedKey）。
                        _real_key = _key_of(request)
                        if _real_key is not None and str(
                                getattr(_real_key, "platform", "") or "").strip():
                            scope["_wb_api_key"] = _ReroutedKey(_real_key)
                        logger.info("dispatch 兜底改道 | model=%r -> platform=%r (%s)",
                                    _m, platform_id, _target[2])
            except Exception:  # noqa: BLE001
                logger.debug("兜底改道失败", exc_info=True)
        # 默认平台**本身没有独立网关实现**（它就是主应用），
        # 所以带 `-workbuddy` 后缀时必须回主应用；否则会 503。
        # 注意用 `_spec_with_gateway`：`trae` 这类「存储平台」在注册表里
        # 没有自己的 spec，直接 get 会拿到 None，于是被误判成
        # 「没有独立网关」而回落主应用 —— Trae 的请求会打到 WorkBuddy 上。
        _spec_chk = _spec_with_gateway(platform_id, realm)
        _has_gateway = False
        if _spec_chk is not None and platform_id != registry.DEFAULT_PLATFORM:
            try:
                _mod = _module_of(_spec_chk)
                _has_gateway = getattr(_mod, "dispatch", None) is not None
            except Exception:  # noqa: BLE001
                _has_gateway = False
        if not _has_gateway:
            explicit_platform = False

        # 每次请求都记一条分叉决策：出问题时能直接看出「为什么落到了主应用」。
        logger.info("dispatch 分叉 | raw_model=%r -> platform=%r explicit=%s "
                    "has_gw=%s default=%r suffix_platform=%r",
                    (_model_of_body(body) if body else ""), platform_id,
                    explicit_platform, _has_gateway, registry.DEFAULT_PLATFORM,
                    suffix_platform)

        if platform_id == registry.DEFAULT_PLATFORM and not explicit_platform:
            # **已下线平台的模型名：直接 404，不许漏进主应用。**
            # 没有任何平台认领它、主应用白名单里也没有；漏过去就是拿一个
            # 不存在的模型打真上游（挂起/报错，还白占默认平台额度）。
            if body:
                _retired_model = _model_of_body(body)
                _retired = _retired_platform_of(_retired_model)
                if _retired:
                    logger.info("已下线平台的模型请求被拒 | model=%r platform=%r",
                                _retired_model, _retired)
                    return await JSONResponse(
                        status_code=404,
                        content={"error": {
                            "message": "模型 %s 所属的平台（%s）已下线，请改用其它模型"
                                       % (_retired_model, _retired),
                            "type": "invalid_request_error",
                            "code": "model_not_found",
                        }})(scope, receive, send)
            # 默认平台走主应用。但**聚合名要先映射成它自己的 model_id**：
            # 主应用只认白名单里的 id，`deepseek-flash` 这类聚合名会被
            # 直接 400「模型不存在」。之前只有非默认平台做映射，
            # 于是把调度策略切到「优先级」（WorkBuddy 排第一）后，
            # 所有聚合名请求都挂了 —— 这是必须补上的一步。
            if body:
                try:
                    spec0 = registry.get(platform_id)
                    storage0 = spec0.storage() if spec0 else platform_id
                    model0 = _model_of_body(body)
                    # **sluge 反查优先**：`/v1/models` 给客户端的是规范 slug
                    # （`deepseek-v4.1-flash`），但上游对**大小写敏感** ——
                    # 发 `DeepSeek-V4.1-Flash` 会回 11102
                    # 「model [...] service info not found」，而且这个负缓存
                    # 会把 (账号, 模型) 封 6 小时，所有请求都被挡住。
                    # 先按 slug 反查成上游真实 id，再走原来的映射。
                    fixed0 = model0
                    if model0:
                        try:
                            from admin.platform import models_router
                            real0 = await _run_db(models_router.upstream_of, model0)
                            if real0 and real0 != model0:
                                fixed0 = real0
                        except Exception:  # noqa: BLE001
                            fixed0 = model0
                        if fixed0 != model0:
                            body = await _rewrite_model(body, fixed0)
                            receive = _replay_receive(body, tail, more=body_more)
                            request = Request(scope, receive)
                    mapped0 = _model_id_for(_db(), storage0, fixed0) if fixed0 else ""
                    if mapped0 and mapped0 != model0:
                        body = await _rewrite_model(body, mapped0)
                        receive = _replay_receive(body, tail, more=body_more)
                        request = Request(scope, receive)
                except Exception:  # noqa: BLE001 - 映射失败按原样转发
                    logger.debug("默认平台模型映射失败", exc_info=True)
            # 默认平台也回显落点：不带后缀的请求同样需要知道「这次落在哪」。
            async def _wrapped(message):
                if message.get("type") == "http.response.start":
                    headers = list(message.get("headers") or [])
                    headers.append((b"x-gateway-platform",
                                    str(platform_id).encode()))
                    requested = scope.get("_wb_requested_model")
                    if requested:
                        headers.append((b"x-gateway-model",
                                        str(requested).encode()))
                    message = dict(message)
                    message["headers"] = headers
                await send(message)

            return await self.app(scope, receive, _wrapped)

        spec = _spec_with_gateway(platform_id, realm)
        module = _module_of(spec)
        dispatch = getattr(module, "dispatch", None) if module is not None else None
        if dispatch is None:
            if _retired_platform_of(str(platform_id) + "-") or str(platform_id) in \
                    RETIRED_PLATFORM_PREFIXES.values():
                # 显式点了已下线平台（`X-Platform: doubao`）：给 404 而不是 503，
                # 免得用户以为是暂时故障、反复重试。
                return await JSONResponse(
                    status_code=404,
                    content={"error": {
                        "message": "平台 %s 已下线，请改用其它平台" % platform_id,
                        "type": "invalid_request_error",
                        "code": "platform_retired"}})(scope, receive, send)
            logger.warning("平台 %s 未装配网关实现，请求被拒绝", platform_id)
            return await JSONResponse(
                status_code=503,
                content={"error": {
                    "message": f"平台 {platform_id} 未装配网关实现",
                    "type": "server_error", "code": "platform_unavailable"}})(scope, receive, send)

        explicit = bool(_explicit_selector(request))
        key = _key_of(request)
        bound = bool(str(getattr(key, "platform", "") or "").strip()) if key else False
        auto_route = bool(body) and not explicit and not bound and _aggregate_enabled(key)
        model = _model_of_body(body) if body else ""

        # 显式指定平台（或 Key 绑定平台）时也要做模型名映射：见 _model_for_platform
        # 的注释 —— 不映射时 Loomy/Qoder 会拿默认模型"假装成功"。
        if model and not auto_route and spec is not None:
            try:
                with _db() as db:
                    mapped, error = _model_for_platform(db, spec.storage(), model)
            except Exception:  # noqa: BLE001 - 映射失败就按原样转发
                mapped, error = model, None
            if error is not None:
                logger.info("模型不属于目标平台 model=%s platform=%s", model, platform_id)
                return await JSONResponse(status_code=404,
                                          content={"error": error})(scope, receive, send)
            if mapped != model and not prefix_only:
                body = await _rewrite_model(body, mapped)
                scope["_wb_body"] = body

        # 前缀模式下 `body` 只有前 `_PEEK_PREFIX_BYTES`：**不能**当「可改写的完整
        # body」塞进候选再回放（下游会拿到半截 JSON）。候选 body 留空，让
        # `attempt_request` 用 `request` 自己那条流式 receive。
        candidate_body = body if not prefix_only else b""
        candidates: list[tuple[str, str, bytes]] = [(platform_id, realm, candidate_body)]
        # 只有「按模型自动选路」才允许多平台重试：
        # 用户显式指定平台 / Key 绑定了平台时，换平台等于违背用户意图。
        if auto_route and model:
            try:
                with _db() as db:
                    extra = _candidates_for_model(db, model, key)
            except Exception:  # noqa: BLE001
                extra = []
            seen = {platform_id}
            for pid, target_realm, mapped in extra:
                if pid in seen:
                    continue
                seen.add(pid)
                candidates.append((pid, target_realm, await _rewrite_model(candidate_body, mapped)))
            # 首个候选也按目标平台的 model_id 改写（例如
            # `deepseek-flash` -> Loomy 的 `DeepSeek-V4.1-Flash`）。
            try:
                with _db() as db:
                    mapped = _model_id_for(db, spec.storage(), model) if spec else model
            except Exception:  # noqa: BLE001
                mapped = model
            candidates[0] = (platform_id, realm, await _rewrite_model(candidate_body, mapped))

        last_response = None
        for index, (target, target_realm, target_body) in enumerate(candidates[:3]):
            # 同样走兜底：`trae` 这类存储平台没有自己的 spec，
            # 直接 get 会得到 None -> 被 continue 跳过 -> 最后报 no_platform。
            target_spec = _spec_with_gateway(target, target_realm)
            target_module = _module_of(target_spec)
            target_dispatch = (getattr(target_module, "dispatch", None)
                               if target_module is not None else None)
            if target_dispatch is None:
                continue
            # 回显用 **spec.id**（`trae-cn`）而不是存储名（`trae`）：
            # 面板上看到的是「Trae 国内版」，`x-gateway-platform`
            # 回 `trae` 对不上，排查时会以为落错平台。
            _set_state(scope, (target_spec.id if target_spec else target),
                       target_realm)
            if target_body:
                scope["_wb_body"] = target_body
            attempt_request = Request(scope, _replay_receive(target_body, tail)) if target_body else request
            response = await _run_platform(target_dispatch, attempt_request,
                                            path, target)
            status = int(getattr(response, "status_code", 200) or 200)
            if _is_uncertain(response):
                # 平台内部异常：副作用可能已经发生，**不许**换平台重放。
                # 哪怕状态码是「可重试」的 502，这次也和"平台明确说做不了"不同。
                logger.warning(
                    "平台 %s 内部异常，结果不确定，停止尝试其它候选平台", target)
                return await response(scope, receive, send)
            if status not in _RETRYABLE_STATUS or index == len(candidates) - 1:
                return await response(scope, receive, send)
            last_response = response
            logger.info("平台 %s 返回 %s，尝试下一个候选平台", target, status)

        if last_response is not None:
            return await last_response(scope, receive, send)
        return await JSONResponse(
            status_code=503,
            content={"error": {"message": "没有可用的上游平台",
                               "type": "server_error", "code": "no_platform"}})(scope, receive, send)


def install(app) -> None:
    """把中间件装到 app 上。

    必须在**其它中间件注册之前**调用：Starlette 的 `add_middleware` 是
    前插，先注册者最后被包裹 = 最内层，这样安全头/限流/准入仍然覆盖平台请求。
    """
    app.add_middleware(PlatformDispatchMiddleware)
