"""星驰管理接口（/api/xingchi/*）。

两条入口并存：

* **导入凭证**（import-only）：粘贴 `sk-` Key 直接入池，不需要站点账号；
* **批量建号**（2026-12-04 吸纳上游）：拉起本机 Chromium 过 Cloudflare
  Turnstile 注册 → 换 refresh_token → 签到 → 建 key → 入池。

建号那条依赖站点账号面（`services/site.py`），只有 `refresh_token` 在的地方
才能签到 / 补 key；纯 key 导入的号这两件事天生做不了，接口会如实跳过。
"""
from __future__ import annotations

import json
import logging
import random
import threading
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator

from admin import jobrunner
from admin.db import SessionLocal
from admin.models import Account
from admin.platform.xingchi.core import client
from admin.platform.xingchi.core.endpoints import PUBLIC
from admin.platform.xingchi.services import accounts as xingchi_accounts
from admin.platform.xingchi.services import site as xingchi_site
from admin.security import require_admin
from admin.db import get_db

logger = logging.getLogger("admin.platform.xingchi.routers")

router = APIRouter(prefix="/api/xingchi", tags=["xingchi"])


class ImportIn(BaseModel):
    text: str = ""


class ImportLocalIn(BaseModel):
    uids: list[str] = []
    all: bool = False


class AccountPatch(BaseModel):
    status: str | None = None
    name: str | None = None


@router.get("/meta")
def meta(_: bool = Depends(require_admin)):
    return {
        "platform": PUBLIC,
        "label": "星驰 XingChi",
        "regions": [{"key": "cn", "label": "默认", "default": True}],
        "auth": {"mode": "import-only",
                 "explain": "在 https://xingchiapi.com/keys 申请 sk- API Key，粘贴导入"},
        "quota_kind": "none",
        "note": "星驰 API 公益站：Responses 协议上游，API Key 号池。"
                "本站不提供余额查询，可用性靠目录读取 + 真实请求验证。",
        "auth_mode": "import-only",
        "auth_explain": "星驰没有本机客户端登录态，也没有扫码/设备授权，"
                        "只能把 sk- API Key 粘贴到「导入凭证」。",
        "auth_home": "",
        "capabilities": {
            "scan": False, "import": True, "checkin": False,
            "refresh_quota": True, "credits": False,
        },
    }


@router.get("/accounts")
def list_accounts(realm: str = "", _: bool = Depends(require_admin),
                  db=Depends(get_db)):
    return {"platform": PUBLIC,
            "items": [xingchi_accounts.public_view(row)
                      for row in xingchi_accounts.accounts_for(db, realm)]}


@router.post("/accounts/import-local")
def import_local(body: ImportLocalIn, _: bool = Depends(require_admin),
                 db=Depends(get_db)):
    return xingchi_accounts.import_local(db)


@router.post("/accounts/import")
def import_batch(body: ImportIn, _: bool = Depends(require_admin),
                 db=Depends(get_db)):
    return xingchi_accounts.import_batch(db, body.text)


@router.post("/accounts/{account_id}/refresh")
def refresh_account(account_id: int, _: bool = Depends(require_admin),
                    db=Depends(get_db)):
    from admin.models import Account

    account = (db.query(Account)
               .filter(Account.id == account_id,
                       Account.platform == PUBLIC).first())
    if account is None:
        return {"ok": False, "error": "账号不存在"}
    try:
        result = xingchi_accounts.sync_quota(db, account)
    except client.UpstreamError as exc:
        return {"ok": False, "error": exc.message, "kind": exc.kind}
    return {"ok": bool(result.get("ok")),
            "account": xingchi_accounts.public_view(account),
            "models": result.get("models"),
            "note": result.get("error") or ""}


@router.patch("/accounts/{account_id}")
def patch_account(account_id: int, body: AccountPatch,
                  _: bool = Depends(require_admin), db=Depends(get_db)):
    from admin.models import Account

    account = (db.query(Account)
               .filter(Account.id == account_id,
                       Account.platform == PUBLIC).first())
    if account is None:
        return {"ok": False, "error": "账号不存在"}
    if body.status is not None:
        account.status = body.status
    if body.name is not None:
        from admin.security import clean_display_name
        account.name = clean_display_name(body.name)
    db.commit()
    return {"ok": True, "account": xingchi_accounts.public_view(account)}


@router.delete("/accounts/{account_id}")
def delete_account(account_id: int, _: bool = Depends(require_admin),
                   db=Depends(get_db)):
    from admin.models import Account

    account = (db.query(Account)
               .filter(Account.id == account_id,
                       Account.platform == PUBLIC).first())
    if account is None:
        return {"ok": False, "error": "账号不存在"}
    db.delete(account)
    db.commit()
    return {"ok": True}


@router.get("/export")
def export_accounts(ids: str = "", _: bool = Depends(require_admin),
                    db=Depends(get_db)):
    id_list = None
    if ids.strip():
        try:
            id_list = [int(i) for i in ids.split(",") if i.strip()]
        except ValueError:
            id_list = None
    from admin.platform.xingchi.platform_gateway import XingChiAccountOps
    return XingChiAccountOps().export(db, id_list)


# ---------------------------------------------------------------------------
# 批量建号（2026-12-04 吸纳上游）
#
# 站点的注册 / 登录都要过 Cloudflare Turnstile：Playwright launch() 出来的
# 实例带 `navigator.webdriver = true`，点完复选框一直转圈再重置。只有
# 「正常启动的 Chromium + CDP 附加」才过 —— 见 services/browser.py 的说明。
# 所以这里是**在本机拉起真实浏览器**，不是纯 HTTP 打接口。
#
# 一个号建出来必须按顺序做完三件事，否则在池子里是「有号但没用」：
#   1. refresh   → 换 access_token（refresh_token 一次性轮换，顺手读回余额）
#   2. checkin   → 领当天额度，以它返回的 new_balance 为准
#   3. create_key→ 建上游 sk- key，这才是打模型的凭据
# ---------------------------------------------------------------------------
class BatchRegisterBody(BaseModel):
    count: int = Field(default=1, ge=1, le=50)
    email_digits: int = Field(default=10, ge=4, le=12)
    email_suffix: str = Field(default="@qq.com")
    password: str | None = None
    provision: bool = Field(default=True, description="建号后自动签到 + 建 key")


class AutofillBody(BaseModel):
    """「边封边蹬」可改字段（只传要改的）。"""

    enabled: bool | None = None
    target: int | None = Field(default=None, ge=1, le=200)
    max_per_round: int | None = Field(default=None, ge=1, le=50)
    min_interval_s: int | None = Field(default=None, ge=0, le=86400)
    cleanup_inactive: bool | None = None
    cleanup_mode: str | None = None


class ConcurrencyBody(BaseModel):
    account_inflight: int | None = Field(default=None, ge=1, le=50)
    base_inflight: int | None = Field(default=None, ge=1, le=50)
    apply_to_all: bool = False

    @model_validator(mode="before")
    @classmethod
    def _check_change(cls, values):
        if isinstance(values, dict):
            if not ({"account_inflight", "base_inflight"} & set(values)):
                raise ValueError("至少提供 account_inflight 或 base_inflight")
            changed = {"account_inflight", "base_inflight"} & set(values)
            if any(values.get(name) is None for name in changed):
                raise ValueError("并发配置不能为 null")
        return values


class AccountConcurrencyBody(BaseModel):
    account_inflight: int | None = Field(default=None, ge=1, le=50)


class _NullJob:
    """手动/scheduler 触发自动补号时给 `_register_worker` 的进度桩。"""

    id = "autofill"

    def set_phase(self, *_a, **_k) -> None:
        pass

    def beat(self, *_a, **_k) -> None:
        pass

    def add_item(self, *_a, **_k) -> None:
        pass


#: 同一时刻只允许一个批量建号任务（共享一个浏览器实例）
_REGISTER_LOCK = threading.Lock()


def _browser_host():
    from admin.platform.xingchi.services import browser as xbrowser

    return xbrowser.BrowserHost()


@router.get("/status")
def status(_: bool = Depends(require_admin), db=Depends(get_db)):
    rows = xingchi_accounts.accounts_for(db)
    with_site = sum(1 for a in rows if xingchi_accounts.credentials_of(a).get("refresh_token"))
    try:
        browser_status = _browser_host().status()
    except Exception as error:  # noqa: BLE001 - 状态查询不能因为浏览器探测失败而 500
        browser_status = {"error": str(error)[:200]}
    return {
        "platform": PUBLIC,
        "accounts": len(rows),
        "active": sum(1 for a in rows if a.status == "active"),
        "with_site_account": with_site,
        "browser": browser_status,
        "note": "with_site_account = 有 refresh_token 的号（能签到 / 补 key）；"
                "纯 key 导入的号没有这一项。",
    }


@router.post("/browser/start")
def browser_start(_: bool = Depends(require_admin)):
    """预热浏览器（第一次批量建号前点一下，省掉首号冷启动）。"""
    try:
        return {"ok": True, **_browser_host().ensure()}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"浏览器启动失败：{exc}") from exc


def _provision_new(db, account: Account, item: dict) -> None:
    """新号三件套走 `provision_fast`，并把拿到的 key 交给号池入库。"""
    packed = xingchi_site.provision_fast(account)
    patch = packed["patch"]
    result = packed["result"]

    info = xingchi_accounts.credentials_of(account)
    info.update({k: v for k, v in patch.items() if v is not None})
    info["token_updated_at"] = int(time.time() * 1000)
    account.auth_json = json.dumps(info, ensure_ascii=False)
    if patch.get("balance") is not None:
        account.balance_remain = int(round(float(patch["balance"])))
        account.balance_total = account.balance_remain
    db.add(account)
    db.commit()

    if not patch.get("key"):
        raise RuntimeError("签到成功但没有建出 key（站点返回空 key）")

    # 建出来的 key 才是号池的凭证。site 字段一并带过去，后续签到 / 补 key 靠它。
    record = {
        "key": patch["key"],
        "uid": str(account.uid or "").strip(),
        "name": str(account.uid or "").strip(),
        "source": "browser",
        "refresh_token": patch.get("refresh_token"),
        "access_token": patch.get("access_token"),
        "user_id": patch.get("user_id"),
        "password": info.get("password"),
        "group": patch.get("group"),
        "group_id": patch.get("group_id"),
        "key_id": patch.get("key_id"),
        "balance": patch.get("balance"),
        "concurrency": patch.get("concurrency"),
        "token_updated_at": info["token_updated_at"],
    }
    saved, _created = xingchi_accounts.import_record(db, record)
    item.update(result)
    item["balance"] = saved.balance_remain
    item["id"] = saved.id


def _register_worker(job: jobrunner.Job, body: BatchRegisterBody) -> dict:
    """jobrunner worker：建 count 个号，逐个上报进度。"""
    if not _REGISTER_LOCK.acquire(blocking=False):
        raise RuntimeError("已有批量建号任务在跑，等它结束再试")
    page = None
    ok = failed = 0
    try:
        from admin.platform.xingchi.core.cdp import CDPPage
        from admin.platform.xingchi.services import browser as xbrowser

        host = _browser_host()
        job.set_phase("启动浏览器")
        host.ensure()

        # 每个任务开**独立标签页**：不带上次残留的 cookie / localStorage，
        # 也不会撞上别的任务正在用的那个页面。
        page = CDPPage(host.port)
        for index in range(body.count):
            job.set_phase(f"注册第 {index + 1}/{body.count} 个")
            job.beat("正在过 Turnstile")
            item: dict = {}
            try:
                reg = xbrowser.register_one(page, password=body.password)
                item.update({"email": reg["email"], "state": "ok",
                             "user_id": reg.get("user_id")})
                db = SessionLocal()
                try:
                    # 先建一个**未入库**的临时账号承载站点凭证：provision_fast
                    # 只读 auth_json，不需要它在表里。
                    temp = Account(
                        platform=xingchi_accounts.PLATFORM,
                        uid=reg["email"],
                        domain="cn",
                        status="active",
                        auth_json=json.dumps({
                            "refresh_token": reg.get("refresh_token"),
                            "access_token": reg.get("auth_token"),
                            "password": reg.get("password"),
                            "user_id": reg.get("user_id"),
                            "balance": reg.get("balance"),
                            "token_updated_at": int(time.time() * 1000),
                        }, ensure_ascii=False),
                    )
                    if body.provision:
                        job.set_phase(f"{reg['email']} 签到 + 建 key")
                        _provision_new(db, temp, item)
                    else:
                        # 只建号不建 key：仍要落一条（有 refresh_token、无 key），
                        # 之后可以用「补建 key」补上。**必须 disabled** —— 没有
                        # key 的号进了候选池只会让网关挑到它然后报「账号没有 API Key」。
                        saved, _ = xingchi_accounts._upsert(db, {
                            "key": "",
                            "uid": reg["email"],
                            "name": reg["email"],
                            "source": "browser",
                            "refresh_token": reg.get("refresh_token"),
                            "access_token": reg.get("auth_token"),
                            "password": reg.get("password"),
                            "user_id": reg.get("user_id"),
                            "balance": reg.get("balance"),
                        })
                        saved.status = "disabled"
                        saved.last_err_msg = "已注册但未建 key（点「补建 Key」后可启用）"
                        db.add(saved)
                        db.commit()
                        item["id"] = saved.id
                        item["state"] = "pending-key"
                finally:
                    db.close()
                ok += 1
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)[:200]
                state = "skipped" if ("已存在" in msg or "already" in msg.lower()) else "error"
                item.update({"state": state, "error": msg})
                if state != "skipped":
                    failed += 1
                logger.info("星驰建号单条结果：%s %s", state, msg)
            job.add_item(item)
    finally:
        try:
            if page is not None:
                page.close()
        except Exception:  # noqa: BLE001
            pass
        _REGISTER_LOCK.release()
    return {"ok": ok, "failed": failed, "total": body.count}


@router.post("/batch-register")
def batch_register(body: BatchRegisterBody, _: bool = Depends(require_admin)):
    key = f"xingchi-register-{uuid.uuid4().hex[:8]}"

    def worker(job: jobrunner.Job) -> dict:
        return _register_worker(job, body)

    job = jobrunner.RUNNER.start(key, body.count, worker, title="批量注册账号（星驰公益站）")
    return {"ok": True, "job_id": job.id, "total": body.count}


# ---------------------------------------------------------------------------
# 号池批量动作（签到 / 补 key）
# ---------------------------------------------------------------------------
def _bulk_job(title: str, fn) -> dict:
    db = SessionLocal()
    try:
        ids = [a.id for a in xingchi_accounts.accounts_for(db)]
    finally:
        db.close()
    key = f"xingchi-bulk-{uuid.uuid4().hex[:8]}"

    def worker(job: jobrunner.Job) -> dict:
        ok = failed = skipped = 0
        wdb = SessionLocal()
        try:
            for aid in ids:
                item = {"id": aid}
                try:
                    acc = wdb.get(Account, aid)
                    item["email"] = xingchi_accounts.account_uid(acc) if acc else ""
                    job.beat(item["email"])
                    state = fn(wdb, acc, item)
                    if state == "skipped":
                        skipped += 1
                    else:
                        ok += 1
                except Exception as exc:  # noqa: BLE001
                    item.update({"state": "error", "error": str(exc)[:200]})
                    failed += 1
                job.add_item(item)
        finally:
            wdb.close()
        return {"ok": ok, "failed": failed, "skipped": skipped, "total": len(ids)}

    job = jobrunner.RUNNER.start(key, len(ids), worker, title=title)
    return {"ok": True, "job_id": job.id, "total": len(ids)}


@router.post("/checkin-all")
def checkin_all(_: bool = Depends(require_admin)):
    """全部签到领额度。

    号间隔：站点对 `/auth/refresh` 按出口 IP 限频，连着打整个池子尾部必然 429。
    两条入口（这里和定时任务）共用 `site.checkin_gap` + `checkin_with_retry`。
    """
    paced = {"first": True}

    def one(db, acc, item):
        if not xingchi_accounts.credentials_of(acc).get("refresh_token"):
            item["state"] = "skipped"
            item["error"] = "纯 key 导入的号没有 refresh_token，无法签到"
            return "skipped"
        if not paced["first"]:
            time.sleep(xingchi_site.checkin_gap() + random.random())
        paced["first"] = False
        result = xingchi_site.checkin_with_retry(acc, db)
        if result.get("banned"):
            xingchi_accounts.mark_site_banned(
                db, acc,
                detail=str(result.get("ban_detail") or result.get("error") or ""),
                reason="USER_INACTIVE 站点已禁用该账号（签到）")
            info = xingchi_accounts.credentials_of(acc)
            acc.auth_json = json.dumps(info, ensure_ascii=False)
            db.add(acc)
            db.commit()
            item.update({"state": "error", "error": result.get("error", ""),
                         "banned": True})
            return "ok"
        info = xingchi_accounts.credentials_of(acc)
        if result.get("new_refresh"):
            info["refresh_token"] = result["new_refresh"]
            info["token_updated_at"] = int(time.time() * 1000)
        if result.get("new_access"):
            info["access_token"] = result["new_access"]
        acc.auth_json = json.dumps(info, ensure_ascii=False)
        if result.get("balance") is not None:
            acc.balance_remain = int(round(float(result["balance"])))
            acc.balance_total = acc.balance_remain
            info["balance"] = result["balance"]
            acc.auth_json = json.dumps(info, ensure_ascii=False)
        db.add(acc)
        db.commit()
        item.update({"state": "ok" if result.get("ok") else "error",
                     "amount": result.get("amount"),
                     "already": bool(result.get("already")),
                     "error": result.get("error", "")})
        return "ok"

    return _bulk_job("全部签到（星驰公益站）", one)


@router.post("/provision-all")
def provision_all(_: bool = Depends(require_admin)):
    """给「有站点账号但没 key」的号补建 key（顺手签到）。"""

    def one(db, acc, item):
        info = xingchi_accounts.credentials_of(acc)
        if info.get("key"):
            item["state"] = "skipped"
            return "skipped"
        if not info.get("refresh_token"):
            item["state"] = "skipped"
            item["error"] = "没有 refresh_token，无法补建 key"
            return "skipped"
        try:
            _provision_new(db, acc, item)
        except Exception as exc:  # noqa: BLE001 - USER_INACTIVE 也在这里即时停用
            if xingchi_accounts.is_user_inactive_error(exc):
                xingchi_accounts.mark_site_banned(
                    db, acc, detail=str(exc)[:300],
                    reason="USER_INACTIVE 站点已禁用该账号（补建 key）")
                item.update({"state": "error", "error": str(exc)[:200],
                             "banned": True})
                return "ok"
            raise
        item["state"] = "ok"
        return "ok"

    return _bulk_job("补建 API Key（星驰公益站）", one)


# ---------------------------------------------------------------------------
# 并发设置（控制台 UI 已调用这些路径）
# ---------------------------------------------------------------------------
@router.get("/concurrency")
def concurrency_get(_: bool = Depends(require_admin)):
    """当前统一并发配置 + 各号覆盖情况。"""
    db = SessionLocal()
    try:
        accounts = xingchi_accounts.accounts_for(db)
        settings = xingchi_accounts.configured_concurrency(db, accounts=accounts)
        overrides = [
            {"id": a.id, "email": a.uid, "max_in_flight": a.max_in_flight,
             "effective": xingchi_accounts.effective_inflight(a)}
            for a in accounts if a.max_in_flight is not None
        ]
        return {"ok": True, **settings, "accounts": len(accounts),
                "overrides": overrides}
    finally:
        db.close()


@router.put("/concurrency")
def concurrency_put(body: ConcurrencyBody, _: bool = Depends(require_admin)):
    """保存统一并发设置并同步到星驰账号；`apply_to_all` 时清全部单号覆盖。"""
    db = SessionLocal()
    try:
        settings = xingchi_accounts.set_configured_concurrency(
            db, account_inflight=body.account_inflight,
            base_inflight=body.base_inflight)
        # 本网关没有独立的「基础并发」层：统一值本身就是逐号写入，
        # 每次保存都已覆盖全部号，所以 apply_to_all 恒为已生效。
        return {"ok": True, **settings,
                "applied_to_all": bool(body.apply_to_all),
                "cleared_overrides": int(settings.get("accounts_updated") or 0)}
    finally:
        db.close()


@router.put("/accounts/{account_id}/concurrency")
def account_concurrency_put(account_id: int, body: AccountConcurrencyBody,
                            _: bool = Depends(require_admin)):
    """单号覆盖（传 null 恢复跟随统一设置）。"""
    db = SessionLocal()
    try:
        acc = db.get(Account, account_id)
        if not acc or acc.platform != xingchi_accounts.PLATFORM:
            raise HTTPException(404, "账号不存在")
        xingchi_accounts.set_account_inflight(db, acc, body.account_inflight)
        return {"ok": True, "id": acc.id, "email": acc.uid,
                "max_in_flight": acc.max_in_flight,
                "effective": xingchi_accounts.effective_inflight(acc)}
    finally:
        db.close()


@router.get("/jobs/running")
def jobs_running(_: bool = Depends(require_admin)):
    """当前还在跑的星驰任务 —— 页面刷新后靠它把进度条接回来。"""
    out = []
    try:
        for job in list(jobrunner.RUNNER._jobs.values()):  # noqa: SLF001 - 只读枚举
            if getattr(job, "status", "") != "running":
                continue
            if not str(getattr(job, "key", "")).startswith("xingchi-"):
                continue
            out.append({
                "job_id": job.id,
                "key": job.key,
                "title": job.title,
                "done": job.done,
                "total": job.total,
                "phase": job.phase,
            })
    except Exception:  # noqa: BLE001
        pass
    out.sort(key=lambda j: j.get("done", 0))
    return {"jobs": out}


# ---------------------------------------------------------------------------
# 边封边蹬（自动补号）—— 只针对星驰
# ---------------------------------------------------------------------------
@router.get("/autofill")
def autofill_get(probe: bool = False, _: bool = Depends(require_admin)):
    """边封边蹬配置 + 当前可用数；`probe=1` 走真实探活（逐号打上游 /v1/models）。"""
    db = SessionLocal()
    try:
        cfg = xingchi_accounts.get_autofill_config(db)
        db_usable = len(xingchi_accounts.usable(db))
        out = {
            "ok": True,
            "config": cfg,
            "usable_db": db_usable,
            "accounts": len(xingchi_accounts.accounts_for(db)),
            "gap": max(0, cfg["target"] - db_usable),
            "task": "xingchi_autofill",
            "note": "可用数默认取 DB 口径；probe=1 是真实探活口径。",
        }
        if probe:
            out["probe"] = xingchi_accounts.probe_usability(db)
            out["usable"] = out["probe"]["usable"]
            out["gap"] = max(0, cfg["target"] - out["usable"])
        else:
            out["usable"] = db_usable
        return out
    finally:
        db.close()


@router.put("/autofill")
def autofill_put(body: AutofillBody, _: bool = Depends(require_admin)):
    """改边封边蹬配置，改完立刻生效（不重启）。"""
    db = SessionLocal()
    try:
        cfg = xingchi_accounts.set_autofill_config(
            db, body.model_dump(exclude_none=True))
        return {"ok": True, "config": cfg}
    finally:
        db.close()


@router.post("/autofill/run")
def autofill_run(_: bool = Depends(require_admin)):
    """立刻跑一轮边封边蹬（同步）：探活 → 清死号 → 不够就建号 → 再探活。"""
    return {"ok": True, **_run_autofill()}


def _run_autofill() -> dict:
    """边封边蹬：先清死号，再按缺口补号。定时与手动共用。"""
    gap = 0
    usable = 0
    cleaned: dict = {"mode": "disable", "disabled": 0, "deleted": 0, "accounts": []}
    db = SessionLocal()
    try:
        cfg = xingchi_accounts.get_autofill_config(db)
        if not cfg["enabled"]:
            return {"skipped": "disabled",
                    "hint": "在控制台把边封边蹬打开才会自动清理与建号"}
        probe = xingchi_accounts.probe_usability(db)
        usable = probe["usable"]
        if cfg.get("cleanup_inactive", True):
            dead = list(probe.get("inactive_ids") or []) + \
                list(probe.get("no_key_ids") or [])
            if dead:
                cleaned = xingchi_accounts.cleanup_inactive_accounts(
                    db, dead, mode=cfg.get("cleanup_mode") or "disable")
        if usable >= cfg["target"]:
            return {"cleaned": cleaned, "usable": usable,
                    "target": cfg["target"], "skipped": "enough"}
        gap = min(cfg["max_per_round"], cfg["target"] - usable)
        waited = time.time() - float(cfg.get("last_register_at") or 0)
        if cfg["min_interval_s"] and waited < cfg["min_interval_s"]:
            return {"cleaned": cleaned, "usable": usable,
                    "target": cfg["target"], "skipped": "throttled",
                    "retry_in_s": int(cfg["min_interval_s"] - waited)}
    finally:
        db.close()

    if gap <= 0:
        return {"cleaned": cleaned, "usable": usable, "skipped": "no_gap"}

    # 先记本轮尝试时间：建号失败（锁被占 / 浏览器起不来）也受节流约束。
    db = SessionLocal()
    try:
        xingchi_accounts.touch_autofill_register_at(db)
    finally:
        db.close()

    body = BatchRegisterBody(count=gap, provision=True)
    try:
        created = _register_worker(_NullJob(), body)
    except Exception as exc:  # noqa: BLE001
        return {"cleaned": cleaned, "usable_before": usable,
                "requested": gap, "error": str(exc)[:200]}

    db = SessionLocal()
    try:
        after = xingchi_accounts.probe_usability(db)
    finally:
        db.close()
    return {
        "cleaned": cleaned,
        "usable_before": usable,
        "requested": gap,
        "created": created,
        "usable_after": after["usable"],
        "target": cfg["target"],
        "details": after["details"],
    }


@router.post("/diagnose-bans")
def diagnose_bans(_: bool = Depends(require_admin)):
    """站点账号面封号诊断（/auth/me），命中 USER_INACTIVE 即标停用。"""
    db = SessionLocal()
    try:
        out = xingchi_site.diagnose_bans(xingchi_accounts.accounts_for(db), db)
        return {"ok": True, **out}
    finally:
        db.close()


@router.post("/purge-banned")
def purge_banned(_: bool = Depends(require_admin)):
    """删除 site_status=banned 且 disabled 的号；手动停用的号不动。"""
    db = SessionLocal()
    try:
        from admin.platform.xingchi.platform_gateway import XingChiAccountOps

        out = XingChiAccountOps().purge_banned(db)
        return {"ok": True, **out}
    finally:
        db.close()
