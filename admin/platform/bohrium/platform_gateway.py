"""Bohrium Gateway 契约实现（账号池 / 任务 / 探测 / 卡片）。

## 任务清单（调度器直接按名字跑）

    bohrium_daily_tasks      每日：club 每日 + 积分领取 + 新手任务
    bohrium_weekly_tasks     每周：积分页可领项（上游无独立周期接口）
    bohrium_longterm_tasks   长期：新手任务 7 日包
    bohrium_checkin          签到（= 每日任务，语义对齐其它平台）
    bohrium_keepalive        保活：token 探针 + 额度快照
    bohrium_protect          保护：指纹一致性 + 失效号隔离
    bohrium_refresh_quota    刷额度写回列

## 只读列表

`list()` 只读 `credits_snapshot`，过期号交给后台刷新 —— 在请求线程里串行
拉额度会把接口拖到秒级（skill 里记过这个坑）。
"""
from __future__ import annotations

import json
import logging

from admin.platform.bohrium.core import client, endpoints
from admin.platform.bohrium.services import accounts as ba
from admin.platform.bohrium.services import tasks as bt
from admin.platform.gateway import AccountOps, ClientProbe, Gateway

logger = logging.getLogger("admin.platform.bohrium.platform_gateway")
PLATFORM = endpoints.PLATFORM


# ---------------------------------------------------------------------------
# 任务实现（签名 `(db, schedule)`）
# ---------------------------------------------------------------------------
def _run_period(db, schedule, period: str) -> dict:
    ok = failed = 0
    details = []
    for account in ba.accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        try:
            result = bt._sweep(db, account, period=period)
            if result.get("supported") is False:
                details.append({"account_id": account.id, "skipped": result.get("reason")})
                continue
            ok += 1
            details.append({"account_id": account.id,
                            "summary": result.get("summary"),
                            "parts": result.get("parts")})
        except client.UpstreamError as exc:
            failed += 1
            details.append({"account_id": account.id, "error": exc.message[:160]})
        except Exception as exc:  # noqa: BLE001
            failed += 1
            logger.exception("Bohrium 任务失败 acc=%s", getattr(account, "id", 0))
            details.append({"account_id": account.id, "error": str(exc)[:160]})
    return {"ok": failed == 0, "platform": PLATFORM, "period": period,
            "accounts": ok, "failed": failed, "details": details[:20],
            "summary": "%s任务：%d 个号成功，%d 个失败" % (
                {"daily": "每日", "weekly": "每周", "longterm": "长期"}.get(period, period),
                ok, failed)}


def run_daily_tasks(db, schedule=None) -> dict:
    return _run_period(db, schedule, "daily")


def run_weekly_tasks(db, schedule=None) -> dict:
    return _run_period(db, schedule, "weekly")


def run_longterm_tasks(db, schedule=None) -> dict:
    return _run_period(db, schedule, "longterm")


def run_checkin(db, schedule=None) -> dict:
    result = run_daily_tasks(db, schedule)
    result["kind"] = "checkin"
    return result


def run_keepalive(db, schedule=None) -> dict:
    """保活：token 探针 + 额度快照；失效号立刻标红。"""
    refreshed = failed = 0
    problems = []
    for account in ba.accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        data = ba.credentials_of(account)
        token = ba.token_of(data)
        if not token or not client.verify_token(token, account_id=int(account.id or 0)):
            failed += 1
            account.status = "invalid"
            db.commit()
            problems.append({"account_id": account.id, "error": "登录态失效，需要重新扫码/导入"})
            continue
        snap = ba.sync_quota(db, account)
        if snap.get("ok"):
            refreshed += 1
        else:
            failed += 1
            problems.append({"account_id": account.id,
                             "error": (snap.get("error") or {}).get("message", "")[:120]})
    return {"ok": failed == 0, "platform": PLATFORM, "refreshed": refreshed,
            "failed": failed, "problems": problems[:20],
            "summary": "保活 %d 个号，失败 %d" % (refreshed + failed, failed)}


def run_protect(db, schedule=None) -> dict:
    """保护：指纹一致性 + 失效号隔离 + 余额异常提示。"""
    checks = []
    device = endpoints.read_device_id()
    for account in ba.accounts_for(db):
        data = ba.credentials_of(account)
        token = ba.token_of(data)
        stored = str(data.get("device_id") or "")
        item = {"account_id": account.id, "device_id_ok": bool(device),
                "token_ok": bool(token)}
        if not token:
            account.status = "invalid"
            item["note"] = "缺登录态"
        elif not stored:
            data["device_id"] = device
            account.auth_json = json.dumps(data, ensure_ascii=False)
            item["note"] = "补齐设备指纹"
        snap = ba.snapshot_of(account)
        if snap and int(snap.get("integral") or 0) <= 0:
            item["note"] = (item.get("note") or "") + " 余额为 0"
        if item.get("note"):
            checks.append(item)
        db.commit()
    return {"ok": True, "platform": PLATFORM, "device_id": device[:16],
            "checked": len(ba.accounts_for(db)), "notes": checks[:20],
            "summary": "保护检查完成：%d 个号，%d 条待处理" % (
                len(ba.accounts_for(db)), len(checks))}


def run_refresh_quota(db, schedule=None) -> dict:
    ok = failed = 0
    errors = []
    for account in ba.accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        result = ba.sync_quota(db, account)
        if result.get("ok"):
            ok += 1
        else:
            failed += 1
            errors.append({"account_id": account.id,
                           "error": (result.get("error") or {}).get("message", "")[:120]})
    return {"ok": failed == 0, "platform": PLATFORM, "refreshed": ok,
            "failed": failed, "errors": errors[:20],
            "summary": "刷新额度 %d 个号，失败 %d" % (ok + failed, failed)}


def run_sync_models(db, schedule=None) -> dict:
    """同步模型目录 + 倍率到 `model_configs`（决定积分怎么算）。"""
    from admin.platform.bohrium.services import models as bm

    result = bm.sync_from_pool(db)
    result["platform"] = PLATFORM
    result.setdefault("summary", "同步 %d 个模型（命中倍率 %d）" % (
        int(result.get("synced") or 0), int(result.get("matched_multiplier") or 0)))
    return result


TASKS = {
    "bohrium_daily_tasks": run_daily_tasks,
    "bohrium_weekly_tasks": run_weekly_tasks,
    "bohrium_longterm_tasks": run_longterm_tasks,
    "bohrium_keepalive": run_keepalive,
    "bohrium_protect": run_protect,
    "bohrium_refresh_quota": run_refresh_quota,
    "bohrium_sync_models": run_sync_models,
}


# ---------------------------------------------------------------------------
# 账号池
# ---------------------------------------------------------------------------
class BohriumAccountOps:
    def __init__(self, realm: str = ""):
        self.realm = realm or ""

    def list(self, db):
        views = []
        stale = []
        for account in ba.accounts_for(db, self.realm):
            if not ba.quota_is_fresh(account):
                stale.append(int(account.id or 0))
            views.append(ba.public_view(account))
        if stale:
            from admin.platform import shared

            shared.kick_background_refresh(
                "bohrium", stale, lambda session, account: ba.sync_quota(session, account),
                max_items=6, min_gap=10.0)
        return {"items": views, "summary": ba.summarize(views)}

    def scan(self):
        return ba.scan_local()

    def import_local(self, db):
        return ba.import_local(db)

    def import_record(self, db, record):
        return ba.import_record(db, record)

    def refresh(self, db, account_id, *, force=False):
        from admin.models import Account

        account = db.query(Account).filter(Account.id == int(account_id),
                                           Account.platform == PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        result = ba.sync_quota(db, account)
        if force:
            result["checked"] = True
        return result

    def keepalive(self, db):
        return run_keepalive(db)

    def checkin(self, db):
        return run_checkin(db)

    def credits(self, db):
        data = self.list(db)
        summary = data["summary"]
        return {"items": data["items"],
                "summary": {"total": summary["total"], "active": summary["active"],
                            "points": summary["points"], "unit": "积分/光子",
                            "checkin_ready": summary["checkin_ready"]}}

    def usage(self, db, **filters):
        days = int(filters.get("days") or 30)
        return {"platform": PLATFORM, "days": days, "source": "gateway_ledger",
                "local": _local_ledger(db, self.realm, days),
                "note": "上游按秒计费不按 key 出明细，以下为本网关记录"}

    def health(self, db, account_id):
        from admin.models import Account

        account = db.query(Account).filter(Account.id == int(account_id),
                                           Account.platform == PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        stages = {}
        data = ba.credentials_of(account)
        token = ba.token_of(data)
        stages["credential"] = {"ok": bool(token),
                                "detail": "登录态 %s" % ba.mask_key(token) if token else "缺少登录态"}
        if token:
            stages["token"] = {"ok": client.verify_token(token, account_id=int(account.id or 0)),
                               "detail": "AK 探针 /bohrapi/v1/ak/list"}
            try:
                gateway_key = ba.ensure_key(db, account)
                stages["key"] = {"ok": bool(gateway_key),
                                 "detail": "模型网关 Key %s" % ba.mask_key(gateway_key, keep=10)
                                 if gateway_key else "签 Key 失败"}
                models = client.fetch_models(gateway_key, account_id=int(account.id or 0))
                stages["models"] = {"ok": bool(models),
                                    "detail": "%d 个模型（models 网关动态目录）" % len(models)}
            except client.UpstreamError as exc:
                stages["models"] = {"ok": False, "detail": exc.message[:100]}
            try:
                integral = client.fetch_integral(token, account_id=int(account.id or 0))
                stages["quota"] = {"ok": True,
                                   "detail": "积分 %s" % (integral.get("balance") or 0)}
            except client.UpstreamError as exc:
                stages["quota"] = {"ok": False, "detail": exc.message[:100]}
        else:
            stages["token"] = {"ok": False, "detail": "跳过：没有登录态"}
        return {"account_id": account.id, "account": account.name,
                "ok": all(bool(s.get("ok")) for s in stages.values()), "stages": stages}

    def inject(self, db, account_id):
        return {"supported": False,
                "summary": "Bohrium 登录态由客户端扫码写入，网关侧不回写客户端"}

    def export(self, db, ids=None):
        return ba.export_accounts(db, ids)

    # 平台专有：手动跑某一周期任务
    def run_tasks(self, db, period: str):
        from admin.models import Account

        results = []
        for account in ba.accounts_for(db, self.realm):
            if (getattr(account, "status", "") or "") != "active":
                continue
            results.append({"account_id": account.id,
                            "result": bt._sweep(db, account, period=period)})
        return {"platform": PLATFORM, "period": period, "items": results}


class BohriumClientProbe:
    def __init__(self, realm: str = ""):
        self.realm = realm or ""

    def dirs(self):
        import os

        out = []
        client_dir = endpoints.client_dir()
        if client_dir and os.path.isdir(client_dir):
            out.append(client_dir)
        appdata = os.path.join(os.environ.get("APPDATA", ""), "com.bohrium.scix")
        if os.path.isdir(appdata) and appdata not in out:
            out.append(appdata)
        return out

    def probe(self):
        import os

        cookie = endpoints.cookie_file()
        installed = os.path.exists(endpoints.client_dir())
        has_login = os.path.exists(cookie)
        token = client.brm_token_from_client() if has_login else ""
        claims = client.token_claims(token) if token else {}
        identity = (claims.get("identity") or {}) if isinstance(claims, dict) else {}
        return {"platform": PLATFORM,
                "installed": installed,
                "running": has_login,
                "has_login": has_login,
                "user_id": str(identity.get("userId") or ""),
                "org_id": str(identity.get("orgId") or ""),
                "device_id": endpoints.read_device_id()[:16],
                "data_dirs": self.dirs(),
                "hint": "" if has_login else "客户端还没有登录态：先登录玻尔科学空间"}

    def schema(self):
        return []

    def read(self, key: str):
        return None

    def write(self, key: str, value):
        return {"supported": False, "summary": "Bohrium 客户端参数由客户端自身管理"}


class BohriumGateway:
    platform_id = PLATFORM

    def __init__(self, realm: str = ""):
        self.realm = realm or ""

    # 转发
    def chat_completions(self, request, body):
        from admin.platform.bohrium import gateway as impl

        return impl.chat_completions(request)

    def responses(self, request, body):
        from admin.platform.bohrium import gateway as impl

        return impl.responses(request)

    def messages(self, request, body):
        from admin.platform.bohrium import gateway as impl

        return impl.messages(request)

    def count_tokens(self, request, body):
        from admin.platform.bohrium import gateway as impl

        return impl.count_tokens(request)

    def list_models(self, request):
        from admin.platform.bohrium import gateway as impl

        return impl.list_models(request)

    def balance(self, request):
        from admin.platform.bohrium import gateway as impl

        return impl.balance(request)

    # 管理
    def account_ops(self) -> AccountOps:
        return BohriumAccountOps(self.realm)

    def task_runners(self) -> dict:
        return dict(TASKS)

    def client_probe(self) -> ClientProbe:
        return BohriumClientProbe(self.realm)

    def overview_cards(self, db) -> list[dict]:
        rows = ba.accounts_for(db, self.realm)
        views = [ba.public_view(row) for row in rows]
        total = len(views)
        active = sum(1 for v in views if v.get("status") == "active")
        points = sum(int(v.get("integral") or 0) for v in views)
        level = next((v.get("level") for v in views if v.get("level")), "")
        return [
            {"key": "accounts", "label": "账号总数", "value": total,
             "sub": "启用 %d · 停用 %d" % (active, total - active),
             "icon": "fa-users", "tone": ""},
            {"key": "points", "label": "积分 / 光子", "value": points,
             "sub": ("会员 %s" % level) if level else "来自 Bohrium 账号",
             "icon": "fa-coins", "tone": "brand" if points else "warn"},
            {"key": "tasks", "label": "任务通道", "value": 4,
             "sub": "每日 / 每周 / 长期 + club",
             "icon": "fa-list-check", "tone": ""},
            {"key": "protect", "label": "保护", "value": "开",
             "sub": "指纹一致 · 任务节流 · 失效隔离",
             "icon": "fa-shield-halved", "tone": ""},
        ]


def _local_ledger(db, realm: str, days: int) -> dict:
    from datetime import datetime, timedelta

    from sqlalchemy import func

    from admin.models import Account, UsageLog

    since = datetime.utcnow() - timedelta(days=max(1, int(days)))
    query = db.query(UsageLog.model.label("model"),
                     func.count(UsageLog.id).label("requests"),
                     func.coalesce(func.sum(UsageLog.total_tokens), 0).label("total")
                     ).filter(UsageLog.platform == PLATFORM, UsageLog.created_at >= since)
    if realm:
        ids = [row[0] for row in db.query(Account.id).filter(
            Account.platform == PLATFORM, Account.domain == realm).all()]
        if not ids:
            return {"days": days, "items": [], "totals": {}}
        query = query.filter(UsageLog.account_id.in_(ids))
    items = [{"model": r.model or "-", "requests": int(r.requests or 0),
              "total_tokens": int(r.total or 0)}
             for r in query.group_by(UsageLog.model).all()]
    return {"days": days, "items": items,
            "totals": {"requests": sum(i["requests"] for i in items),
                       "total_tokens": sum(i["total_tokens"] for i in items)}}


gateway = BohriumGateway("")
