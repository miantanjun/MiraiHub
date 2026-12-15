"""总览聚合接口：`/api/overview`。

## 为什么单独一个接口

首页要把「积分 / 用量 / 额度 / 缓存命中 / 账号监测 / 风控告警」一次画出来。
如果前端分别去拉 `/api/accounts` + `/api/stats/usage` + `/api/credits/expiry`
+ `/api/sentinel/status` + `/api/models/configs`，就是 5 次串行请求、
5 份重复的全表扫描，而且**口径还可能不一致**（各自算各自的时间窗）。

因此这里在服务端一次性算完，返回一个扁平结构。所有聚合都在 SQL 侧完成，
不把明细拉进 Python。

## 口径约定（和既有面板保持一致，不另立一套）

* 「今日」= 本地时区当天 0 点起（与 `usage_logs.created_at` 的 UTC 存储换算）；
* 积分/额度只统计 `status='active'` 的账号（与 `/api/accounts` 一致）；
* 用量只统计成功请求的 token（`error_kind` 为空或 success），
  请求次数则统计全部（含失败）—— 与 `/api/stats/usage` 同口径；
* 缓存命中率的分母只算「有缓存统计之后」的输入 token，否则历史数据会
  永久拉低命中率（upstream 早期不回传 cached_tokens）。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import and_, case, func
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.models import Account, ApiKey, ModelConfig, UsageLog
from admin.platform import registry
from admin.platform import scope as platform_scope
from admin.security import require_admin

logger = logging.getLogger("admin.overview")

router = APIRouter(prefix="/api/overview", tags=["overview"])

#: 视为「成功」的 error_kind（与 routers/stats.py 保持一致）
_OK_KINDS = ("", "success")

#: 本地时区偏移（小时）。usage_logs.created_at 存 UTC。
#: 仅作兼容保留；实际切日统一走 `rollup.local_day_start()`（环境变量
#: ADMIN_STATS_TZ_OFFSET_HOURS，默认 8），与看板 `window=day`、模型限额同一来源（N5）。
_LOCAL_OFFSET = 8


def _day_start(days_back: int = 0) -> datetime:
    """本地时区「今天 0 点」对应的 UTC 时间（naive，与库里的值可直接比较）。"""
    from admin import rollup as rollup_mod

    return rollup_mod.local_day_start(days_back)


def _usage_scope(db: Session, platform: str, realm: str):
    """概览用量的平台条件（与 `/api/stats/usage`、`/api/logs` 同一口径，N5 / P1-8）。

    返回 `None`（不过滤）、`[]`（必然为空）或一个 SQL 条件：
      * 不带区：`platform 列 ∈ {落库名, 对外 id}` **并上** `account_id ∈ 该平台账号`
        —— 原来只按 account_id，无号 503 / 准入拒绝这类 `account_id=0` 的失败
        请求在概览里统统看不到，和日志页对不上；
      * 带区：该区账号 + platform 列恰好写着该区对外 id 的行（落库名是两区合计，
        并进来区筛选就失效）。
    """
    if not platform:
        return None
    from sqlalchemy import or_

    specs = [spec for spec in registry.all_platforms(enabled_only=False)
             if str(spec.storage() or "").lower() == platform]
    ids = platform_scope.account_ids(db, platform, realm) or []
    if realm:
        values = {str(spec.id).lower() for spec in specs
                  if (spec.realm or "") == realm and str(spec.id).lower() != platform}
    else:
        values = {platform} | {str(spec.id).lower() for spec in specs}
    clauses = []
    if values:
        clauses.append(UsageLog.platform.in_(sorted(values)))
    if ids:
        clauses.append(UsageLog.account_id.in_(ids))
    if not clauses:
        return []
    return or_(*clauses)


def _scoped(query, scope_ids):
    """把 `scope_ids`（None / 账号 id 列表 / SQL 条件）套到用量查询上。

    返回 `(query, empty)`；`empty=True` 表示必然没有结果，调用方直接给空值。
    """
    if scope_ids is None:
        return query, False
    if isinstance(scope_ids, (list, tuple, set)):
        if not scope_ids:
            return query, True
        return query.filter(UsageLog.account_id.in_(list(scope_ids))), False
    return query.filter(scope_ids), False


def _window(db: Session, since: datetime, scope_ids=None) -> dict:
    """一段时间的用量聚合（一次 SQL 出全部数字）。"""
    ok = func.coalesce(UsageLog.error_kind, "").in_(_OK_KINDS)
    query = db.query(
        func.count(UsageLog.id),
        func.coalesce(func.sum(case((ok, 1), else_=0)), 0),
        func.coalesce(func.sum(case((ok, UsageLog.prompt_tokens), else_=0)), 0),
        func.coalesce(func.sum(case((ok, UsageLog.completion_tokens), else_=0)), 0),
        func.coalesce(func.sum(case((ok, UsageLog.total_tokens), else_=0)), 0),
        func.coalesce(func.sum(case((ok, UsageLog.cached_tokens), else_=0)), 0),
        func.coalesce(func.sum(case((ok, UsageLog.credits), else_=0)), 0),
    ).filter(UsageLog.created_at >= since)
    query, empty = _scoped(query, scope_ids)
    if empty:
        return {"requests": 0, "ok_requests": 0, "prompt_tokens": 0,
                "completion_tokens": 0, "total_tokens": 0,
                "cached_tokens": 0, "credits": 0.0}
    row = query.one()
    return {
        "requests": int(row[0] or 0),
        "ok_requests": int(row[1] or 0),
        "prompt_tokens": int(row[2] or 0),
        "completion_tokens": int(row[3] or 0),
        "total_tokens": int(row[4] or 0),
        "cached_tokens": int(row[5] or 0),
        "credits": float(row[6] or 0),
    }


def _cache_hit(db: Session, since: datetime, scope_ids=None) -> dict:
    """缓存命中率。

    分母只算**有缓存统计之后**的输入 token：早期上游不回传 cached_tokens，
    那些行会把命中率永久拉低（实测能差出几十个百分点）。
    因此单独取最早一条 `cached_tokens > 0` 的时间作为统计起点。

    除总命中率外还给出两样东西，都是缓存卡里“看着空”缺的那部分：

      * `miss_tokens` —— 未命中的输入 token（prompt - cached）。
        只给命中率不给绝对量，用户无法判断“99% 到底省了多少”；
      * `by_platform` —— 按平台拆开的命中率。
        命中率是按平台差异极大的一项（各家 prompt 复用策略不同），
        混成一个总数字时，一个平台拖后腿会被总量盖住。
    """
    first_cached = _first_cached_at(db)
    start = since
    note = ""
    if first_cached and first_cached > since:
        start = first_cached
        note = "自 %s 起（此前的上游响应不含缓存字段）" % first_cached.strftime("%Y-%m-%d")
    row = db.query(
        func.coalesce(func.sum(UsageLog.prompt_tokens), 0),
        func.coalesce(func.sum(UsageLog.cached_tokens), 0),
        func.count(UsageLog.id),
    ).filter(UsageLog.created_at >= start,
             func.coalesce(UsageLog.error_kind, "").in_(_OK_KINDS))
    row, empty = _scoped(row, scope_ids)
    if empty:
        return {"cached_tokens": 0, "prompt_tokens": 0, "miss_tokens": 0,
                "rate": None, "samples": 0,
                "note": "当前平台没有流量", "by_platform": []}
    prompt, cached, samples = row.one()
    prompt = int(prompt or 0)
    cached = int(cached or 0)
    return {
        "cached_tokens": cached,
        "prompt_tokens": prompt,
        # 未命中 = 输入 - 命中。负数只可能是脏数据，钳到 0。
        "miss_tokens": max(0, prompt - cached),
        # 分母是输入 token；没有样本时给 None 而不是 0（0% 会被读成「测过且为零」）
        "rate": (cached / prompt) if prompt else None,
        "samples": int(samples or 0),
        "note": note,
        "by_platform": _cache_hit_by_platform(db, start, scope_ids),
    }


#: 平台 id → 展示名。这里不查库也不加载平台插件：
#: 缓存卡只是「哪个平台拖了后腿」的速览，标签不准不影响结论；
#: 走 registry 拿不到时（`trae` 这种已拆区的落库值）用这张静态表兜底。
_PLATFORM_LABELS = {
    "workbuddy": "WorkBuddy",
    "trae": "Trae",
    "qoder": "Qoder",
    "loomy": "Loomy",
    "raccoon": "小浣熊",
    "codearts": "CodeArts",
    "mobileclaw": "移动云 MobileClaw",
}


def _platform_label_of(pid: str) -> str:
    key = str(pid or "").strip().lower()
    if not key:
        return "未标注平台"
    try:
        spec = registry.get(key)
        if spec is not None and spec.label:
            return spec.label
    except Exception:  # noqa: BLE001 - 注册表不可用就退回静态表
        pass
    return _PLATFORM_LABELS.get(key, key)


def _cache_hit_by_platform(db: Session, since: datetime, scope_ids=None,
                           limit: int = 6) -> list[dict]:
    """按平台的缓存命中率（按输入 token 降序，最多 `limit` 条）。

    `usage_logs.platform` 是写入时填的落库平台；历史行可能为空 ——
    空值单独归成「未标注平台」，**不要**为了补它去 join 账号表：
    那是 20 万行的额外关联，而这条信息只是给缓存卡做分布参考。
    """
    ok = func.coalesce(UsageLog.error_kind, "").in_(_OK_KINDS)
    query = db.query(
        UsageLog.platform,
        func.coalesce(func.sum(UsageLog.prompt_tokens), 0),
        func.coalesce(func.sum(UsageLog.cached_tokens), 0),
        func.count(UsageLog.id),
    ).filter(UsageLog.created_at >= since, ok)
    query, empty = _scoped(query, scope_ids)
    if empty:
        return []
    try:
        rows = query.group_by(UsageLog.platform).all()
    except Exception:  # noqa: BLE001 - 分组失败不该让整张卡空白
        logger.debug("按平台统计缓存命中率失败", exc_info=True)
        return []
    items = []
    for pid, prompt, cached, samples in rows:
        prompt = int(prompt or 0)
        cached = int(cached or 0)
        if prompt <= 0:
            continue
        items.append({
            "platform": str(pid or ""),
            "label": _platform_label_of(pid),
            "prompt_tokens": prompt,
            "cached_tokens": cached,
            "miss_tokens": max(0, prompt - cached),
            "rate": cached / prompt if prompt else None,
            "samples": int(samples or 0),
        })
    items.sort(key=lambda item: -item["prompt_tokens"])
    return items[:limit]


#: 「最早一条带缓存命中的记录」的记忆值。
#:
#: 它是**历史常量**（一旦出现就不会再往前），但原实现每算一次命中率就
#: `SELECT MIN(created_at) WHERE cached_tokens > 0` 扫一遍 42 万行
#: ——线上实测 104ms，而且一屏概览要算两三个窗口，白烧 300ms。
_FIRST_CACHED = {"at": 0.0, "value": None}
_FIRST_CACHED_TTL = 600.0
_FIRST_CACHED_LOCK = threading.Lock()


def _first_cached_at(db: Session):
    """带缓存命中的最早记录时间（进程内记忆 10 分钟）。"""
    now = time.time()
    with _FIRST_CACHED_LOCK:
        cached = _FIRST_CACHED
        if cached["at"] and now - cached["at"] < _FIRST_CACHED_TTL:
            return cached["value"]
    try:
        value = db.query(func.min(UsageLog.created_at)).filter(
            UsageLog.cached_tokens > 0).scalar()
    except Exception:  # noqa: BLE001 - 取不到就退回「不裁剪窗口」
        return None
    with _FIRST_CACHED_LOCK:
        _FIRST_CACHED["at"] = now
        _FIRST_CACHED["value"] = value
    return value


#: 「本月累计」的进程内缓存（60 秒）。
#:
#: 它只是 `average_credits`（户均消耗）的来源，变化极慢，却是 7 天/30 天
#: 口径里最贵的一次扫描（线上 29 天 = 371ms）。按 60 秒缓存后，
#: 同一个平台下的连续请求不再重复付这笔钱。
_MONTH_CACHE: dict[str, tuple[float, dict]] = {}
_MONTH_TTL = 60.0
_MONTH_LOCK = threading.Lock()


def _cached_month(db: Session, month_start: datetime, scope_ids=None,
                  platform: str = "", realm: str = "") -> dict:
    """本月累计（带 60 秒缓存）。算失败不影响主流程，退回直算。"""
    key = "%s|%s|%s" % (month_start.isoformat(), platform or "", realm or "")
    now = time.time()
    with _MONTH_LOCK:
        hit = _MONTH_CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    try:
        value = _window(db, month_start, scope_ids)
    except Exception:  # noqa: BLE001
        raise
    with _MONTH_LOCK:
        for stale in [k for k, (exp, _v) in _MONTH_CACHE.items() if exp < now]:
            _MONTH_CACHE.pop(stale, None)
        _MONTH_CACHE[key] = (now + _MONTH_TTL, value)
    return value


def _account_monitor(db: Session, scope_ids=None, platform: str = "") -> dict:
    """账号监测：按状态分桶，给出「谁正处于什么阶段」。

    分桶顺序即用户关心的优先级：异常 → 冷却 → 额度耗尽 → 活跃。
    一次查询拿到全部账号的这些字段，不做 N+1。

    **与风控哨兵联动**：`colling` 的账号会带上哨兵在最近窗口里记录到的
    业务码（11140 / 403 …）和信号次数 —— 用户要的就是「这个号为什么在冷、
    上游到底回了什么」。哨兵是 Redis 里的短命数据，读不到就降级为空，
    绝不让监测面板因此打不开。
    """
    now = datetime.utcnow()
    query = db.query(Account.id, Account.name, Account.platform, Account.domain,
                     Account.status, Account.cool_until, Account.cool_kind,
                     Account.breaker_until, Account.balance_remain,
                     Account.last_err_msg, Account.last_err_at)
    if scope_ids is not None and not scope_ids:
        return {"active": 0, "cooling": 0, "breaker": 0, "disabled": 0,
                "no_balance": 0, "total": 0, "items": []}
    if scope_ids:
        query = query.filter(Account.id.in_(scope_ids))
    rows = query.all()

    # 哨兵信号（按账号聚合）。只覆盖有信号的号，通常是个位数量。
    #
    # 两个坑（2026-11-24 修）：
    #   * `sentinel.by_account()` 返回的是 `{account_id: item}` 字典，原来按列表
    #     遍历拿到的是 int 键，`item.get` 抛 AttributeError 被吞掉 —— 监测面板
    #     上的哨兵业务码**从来没显示过**；
    #   * 哨兵事件按**对外 id** 记（`trae-cn` / `qoder-intl`），这里拿到的是落库名
    #     （`trae`），要展开成该落库名下的每个对外 id 分别查。
    signal_map: dict[int, dict] = {}
    try:
        from admin import sentinel

        targets = [""]
        if platform:
            targets = sorted({str(spec.id).lower()
                              for spec in registry.all_platforms(enabled_only=False)
                              if str(spec.storage() or "").lower() == platform}
                             | {platform})
        for target in targets:
            found = sentinel.by_account(target) or {}
            values = found.values() if isinstance(found, dict) else found
            for item in values:
                if isinstance(item, dict):
                    signal_map.setdefault(int(item.get("account_id") or 0), item)
    except Exception:  # noqa: BLE001 - 哨兵不可用不影响监测
        signal_map = {}

    buckets = {"active": 0, "cooling": 0, "breaker": 0, "disabled": 0, "no_balance": 0}
    items = []
    for (acc_id, name, platform, domain, status, cool_until, cool_kind,
         breaker_until, balance, last_err, last_err_at) in rows:
        if status != "active":
            state, label = "disabled", "已禁用"
        elif breaker_until and breaker_until > now:
            state, label = "breaker", "熔断中"
        elif cool_until and cool_until > now:
            state, label = "cooling", cool_kind or "冷却中"
        # ⚠️ 只有**明确的 0** 才算额度耗尽。
        # `balance_remain` 是 Integer，负数（-1）是「余额未知」的哨兵值 ——
        # 星驰这类没有余额接口的平台恒填 UNKNOWN_BALANCE=-1
        # （见 xingchi/services/accounts.py:31）。原来写 `(balance or 0) <= 0`
        # 会把它当 0：2026-12-07 实测星驰 4 个真实余额 1141 的号被标成
        # 「额度耗尽」，概览红了一片，而它们一直在正常出流量。
        # `None` 同理视为未知，不判耗尽。
        elif balance is not None and balance == 0:
            state, label = "no_balance", "额度耗尽"
        else:
            state, label = "active", "活跃"
        buckets[state] = buckets.get(state, 0) + 1
        signal = signal_map.get(int(acc_id or 0)) or {}
        items.append({
            "id": acc_id,
            "name": name or "",
            "platform": platform or registry.DEFAULT_PLATFORM,
            "domain": domain or "",
            "state": state,
            "label": label,
            "balance": int(balance or 0),
            "until": (breaker_until or cool_until).isoformat() + "Z"
            if ((breaker_until and breaker_until > now)
                or (cool_until and cool_until > now)) and (breaker_until or cool_until) else None,
            # 距离自动恢复还有多少秒（前端直接显示「xx 分钟后自动重试」）
            "cool_remaining": (
                int(((breaker_until or cool_until) - now).total_seconds())
                if ((breaker_until and breaker_until > now)
                    or (cool_until and cool_until > now)) else 0),
            "last_error": (last_err or "")[:120],
            "last_error_at": last_err_at.isoformat() + "Z" if last_err_at else None,
            # 哨兵记录到的真实业务码与次数（有就是有，没有就是空）
            "signal_code": signal.get("code") or "",
            "signal_count": int(signal.get("count") or 0),
            "signal_label": signal.get("label") or "",
            "signal_last_at": signal.get("last_ts") or None,
        })
    # 异常优先展示：出问题的号要排在最前面
    order = {"breaker": 0, "disabled": 1, "cooling": 2, "no_balance": 3, "active": 4}
    items.sort(key=lambda item: (order.get(item["state"], 9), item["id"]))
    buckets["total"] = len(rows)
    buckets["items"] = items[:60]
    return buckets


#: 概览结果缓存。
#:
#: ## 为什么要它
#:
#: 控制台会同时打 overview + platforms + sentinel，切页、点刷新、
#: 多开标签页都会重复请求同一个 overview。这些聚合本身不便宜
#: （线上 42 万行时单次约 1.4s），重复算纯属浪费。
#:
#: TTL 给 **3 秒**：短到用户点「刷新」时视觉上仍是新的
#: （概览本来就是「趋势看板」，不是逐笔账），
#: 又长到足以吃掉同一页面里连续几次请求。
#:
#: 只缓存**成功**结果；算失败不写缓存，避免把一次抖动钉死 3 秒。
#:
#: 2026-11-07 起实现收敛到 admin/stats_cache.py（L1 内存 + L2 Redis +
#: 单飞）—— 此前并发同 key 的首次请求会各自把 1.4s 的聚合各跑一遍。
_OVERVIEW_TTL = 3.0


def _ttl_for(days: int) -> float:
    """按窗口给 TTL：窗口越大、数据变化越慢，缓存留得越久。

    今日数据每秒都在变，3 秒已经够吃掉「切页/刷新/多标签」的重复请求；
    7 天 / 30 天是趋势口径，20~45 秒内的重复请求完全没必要重算
    （那是 20 万行的全量聚合）。前端有骨架屏，用户看到的是「秒开」。
    """
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = 1
    if days <= 1:
        return 3.0
    if days <= 7:
        return 20.0
    return 45.0


def _cache_key(days: int, platform: str, realm: str, section: str = "all") -> str:
    return "%s|%d|%s|%s" % (section, int(days), platform or "", realm or "")


def _shared_key(key: str) -> tuple:
    from admin.stats_cache import cache_key
    return cache_key("overview", (key,))


def _cache_get(key: str) -> dict | None:
    from admin.stats_cache import cache_get
    hit = cache_get(_shared_key(key))
    return dict(hit) if isinstance(hit, dict) else hit


def _cache_put(key: str, payload: dict, ttl: float | None = None) -> None:
    from admin.stats_cache import cache_put
    cache_put(_shared_key(key), payload, _OVERVIEW_TTL if ttl is None else ttl)


@router.get("")
def overview(days: int = Query(default=1, ge=1, le=30),
             sections: str = Query(default="all"),
             request: Request = None,
             _: bool = Depends(require_admin),
             db: Session = Depends(get_db)):
    """首页总览：一次返回所有需要的聚合。

    平台作用域：控制台带 `X-Platform` 时只统计该平台（与其它面板一致）；
    不带则统计全部（老脚本 / curl 行为不变）。

    ## `sections=usage`：只算「区间相关」的那部分

    用量卡上的「今日 / 7 天 / 30 天」是**局部**切换：它只改变「用量」与
    「缓存命中率」两张卡的数字，左侧「剩余额度」、右侧「账号监测」「平台状态」
    跟区间毫无关系。可原来切一下 tab 就要重算整份概览（额度 2 条 SQL +
    今日/窗口/本月 3 次扫描 + 缓存命中 + 账号监测 + 模型/Key 计数），
    前端还把左侧卡片一起盖上骨架、重新滚一遍数字 —— 观感就是「整页重新加载」。

    现在 `sections=usage` 只算 `window` + `cache` 两段（2 次聚合），
    其余一概不碰；前端据此只更新那两张卡。

    ## 为什么原来要等 10 多秒

    这个接口串行跑了 **5 个全表/大范围聚合**（今日、窗口、30 天、
    缓存命中率、账号监测），每个都要扫一遍 `usage_logs`。
    数据量一上来（几万行）总耗时就是 5×单次，前端只能干等 ——
    用户看到的是「概览一片空白，等十几秒才出来」。

    另外默认统计范围改成**今日**（前端 `_ovDays = 1`）：
    30 天窗口要扫 22 万行，而用户打开概览多数只想看「今天怎么样」。

    现在加了一层**短 TTL 进程内缓存**：控制台会同时请求 overview +
    platforms + sentinel，切页/刷新/多标签页会重复打同一个接口，
    缓存能把这部分直接吃掉；真正的首屏仍然只算一次。
    """
    platform, realm = platform_scope.from_request(request)
    usage_only = str(sections or "").strip().lower() == "usage"

    # 命中缓存直接返回 —— 短 TTL 内的重复请求不打数据库。
    # 只切区间时优先复用**整份**缓存里的那两段（它包含更全的字段）。
    _ck = _cache_key(days, platform, realm, "usage" if usage_only else "all")
    _hit = _cache_get(_ck)
    if _hit is not None:
        return _hit
    if usage_only:
        _full = _cache_get(_cache_key(days, platform, realm, "all"))
        if _full is not None:
            return _usage_section(_full)

    # 用量口径与 stats/logs 统一（platform 列 ∪ 账号归属）；账号类聚合仍按账号表。
    scope_ids = _usage_scope(db, platform, realm)

    today_start = _day_start(0)
    month_start = _day_start(29)
    window_start = _day_start(days - 1)

    # ---- 区间相关的两段：局部刷新只要这两段 ----
    window = _window(db, window_start, scope_ids) if window_start != today_start \
        else _window(db, today_start, scope_ids)
    cache_hit = _cache_hit(db, window_start, scope_ids)
    if usage_only:
        payload = {
            "platform": platform,
            "realm": realm,
            "platform_label": platform_scope.label(platform, realm),
            "window": dict(window, days=days),
            "cache": cache_hit,
            "sections": "usage",
            "windows": _windows_meta(today_start, window_start, month_start, days),
            "scopes": _scopes_meta(platform),
            "now": datetime.utcnow().isoformat() + "Z",
        }
        _cache_put(_ck, payload, _ttl_for(days))
        return payload

    # ---- 额度（只算 active）----
    # `balance_remain < 0` 是「余额未知」的哨兵值（星驰等无余额接口的平台填 -1），
    # 直接 SUM 会把它当真实负数减掉，把汇总余额压低。这里只累计 >= 0 的部分。
    known_remain = case((Account.balance_remain >= 0, Account.balance_remain), else_=0)
    known_total = case((Account.balance_total >= 0, Account.balance_total), else_=0)
    acc_query = db.query(
        func.count(Account.id),
        func.coalesce(func.sum(known_remain), 0),
        func.coalesce(func.sum(known_total), 0),
    ).filter(Account.status == "active")
    acc_query = platform_scope.filter_accounts(acc_query, db, platform, realm)
    total_accounts, balance_remain, balance_total = acc_query.one()

    # 已禁用账号那部分余额：透明展示，但不计入「可用」
    disabled_query = db.query(func.coalesce(func.sum(known_remain), 0)).filter(
        Account.status != "active")
    disabled_query = platform_scope.filter_accounts(disabled_query, db, platform, realm)
    disabled_balance = int(disabled_query.scalar() or 0)

    # ---- 三个时间窗口 + 缓存命中率 + 账号监测：**串行执行** ----
    #
    # ## 为什么不用线程池并发（曾经用过，实测更慢，已回退）
    #
    # 本地 SQLite 上并发看起来能省 13%；但**线上是 MySQL + 有限连接池**，
    # 并发立刻暴露两个问题：
    #
    #   1. 每个线程各开一个 Session，等于同一时刻占掉 5 条连接。
    #      线上还有网关请求在跑，池子被占满后**所有查询一起排队**，
    #      实测「7 天」从 1.4s 恶化到 13.8s（慢了 10 倍）。
    #   2. MySQL 是按连接串行处理同一张表的扫描的，五个并发 scan
    #      并不会真的并行，只是把排队从「进程内」挪到了「数据库端」。
    #
    # 关键数据：线上单条 `COUNT(*) WHERE created_at >= ?`
    #   今日 17ms / 7 天 45ms / 30 天 107ms。
    #   串行跑完这 5 段 ≈ 230ms —— 完全够快，根本不需要并发。
    #
    # 结论：**这里的瓶颈从来不是「没并行」，而是「扫了太多行」**。
    # 真正的解法是「别重复扫」+ 结果短缓存，实测下来三招最有效：
    #
    #   1. **30 天口径下 `window` 与 `month` 是同一个区间**（都是 _day_start(29)），
    #      原来算了整整两遍 —— 线上实测白烧 371ms；
    #   2. 「最早一条带缓存的记录」是历史常量，不再每次扫 42 万行（省 ~100ms/次）；
    #   3. 本月累计（amount_credits 的来源）单独按 60s 缓存 —— 它变化极慢，
    #      却占着 7 天/30 天口径里最大的一笔扫描（371ms）。
    #
    # 反面教材（实测过、不要回去）：把三个窗口用 CASE 合成一次扫描，
    # MySQL 上是 **1335ms**，比分开查的 494ms 还慢一倍 —— 因为小窗口本来
    # 只扫几千行，合成后每行都要过 18 个聚合表达式。
    # 「今日」口径下 window 与 today 是同一个区间：直接复用，不再扫第二遍（R1 6.4）。
    today = dict(window) if window_start == today_start else _window(db, today_start, scope_ids)
    # `window` / `cache_hit` 已经在上面算过（局部刷新共用同一段）；
    # 命中缓存时 `window` 是从缓存里取的 dict，这里补一次 days 字段。
    window = dict(window, days=days)
    if window_start == month_start:
        # 30 天口径：两个窗口完全重合，绝不能算两遍
        month = dict(window)
    else:
        month = _cached_month(db, month_start, scope_ids,
                              platform=platform, realm=realm)
    # 账号监测按**账号表**收窄：这里要的是账号 id 列表，不是用量条件
    monitor = _account_monitor(db, platform_scope.account_ids(db, platform, realm), platform)
    # ---- 模型 / Key 计数 ----
    model_query = db.query(func.count(ModelConfig.id)).filter(ModelConfig.enabled == 1)
    if platform:
        model_query = model_query.filter(
            ModelConfig.platform == (registry.get(platform).storage()
                                     if registry.get(platform) else platform))
    enabled_models = int(model_query.scalar() or 0)

    total_keys = int(db.query(func.count(ApiKey.id)).filter(
        ApiKey.status == "active").scalar() or 0)

    payload = {
        "platform": platform,
        "realm": realm,
        "platform_label": platform_scope.label(platform, realm),
        "accounts": {
            "total": int(total_accounts or 0),
            "balance_remain": int(balance_remain or 0),
            "balance_total": int(balance_total or 0),
            "disabled_balance": disabled_balance,
            # 已用比例：进度条用；总额为 0 时给 None（避免除零与「0%」误导）
            "used_ratio": (1 - (int(balance_remain or 0) / int(balance_total))
                           if int(balance_total or 0) > 0 else None),
        },
        "models": enabled_models,
        "keys": total_keys,
        "today": today,
        "window": dict(window, days=days),
        "month": month,
        # 户均：本月消耗 / active 账号数（无账号时为 None）
        "average_credits": (month["credits"] / int(total_accounts)
                            if int(total_accounts or 0) > 0 else None),
        "cache": cache_hit,
        "monitor": monitor,
        "sections": "all",
        "windows": _windows_meta(today_start, window_start, month_start, days),
        "scopes": _scopes_meta(platform),
        "now": datetime.utcnow().isoformat() + "Z",
    }
    _cache_put(_ck, payload, _ttl_for(days))
    return payload


def _iso(value: datetime) -> str:
    return value.isoformat() + "Z"


def _windows_meta(today_start: datetime, window_start: datetime,
                  month_start: datetime, days: int) -> dict:
    """显式写出概览每段数字的时间窗（N5：一个页面三种口径，前端要能标注）。

    全部是**服务器配置时区的自然日**（默认 Asia/Shanghai 00:00 起，见
    `rollup.local_offset()`），与 `/api/stats/dashboard?window=day` 同口径；
    `start` 是对应的 UTC 时刻。
    """
    from admin import rollup as rollup_mod

    return {
        "kind": "natural_day",
        "tz": rollup_mod.local_tz_name(),
        "tz_offset_minutes": int(rollup_mod.local_offset().total_seconds() // 60),
        "today": {"start": _iso(today_start), "days": 1},
        "window": {"start": _iso(window_start), "days": int(days)},
        "month": {"start": _iso(month_start), "days": 30},
        "dashboard_hint": "/api/stats/dashboard?days=%d&window=day" % int(days),
    }


def _scopes_meta(platform: str) -> dict:
    """每块数据的作用域：`platform` = 跟随 X-Platform；`gateway` = 全网关（N5）。

    前端 `platformScoped` 以这里为准：`keys` 是全局计数，流量带
    （`/api/stats/dashboard`）与哨兵（`/api/sentinel/*`）也是全网关口径。
    """
    scoped = "platform" if platform else "gateway"
    return {
        "accounts": scoped, "usage": scoped, "cache": scoped, "monitor": scoped,
        "models": scoped, "keys": "gateway",
        "traffic": "gateway", "sentinel": "gateway",
    }


def _usage_section(full: dict) -> dict:
    """从整份概览里切出「只切区间会变」的那两段。

    用于「整份缓存还在、但这次只要区间数据」的场景 —— 比重新算一遍便宜得多，
    而且保证局部刷新与整页刷新拿到的是**同一份数字**（不会因为两次查询
    中间有新记录而出现「左卡和右卡对不上」）。
    """
    return {
        "platform": full.get("platform", ""),
        "realm": full.get("realm", ""),
        "platform_label": full.get("platform_label", ""),
        "window": full.get("window") or {},
        "cache": full.get("cache") or {},
        "windows": full.get("windows") or {},
        "scopes": full.get("scopes") or {},
        "sections": "usage",
        "now": full.get("now") or datetime.utcnow().isoformat() + "Z",
    }