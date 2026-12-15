"""星驰管理契约实现（Gateway / AccountOps / ClientProbe）。

冷路径：账号池 11 项操作、模型目录刷新、客户端探测、概览卡片。
转发热路径在 `gateway.py`。星驰是 import-only 平台：
无本机登录态可扫、无授权接口、无签到、无余额查询。
"""
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from admin.models import Account
from admin.platform.xingchi.core import client
from admin.platform.xingchi.core.endpoints import PUBLIC, MODEL_SLUGS
from admin.platform.xingchi.services import accounts as xingchi_accounts

logger = logging.getLogger("admin.platform.xingchi.platform_gateway")

#: 健康检查用的模型（星驰当前只有一个）
_HEALTH_MODEL = "gpt-6.1-sol"


def _explain_checkin_error(message) -> str:
    """把站点侧的错误码翻成人能看懂的一句话。

    站点对「refresh_token 已作废」只回 `refresh 401` 这种六字短句，
    面板直接弹出来没人看得懂，也不知道下一步该做什么。
    """
    text = str(message or "").strip()
    low = text.lower()
    if "refresh 401" in low or "invalid refresh" in low or "token_expired" in low:
        return ("站点会话已失效（refresh_token 一次性，已被轮换或过期）："
                "需要用账号密码重新登录这个号才能再签到")
    if "429" in low:
        return "站点限流（429）：站点按出口 IP 限频，等十几秒再点一次"
    if "缺少 refresh_token" in text:
        return "这个号没有站点账号（纯 API Key 导入），签到签的是站点账号"
    return text or "签到失败（站点没有返回原因）"


def _run_refresh_quota(db: Session, schedule=None) -> dict:
    """刷新所有 key 的模型目录（星驰没有余额接口）。"""
    from admin.platform.shared import run_account_batch

    # 停用/封禁的号不再打上游（防止每次刷新都拿被禁的 Key 白撞 401）。
    rows = [row for row in xingchi_accounts.accounts_for(db)
            if getattr(row, "status", "") == "active"]
    ids = [int(row.id or 0) for row in rows]
    if not ids:
        return {"ok": False, "refreshed": 0, "failed": 0, "summary": "没有账号"}

    def worker(session: Session, account) -> dict:
        result = xingchi_accounts.sync_quota(session, account)
        return {"ok": bool(result.get("ok")),
                "models": result.get("models"),
                "error": result.get("error")}

    results = run_account_batch(ids, worker, label="xingchi-refresh-catalog")
    ok = sum(1 for r in results if r.get("ok"))
    return {"ok": ok > 0 and ok == len(ids), "refreshed": len(ids),
            "failed": len(ids) - ok,
            "summary": "校验 %d 个 API Key（%d 个失败）" % (len(ids), len(ids) - ok)}


def _run_checkin_all(db: Session, schedule=None) -> dict:
    """定时任务：号池每日签到。

    只对**有 refresh_token 的号**有效 —— 纯 key 导入的号没有站点账号，
    签到接口对它无从下手，跳过而不算失败（否则每天报警里全是误报）。
    """
    import json
    import random
    import time

    from admin.platform.xingchi.services import site as xingchi_site

    rows = [row for row in xingchi_accounts.accounts_for(db)
            if getattr(row, "status", "") == "active"
            and xingchi_accounts.credentials_of(row).get("refresh_token")]
    if not rows:
        return {"ok": True, "checked": 0,
                "summary": "没有带站点账号的号（纯 key 导入的号无法签到）"}

    ok = failed = 0
    errors = []
    gap = xingchi_site.checkin_gap()
    for index, row in enumerate(rows):
        uid = "?"
        try:
            uid = row.uid
            result = xingchi_site.checkin_with_retry(row, db)
            if not isinstance(result, dict):
                raise ValueError("签到结果不是字典")
            info = xingchi_accounts.credentials_of(row)
            if result.get("new_refresh"):
                info["refresh_token"] = result["new_refresh"]
                info["token_updated_at"] = int(time.time() * 1000)
            if result.get("new_access"):
                info["access_token"] = result["new_access"]
            if result.get("banned"):
                row.auth_json = json.dumps(info, ensure_ascii=False)
                db.add(row)
                db.commit()
                xingchi_accounts.mark_site_banned(
                    db, row, detail=str(result.get("ban_detail") or result.get("error") or ""),
                    reason="USER_INACTIVE 站点已禁用该账号（签到）")
            if result.get("balance") is not None:
                # 统一走 apply_balance：DB 两个字段 + 凭证里的 balance 缓存一起写，
                # 避免「DB 有值、凭证没值」或反过来导致面板一会儿有余额一会儿 -1。
                if xingchi_accounts.apply_balance(row, result["balance"]) < 0:
                    # 余额异常不能丢弃已经轮换的一次性 token。
                    result["ok"] = False
                    result["error"] = "余额不是有限数值"
                else:
                    # auth_json 紧接着会用 `info` 整段覆写，余额得同步进 info。
                    info["balance"] = result["balance"]
            row.auth_json = json.dumps(info, ensure_ascii=False)
            db.add(row)
            db.commit()
        except Exception as exc:  # noqa: BLE001 - 单号失败不能中断整批
            db.rollback()
            result = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        if result.get("ok"):
            ok += 1
        else:
            failed += 1
            errors.append({"uid": uid, "error": result.get("error")})
            logger.info("星驰签到失败 %s：%s", uid, result.get("error"))
        if index < len(rows) - 1:
            # 站点按出口 IP 对 refresh 限频：号池一次性连打，尾部必然 429。
            time.sleep(gap + random.random())
    return {"ok": failed == 0, "checked": len(rows), "ok_count": ok,
            "failed": failed, "errors": errors,
            "summary": "签到 %d 个号（%d 成功 / %d 失败）" % (len(rows), ok, failed)}


class XingChiAccountOps:
    """账号池 11 项操作（Gateway 契约 §AccountOps）。"""

    def list(self, db: Session) -> list[dict]:
        return [xingchi_accounts.public_view(row)
                for row in xingchi_accounts.accounts_for(db)]

    def scan(self) -> dict:
        return {"platform": PUBLIC, "items": [], "data_root": "",
                "summary": "星驰只能粘贴 API Key 导入（无本机登录态）"}

    def import_local(self, db: Session) -> dict:
        return xingchi_accounts.import_local(db)

    def import_record(self, db: Session, record: dict):
        return xingchi_accounts.import_record(db, record)

    def refresh(self, db: Session, account_id: int, *, force: bool = False) -> dict:
        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == PUBLIC).first()
        if account is None:
            return {"ok": False, "error": "账号不存在"}
        try:
            result = xingchi_accounts.sync_quota(db, account)
        except client.UpstreamError as exc:
            return {"ok": False, "error": exc.message, "kind": exc.kind}
        view = xingchi_accounts.public_view(account)
        return {"ok": bool(result.get("ok")), "account": view,
                "models": result.get("models"),
                "note": result.get("error") or ""}

    def keepalive(self, db: Session) -> dict:
        # API Key 不过期（除非用户在官网吊销），保活 = 逐个拉目录复检。
        rows = [row for row in xingchi_accounts.accounts_for(db)
                if getattr(row, "status", "") == "active"]
        ok = checked = 0
        errors = []
        for row in rows:
            account_id = row.id
            checked += 1
            try:
                result = xingchi_accounts.sync_quota(db, row)
                if result.get("ok"):
                    ok += 1
                else:
                    errors.append({"account_id": account_id, "error": result.get("error")})
            except Exception as exc:  # noqa: BLE001 - 单号失败不能中断整批
                db.rollback()
                errors.append({"account_id": account_id, "error": str(exc)})
        failed = checked - ok
        return {"ok": ok > 0 and failed == 0, "checked": checked, "renewed": ok,
                "failed": failed, "errors": errors,
                "summary": "复检 %d 个 API Key（%d 个有效）" % (checked, ok)}

    def checkin(self, db: Session) -> dict:
        """号池签到（2026-12-04 起真实执行）。

        有 refresh_token 的号才打得动签到接口；纯 key 导入的号跳过。
        """
        result = _run_checkin_all(db)
        return result

    def checkin_account(self, db: Session, account: Account) -> dict:
        """单号签到 —— 账号页那个「签到」按钮走这里（平台契约 `checkin_account`）。

        和「全部签到」共用 `site.checkin_with_retry`（同号刷新锁 + 429 退避），
        但只动一个号：不会因为池子里别的号被限流而连坐，也不会给整池打机器特征。
        签完顺手把站点返回的 `new_balance` 写回，省一次 `/auth/me`。
        """
        import json

        from admin.platform.xingchi.services import site as xingchi_site

        info = xingchi_accounts.credentials_of(account)
        if not info.get("refresh_token"):
            # supported=True：星驰**有**单号签到能力，只是这个号没绑站点账号。
            # 回 supported=False 会让前端把这个平台的按钮整个藏掉。
            return {"ok": False, "supported": True,
                    "reason": "这个号是纯 API Key 导入的，没有站点账号（签到签的是"
                              "站点账号，不是 sk-key），只能签到带密码的那些号"}

        result = xingchi_site.checkin_with_retry(account, db)
        recovered = False
        if (not result.get("ok") and info.get("password")
                and xingchi_site.is_session_dead(result.get("error"))):
            # refresh_token 一次性，过期后只能重登。签到按钮是最自然的「我要用
            # 这个号」的入口，顺手补一次浏览器登录，省掉单独的重登按钮。
            try:
                fresh = xingchi_site.relogin(account) or {}
                xingchi_accounts._persist_rotated(account, info, fresh)
                account.auth_json = json.dumps(info, ensure_ascii=False)
                db.add(account)
                db.commit()
                result = xingchi_site.checkin_with_retry(account, db)
                recovered = True
            except Exception as exc:  # noqa: BLE001 - 重登失败保留原始错误更准确
                logger.info("星驰#%s 签到前重新登录失败：%s",
                            getattr(account, "id", "?"), exc)
        # checkin_with_retry 内部已经把轮换后的 token 落库（save_rotated），
        # 这里只补余额。
        if result.get("balance") is not None:
            if xingchi_accounts.apply_balance(account, result["balance"]) < 0:
                result["ok"] = False
                result.setdefault("error", "余额不是有限数值")
            db.add(account)
            try:
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
        if recovered:
            result["recovered"] = True
        if not result.get("ok") and result.get("error"):
            result["error_hint"] = _explain_checkin_error(result.get("error"))
        return result

    def credits(self, db: Session) -> dict:
        return xingchi_accounts.summarize(db)

    def usage(self, db: Session, **filters) -> dict:
        from admin.models import UsageLog

        query = (db.query(UsageLog)
                 .filter(UsageLog.platform == PUBLIC))
        rows = query.order_by(UsageLog.id.desc()).limit(50).all()
        return {"platform": PUBLIC, "recent": [
            {"id": row.id, "model": row.model, "credits": row.credits,
             "created_at": row.created_at.isoformat() if row.created_at else None}
            for row in rows]}

    def health(self, db: Session, account_id: int) -> dict:
        """健康检查：API Key 有效性（拉目录）+ 真实对话（gpt-6.1-sol）。"""
        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == PUBLIC).first()
        if account is None:
            return {"ok": False, "error": "账号不存在"}
        steps: dict = {}
        try:
            data = xingchi_accounts.credentials_of(account)
            token = xingchi_accounts.token_of(data)
            steps["token"] = {"ok": bool(token)}
            if not token:
                return {"ok": False, "steps": steps,
                        "error": "账号凭证缺少 API Key"}
            catalog = client.fetch_catalog(token, account_id=int(account.id or 0))
            steps["catalog"] = {"ok": True, "models": len(catalog)}
            # 当前 key 的目录决定模型权限，不能使用其他分组的静态模型。
            slugs = [item["slug"] for item in catalog if item.get("slug")]
            model = _HEALTH_MODEL if _HEALTH_MODEL in slugs else \
                (slugs[0] if slugs else _HEALTH_MODEL)
            result = client.request_responses(
                token,
                {"model": model, "max_output_tokens": 8,
                 "input": [{"role": "user",
                            "content": [{"type": "input_text", "text": "ping"}]}]},
                account_id=int(account.id or 0))
            steps["chat"] = {"ok": isinstance(result, dict)
                             and result.get("object") == "response"
                             and result.get("status") not in ("failed", "incomplete")
                             and "error" not in result}
            return {"ok": all(s.get("ok") for s in steps.values()),
                    "steps": steps}
        except client.UpstreamError as exc:
            if xingchi_accounts.is_user_inactive_error(exc):
                xingchi_accounts.mark_site_banned(
                    db, account,
                    detail=" ".join(str(x) for x in (exc.message, exc.detail) if x))
            steps["error"] = {"ok": False, "kind": exc.kind,
                              "message": exc.message}
            return {"ok": False, "steps": steps}

    def inject(self, db: Session, account_id: int) -> dict:
        return {"supported": False,
                "message": "星驰 API Key 请在面板「导入凭证」里粘贴"}

    def diagnose_bans(self, db: Session) -> dict:
        """站点账号面封号诊断（带 access_token 的号逐个 /auth/me）。"""
        from admin.platform.xingchi.services import site as xingchi_site

        return xingchi_site.diagnose_bans(xingchi_accounts.accounts_for(db), db)

    def purge_banned(self, db: Session) -> dict:
        """删掉 site_status=banned 且 status=disabled 的号（只删站点明确封禁的）。"""
        removed = []
        for acc in xingchi_accounts.accounts_for(db):
            info = xingchi_accounts.credentials_of(acc)
            if info.get("site_status") == "banned" and acc.status == "disabled":
                removed.append({"id": acc.id, "email": acc.uid})
                db.delete(acc)
        db.commit()
        return {"removed": len(removed), "accounts": removed,
                "left": len(xingchi_accounts.accounts_for(db))}

    def export(self, db: Session, ids=None) -> dict:
        rows = xingchi_accounts.accounts_for(db)
        if ids:
            want = {int(i) for i in ids}
            rows = [row for row in rows if int(row.id or 0) in want]
        items = []
        for row in rows:
            data = xingchi_accounts.credentials_of(row)
            items.append({
                "platform": PUBLIC,
                "uid": xingchi_accounts.account_uid(row),
                "name": row.name,
                "credential": data,
            })
        return {"format": "xingchi-backup", "version": 1, "items": items}


class XingChiClientProbe:
    """客户端探测：星驰是 import-only，无本机登录态目录。"""

    def dirs(self) -> list[str]:
        return []

    def probe(self) -> dict:
        return {"platform": PUBLIC, "data_root": "", "roots": [],
                "session_files": 0, "accounts": 0,
                "summary": "星驰只能粘贴 API Key，无本机客户端可探测"}

    def schema(self) -> list[dict]:
        return []

    def read(self, key: str):
        return None

    def write(self, key: str, value) -> dict:
        return {"supported": False,
                "message": "星驰 API Key 请在面板「导入凭证」里粘贴"}


class XingChiGateway:
    """Gateway 管理契约实现（转发方法委托 gateway.py）。"""

    platform_id = PUBLIC

    def __init__(self, realm: str = ""):
        self.realm = realm

    # ---- 转发（热路径委托） ----
    def chat_completions(self, request, body):
        from admin.platform.xingchi import gateway
        return gateway.chat_completions(request)

    def responses(self, request, body):
        from admin.platform.xingchi import gateway
        return gateway.responses(request)

    def messages(self, request, body):
        from admin.platform.xingchi import gateway
        return gateway.messages(request)

    def count_tokens(self, request, body):
        from admin.platform.xingchi import gateway
        return gateway.count_tokens(request)

    def list_models(self, request):
        from admin.platform.xingchi import gateway
        return gateway.list_models(request)

    def balance(self, request):
        from admin.platform.xingchi import gateway
        return gateway.balance(request)

    # ---- 管理契约 ----
    def account_ops(self) -> XingChiAccountOps:
        return XingChiAccountOps()

    def task_runners(self) -> dict:
        # 延迟 import：routers 反过来依赖本模块，顶层 import 会成环。
        from admin.platform.xingchi.routers import accounts as _routes

        return {"xingchi_refresh_catalog": _run_refresh_quota,
                "xingchi_checkin": _run_checkin_all,
                "xingchi_autofill": _routes._run_autofill}

    def client_probe(self) -> XingChiClientProbe:
        return XingChiClientProbe()

    def overview_cards(self, db: Session) -> list[dict]:
        summary = xingchi_accounts.summarize(db)
        return [
            {"key": "accounts", "label": "API Key 数",
             "value": summary["total"],
             "sub": "启用 %d" % summary["active"],
             "icon": "fa-users", "tone": ""},
            {"key": "credits", "label": "余额",
             "value": "—",
             "sub": "星驰不提供余额查询",
             "icon": "fa-wallet", "tone": "brand"},
        ]


gateway = XingChiGateway("")
