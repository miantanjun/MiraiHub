"""Bohrium 管理接口：`/api/bohrium/*`。

    GET  /api/bohrium/meta                 平台元信息
    GET  /api/bohrium/local-gateway        本地模式网关发现结果（端口/会话/提示）
    GET  /api/bohrium/scan-local           扫描本机客户端登录态（不含 token）
    POST /api/bohrium/import-local         从客户端导入
    POST /api/bohrium/import               粘贴 token 导入
    GET  /api/bohrium/accounts             账号列表
    POST /api/bohrium/accounts/{id}/refresh 刷新额度（先验 token）
    POST /api/bohrium/accounts/{id}/test    分段健康检查
    POST /api/bohrium/accounts/{id}/checkin 单号签到（= 每日任务）
    POST /api/bohrium/checkin              全池签到
    POST /api/bohrium/tasks                手动跑某周期任务（daily/weekly/longterm）
    GET  /api/bohrium/models               模型目录（本地网关动态优先）
    GET  /api/bohrium/usage                用量（本网关账本）
    GET  /api/bohrium/export               导出（脱敏）

## 为什么模型目录在这里再暴露一次

客户端 `/v1/models` 在**本地网关**上，控制台需要能直接看到「这台机器现在能
调到哪些模型、上下文多大、倍率多少」。同一条 `client.list_models()` 被
`/v1/models` 和管理接口共用，避免两处口径不一致（skill 里点过这个坑）。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.models import Account
from admin.platform.bohrium.core import client, endpoints
from admin.platform.bohrium.services import accounts as ba
from admin.platform.bohrium.services import tasks as bt
from admin.security import require_admin

logger = logging.getLogger("admin.platform.bohrium.routers")
router = APIRouter(prefix="/api/bohrium", tags=["bohrium"])


def _account_or_404(db: Session, acc_id: int) -> Account:
    account = db.query(Account).filter(Account.id == int(acc_id),
                                       Account.platform == endpoints.PLATFORM).first()
    if account is None:
        raise HTTPException(404, "账号不存在或不属于 Bohrium")
    return account


@router.get("/meta")
def meta(_: bool = Depends(require_admin)):
    return {
        "platform": endpoints.PLATFORM,
        "label": "Bohrium 科学空间",
        "auth": "客户端登录态（brmToken）；本地模式走 127.0.0.1 客户端网关",
        "auth_mode": "local-scan",
        "quota_kind": "integral",
        "protocols": ["openai", "anthropic", "responses"],
        "models_source": "本地网关 /v1/models（动态）",
        "tasks": ["daily", "weekly", "longterm", "checkin", "keepalive", "protect"],
        "note": ("玻尔科学空间（SciX）是本地 agent + 本地模型网关：模型目录与"
                 "上游凭据都在桌面端，网关这边只做发现与转发。任务面覆盖"
                 "积分领取、新手任务、club 每日三档。"),
    }


@router.get("/local-gateway")
def local_gateway(_: bool = Depends(require_admin)):
    """本地模式网关发现：端口、storeId、可用会话、提示。"""
    info = client.discover()
    models = []
    if info.get("ok"):
        try:
            models = client.list_models(info)
        except client.UpstreamError as exc:
            return {"ok": False, "error": exc.to_dict(), **{k: info.get(k) for k in
                                                            ("base", "source", "store_id")}}
    return {
        "ok": bool(info.get("ok")),
        "base": info.get("base") or "",
        "source": info.get("source") or "",
        "store_id": info.get("store_id") or "",
        "sessions": info.get("sessions") or [],
        "hint": info.get("hint") or "",
        "model_count": len(models),
        "models": models,
    }


@router.get("/scan-local")
def scan_local(_: bool = Depends(require_admin)):
    return ba.scan_local()


@router.post("/auth/start")
def auth_start(_: bool = Depends(require_admin)):
    """浏览器授权登录：起一个独立 profile 的浏览器，登录完自动落号池。"""
    from admin.platform.bohrium.services import login as bl

    try:
        return bl.start()
    except RuntimeError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@router.get("/auth/poll")
def auth_poll(session: str, _: bool = Depends(require_admin),
              db: Session = Depends(get_db)):
    from admin.platform.bohrium.services import login as bl

    result = bl.poll(session)
    if result.get("ok") and result.get("record"):
        account, created = ba.import_record(db, result.pop("record"))
        result["account_id"] = int(account.id or 0)
        result["created"] = created
    return result


@router.post("/auth/cancel")
def auth_cancel(session: str, _: bool = Depends(require_admin)):
    from admin.platform.bohrium.services import login as bl

    return bl.cancel(session)


@router.post("/import-local")
def import_local(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    return ba.import_local(db)


class ImportIn(BaseModel):
    credential: dict | None = None
    token: str = ""
    text: str = ""
    name: str = ""


@router.post("/import")
def import_account(body: ImportIn, _: bool = Depends(require_admin),
                   db: Session = Depends(get_db)):
    record = dict(body.credential or {})
    raw = (body.token or body.text or "").strip()
    if raw and not record:
        record = {"token": raw.splitlines()[0].strip()}
    if body.name:
        record.setdefault("name", body.name)
    token = str(record.get("token") or "")
    if token.lower().startswith("bearer "):
        record["token"] = token[7:].strip()
    if not record.get("token"):
        raise HTTPException(400, detail="需要 credential 或 token")
    try:
        account, created = ba.import_record(db, record)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    return {"ok": True, "id": account.id, "name": account.name,
            "uid": account.uid, "created": created}


@router.get("/accounts")
def list_accounts(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    from admin.platform.bohrium.platform_gateway import BohriumAccountOps

    return BohriumAccountOps("").list(db)


@router.post("/accounts/{acc_id}/refresh")
def refresh(acc_id: int, _: bool = Depends(require_admin),
            db: Session = Depends(get_db)):
    from admin.platform.bohrium.platform_gateway import BohriumAccountOps

    try:
        return BohriumAccountOps("").refresh(db, acc_id, force=True)
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.post("/accounts/{acc_id}/test")
def test(acc_id: int, _: bool = Depends(require_admin),
         db: Session = Depends(get_db)):
    from admin.platform.bohrium.platform_gateway import BohriumAccountOps

    try:
        return BohriumAccountOps("").health(db, acc_id)
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.post("/accounts/{acc_id}/checkin")
def checkin_account(acc_id: int, _: bool = Depends(require_admin),
                    db: Session = Depends(get_db)):
    account = _account_or_404(db, acc_id)
    try:
        return bt._sweep(db, account, period="daily")
    except client.UpstreamError as exc:
        raise HTTPException(502, detail=exc.message) from exc


@router.post("/checkin")
def checkin_all(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    from admin.platform.bohrium.platform_gateway import run_checkin

    result = run_checkin(db)
    if not result.get("accounts"):
        return {"supported": True, "ok": False,
                "summary": "没有可签到的账号（先扫描/导入登录态）"}
    return result


class TasksIn(BaseModel):
    period: str = "daily"


@router.post("/tasks")
def run_tasks(body: TasksIn, _: bool = Depends(require_admin),
              db: Session = Depends(get_db)):
    """手动跑一档任务：daily / weekly / longterm。

    这三档同时被调度器按 `bohrium_daily_tasks` / `bohrium_weekly_tasks` /
    `bohrium_longterm_tasks` 触发，手动入口只是补一次。
    """
    period = str(body.period or "daily").lower()
    if period not in ("daily", "weekly", "longterm"):
        raise HTTPException(400, detail="period 只支持 daily / weekly / longterm")
    from admin.platform.bohrium.platform_gateway import _run_period

    return _run_period(db, None, period)


@router.get("/models")
def models(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """模型目录：直接用号池里的 Key 打模型网关（46 个，动态）。"""
    rows = []
    account = None
    token = ""
    for candidate in ba.accounts_for(db):
        if (getattr(candidate, "status", "") or "") != "active":
            continue
        try:
            gateway_key = ba.ensure_key(db, candidate)
            rows = client.fetch_models(gateway_key, account_id=int(candidate.id or 0))
            account = candidate
            token = ba.token_of(ba.credentials_of(candidate))
            break
        except client.UpstreamError:
            continue
    if not rows:
        fallback = client.brm_token_from_client()
        if fallback:
            try:
                minted = client.ensure_gateway_key(fallback)
                rows = client.fetch_models(minted["key"])
                token = fallback
            except client.UpstreamError as exc:
                return {"models": [], "count": 0, "error": exc.to_dict()}
    synced = {}
    if rows:
        from admin.platform.bohrium.services import models as bm

        try:
            synced = bm.sync_model_configs(
                db, token=token, models=rows,
                account_id=int(getattr(account, "id", 0) or 0))
        except Exception:  # noqa: BLE001 - 同步失败不影响目录返回
            logger.exception("Bohrium 模型配置同步失败")
    return {"models": rows, "count": len(rows),
            "source": "model-gateway",
            "gateway": endpoints.GATEWAY,
            "account": getattr(account, "name", "") or "",
            "synced": synced}


@router.get("/usage")
def usage(days: int = 30, _: bool = Depends(require_admin),
          db: Session = Depends(get_db)):
    from admin.platform.bohrium.platform_gateway import BohriumAccountOps

    return BohriumAccountOps("").usage(db, days=days)


@router.get("/export")
def export(ids: str = "", _: bool = Depends(require_admin),
           db: Session = Depends(get_db)):
    parsed = [int(part) for part in ids.split(",") if part.strip().isdigit()]
    return ba.export_accounts(db, parsed or None)
