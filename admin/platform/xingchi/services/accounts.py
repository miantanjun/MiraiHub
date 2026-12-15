"""星驰账号池：API Key 导入 / 幂等 upsert / 目录同步 / 边封边蹬 / 并发配置。

## 凭证结构（import-only）

    {"key": "<sk-api-key>", "source": "import", "uid":…, "name":…}

星驰只有 API Key（在 https://xingchiapi.com/keys 申请），没有本机登录态
可扫、没有设备授权、没有余额查询接口。所以：
  * import_local / scan 返回空（no-op），前端靠 `auth_mode=import-only`
    只显示「导入凭证」入口；
  * sync_quota 改为「拉模型目录」，能拉到就判 key 有效（余额不可知，
    `balance_remain` 恒 -1 表示未知，不参与选号排序）。

一把 key 就是一个账号；多把 key 组成号池轮转。
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime

from sqlalchemy.orm import Session

from admin.models import Account
from admin.platform.xingchi.core import client, endpoints
from admin.security import clean_display_name

logger = logging.getLogger("admin.platform.xingchi.services.accounts")

PLATFORM = endpoints.PLATFORM
UNKNOWN_BALANCE = -1  # 星驰没有余额接口；-1 = 未知，不参与按余额排序

#: 边封边蹬配置（system_settings）
AUTOFILL_SETTING_KEY = "xingchi:autofill"
_AUTOFILL_DEFAULTS = {
    "enabled": False,
    "target": 10,
    "max_per_round": 10,
    "min_interval_s": 300,
    "cleanup_inactive": True,
    "cleanup_mode": "disable",
    "last_register_at": 0.0,
}
_AUTOFILL_LIMITS = {
    "target": (1, 200),
    "max_per_round": (1, 50),
    "min_interval_s": (0, 86400),
}

#: 单号并发配置（system_settings）；实际下发到 Account.max_in_flight。
INFLIGHT_SETTING_KEY = "xingchi:concurrency"
XINGCHI_ACCOUNT_INFLIGHT = "XINGCHI_ACCOUNT_INFLIGHT"
_CONCURRENCY_LOCK = threading.RLock()

#: 站点账号面的字段：从凭证体透传，不参与「是不是一把能用的 key」的判定。
#: 见 `_payload_from_record` —— 批量建号的号必须把这些一起留在 auth_json 里。
_EXTRA_FIELDS = ("refresh_token", "access_token", "password", "user_id",
                 "balance", "group", "group_id", "concurrency",
                 "token_updated_at", "key_id", "site_status",
                 # ⚠️ models 必须在这里：它决定「这把 key 属于哪个分组」。
                 # 漏了它，「显式 models 优先」是死代码；而且 _upsert 的合并
                 # 白名单也会漏掉它 ⇒ 重导入时把旧 models 冲成空 ⇒
                 # models_of() 返回空 ⇒ supports_model() 放行一切 ⇒ 跨组 404。
                 "models")


def credentials_of(account) -> dict:
    try:
        data = json.loads(account.auth_json or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _finite_balance(raw) -> int | None:
    """把站点返回的余额（可能是 float / 字符串 / None）转成非负整数。"""
    if raw is None or raw == "":
        return None
    try:
        value = int(round(float(raw)))
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value >= 0 else None


def cached_balance(data: dict) -> int | None:
    """凭证里记着的「最后一次已知余额」。

    站点会话失效时（refresh_token 被轮换 / 过期），`/auth/me` 就查不到余额了。
    这时宁可显示上一次的数字并标注「缓存」，也不该把 2400 多的余额显示成 -1：
    -1 在我们自己的约定里是「从未知道」，不是「0」也不是「查不到」。
    """
    return _finite_balance(data.get("balance"))


def apply_balance(account: Account, raw) -> int:
    """把一次真实读到的余额同时写进 DB 与凭证缓存。返回写入的整数余额。

    星驰的余额有两处副本：`accounts.balance_*`（列表 / 汇总用）与
    `auth_json.balance`（会话失效后的兜底显示）。只写一处就会出现
    「DB 是 -1、凭证里还留着 2498」这种不一致。
    """
    amount = _finite_balance(raw)
    if amount is None:
        return UNKNOWN_BALANCE
    account.balance_remain = amount
    account.balance_total = amount
    data = credentials_of(account)
    data["balance"] = raw
    account.auth_json = json.dumps(data, ensure_ascii=False)
    return amount


def token_of(data: dict) -> str:
    """从凭证体取 API Key（网关转发用）。"""
    return str(data.get("key") or data.get("api_key") or data.get("sk") or "").strip()


def models_of(account) -> frozenset[str]:
    """这把 key 支持的模型集合（星驰按 key 分组，组间模型不重叠）。

    ⚠️ 星驰的 key 是**分组**绑定的：GPT 组的 key 访问 Claude 模型回 404
    `model_not_found`（“not supported by any configured account in this
    group”），反之亦然。所以选号必须先按模型筛出对组的 key，不能整池轮转。
    集合为空 = 未知（旧导入记录），此时不排除任何号，保持向后兼容。
    """
    data = credentials_of(account)
    raw = data.get("models") or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = [raw] if raw else []
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(str(x).strip() for x in raw if str(x).strip())


def supports_model(account, model: str) -> bool:
    models = models_of(account)
    return not models or str(model or "") in models


def selectable_ids(db: Session, model: str) -> set[int]:
    """支持该模型的账号 id 集合（用于给 select_account 构造 exclude_ids）。"""
    ids = {int(row.id) for row in accounts_for(db)
           if getattr(row, "status", "") == "active" and supports_model(row, model)}
    return ids


def session_of(data: dict) -> dict | None:
    # 星驰没有网页会话，保留函数签名兼容调用方
    return None


def uid_of(data: dict) -> str:
    return str(data.get("uid") or "").strip()


def account_uid(account: Account) -> str:
    data = credentials_of(account)
    return uid_of(data) or str(account.uid or "")


def public_view(account: Account) -> dict:
    data = credentials_of(account)
    # ⚠️ 余额优先取**列上的真实值**，不要直接读 `data["balance"]`。
    # `checkin` 成功时会把站点返回的 balance 写进 auth_json（那是「签到金额
    # 300」的快照，不是实时余额）；随后网关消耗不会回写它。
    # 2026-12-14 现场：界面上 9 个号全显示 300，实际 #3 已透支到 -0.53，
    # 人据此以为「额度充足」，排查方向被带偏。
    #
    # 但列上是 -1 / None（未知）时，仍要回落到凭证缓存：站点会话失效后
    # `/auth/me` 查不到余额，宁可显示「上一次读到的值 + 缓存标记」，也不该
    # 把 2498 的余额显示成「—」。`balance_cached` 就是给前端的这层标记。
    remain = _finite_balance(account.balance_remain)
    cached = False
    if remain is None:
        remain = cached_balance(data)
        cached = remain is not None
    unknown = remain is None
    total = _finite_balance(account.balance_total)
    if total is None or (remain is not None and total < remain):
        total = remain
    return {
        "id": account.id,
        "platform": PLATFORM,
        "name": account.name,
        "uid": account_uid(account),
        "source": str(data.get("source") or "import"),
        "status": str(account.status or "active"),
        # 保持原字段名（前端已经在用）；未知一律回落成 -1 哨兵，
        # 前端靠 `balance_known` 判断画「—」，不会把 -1 当真余额显示。
        "balance_remain": int(remain) if remain is not None else UNKNOWN_BALANCE,
        "balance_total": int(total) if total is not None else UNKNOWN_BALANCE,
        "balance_known": not unknown,
        "balance_cached": bool(cached),
        "last_sync_at": account.last_sync_at.isoformat() if account.last_sync_at else None,
        "last_used_at": account.last_used_at.isoformat() if getattr(account, "last_used_at", None) else None,
        # 上游封禁证据（真封号即时限制时写入，解封/重新导入清空）
        "ban_kind": str(getattr(account, "ban_kind", "") or ""),
        "ban_at": account.ban_at.isoformat() if getattr(account, "ban_at", None) else None,
        "ban_reason": str(getattr(account, "ban_reason", "") or ""),
        "site_status": str(data.get("site_status") or ""),
        # 星驰**有**余额查询接口（站点 /api/v1/auth/me 的 data.balance），
        # 只是纯 key 导入的号没有站点凭据查不到 —— 旧注释写「不提供查询」
        # 是错的，会让人以为永远查不了余额。
        "note": "API Key 导入；余额来自站点 /api/v1/auth/me（纯 key 号显示未知）"
                + ("（缓存值）" if cached else ""),
    }


def accounts_for(db: Session, realm: str = "") -> list[Account]:
    return (db.query(Account)
            .filter(Account.platform == PLATFORM)
            .order_by(Account.id.asc()).all())


def list_accounts(db: Session, key=None) -> list[Account]:
    """兼容上游命名：账号列表。"""
    return accounts_for(db)


def _load(account) -> dict:
    return credentials_of(account)


# ---------------------------------------------------------------------------
# 「真封号」识别与即时限制（USER_INACTIVE）
# ---------------------------------------------------------------------------
BAN_KIND_USER_INACTIVE = "xingchi_user_inactive"


def is_user_inactive_error(exc_or_text) -> bool:
    """上游是否明确回了站点封号（USER_INACTIVE / User account is not active）。

    只认这两类特征，普通的 401「Key 无效 / 过期」不能触发封号。
    """
    if exc_or_text is None:
        return False
    if isinstance(exc_or_text, BaseException):
        parts = []
        code = getattr(exc_or_text, "code", None)
        if code:
            parts.append(str(code))
        for attr in ("message", "detail"):
            value = getattr(exc_or_text, attr, "")
            if value:
                parts.append(str(value))
        payload = getattr(exc_or_text, "payload", None)
        if payload is not None:
            try:
                parts.append(json.dumps(payload, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                parts.append(str(payload))
        text = " ".join(parts)
    else:
        text = str(exc_or_text)
    low = text.lower()
    return "user_inactive" in low or "not active" in low


def apply_site_ban(account: Account, *, detail: str = "", reason: str = "",
                   ban_kind: str = BAN_KIND_USER_INACTIVE) -> None:
    """把账号就地标成「被星驰站点封禁」：立即停用 + 记封禁证据。"""
    now = datetime.utcnow()
    account.status = "disabled"
    account.ban_kind = str(ban_kind or BAN_KIND_USER_INACTIVE)[:32]
    account.ban_at = now
    reason_text = str(reason or detail or "USER_INACTIVE").strip()[:500]
    account.ban_reason = reason_text
    account.last_err_at = now
    account.last_err_msg = "USER_INACTIVE 站点已禁用该账号"
    try:
        info = credentials_of(account)
        info["site_status"] = "banned"
        info["ban_reason"] = reason_text
        account.auth_json = json.dumps(info, ensure_ascii=False)
    except Exception:  # noqa: BLE001 - 凭证字段坏了也不能挡住停用
        pass


def mark_site_banned(db: Session | None, account: Account | None, *,
                     detail: str = "", reason: str = "",
                     ban_kind: str = BAN_KIND_USER_INACTIVE,
                     commit: bool = True) -> bool:
    """即时限制一个真封号：status=disabled + ban_kind/ban_at/ban_reason。"""
    if account is None:
        return False
    try:
        apply_site_ban(account, detail=detail, reason=reason, ban_kind=ban_kind)
        # 仅持久化已入库的行；未入库的临时账号由调用方自行丢弃。
        if db is not None and getattr(account, "id", None):
            db.add(account)
            if commit:
                db.commit()
        return True
    except Exception:  # noqa: BLE001 - 写回失败不能盖住原始上游错误
        logger.warning("xingchi 封号标记写回失败 acc=%s",
                       getattr(account, "id", "?"), exc_info=True)
        if db is not None and commit:
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        return False


def _payload_from_record(record: dict) -> dict:
    """外部凭证 → 标准入库 payload（key 必填）。

    可接受的键：key / api_key / sk / token（单字段即可），
    以及 uid / name / source。

    ⚠️ 站点账号面的字段（`refresh_token` / `access_token` / `user_id` …）要
    **原样带过去**：批量建号是先拿 refresh_token、再建 key 才入池的，把这些
    丢掉就等于「号能用但签不了到、补不了 key」，下次 refresh_token 轮换后
    直接变死号。导入纯 key 的路径不带这些字段，行为不变。
    """
    key = ""
    for field in ("key", "api_key", "sk", "token", "modelBearerToken"):
        key = str(record.get(field) or "").strip()
        if key:
            break
    if not key:
        raise ValueError("凭证缺少 API Key（key / api_key / sk）")
    if not key.startswith("sk-"):
        raise ValueError("星驰 API Key 应以 sk- 开头")
    payload = {
        "key": key,
        "source": str(record.get("source") or "import"),
        "uid": str(record.get("uid") or "").strip(),
        "name": str(record.get("name") or "").strip(),
    }
    for field in _EXTRA_FIELDS:
        value = record.get(field)
        if value is not None and value != "":
            payload[field] = value
    return payload


def _fallback_uid(key: str) -> str:
    import hashlib
    return "xc-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def key_label(key: str) -> str:
    """账号名默认取 key 的前段，便于在面板里一眼分辨是哪把 key。

    星驰的 key 是 `sk-` + 长十六进制串：`sk-324c395655d8…`。
    取 `sk-` + 前 9 位（共 12 字符）已足够区分多把 key，
    又不会把完整 key 暴露在列表 / 截图 / 日志里。
    """
    text = str(key or "").strip()
    if not text:
        return ""
    if text.startswith("sk-"):
        return "sk-" + text[3:12]
    return text[:12]


def _is_auto_name(name: str, uid: str) -> bool:
    """判断名字是不是导入时自动生成的（可以跟着 key 刷新）。

    用户手动改过的名字必须保留，否则每次刷新目录都会把他的命名冲掉。
    """
    value = str(name or "").strip()
    return (not value) or value in ("星驰", "xingchi") or value == uid \
        or value.startswith("xc-")


def _upsert(db: Session, payload: dict) -> tuple[Account, bool]:
    """按 (platform, uid) 幂等写入；同 key 也幂等（防重复导入）。"""
    uid = str(payload.get("uid") or "").strip()
    key = str(payload.get("key") or "")
    existing = None
    if uid:
        existing = (db.query(Account)
                    .filter(Account.platform == PLATFORM,
                            Account.uid == uid).first())
    if existing is None and key:
        for row in accounts_for(db):
            if token_of(credentials_of(row)) == key:
                existing = row
                break
    created = existing is None
    if existing is None:
        if not uid:
            uid = _fallback_uid(key)
        existing = Account(platform=PLATFORM, uid=uid, status="active",
                           domain="cn")
        db.add(existing)
        # 新号自动继承控制台「统一并发设置」（若已配置）。
        inherited = _persisted_account_inflight(db)
        if inherited is not None:
            existing.max_in_flight = inherited
    elif uid and existing.uid != uid:
        existing.uid = uid
    # 账号名：显式给了就用显式的；否则默认取 key 前段（`sk-324c39565`），
    # 这样面板里能直接分辨是哪把 key、要禁哪个号，不用点进去看凭证。
    label = str(payload.get("name") or "").strip()
    if not label:
        current = str(existing.name or "").strip()
        label = key_label(key) if _is_auto_name(current, uid) else current
    existing.name = clean_display_name(label or key_label(key) or uid or "星驰")
    existing.domain = "cn"
    # 合并而不是整体覆盖：重复导入一把纯 key 时，不能把建号时留下的
    # refresh_token / access_token 冲掉（冲掉就再也签不了到、补不了 key）。
    merged = dict(payload)
    old = credentials_of(existing)
    for field in ("refresh_token", "access_token", "user_id", "password",
                  "concurrency", "group", "group_id", "key_id", "models"):
        if not merged.get(field) and old.get(field):
            merged[field] = old[field]
    existing.auth_json = json.dumps(merged, ensure_ascii=False)
    if created:
        existing.balance_total = UNKNOWN_BALANCE
        existing.balance_remain = UNKNOWN_BALANCE
    existing.status = "active"
    # 真封号的可逆停用：同一 uid 重新导入入池时清掉封禁标记；
    # 手工停用/熔断不因一次导入被悄悄复活（status 仍按原逻辑 active）。
    if not created and old.get("site_status") == "banned":
        merged.pop("site_status", None)
        merged.pop("ban_reason", None)
        existing.auth_json = json.dumps(merged, ensure_ascii=False)
        existing.ban_kind = ""
        existing.ban_at = None
        existing.ban_reason = ""
    existing.last_sync_at = datetime.utcnow()
    db.commit()
    db.refresh(existing)
    return existing, created


def import_record(db: Session, record: dict) -> tuple[Account, bool]:
    """导入一条凭证（幂等）。"""
    payload = _payload_from_record(record)
    # 显式 models 优先；没有就立刻拉一次目录，把 key 归属的分组记下来。
    # 星驰按 key 分组隔离模型，缺这个字段号池会把 GPT / Claude key 混着选。
    if not payload.get("models"):
        try:
            payload["models"] = sorted(
                m["slug"] for m in client.fetch_catalog(payload["key"])
                if isinstance(m, dict) and m.get("slug"))
        except Exception:  # noqa: BLE001 - 探测失败不挡导入，sync_quota 会补刷
            pass
    account, created = _upsert(db, payload)
    try:
        from admin.platform import shared as _shared
        _shared.schedule_import_refresh(PLATFORM, [account.id])
    except Exception:  # noqa: BLE001 - 补刷排队失败不影响导入结果
        pass
    return account, created


def _key_from_line(line: str) -> str:
    """从一行自由文本里抠出 key（容错粘贴时的引号 / Bearer / 备注）。

    用户在面板里粘贴的形态很杂：`sk-xxx`、`"sk-xxx"`、
    `Bearer sk-xxx`、`sk-xxx, 主号`、`sk-xxx  备注`。统一归一成裸 key，
    认不出（不是 sk- 开头）就返回空串，交给后面的 JSON 解析去试。
    """
    value = str(line or "").strip().strip("\"'").strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    for sep in (",", "\t", "，", "|", " ", "  "):
        if sep in value:
            head = value.split(sep, 1)[0].strip().strip("\"'")
            if head.startswith("sk-"):
                value = head
                break
    return value if value.startswith("sk-") else ""


def import_batch(db: Session, text: str) -> dict:
    """批量导入（裸 key 每行一条 / JSONL / JSON 数组 / 单对象）。

    ⭐ 面板上「导入」直接粘贴 key 即可：一行一个，名字自动取 key 前段。
    """
    text = (text or "").strip()
    if not text:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0,
                "total": 0, "errors": ["没有提供任何凭证"]}
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    items: list = []
    if isinstance(parsed, dict):
        items = [parsed]
    elif isinstance(parsed, list):
        items = [row for row in parsed if isinstance(row, dict)]
    else:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            bare = _key_from_line(line)
            if bare:
                items.append({"key": bare})
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                items.append(obj)
    if not items:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0,
                "total": 0,
                "errors": ["没有解析出任何凭证（应为 sk- key、JSONL 或 JSON 数组）"]}
    added = updated = failed = 0
    errors: list[str] = []
    for item in items:
        try:
            _account, created = import_record(db, item)
            added += 1 if created else 0
            updated += 0 if created else 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            errors.append("跳过一条：%s" % str(exc)[:120])
    return {"ok": failed == 0, "added": added, "updated": updated,
            "failed": failed, "total": len(items), "errors": errors[:20]}


def import_local(db: Session, uids: list[str] | None = None) -> dict:
    """星驰无本机登录态可扫 —— import-only，恒返回空。"""
    return {"ok": True, "platform": PLATFORM, "added": 0, "updated": 0,
            "items": [], "summary": "星驰只能粘贴 API Key 导入（无本机登录态）"}


def refresh_from_disk(db: Session, account: Account) -> bool:
    """星驰无本机登录态，恒 False。"""
    return False


def _persist_rotated(account: Account, data: dict, info: dict) -> bool:
    """把一次 refresh 换出来的新 token 写回凭证体。返回是否有改动。

    `site.refresh_account` 返回的键是 `refresh_token` / `access_token`
    （不是 `new_refresh`），和 `checkin_account` 的返回形状不同，这里统一处理。
    """
    import time

    changed = False
    new_rt = str(info.get("refresh_token") or "").strip()
    if new_rt and new_rt != str(data.get("refresh_token") or ""):
        data["refresh_token"] = new_rt
        data["token_updated_at"] = int(time.time() * 1000)
        changed = True
    new_at = str(info.get("access_token") or "").strip()
    if new_at and new_at != str(data.get("access_token") or ""):
        data["access_token"] = new_at
        changed = True
    if changed:
        account.auth_json = json.dumps(data, ensure_ascii=False)
    return changed


def sync_quota(db: Session, account: Account) -> dict:
    """拉模型目录验证 key 有效性，并顺带同步真实余额。

    星驰**有**余额接口（站点 `/api/v1/auth/me` 的 `data.balance`），只是只对
    「有站点账号」（refresh_token / access_token）的号可用。纯 key 导入的号
    查不到，仍按 `UNKNOWN_BALANCE = -1` 存 —— 面板据此显示「未知」而不是
    「额度耗尽」（2026-12-07 修：-1 曾被概览当成 0）。
    """
    data = credentials_of(account)
    key = token_of(data)
    if not key:
        return {"ok": False, "error": "账号没有 API Key"}
    try:
        catalog = client.fetch_catalog(key, account_id=account.id)
    except client.UpstreamError as exc:
        if is_user_inactive_error(exc):
            mark_site_banned(db, account, detail=exc.detail or exc.message)
            return {"ok": False, "error": exc.message, "kind": exc.kind,
                    "banned": True}
        return {"ok": False, "error": exc.message, "kind": exc.kind}
    account.last_sync_at = datetime.utcnow()
    # ⛔⛔ 这里**不能**无条件写 -1：`-1` 在我们的约定里是「从未知道」，不是
    # 「查不到」。写 -1 会把一个余额 2499 的号在面板上变成「—」，而且
    # `summarize()` 会把整池余额汇总成「未知」（2026-12-07 修过一次，
    # 家侧快照又把它退回去了）。查不到就沿用 DB 旧值，见下面余额段。
    # 回写这把 key 支持的模型集：星驰按 key 分组，组间模型不重叠，
    # 网关选号必须靠它把 Claude key / GPT key 分开（见 models_of）。
    data = credentials_of(account)
    slugs = sorted({str(m.get("slug") or m.get("id") or "").strip()
                    for m in catalog if isinstance(m, dict)} - {""})
    if slugs:
        data["models"] = slugs
        account.auth_json = json.dumps(data, ensure_ascii=False)

    # ---- 余额（只读，不轮换 refresh_token，避免把在跑的请求踢成 401）----
    remain = _finite_balance(account.balance_remain)
    if remain is None:
        # DB 里是未知：先看凭证里有没有上一次的已知值，别把它丢掉。
        remain = cached_balance(data)
    if data.get("access_token") or data.get("refresh_token"):
        try:
            from admin.platform.xingchi.services import site as _site

            info = _site.refresh_balance_only(account) or {}
            raw = info.get("balance")
            if raw is not None:
                remain = int(round(float(raw)))
                # ⚠️ `refresh_balance_only` 拿不到一次性 refresh_token 的新值
                # 就会把号的下次调用踢成 401 —— 它内部已轮换过，必须落库。
                try:
                    _persist_rotated(account, data, info)
                except Exception:  # noqa: BLE001
                    logger.info("xingchi#%s 轮换 token 落库失败",
                                getattr(account, "id", "?"))
        except Exception as exc:  # noqa: BLE001 - 余额查不到不影响 key 有效性判定
            if is_user_inactive_error(exc):
                mark_site_banned(db, account, detail=str(exc))
                return {"ok": False, "error": "USER_INACTIVE 站点已禁用该账号",
                        "kind": "auth", "banned": True}
            logger.info("xingchi#%s 余额同步失败：%s",
                        getattr(account, "id", "?"), exc)
    # 有值才写：`remain is None` = 从来不知道，保持 -1 哨兵；查失败沿用旧值。
    if remain is not None:
        account.balance_total = remain
        account.balance_remain = remain
    # 必须写 `balance_synced_at`：这是「余额这个数字是什么时候拿到的」的唯一
    # 依据。星驰这里一直只写 `last_sync_at`（目录校验时间），于是
    # `balance_synced_at` 恒为 NULL —— 现场 9 个号全是 NULL，
    # UI 无法区分「刚查过、确实没钱」和「从来没查过、数字是导入时的旧值」。
    # 只在真的拿到数（非未知）时记时间：查失败不能伪装成「已同步」。
    if remain is not None and int(remain) >= 0:
        account.balance_synced_at = datetime.utcnow()
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        pass
    shown = UNKNOWN_BALANCE if remain is None else int(remain)
    return {"ok": True, "models": len(catalog),
            "remain": shown, "total": shown,
            "summary": "密钥有效，目录 %d 个模型，余额 %s"
                       % (len(catalog), "未知" if shown < 0 else shown)}


def summarize(db: Session) -> dict:
    rows = accounts_for(db)
    active = sum(1 for r in rows if r.status == "active")
    # 余额已经不是「查不到」了：站点 /api/v1/auth/me 的 data.balance 会被
    # sync_quota 写进 balance_remain。这里按「已知余额求和」口径汇总。
    # ⚠️ -1 / None 是「未知」哨兵，不能当 0 参与求和（历史 bug：4 个余额
    #    1141 的号被标成额度耗尽）。全未知时才回落哨兵。
    known = [r.balance_remain for r in rows
             if r.balance_remain is not None and int(r.balance_remain) >= 0]
    remain = sum(int(v) for v in known) if known else UNKNOWN_BALANCE
    return {"platform": PLATFORM, "total": len(rows), "active": active,
            "balance_remain": remain,
            "balance_known": len(known),
            "note": "余额来自星驰站点 /api/v1/auth/me；未知（-1）的号不计入合计"}


# ---------------------------------------------------------------------------
# DB 口径可用数 / 「边封边蹬」配置与真实探活
# ---------------------------------------------------------------------------
def _read_setting(db, key: str) -> dict:
    """读 system_settings 里的一条 JSON 配置（读不到返回 {}）。"""
    try:
        from admin.models import SystemSetting

        row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
        if not row or not row.value:
            return {}
        data = json.loads(row.value)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_setting(db, key: str, value: dict) -> None:
    from admin.models import SystemSetting

    row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
    text = json.dumps(value, ensure_ascii=False)
    if row is None:
        db.add(SystemSetting(key=key, value=text))
    else:
        row.value = text
    db.commit()


def usable(db: Session) -> list[Account]:
    """DB 口径的可用账号（active、未在冷却/熔断/降级窗口、有 key）。

    真实可用性看 `probe_usability`：被站点标成 USER_INACTIVE 的号在 DB 里
    仍是 active，直到被限制或清理。
    """
    now = datetime.utcnow()
    out = []
    for acc in accounts_for(db):
        if getattr(acc, "status", "") != "active":
            continue
        if not token_of(credentials_of(acc)):
            continue
        for attr in ("cool_until", "breaker_until", "degrade_until"):
            until = getattr(acc, attr, None)
            if until is not None and until > now:
                break
        else:
            if getattr(acc, "ban_kind", ""):
                continue
            out.append(acc)
    return out


def _normalize_autofill(cfg: dict) -> dict:
    out = dict(_AUTOFILL_DEFAULTS)
    out.update({k: v for k, v in (cfg or {}).items() if v is not None})
    out["enabled"] = bool(out.get("enabled"))
    for key, (low, high) in _AUTOFILL_LIMITS.items():
        try:
            value = int(out.get(key))
        except (TypeError, ValueError):
            value = _AUTOFILL_DEFAULTS[key]
        out[key] = max(low, min(high, value))
    mode = str(out.get("cleanup_mode") or "disable").strip().lower()
    out["cleanup_mode"] = mode if mode in ("disable", "delete") else "disable"
    out["cleanup_inactive"] = bool(out.get("cleanup_inactive", True))
    try:
        out["last_register_at"] = float(out.get("last_register_at") or 0.0)
    except (TypeError, ValueError):
        out["last_register_at"] = 0.0
    return out


def get_autofill_config(db) -> dict:
    """读「边封边蹬」配置；缺项用默认值补齐，越界值就地纠正。"""
    return _normalize_autofill(_read_setting(db, AUTOFILL_SETTING_KEY))


def set_autofill_config(db, patch: dict) -> dict:
    """改配置（只覆盖传入字段）。控制台改完立刻生效，不用重启。"""
    cfg = get_autofill_config(db)
    for key in _AUTOFILL_DEFAULTS:
        if key in (patch or {}):
            cfg[key] = patch[key]
    cfg = _normalize_autofill(cfg)
    _write_setting(db, AUTOFILL_SETTING_KEY, cfg)
    return cfg


def touch_autofill_register_at(db) -> None:
    """记下「本轮尝试过建号」的时间（节流用，成功失败都记）。"""
    import time as _time

    cfg = get_autofill_config(db)
    cfg["last_register_at"] = _time.time()
    _write_setting(db, AUTOFILL_SETTING_KEY, cfg)


def probe_usability(db, *, timeout: float = 12.0, workers: int = 3) -> dict:
    """真实探活：拿每个 active 号的 key 打一次上游 `/v1/models`。

    DB 口径的 `usable()` 在账号被上游标成 `USER_INACTIVE` 时依然算可用；
    补号判断必须看这个函数，否则号全废了池子还显示「满员」。
    """
    from concurrent.futures import ThreadPoolExecutor

    accs = [a for a in accounts_for(db) if a.status == "active"]

    def _one(acc):
        key = token_of(credentials_of(acc))
        if not key:
            return acc.id, "no_key"
        try:
            client.fetch_catalog(key, account_id=acc.id)
            return acc.id, "ok"
        except Exception as exc:  # noqa: BLE001
            if is_user_inactive_error(exc):
                return acc.id, "inactive"
            text = str(exc)[:60]
            return acc.id, f"error:{text}"

    if not accs:
        return {"total": 0, "usable": 0, "inactive": 0, "details": {},
                "inactive_ids": [], "no_key_ids": []}
    with ThreadPoolExecutor(max_workers=max(1, int(workers or 3))) as pool:
        results = list(pool.map(_one, accs))
    details: dict = {}
    inactive_ids: list[int] = []
    no_key_ids: list[int] = []
    for acc_id, tag in results:
        details[tag] = details.get(tag, 0) + 1
        if tag == "inactive":
            inactive_ids.append(acc_id)
        elif tag == "no_key":
            no_key_ids.append(acc_id)
    return {
        "total": len(accs),
        "usable": details.get("ok", 0),
        "inactive": details.get("inactive", 0),
        "details": details,
        "inactive_ids": inactive_ids,
        "no_key_ids": no_key_ids,
    }


def cleanup_inactive_accounts(db, account_ids, *, mode: str = "disable") -> dict:
    """清理被上游停用（或没有 key）的号。

    `mode="disable"`（默认，可逆）：标 disabled + ban_kind/site_status=banned；
    `mode="delete"`：直接从库里删掉。只动传进来的 id，按固定顺序持锁。
    """
    from contextlib import ExitStack

    ids = {int(i) for i in (account_ids or [])}
    mode = mode if mode in ("disable", "delete") else "disable"
    if not ids:
        return {"mode": mode, "disabled": 0, "deleted": 0, "accounts": []}
    from admin import auth_locks

    touched: list[dict] = []
    # 锁键用 uid（与登录/刷新链同一把锁）；先读 uid 再进锁，进锁后重读。
    uids = [str(a.uid or "") for a in accounts_for(db) if int(a.id) in ids]
    no_uid_ids = [int(a.id) for a in accounts_for(db)
                  if int(a.id) in ids and not str(a.uid or "").strip()]
    with ExitStack() as locks:
        for uid in sorted(u for u in uids if u):
            locks.enter_context(auth_locks.account_lock(uid=uid))
        for account_id in sorted(no_uid_ids):
            locks.enter_context(auth_locks.account_lock(account_id=account_id))
        # 结束旧快照，重读目标行后再批量写入，避免覆盖并发更新。
        db.rollback()
        try:
            db.expire_all()
        except Exception:  # noqa: BLE001 - 测试桩没有 expire_all
            pass
        with db.no_autoflush:
            accounts = [acc for acc in accounts_for(db) if int(acc.id) in ids]
        for acc in accounts:
            touched.append({"id": acc.id, "email": acc.uid})
            if mode == "delete":
                db.delete(acc)
                continue
            apply_site_ban(acc, reason="上游 USER_INACTIVE（边封边蹬探活）")
            db.add(acc)
        db.commit()
    return {
        "mode": mode,
        "disabled": 0 if mode == "delete" else len(touched),
        "deleted": len(touched) if mode == "delete" else 0,
        "accounts": touched,
    }


# ---------------------------------------------------------------------------
# 并发配置（控制台「统一并发设置」→ 落到各号 max_in_flight）
# ---------------------------------------------------------------------------
def _pool_global_limit() -> int:
    try:
        from admin.pool import POOL

        value = getattr(POOL, "max_in_flight", None)
        if value is not None:
            return max(0, int(value))
    except Exception:  # noqa: BLE001
        pass
    try:
        from admin.config import settings

        return max(0, int(getattr(settings, "MAX_IN_FLIGHT", 3) or 0))
    except Exception:  # noqa: BLE001
        return 3


def _persisted_account_inflight(db) -> int | None:
    """system_settings 里显式保存的统一并发上限；未配置返回 None。"""
    import os

    # 与上游一致：环境变量 XINGCHI_ACCOUNT_INFLIGHT 优先于设置表（显式覆盖
    # 入口，方便临时压测/限流，不用改进库）。
    raw = (os.environ.get(XINGCHI_ACCOUNT_INFLIGHT) or "").strip()
    if raw:
        try:
            return max(1, min(50, int(raw)))
        except ValueError:
            pass
    cfg = _read_setting(db, INFLIGHT_SETTING_KEY)
    if cfg.get("account_inflight") is not None:
        try:
            return max(1, min(50, int(cfg.get("account_inflight"))))
        except (TypeError, ValueError):
            pass
    return None


def configured_inflight() -> int:
    """当前生效的统一并发上限：显式配置 → 号池全局默认。"""
    try:
        from admin.db import SessionLocal

        db = SessionLocal()
        try:
            value = _persisted_account_inflight(db)
        finally:
            db.close()
        if value is not None:
            return value
    except Exception:  # noqa: BLE001
        pass
    fallback = _pool_global_limit()
    return fallback if fallback > 0 else 3


def effective_inflight(acc: Account | None) -> int:
    """这个号实际允许的在途请求上限（与 POOL.limit_for 同口径）。"""
    value = getattr(acc, "max_in_flight", None) if acc is not None else None
    if value is not None:
        try:
            base = max(0, int(value))
        except (TypeError, ValueError):
            base = _pool_global_limit()
    else:
        base = _pool_global_limit()
    if base > 0 and acc is not None:
        try:
            from admin import pool as _pool

            if _pool.is_cold(acc):
                base = min(base, _pool.COLD_WARMUP_INFLIGHT)
        except Exception:  # noqa: BLE001
            pass
    return base


def _uniform_accounts_inflight(accounts) -> int | None:
    """若现有星驰号都带同一个 max_in_flight 覆盖，就用它当回执里的「当前值」。"""
    values = {getattr(a, "max_in_flight", None) for a in (accounts or [])}
    if len(values) == 1:
        only = next(iter(values))
        if only is not None:
            try:
                return max(1, min(50, int(only)))
            except (TypeError, ValueError):
                return None
    return None


def configured_concurrency(db=None, accounts=None) -> dict:
    """并发配置回执（读 system_settings + 环境变量说明）。"""
    import os

    with _CONCURRENCY_LOCK:
        stored: dict = {}
        own_db = None
        try:
            if db is None:
                from admin.db import SessionLocal

                own_db = SessionLocal()
                db = own_db
            stored = _read_setting(db, INFLIGHT_SETTING_KEY)
            if accounts is None:
                accounts = accounts_for(db)
        except Exception:  # noqa: BLE001
            stored = {}
        finally:
            if own_db is not None:
                try:
                    own_db.close()
                except Exception:  # noqa: BLE001
                    pass
        env_raw = (os.environ.get(XINGCHI_ACCOUNT_INFLIGHT) or "").strip()
        env_valid = False
        if env_raw:
            try:
                parsed = int(env_raw)
                env_valid = 1 <= parsed <= 50
            except ValueError:
                pass
        if env_valid:
            unified = max(1, min(50, int(env_raw)))
        elif stored.get("account_inflight") is not None:
            try:
                unified = max(1, min(50, int(stored["account_inflight"])))
            except (TypeError, ValueError):
                unified = configured_inflight()
        else:
            unified = _uniform_accounts_inflight(accounts) or configured_inflight()
        return {
            "account_inflight": unified,
            "base_inflight": unified,
            "configured": {"account_inflight": unified, "base_inflight": unified},
            "persisted": {"account_inflight": stored.get("account_inflight"),
                          "base_inflight": stored.get("base_inflight")},
            "account_effective": unified,
            "base_effective": unified,
            "max_inflight": unified,
            "env_override": env_valid,
            "env": {"name": XINGCHI_ACCOUNT_INFLIGHT, "present": bool(env_raw),
                    "valid": env_valid},
            "note": ("统一并发设置写入 system_settings[xingchi:concurrency]，"
                     "并同步到全部星驰账号的 max_in_flight；新注册/导入的号自动继承。"
                     "单号覆盖优先于统一设置。"),
        }


def set_configured_concurrency(db, *, account_inflight: int | None = None,
                               base_inflight: int | None = None) -> dict:
    """保存统一并发设置，并同步到全部星驰账号。

    活网关的池子按 `Account.max_in_flight`（NULL 回落全局默认）限流，不读取
    独立设置键，所以这里必须把统一值写进各号的 `max_in_flight` 才真正生效。
    """
    if account_inflight is None and base_inflight is None:
        raise ValueError("至少提供 account_inflight 或 base_inflight")
    for value in (account_inflight, base_inflight):
        if value is not None and not (type(value) is int and 1 <= value <= 50):
            raise ValueError("并发配置必须是 1 到 50 的整数")
    unified = account_inflight if account_inflight is not None else base_inflight
    with _CONCURRENCY_LOCK:
        cfg = _read_setting(db, INFLIGHT_SETTING_KEY)
        cfg["account_inflight"] = int(unified)
        if base_inflight is not None:
            cfg["base_inflight"] = int(base_inflight)
        _write_setting(db, INFLIGHT_SETTING_KEY, cfg)
        # 活库只有一个「单号并发上限」口径：无论从哪个字段提交，统一值都
        # 必须真正写进各号 max_in_flight，否则界面显示改了、池子还是旧值。
        updated = 0
        for acc in accounts_for(db):
            if acc.max_in_flight != int(unified):
                acc.max_in_flight = int(unified)
                db.add(acc)
                updated += 1
        db.commit()
        receipt = configured_concurrency(db, accounts=accounts_for(db))
        receipt["accounts_updated"] = updated
        return receipt


def set_account_inflight(db, acc: Account, value: int | None) -> Account:
    """设置单号覆盖；传 None 跟随统一设置（有统一设置则写该值，否则 NULL）。"""
    if value is None:
        fallback = _persisted_account_inflight(db)
        acc.max_in_flight = fallback
    else:
        acc.max_in_flight = max(1, min(50, int(value)))
    db.add(acc)
    db.commit()
    try:
        db.refresh(acc)
    except Exception:  # noqa: BLE001
        pass
    return acc
