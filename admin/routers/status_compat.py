"""`GET /status` —— WorkDaddy 外壳契约（号池快照）。

## 为什么这个文件存在

daemon 的 `GET /api/gateway/pool`（`scripts/daemon.js:17158`）走
`gatewayFetchJson('/status')`，把返回交给 `gatewayPoolSnapshot()`
（`scripts/daemon.js:13424`）映射成面板上的号池卡片。

MiraiHub 上游**没有**这个端点 —— 它只有 `/api/accounts`（JWT + CSRF 双鉴权）。
所以切流之后，WorkDaddy 面板的号池会直接空白，这是 S2 的硬阻塞项。

这里按 Go 侧 `/status` 的**字段口径原样实现**（口径来源：
`vendor/wb2api-go/internal/server/handler.go` 的 `handleStatus` 与
`internal/server/status.go` 的 `StatusView`），字段名一个都不能改。

## 鉴权口径

daemon 送的是 `Authorization: Bearer <dataDir>/gateway/.api_key`
（见 `gatewayFetchJson`），**与 MiraiHub 自己的 `sk-` API Key 是两套东西**。

因此在 `ADMIN_WB_GATEWAY_KEY_FILE` 指向的文件存在时，严格比对那串 key；
文件不存在（纯净开发环境）时退化为「只允许 loopback」，因为本服务本来就
只绑 `127.0.0.1`，而这个端点只吐聚合后的号池数字，不含任何凭证。
"""

from __future__ import annotations

import hmac
import os
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.models import Account
from admin.platform import registry
from admin.pool import POOL

router = APIRouter(tags=["status"])

#: 与 Go 侧同一份到期字段。任一未到期即「不在可选状态」。
_BLOCKING_UNTIL_FIELDS = ("cool_until", "breaker_until", "degrade_until")

#: daemon 侧的 key 文件。默认取 WorkDaddy 的标准数据目录；
#: 换机器/换安装位置时用 `ADMIN_WB_GATEWAY_KEY_FILE` 覆盖。
_DEFAULT_KEY_FILE = Path(
    os.getenv("APPDATA") or Path.home() / "AppData" / "Roaming"
) / "WorkDaddy" / "gateway" / ".api_key"


def _key_file() -> Path:
    override = os.getenv("ADMIN_WB_GATEWAY_KEY_FILE", "").strip()
    return Path(override) if override else _DEFAULT_KEY_FILE


def _is_loopback(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    return host in ("127.0.0.1", "::1", "localhost")


def _authorized(request: Request) -> bool:
    """校验 Bearer。文件存在时必须精确匹配；不存在时只放行本机。"""
    header = request.headers.get("authorization", "") or ""
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    try:
        expected = _key_file().read_text(encoding="utf-8").strip()
    except OSError:
        expected = ""
    if expected:
        return bool(token) and hmac.compare_digest(token, expected)
    return _is_loopback(request)


def _realm_of(acc: Account) -> str:
    """与 `healthz.py` 同一口径（对齐 Go 的 `isGlobalDomain`）。"""
    domain = (getattr(acc, "domain", "") or "").strip().lower()
    if not domain:
        return "cn"
    if "codebuddy.cn" in domain or "workbuddy.cn" in domain or domain.endswith(".cn"):
        return "cn"
    return "global"


def _latest_block(acc: Account) -> datetime | None:
    vals = [getattr(acc, f) for f in _BLOCKING_UNTIL_FIELDS]
    vals = [v for v in vals if v is not None]
    return max(vals) if vals else None


def _iso(value) -> str:
    return value.isoformat() + "Z" if isinstance(value, datetime) else ""


def _iso_any(value) -> str:
    """原生 SQL 取回的 `created_at` 是字符串（SQLAlchemy 不知道列类型），
    而 ORM 取回的是 `datetime` —— 两种都要能转成 Go 侧那套 RFC3339。"""
    if isinstance(value, datetime):
        return value.isoformat() + "Z"
    if isinstance(value, str) and value.strip():
        out = value.strip().replace(" ", "T", 1)
        return out if out.endswith("Z") else out + "Z"
    return ""


def _blank_usage() -> dict:
    return {"requests": 0, "success": 0, "last_model": "",
            "last_latency_ms": 0, "last_tps": 0.0, "last_used_at": None}


def _usage_stats(db: Session, account_ids: list[int]) -> dict[int, dict]:
    """按账号聚合 `usage_logs`，口径对齐 Go `pool.RecordTokenUsage`。

    两点差异必须写清楚，免得后人对不上数：
    * **`request_count`**：Go 计的是「每次**账号尝试**」（一个请求换号重试会 +N）；
      MH 的 `usage_logs` 是**每请求一行**（`account_id` 记最终使用的号）⇒ 这里数的是行数。
      面板展示够用，但**不能拿它和 Go 的数直接比**。
    * **`last_tokens_per_second`**：Go 在失败或缺 `completion_tokens` 时把指针置 nil
      （= 不再展示上一次的旧吞吐）；这里同样只在「成功 + 有 completion_tokens + latency>0」
      时给值，否则 0。0 在面板上与空等价。

    一次聚合 + 一次最新行扫描，避免 N+1（`ix_usage_logs_account_id` /
    `ix_usage_logs_account_created` 都在）。
    """
    if not account_ids:
        return {}
    stats: dict[int, dict] = {}

    agg = text(
        "select account_id, count(*) as req, "
        "sum(case when error_kind = 'success' then 1 else 0 end) as succ "
        "from usage_logs where account_id in :ids group by account_id"
    ).bindparams(bindparam("ids", expanding=True))
    for aid, req, succ in db.execute(agg, {"ids": account_ids}):
        row = _blank_usage()
        row["requests"] = int(req or 0)
        row["success"] = int(succ or 0)
        stats[int(aid)] = row

    latest = text(
        "select account_id, model, latency_ms, completion_tokens, error_kind, created_at "
        "from usage_logs where account_id in :ids "
        "order by created_at desc, id desc"
    ).bindparams(bindparam("ids", expanding=True))
    seen: set[int] = set()
    for aid, model, latency, comp, err_kind, created in db.execute(latest, {"ids": account_ids}):
        aid = int(aid)
        if aid in seen:
            continue
        seen.add(aid)
        row = stats.setdefault(aid, _blank_usage())
        row["last_model"] = model or ""
        row["last_latency_ms"] = int(latency or 0)
        if err_kind == "success" and latency and latency > 0 and (comp or 0) > 0:
            row["last_tps"] = round(float(comp) * 1000.0 / float(latency), 2)
        row["last_used_at"] = created
    return stats


@router.get("/status")
def status(request: Request, db: Session = Depends(get_db)):
    if not _authorized(request):
        return JSONResponse({"error": {"message": "missing or invalid API key",
                                       "type": "invalid_request_error",
                                       "code": "invalid_api_key"}},
                            status_code=401)

    now = datetime.utcnow()
    rows = (db.query(Account)
            .filter(Account.platform == registry.DEFAULT_PLATFORM)
            .all())

    usage = _usage_stats(db, [int(acc.id) for acc in rows if acc.id is not None])

    inflight = POOL.status().get("inflight") or {}
    accounts: list[dict] = []
    in_flight_full = 0
    realm_totals = {"cn": {"total": 0, "healthy": 0},
                    "global": {"total": 0, "healthy": 0}}

    for acc in rows:
        key = POOL.key_for(acc)
        used = int(POOL.inflight.count(key))
        limit = POOL.limit_for(acc)
        full = bool(limit > 0 and used >= limit)
        if full:
            in_flight_full += 1

        blocked_until = _latest_block(acc)
        cooling = blocked_until is not None and blocked_until > now
        disabled = ((acc.status or "") != "active") or bool((acc.ban_kind or "").strip())
        healthy = (not disabled) and (not cooling)

        realm = _realm_of(acc)
        realm_totals[realm]["total"] += 1
        if healthy:
            realm_totals[realm]["healthy"] += 1

        u = usage.get(int(acc.id), _blank_usage()) if acc.id is not None else _blank_usage()

        accounts.append({
            "uid": acc.uid or "",
            "nickname": acc.name or "",
            "realm": realm,
            "credits": int(acc.balance_remain or 0),
            "credits_total": int(acc.balance_total or 0),
            # 7 天窗口优先（`credits_expiring` 是 30 天口径的历史字段）。
            "credits_expiring": int(acc.credits_expiring_soon or acc.credits_expiring or 0),
            "credits_earliest_expiry": _iso(acc.credits_soonest_expire_at),
            "disabled": disabled,
            "cooling": cooling,
            "until": _iso(blocked_until),
            "in_flight": used,
            "success_count": int(u["success"]),
            "consecutive_fails": int(acc.consecutive_fails or 0),
            "token_usage": {
                "request_count": int(u["requests"]),
                "last_model": u["last_model"] or "",
                "last_latency_ms": int(u["last_latency_ms"]),
                "last_tokens_per_second": float(u["last_tps"]),
                # 有 usage_logs 就用它的时间；一张日志都没有（新导入的号）才退回账号字段。
                "last_used_at": _iso_any(u["last_used_at"]) or _iso(acc.last_used_at),
            },
        })

    body = {
        "accounts": accounts,
        "total": len(accounts),
        "healthy": sum(1 for a in accounts if not a["disabled"] and not a["cooling"]),
        "disabled": sum(1 for a in accounts if a["disabled"]),
        "cooling": sum(1 for a in accounts if a["cooling"]),
        "in_flight_full": in_flight_full,
        "sticky_sessions": int(POOL.status().get("sticky_bindings") or 0),
        "realm_totals": realm_totals,
    }
    return JSONResponse(body, headers={"Cache-Control": "no-store"})
