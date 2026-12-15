"""`GET /healthz` —— WorkDaddy 外壳契约。

## 为什么这个文件存在

MiraiHub 上游**没有**任何 HTTP 健康检查端点（`admin/health.py` 里只有
「账号/模型健康度统计」的业务函数，不是探活接口）。而 WorkDaddy 的外壳
依赖这个端点：

  * daemon 的 `normalizeGatewayHealth()`（`scripts/daemon.js:13408`）只读
    四个键：`healthy` / `total` / `realm_servable` / `service`；
  * OpenWrt 路由器上的 `wd-portal` 拿它做探活与状态展示；
  * frpc 后的公网 `17443/healthz` 是外部唯一「这台还活着吗」的入口。

所以这里**逐键照抄** Go 网关 `/healthz` 的返回结构和判定口径（口径来源：
`vendor/wb2api-go/internal/server/handler.go:247` 与 `internal/pool/state.go:484`），
一个字段名都不能改 —— 改 `service` 会让面板显示「网关离线」。

## 判定口径（与 Go 侧对齐）

* `total`：池内账号总数，**包含**禁用/暂停的。
* `healthy`：`status == active` 且未被封禁、未处于冷却/熔断/降权期。
  与 Go 一致：**不看余额**，也不看是否在途占满（那是 servable 的事）。
* `realm_servable[realm]`：该 realm 下存在「healthy 且未占满在途」的账号。
  在途维度必须叠加，否则会出现「全账号 healthy 但都占满」时探活报 200、
  而 chat 实际返回 429/503 的口径裂缝。
* HTTP 状态码：可服务 → 200，否则 503（负载均衡/编排只看状态码）。
* 恒无鉴权：探活请求不带任何凭据，加鉴权等于让监控全红。
"""

from datetime import datetime

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.models import Account
from admin.platform import registry
from admin.pool import POOL

router = APIRouter(tags=["healthz"])

#: 与 Go 侧 `ServiceName` **一字不差**。daemon 与路由器面板都按它识别服务身份。
SERVICE_NAME = "workbuddy2api"

#: 会把账号挡在选号之外的本地状态字段（对应 Go 的 healthy()）。
_BLOCKING_UNTIL_FIELDS = ("cool_until", "breaker_until", "degrade_until")


def _realm_of(acc: Account) -> str:
    """按 domain 推断 realm（对齐 Go 的 `isGlobalDomain`）。

    空 domain 按 cn —— 与 Go 一致：`realmLocked()` 在 global 逃生门关闭时
    一律返回 "cn"，而我们的凭证全部来自 www.codebuddy.cn。
    """
    domain = (getattr(acc, "domain", "") or "").strip().lower()
    if not domain:
        return "cn"
    if "codebuddy.cn" in domain or "workbuddy.cn" in domain or domain.endswith(".cn"):
        return "cn"
    return "global"


def _is_healthy(acc: Account, now: datetime) -> bool:
    """状态机权威判定：与 Go 的 `entry.healthy(now)` 同口径（不含在途维度）。"""
    if (acc.status or "") != "active":
        return False
    # 已被上游封禁的号不算健康（Go 侧封禁直接落 disabled，这里单独拦一道）。
    if (acc.ban_kind or "").strip():
        return False
    for name in _BLOCKING_UNTIL_FIELDS:
        until = getattr(acc, name, None)
        if until is not None and until > now:
            return False
    return True


@router.get("/healthz")
def healthz(db: Session = Depends(get_db)):
    now = datetime.utcnow()
    rows = (db.query(Account)
            .filter(Account.platform == registry.DEFAULT_PLATFORM)
            .all())

    total = len(rows)
    healthy_rows = [a for a in rows if _is_healthy(a, now)]
    healthy = len(healthy_rows)

    # 在途维度：只对 healthy 的号算，与 Go 的 ServableForRealm 一致。
    free_rows = POOL.available(healthy_rows)
    free_ids = {a.id for a in free_rows}

    realm_servable = {"cn": False, "global": False}
    for acc in free_rows:
        realm_servable[_realm_of(acc)] = True

    body = {
        "healthy": healthy,
        "total": total,
        "service": SERVICE_NAME,
        "realm_servable": realm_servable,
    }
    status = 200 if free_ids else 503
    return JSONResponse(body, status_code=status,
                        headers={"X-Service": SERVICE_NAME,
                                 "Cache-Control": "no-store"})
