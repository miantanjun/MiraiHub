"""xingchi 平台的账号池服务：CRUD + 轮次计数 + 冷却。

## 一个「账号」在这里是什么

星驰是「站点账号 → 站点 key」两层：账号用来签到领额度、建 key；
真正打上游的是 key。所以 `auth_json` 里同时存两样：

    {
      "email": "...", "password": "...",
      "refresh_token": "rt_...",     # 续期用（一次性，刷新后立刻覆盖）
      "key": "sk-...",               # 打上游用
      "key_id": 173414,
      "group": "GPT公益", "group_id": 3
    }

## 轮次计数为什么落库

用户的目标是「快到一个账号的上限就换号」。计数放进程内存会随重启清零，
换号节奏就乱了；放 `auth_json` 又会在高并发下被并发写覆盖。折中：进程内
计数器 + 每次请求完成后顺手把总数写回（覆盖写，容忍丢一两次，因为阈值是
100 量级而丢的是一次计数）。

真正决定「能不能用」的是 `cool_until` / `status`，这两个是 DB 字段，
选号路径每次都读，不依赖内存。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from admin.models import Account

logger = logging.getLogger("admin.platform.xingchi.accounts")

PLATFORM = "xingchi"

#: 单账号在一个「换号周期」内允许的请求数。到线即切下一个未满的号。
#: 站点自身对每个 key 的窗口限流是 rate_limit_{5h,1d,7d}（默认 0 = 不限），
#: 但上游模型侧另有轮次口径，所以这里主动留出余量、提前换。
DEFAULT_ROUND_LIMIT = 100

#: 一个账号同时能接几个在途请求。**默认 1 = 每个并发独占一个账号**。
XINGCHI_ACCOUNT_INFLIGHT = "XINGCHI_ACCOUNT_INFLIGHT"
#: system_settings 里存并发配置的 key（控制台可改，改完立刻生效）
INFLIGHT_SETTING_KEY = "xingchi:concurrency"

# 并发槽（进程内）。MiraiHub 是单进程单 worker，进程内计数就是全局真相；
# 重启归零可以接受 —— 槽只活在一次请求的生命周期内。
_INFLIGHT: dict[int, int] = {}
# 会话粘性：sessionKey -> (account_id, monotonic 时间)
_STICKY: dict[str, tuple[int, float]] = {}
_STICKY_TTL_S = 1800.0

#: 并发配置的内存缓存（避免每个请求都读一次 settings）
_inflight_cache: dict = {"value": None, "at": 0.0}
_INFLIGHT_CACHE_S = 5.0


def _read_setting(db, key: str) -> dict:
    """读 system_settings 的一条 JSON 配置（读不到返回 {}）。"""
    try:
        from admin.models import SystemSetting

        row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
        if not row or not row.value:
            return {}
        return json.loads(row.value)
    except Exception:  # noqa: BLE001
        return {}


def _write_setting(db, key: str, value: dict) -> None:
    from admin.models import SystemSetting

    row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
    if row is None:
        row = SystemSetting(key=key, value=json.dumps(value, ensure_ascii=False))
        db.add(row)
    else:
        row.value = json.dumps(value, ensure_ascii=False)
    db.commit()


def configured_inflight() -> int:
    """控制台配的单号并发上限。环境变量优先（部署时想强制固定就用它）。"""
    import os

    env = (os.environ.get(XINGCHI_ACCOUNT_INFLIGHT) or "").strip()
    if env:
        try:
            return max(1, int(env))
        except ValueError:
            pass
    import time

    if _inflight_cache["value"] is not None and time.monotonic() - _inflight_cache["at"] < _INFLIGHT_CACHE_S:
        return int(_inflight_cache["value"])
    value = 1
    try:
        from admin.db import SessionLocal

        db = SessionLocal()
        try:
            cfg = _read_setting(db, INFLIGHT_SETTING_KEY)
            value = max(1, int(cfg.get("account_inflight") or 1))
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        value = 1
    _inflight_cache["value"] = value
    _inflight_cache["at"] = time.monotonic()
    return value


def set_configured_inflight(value: int) -> int:
    """写并发配置并让缓存立刻失效（控制台改完马上生效，不用重启）。"""
    value = max(1, int(value))
    from admin.db import SessionLocal

    db = SessionLocal()
    try:
        cfg = _read_setting(db, INFLIGHT_SETTING_KEY)
        cfg["account_inflight"] = value
        _write_setting(db, INFLIGHT_SETTING_KEY, cfg)
    finally:
        db.close()
    _inflight_cache["value"] = value
    _inflight_cache["at"] = 0.0
    return value


def account_inflight_limit() -> int:
    return configured_inflight()


def effective_inflight(acc: Account | None) -> int:
    """这个账号**实际**允许的在途请求数。

    两层配置：

      · **统一设置**（`system_settings["xingchi:concurrency"]`）—— 全局默认，
        改一次所有账号立刻生效，**以后新注册的号也自动继承**（它们的
        `max_in_flight` 是 NULL，自然落到这一层）。
      · **单号覆盖**（`accounts.max_in_flight`）—— 只对个别号生效，
        给「这个号额度大/不想用太多」这种场景留口子。

    `max_in_flight = NULL` 跟随全局；`= N` 用 N；`= 0` 视为跟随全局
    （模型里 0 的历史语义是「不限」，这里不做无限并发，避免打爆上游）。
    """
    if acc is not None:
        override = getattr(acc, "max_in_flight", None)
        if override is not None and int(override) > 0:
            return int(override)
    return configured_inflight()


def set_account_inflight(db, acc: Account, value: int | None) -> Account:
    """设置/清除单号覆盖。传 None 表示跟随全局。"""
    acc.max_in_flight = None if value is None else max(1, int(value))
    db.add(acc)
    db.commit()
    db.refresh(acc)
    return acc


def clear_all_overrides(db) -> int:
    """把全部账号的单号覆盖清掉 —— 「统一设置」按下时用，表示所有号都跟全局。"""
    n = 0
    for acc in list_accounts(db):
        if acc.max_in_flight is not None:
            acc.max_in_flight = None
            db.add(acc)
            n += 1
    db.commit()
    return n


def inflight_of(account_id: int) -> int:
    return _INFLIGHT.get(account_id, 0)


def hold(account_id: int) -> int:
    """占用一个并发槽，返回占用后的在途数。"""
    n = _INFLIGHT.get(account_id, 0) + 1
    _INFLIGHT[account_id] = n
    return n


def release(account_id: int) -> None:
    n = _INFLIGHT.get(account_id, 0) - 1
    if n <= 0:
        _INFLIGHT.pop(account_id, None)
    else:
        _INFLIGHT[account_id] = n


def sticky_get(key: str) -> int | None:
    if not key:
        return None
    hit = _STICKY.get(key)
    if hit is None:
        return None
    acc_id, ts = hit
    import time

    if time.monotonic() - ts > _STICKY_TTL_S:
        _STICKY.pop(key, None)
        return None
    return acc_id


def sticky_set(key: str, account_id: int) -> None:
    if not key:
        return
    import time

    _STICKY[key] = (account_id, time.monotonic())


def sticky_drop_account(account_id: int) -> int:
    """把粘在这个号上的会话全部解绑（到轮次上限 / 冷却时调用）。"""
    keys = [k for k, (a, _t) in _STICKY.items() if a == account_id]
    for k in keys:
        _STICKY.pop(k, None)
    return len(keys)


def sticky_count() -> int:
    return len(_STICKY)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _load(acc: Account) -> dict:
    try:
        return json.loads(acc.auth_json or "{}")
    except Exception:  # noqa: BLE001
        return {}


def _save(db, acc: Account, data: dict) -> None:
    acc.auth_json = json.dumps(data, ensure_ascii=False)
    db.add(acc)
    db.commit()


def round_limit() -> int:
    import os

    try:
        return max(1, int(os.environ.get("XINGCHI_ROUND_LIMIT") or DEFAULT_ROUND_LIMIT))
    except (TypeError, ValueError):
        return DEFAULT_ROUND_LIMIT


def list_accounts(db) -> list[Account]:
    return list(db.execute(
        select(Account).where(Account.platform == PLATFORM).order_by(Account.id)
    ).scalars())


def usable(db) -> list[Account]:
    """可参与选号的账号：active + 不在冷却 + 本轮未到上限 + 还有空闲并发槽。"""
    now = _now()
    limit = round_limit()
    out = []
    for acc in list_accounts(db):
        if acc.status != "active":
            continue
        if acc.cool_until and acc.cool_until > now:
            continue
        if acc.breaker_until and acc.breaker_until > now:
            continue
        if acc.max_in_flight is not None and acc.max_in_flight < 0:
            continue
        info = _load(acc)
        if not info.get("key"):
            continue
        if int(info.get("round_used") or 0) >= limit:
            continue
        # 并发槽：在途数已达该号上限（单号覆盖 or 全局统一）就不再参与分配。
        # 这就是「一个并发一个账号」的落点：并发超过单号上限时自动摊到多个号。
        if inflight_of(acc.id) >= effective_inflight(acc):
            continue
        out.append(acc)
    return out


def pick(db, *, exclude: set[int] | None = None, session_key: str = "") -> Account | None:
    """选号。优先会话粘性，其次「本轮用量最少 + 有空闲槽」。

    `session_key` 由调用方给出（X-Session-Id 头或首两条消息摘要）。
    粘性命中但该号已满/已冷却/到线时自动落到下一步，不会卡住。
    """
    exclude = exclude or set()
    cands = [a for a in usable(db) if a.id not in exclude]
    if not cands:
        return None
    if session_key:
        want = sticky_get(session_key)
        if want is not None:
            for a in cands:
                if a.id == want:
                    return a
    cands.sort(key=lambda a: (int(_load(a).get("round_used") or 0), a.last_picked_at or datetime.min))
    return cands[0]


def mark_used(db, acc: Account) -> None:
    info = _load(acc)
    info["round_used"] = int(info.get("round_used") or 0) + 1
    info["last_used_at"] = _now().isoformat(timespec="seconds")
    acc.last_picked_at = _now()
    _save(db, acc, info)
    # 到线即解绑粘在这个号上的会话，下一个请求会挑新号 —— 对客户端是无缝换号
    if int(info["round_used"]) >= round_limit():
        sticky_drop_account(acc.id)


def reset_round(db, acc: Account) -> None:
    info = _load(acc)
    info["round_used"] = 0
    _save(db, acc, info)


def reset_all_rounds(db) -> int:
    n = 0
    for acc in list_accounts(db):
        info = _load(acc)
        if int(info.get("round_used") or 0) != 0:
            info["round_used"] = 0
            _save(db, acc, info)
            n += 1
    _STICKY.clear()
    return n


def cooldown(db, acc: Account, minutes: int, reason: str = "") -> None:
    acc.cool_until = _now() + timedelta(minutes=max(1, minutes))
    acc.cool_kind = "soft_rate"
    acc.last_err_at = _now()
    acc.last_err_msg = (reason or "")[:250]
    db.add(acc)
    db.commit()
    sticky_drop_account(acc.id)


def kill(db, acc: Account, reason: str = "") -> None:
    acc.status = "disabled"
    acc.last_err_msg = (reason or "")[:250]
    db.add(acc)
    db.commit()


def upsert(db, record: dict) -> tuple[Account, bool]:
    """导入/更新一个账号（按 email 幂等）。"""
    email = (record.get("email") or "").strip()
    if not email:
        raise ValueError("email required")
    acc = db.execute(
        select(Account).where(Account.platform == PLATFORM, Account.uid == email)
    ).scalar_one_or_none()
    created = acc is None
    if created:
        acc = Account(platform=PLATFORM, uid=email, name=email, auth_json="{}")
    info = _load(acc)
    for k in ("password", "refresh_token", "access_token", "key", "key_id",
              "group", "group_id", "user_id", "balance"):
        if record.get(k) is not None:
            info[k] = record[k]
    acc.auth_json = json.dumps(info, ensure_ascii=False)
    if record.get("balance") is not None:
        acc.balance_remain = int(record["balance"] or 0)
        acc.balance_total = acc.balance_remain
    if record.get("status"):
        acc.status = record["status"]
    db.add(acc)
    db.commit()
    db.refresh(acc)
    return acc, created


def export_record(acc: Account) -> dict:
    info = _load(acc)
    return {
        "email": acc.uid,
        "password": info.get("password"),
        "refresh_token": info.get("refresh_token"),
        "access_token": info.get("access_token"),
        "key": info.get("key"),
        "key_id": info.get("key_id"),
        "group": info.get("group"),
        "group_id": info.get("group_id"),
        "balance": acc.balance_remain,
        "round_used": int(info.get("round_used") or 0),
        "status": acc.status,
    }


# --- 网关选号适配层（融合 WD 网关时补）-------------------------------------
# WD 的 gateway.py 走「按模型分组选号」：星驰的 key 是**分组**绑定的，
# GPT 组的 key 访问 Claude 模型回 404 model_not_found，反之亦然。
# 所以选号必须先按模型筛出对组的 key，不能整池轮转。
# 主线的 accounts.py 原本是通用并发槽实现，缺这几个入口，这里补齐。
# 全部只读 account.auth_json，不改库结构，不做网络请求。


def credentials_of(account) -> dict:
    """账号凭证体（星驰一个号 = email + refresh_token + sk-key）。"""
    try:
        data = json.loads(getattr(account, "auth_json", "") or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - 坏 JSON 当空凭证，不抛
        return {}


def models_of(account) -> frozenset:
    """这把 key 支持的模型集合；空集 = 未知（旧导入记录），不排除任何模型。"""
    raw = credentials_of(account).get("models") or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = [raw] if raw else []
    if not isinstance(raw, list):
        raw = []
    return frozenset(str(x).strip() for x in raw if str(x).strip())


def supports_model(account, model: str) -> bool:
    models = models_of(account)
    return not models or str(model or "") in models


def accounts_for(db, realm: str = "") -> list:
    """本平台全部账号（不筛状态，供选号/统计自行过滤）。"""
    return (db.query(Account)
            .filter(Account.platform == PLATFORM)
            .order_by(Account.id.asc()).all())


def selectable_ids(db, model: str) -> set:
    """支持该模型的 active 号 id 集合（供 select_account 构造 exclude_ids）。"""
    return {int(r.id) for r in accounts_for(db)
            if getattr(r, "status", "") == "active" and supports_model(r, model)}


def token_of(data: dict) -> str:
    """从凭证体取 API Key（网关转发用）。"""
    return str(data.get("key") or data.get("api_key") or data.get("sk") or "").strip()


#: -1 = 余额未知（纯 key 导入的号查不到站点余额），不要当成 0。
#: 面板按它显示「未知」而不是「额度耗尽」（2026-12-07 修：-1 曾被概览当成 0）。
UNKNOWN_BALANCE = -1


def sync_quota(db, account) -> dict:
    """拉模型目录验证 key 有效性，并顺带同步真实余额。

    星驰**有**余额接口（站点 `/api/v1/auth/me` 的 `data.balance`），只对
    「有站点账号」（refresh_token / access_token）的号可用；纯 key 导入的号
    按 `UNKNOWN_BALANCE` 存。

    ## 为什么要回写 models

    星驰按 key 分组，组间模型不重叠。`models_of` 靠 `auth_json.models` 把
    Claude key / GPT key 分开，网关选号才能不把 GPT 请求打到 Claude key 上。
    """
    from admin.platform.xingchi.core import client

    data = credentials_of(account)
    key = token_of(data)
    if not key:
        return {"ok": False, "error": "账号没有 API Key"}
    try:
        catalog = client.fetch_catalog(key, account_id=account.id)
    except client.UpstreamError as exc:
        return {"ok": False, "error": exc.message, "kind": exc.kind}

    account.last_sync_at = datetime.utcnow()
    account.balance_total = UNKNOWN_BALANCE
    account.balance_remain = UNKNOWN_BALANCE
    data = credentials_of(account)
    slugs = sorted({str(m.get("slug") or m.get("id") or "").strip()
                    for m in catalog if isinstance(m, dict)} - {""})
    if slugs:
        data["models"] = slugs
        account.auth_json = json.dumps(data, ensure_ascii=False)

    # ---- 余额（只读，不轮换 refresh_token，避免把在跑的请求踢成 401）----
    remain = UNKNOWN_BALANCE
    if data.get("access_token") or data.get("refresh_token"):
        try:
            from admin.platform.xingchi.services import site as _site

            info = _site.refresh_balance_only(account) or {}
            raw = info.get("balance")
            if raw is not None:
                remain = int(round(float(raw)))
        except Exception as exc:  # noqa: BLE001 - 余额查不到不影响 key 有效性判定
            logger.info("xingchi#%s 余额同步失败：%s",
                        getattr(account, "id", "?"), exc)
    account.balance_total = remain
    account.balance_remain = remain
    # 必须写 `balance_synced_at`：这是「余额这个数字是什么时候拿到的」的唯一
    # 依据。星驰这里一直只写 `last_sync_at`（目录校验时间），于是
    # `balance_synced_at` 恒为 NULL —— 2026-12-14 现场 9 个号全是 NULL，
    # UI 无法区分「刚查过、确实没钱」和「从来没查过、数字是导入时的旧值」。
    # 只在真的拿到数（非未知）时记时间：查失败不能伪装成「已同步」。
    if remain is not None and int(remain) >= 0:
        account.balance_synced_at = datetime.utcnow()
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "models": len(catalog),
            "remain": remain, "total": remain,
            "summary": "密钥有效，目录 %d 个模型，余额 %s"
                       % (len(catalog), "未知" if remain < 0 else remain)}


def session_of(data: dict):
    """星驰没有网页会话；保留签名以兼容 checkin 等调用方。"""
    return None


def import_record(db, record: dict) -> tuple:
    """导入一条凭证（幂等）。

    星驰的 key 是**分组**绑定的：不记下这把 key 属于哪组模型，号池就会
    把 GPT 请求打到 Claude key 上（上游回 404 model_not_found）。
    所以没有显式 models 时先拉一次目录，把归属记进 `auth_json.models`；
    探测失败不挡导入，`sync_quota` 之后会补刷。
    """
    from admin.platform.xingchi.core import client

    rec = dict(record or {})
    key = token_of(rec)
    if key and not rec.get("models"):
        try:
            rec["models"] = sorted(
                m["slug"] for m in client.fetch_catalog(key)
                if isinstance(m, dict) and m.get("slug"))
        except Exception:  # noqa: BLE001 - 探测失败不挡导入
            pass

    # 主线的 upsert 按 email 幂等；只有 key 的记录用 key 派生一个稳定 uid，
    # 再次导入同一把 key 会更新而不是新建一个号。
    if not str(rec.get("email") or "").strip():
        if not key:
            raise ValueError("导入需要 email 或 key")
        rec["email"] = "key-%d" % (abs(hash(key)) % 10 ** 10)
    rec.setdefault("name", rec.get("email"))

    acc, created = upsert(db, rec)
    try:
        from admin.platform import shared as _shared

        _shared.schedule_import_refresh(PLATFORM, [acc.id])
    except Exception:  # noqa: BLE001 - 补刷排队失败不影响导入结果
        pass
    return acc, created
