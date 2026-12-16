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


def _records_of_text(text: str) -> list[dict]:
    """把导入原文拆成记录列表（JSON 数组 / 单对象 / JSONL 都认）。

    与 `admin/routers/accounts.py:_parse_backup_records` 同口径，但这里要额外
    认一种「裸 token 行」：`brmToken=xxx`、`Bearer xxx`、或直接的 JWT 串。
    玻尔备份未必是 JSON —— 用户从 DevTools 复制 Cookie 粘进来是最常见的用法。
    """
    raw = (text or "").strip()
    if not raw:
        return []
    parsed = None
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, list):
        return [r for r in parsed if isinstance(r, dict)]
    if isinstance(parsed, dict):
        # 整份备份导出成 {"accounts": [...]} 时也要能认。
        for key in ("accounts", "items", "records", "data"):
            nested = parsed.get(key)
            if isinstance(nested, list):
                return [r for r in nested if isinstance(r, dict)]
        return [parsed]
    out: list[dict] = []
    for line in raw.splitlines():
        line = line.strip().rstrip(",")
        if not line or line in ("[", "]"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            out.append(obj)
            continue
        # 裸 token：`brmToken=...` / `Bearer ...` / JWT 本体
        token = line
        explicit = False
        if token.lower().startswith("brmtoken="):
            token = token.split("=", 1)[1]
            explicit = True
        elif token.lower().startswith("bearer "):
            token = token[7:]
            explicit = True
        token = token.split(";")[0].strip().strip('"').strip("'")
        # 带显式前缀（brmToken= / Bearer）一律认；不带前缀只认 JWT 形态，
        # 否则随手粘一行说明文字也会被当成凭证去打上游。
        if token and (explicit or (token.count(".") == 2 and len(token) > 40)):
            out.append({"token": token})
    return out


def _record_token(record: dict) -> str:
    """从一条记录里挖出 brmToken。

    兼容三种形态：直接 `token`/`brm_token`、整条 Cookie 串、以及网关导出的
    `credential`/`auth_json` 嵌套。
    """
    if not isinstance(record, dict):
        return ""
    for key in ("token", "brm_token", "brmToken"):
        value = str(record.get(key) or "").strip()
        if value:
            return value[7:].strip() if value.lower().startswith("bearer ") else value
    for key in ("cookie", "raw_cookie", "text"):
        raw = str(record.get(key) or "")
        for part in raw.replace(";", "\n").splitlines():
            item = part.strip()
            if item.startswith("brmToken="):
                return item.split("=", 1)[1].strip()
    for key in ("credential", "auth_json", "auth"):
        nested = record.get(key)
        if isinstance(nested, dict):
            found = _record_token(nested)
            if found:
                return found
        elif isinstance(nested, str) and nested.strip().startswith("{"):
            try:
                found = _record_token(json.loads(nested))
            except ValueError:
                found = ""
            if found:
                return found
    return ""


def import_batch(db: Session, text: str, *, verify: bool = True) -> dict:
    """批量导入（`/api/accounts/import-async` 走这里）。

    为什么必须补这个函数：通用导入路由靠 `_platform_import_module()` 的白名单
    分发，**表里没有 bohrium ⇒ 一律 400「不支持的导入平台」**；而 `import_batch`
    这个属性不存在时，连「原文兜底」分支也走不到。家侧只实现了
    `import_record`，于是「导入账号 JSON」在玻尔上根本不通 —— 用户看到的就是
    「无法导入账号 json」。

    `verify` 语义与其它平台一致：True 时真调上游确认 token 可用（`verify_token`
    打 `/bohrapi/v1/ak/list`），False 只做结构校验（导入自家备份时用）。
    """
    text = (text or "").strip()
    if not text:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0,
                "total": 0, "errors": ["没有提供任何凭证"]}
    records = _records_of_text(text)
    if not records:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0, "total": 0,
                "errors": ["没有解析出任何账号记录（应为 brmToken / JSON / JSONL）"]}
    added = updated = failed = 0
    errors: list[str] = []
    seen: set[str] = set()
    for record in records:
        token = _record_token(record)
        if not token:
            failed += 1
            if len(errors) < 200:
                errors.append("缺少 brmToken（记录需含 token / brm_token / Cookie）")
            continue
        # 同一批里重复的 token 不去重就会白跑一次上游校验。
        fingerprint = key_identity(token)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        if verify and not client.verify_token(token):
            failed += 1
            if len(errors) < 200:
                errors.append("登录态无效或已过期（brmToken 未通过上游校验）")
            continue
        payload = dict(record)
        payload["token"] = token
        if not payload.get("name"):
            claims = client.token_claims(token)
            identity = (claims.get("identity") or {}) if isinstance(claims, dict) else {}
            user_id = str(identity.get("userId") or "")
            if user_id:
                payload["name"] = "Bohrium %s" % user_id
        try:
            _, is_new = import_record(db, payload)
        except (ValueError, client.UpstreamError) as exc:
            failed += 1
            if len(errors) < 200:
                errors.append(str(exc)[:160])
            continue
        added += 1 if is_new else 0
        updated += 0 if is_new else 1
    return {"ok": failed == 0 or (added + updated) > 0,
            "added": added, "updated": updated, "failed": failed,
            "total": len(records), "errors": errors}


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
