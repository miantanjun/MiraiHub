"""Bohrium 凭证与账号池。

## 一个号两把凭据

| 字段 | 用途 | 怎么来 |
|---|---|---|
| `brm_token` | 门户/权益/任务、AK 探针 | 桌面端登录态（`.cookies` 里的 brmToken） |
| `gateway_key`（`cpa_…`） | 模型网关 `/chat/completions` 等 | 用 brm_token 在门户里签一把（幂等复用） |

`import` 只要求 `brm_token`：第一次转发时自动签 Key 并写回 `auth_json`，
所以「扫描本机 → 导入 → 能调」是三步而不是四步。

## 额度口径

Bohrium 的额度单位是**光子/积分**（整数）。三处来源：

    platform-gateway/v1/benefits/quota/info   total / quotaTotal / quotaAvailable / extraTotal
    platform-gateway/v1/membership/info       level / expireDate
    bohrapi/v1/account/user/integral          balance（流水余额）

账号表整数列存 `balance`（光子），快照里另存套餐额度，前端分两行显示。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime

from sqlalchemy.orm import Session

from admin.models import Account
from admin.platform.bohrium.core import client, endpoints

logger = logging.getLogger("admin.platform.bohrium.accounts")
PLATFORM = endpoints.PLATFORM

QUOTA_TTL = 120


def credentials_of(account: Account) -> dict:
    try:
        data = json.loads(account.auth_json or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def token_of(data: dict) -> str:
    return str(data.get("brm_token") or data.get("token") or "")


def key_of(data: dict) -> str:
    return str(data.get("gateway_key") or data.get("key") or "")


def mask_key(value: str, keep: int = 8) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= keep * 2:
        return text[:keep] + "***"
    return text[:keep] + "*" * 8 + text[-4:]


def key_identity(token: str) -> str:
    return "bh-" + hashlib.sha256(str(token or "").encode()).hexdigest()[:12]


def ensure_token(db: Session, account: Account) -> dict:
    data = credentials_of(account)
    if not token_of(data):
        raise client.UpstreamError("账号缺少登录态（brmToken），请重新扫描或粘贴",
                                   status=401, kind="auth")
    return data


def ensure_key(db: Session, account: Account, *, force: bool = False) -> str:
    """取模型网关 Key：已有就复用，没有就签一把并写回账号。"""
    data = ensure_token(db, account)
    key = key_of(data)
    if key and not force:
        return key
    token = token_of(data)
    minted = client.ensure_gateway_key(token, account_id=int(account.id or 0))
    data["gateway_key"] = minted["key"]
    data["key_id"] = minted.get("key_id") or ""
    data["key_created"] = bool(minted.get("created"))
    account.auth_json = json.dumps(data, ensure_ascii=False)
    if not account.uid:
        account.uid = key_identity(token)
    db.commit()
    return minted["key"]


def accounts_for(db: Session, realm: str = "") -> list[Account]:
    query = db.query(Account).filter(Account.platform == PLATFORM)
    if realm:
        query = query.filter(Account.domain == realm)
    return list(query.all())


# ---------------------------------------------------------------------------
# 扫描 / 导入
# ---------------------------------------------------------------------------
def scan_local() -> dict:
    path = endpoints.cookie_file()
    if not os.path.exists(path):
        return {"items": [], "errors": [{"path": path, "error": "未找到客户端登录态文件"}],
                "summary": {"total": 0, "valid": 0}}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            entries = json.load(handle)
    except (OSError, ValueError) as exc:
        return {"items": [], "errors": [{"path": path, "error": str(exc)[:160]}],
                "summary": {"total": 0, "valid": 0}}
    token = ""
    for entry in entries if isinstance(entries, list) else []:
        raw = str((entry or {}).get("raw_cookie") or "")
        if raw.startswith("brmToken="):
            token = raw.split(";")[0][len("brmToken="):].strip()
            break
    if not token:
        return {"items": [], "errors": [{"path": path, "error": "登录态里没有 brmToken"}],
                "summary": {"total": 0, "valid": 0}}
    claims = client.token_claims(token)
    identity = (claims.get("identity") or {}) if isinstance(claims, dict) else {}
    valid = client.verify_token(token)
    integral = {}
    if valid:
        try:
            integral = client.fetch_integral(token)
        except client.UpstreamError:
            integral = {}
    item = {
        "source": path,
        "token_hint": mask_key(token),
        "has_token": True,
        "device_id": endpoints.read_device_id()[:16],
        "uid": "bh-%s" % (identity.get("userId") or key_identity(token)),
        "user_id": str(identity.get("userId") or integral.get("userId") or ""),
        "org_id": str(identity.get("orgId") or ""),
        "valid": bool(valid),
        "integral": int(integral.get("balance") or 0),
        "name": "Bohrium %s" % (identity.get("userId") or ""),
    }
    return {"items": [item], "errors": [],
            "summary": {"total": 1, "valid": 1 if valid else 0}}


def import_local(db: Session) -> dict:
    scan = scan_local()
    created = updated = 0
    for item in scan.get("items") or []:
        if not item.get("valid"):
            continue
        path = str(item.get("source") or "")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                entries = json.load(handle)
        except (OSError, ValueError):
            continue
        token = ""
        for entry in entries if isinstance(entries, list) else []:
            raw = str((entry or {}).get("raw_cookie") or "")
            if raw.startswith("brmToken="):
                token = raw.split(";")[0][len("brmToken="):].strip()
                break
        if not token:
            continue
        account, is_new = import_record(db, {"token": token,
                                             "name": item.get("name"),
                                             "user_id": item.get("user_id"),
                                             "integral": item.get("integral")})
        created += 1 if is_new else 0
        updated += 0 if is_new else 1
    return {"ok": True, "created": created, "updated": updated,
            "items": scan.get("items") or [], "errors": scan.get("errors") or [],
            "summary": "导入 %d 个，更新 %d 个" % (created, updated)}


def import_record(db: Session, record: dict) -> tuple[Account, bool]:
    token = str(record.get("token") or record.get("brm_token") or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise ValueError("缺少 brmToken")
    claims = client.token_claims(token)
    identity = (claims.get("identity") or {}) if isinstance(claims, dict) else {}
    identity_uid = str(identity.get("userId") or record.get("user_id") or "")
    uid = "bh-%s" % (identity_uid or key_identity(token))
    account = db.query(Account).filter(Account.platform == PLATFORM,
                                       Account.uid == uid).first()
    is_new = account is None
    if account is None:
        account = Account(platform=PLATFORM, uid=uid,
                          name=str(record.get("name") or "Bohrium %s" % uid),
                          status="active")
        db.add(account)
    data = credentials_of(account)
    data["brm_token"] = token
    if record.get("device_id"):
        data["device_id"] = str(record.get("device_id"))
    if identity_uid:
        data["user_id"] = identity_uid
    if record.get("gateway_key"):
        data["gateway_key"] = str(record["gateway_key"])
    if record.get("integral") is not None:
        data["integral"] = int(record.get("integral") or 0)
    account.auth_json = json.dumps(data, ensure_ascii=False)
    if record.get("name"):
        account.name = str(record["name"])
    db.commit()
    db.refresh(account)
    # 导入即刷额度：新号进池后立刻带出光子/套餐，省掉「还要手动点一次刷新」。
    # 失败不影响导入（导入成功、额度稍后再刷是可接受的）。
    try:
        sync_quota(db, account)
    except Exception:  # noqa: BLE001
        logger.info("导入后同步额度失败 acc=%s", getattr(account, "id", 0), exc_info=True)
    return account, is_new


# ---------------------------------------------------------------------------
# 额度
# ---------------------------------------------------------------------------
def quota_is_fresh(account: Account) -> bool:
    synced = getattr(account, "credits_synced_at", None)
    if synced is None:
        return False
    return (datetime.utcnow() - synced).total_seconds() < QUOTA_TTL


def snapshot_of(account: Account) -> dict:
    try:
        snap = json.loads(account.credits_snapshot or "{}")
    except (ValueError, TypeError):
        snap = {}
    return snap if isinstance(snap, dict) else {}


def sync_quota(db: Session, account: Account) -> dict:
    data = ensure_token(db, account)
    token = token_of(data)
    try:
        integral = client.fetch_integral(token, account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        return {"ok": False, "error": exc.to_dict()}
    quota = client.fetch_quota(token, account_id=int(account.id or 0))
    membership = client.fetch_membership(token, account_id=int(account.id or 0))
    balance = int(integral.get("balance") or 0)
    snapshot = {
        "integral": balance,
        "org_balance": int(integral.get("orgBalance") or 0),
        "total": int(quota.get("total") or 0),
        "quota_total": int(quota.get("quotaTotal") or 0),
        "quota_available": int(quota.get("quotaAvailable") or 0),
        "extra_total": int(quota.get("extraTotal") or 0),
        "level": str(membership.get("level") or ""),
        "expire_date": str(membership.get("expireDate") or ""),
        "synced_at": datetime.utcnow().isoformat() + "Z",
    }
    account.balance_remain = balance
    account.balance_total = max(balance, int(quota.get("total") or 0) or balance)
    account.credits_synced_at = datetime.utcnow()
    account.balance_synced_at = datetime.utcnow()
    account.last_sync_at = datetime.utcnow()
    account.credits_snapshot = json.dumps(snapshot, ensure_ascii=False)[:20000]
    data["integral"] = balance
    account.auth_json = json.dumps(data, ensure_ascii=False)
    db.commit()
    return {"ok": True, "integral": balance, "snapshot": snapshot}


def public_view(account: Account) -> dict:
    data = credentials_of(account)
    snap = snapshot_of(account)
    return {
        "id": int(account.id or 0),
        "uid": account.uid,
        "name": account.name,
        "status": account.status,
        "platform": PLATFORM,
        "token_hint": mask_key(token_of(data)),
        "key_hint": mask_key(key_of(data), keep=10),
        "has_token": bool(token_of(data)),
        "has_key": bool(key_of(data)),
        "integral": int(snap.get("integral") or data.get("integral") or 0),
        "balance_remain": int(account.balance_remain or 0),
        "level": snap.get("level") or "",
        "expire_date": snap.get("expire_date") or "",
        "quota_available": int(snap.get("quota_available") or 0),
        "quota_total": int(snap.get("quota_total") or 0),
        "extra_total": int(snap.get("extra_total") or 0),
        "synced_at": snap.get("synced_at") or "",
        "checkin_ready": bool(token_of(data)),
    }


def summarize(views: list[dict]) -> dict:
    return {
        "total": len(views),
        "active": sum(1 for v in views if v.get("status") == "active"),
        "points": sum(int(v.get("integral") or 0) for v in views),
        "checkin_ready": sum(1 for v in views if v.get("checkin_ready")),
    }


def export_accounts(db: Session, ids: list[int] | None = None) -> dict:
    rows = accounts_for(db)
    if ids:
        wanted = {int(i) for i in ids}
        rows = [r for r in rows if int(r.id or 0) in wanted]
    return {"platform": PLATFORM, "format": "masked",
            "accounts": [public_view(r) for r in rows],
            "note": "已脱敏（不含 brmToken / cpa_ Key）"}
