"""定时任务管理：列表 / 新增 / 修改 / 删除 / 启停 / 立即运行。"""
import json
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.models import Schedule, SystemSetting
from admin.scheduler import run_task, _dump_result, start_growth_plan, _next_task_run_at
from admin.security import require_admin, clean_display_name
from admin.schedule_timing import ScheduleTiming, timing_of, next_run_at, cycle_label, display_name

router = APIRouter(prefix="/api/schedules", tags=["schedules"])

#: **内建**任务（WorkBuddy 那批）。
#:
#: 平台专属任务（`trae_checkin` / `qoder_checkin` …）**不列在这里** ——
#: 它们由各平台 `Gateway.task_runners()` 声明，见 `_platform_tasks()`。
#: 写死的清单会让新平台的任务永远进不了下拉框。
TASK_CHOICES = ["refresh_balances", "refresh_credits", "sync_models", "daily_checkin",
                "refresh_growth_tasks", "run_growth_tasks",
                "run_growth_plan", "keepalive_tokens", "ban_recheck",
                "daily_activity"]


def _platform_tasks() -> tuple[dict, dict]:
    """从所有平台收集专属任务。

    返回 `(task -> label, task -> [platform_id, ...])`。

    **失败一律跳过**：某个平台加载不了不能影响其它平台的任务出现在清单里。
    """
    labels: dict = {}
    owners: dict = {}
    try:
        from admin.platform import registry
        from admin.platform.loader import load_platforms

        load_platforms()
        for platform_id in registry.ids():
            spec = registry.get(platform_id)
            if spec is None:
                continue
            gateway = registry.load_platform_gateway(spec, spec.realm)
            if gateway is None:
                continue
            try:
                runners = gateway.task_runners() or {}
            except Exception:  # noqa: BLE001
                continue
            for task in runners:
                name = str(task)
                owners.setdefault(name, []).append(platform_id)
                if name not in labels:
                    labels[name] = "%s（%s）" % (
                        _TASK_FALLBACK_LABEL.get(name, name), spec.label)
    except Exception:  # noqa: BLE001 - 清单收集失败退回内建清单
        pass
    return labels, owners


#: 平台任务的展示名（不写在这里就用任务名本身）
#:
#: 新增平台注册任务时**必须在这里加一行** —— 否则前端下拉会显示
#: 原始任务名（如 `loomy_checkin（Loomy）`），用户看不懂。
_TASK_FALLBACK_LABEL = {
    "xingchi_checkin": "每日签到领额度",
    "xingchi_reset_rounds": "清零本轮轮次计数",
    "xingchi_refresh_balance": "刷新剩余额度",
    "xingchi_autofill": "边封边蹬（自动补号，维持可用数）",
    "trae_checkin": "签到领取积分",
    "qoder_checkin": "签到领取权益",
    "loomy_checkin": "签到领取每日积分（5000）",
    "refresh_quota": "刷新额度",
    # 各平台的会话保活（token 续期）：不需要每天做，按小时跑即可。
    "trae_keepalive": "会话保活",
    "qoder_keepalive": "会话保活",
    "loomy_keepalive": "会话保活",
    "raccoon_keepalive": "会话保活（续期临期 JWT）",
    "marvis_keepalive": "会话保活（续期临期登录态）",
    "raccoon_expiry_sweep": "过期清扫（标记失效账号）",
    "codearts_checkin": "签到领取权益（CodeArts）",
    "codearts_keepalive": "会话保活（续期 STS 临时凭证）",
    "wps_lingxi_checkin": "签到领取灵犀智点",
    "wps_lingxi_keepalive": "会话保活（校验 Cookie + 同步智点）",
    "wps_lingxi_activity": "每日活跃对话（模拟真人使用）",
    "wps_lingxi_ban_recheck": "失效账号复检（Cookie 恢复）",
    "mobileclaw_checkin": "每日签到（领「每日打卡礼」，100 万 token）",
    "mobileclaw_claim_activities": "活动奖励全领（注册礼 / 每月登录礼 / 每日打卡礼）",
    "mobileclaw_keepalive": "会话保活（续期 accessToken + 刷 token 余额）",}
TASK_LABELS = {
    "refresh_balances": "刷新平台总积分",
    "refresh_credits": "更新积分到期快照",
    "sync_models": "同步模型列表",
    "daily_checkin": "签到领取积分（WorkBuddy）",
    "refresh_growth_tasks": "更新成长任务列表",
    "run_growth_tasks": "自动做成长任务",
    "run_growth_plan": "WorkBuddy 成长计划巡检",
    "keepalive_tokens": "token 保活刷新",
    "ban_recheck": "风控封号复核与自动解封",
    "daily_activity": "每日活跃对话（模拟真人使用）",
}


def _task_allowed(task: str) -> bool:
    """任务是否允许（内建 + 平台声明）。"""
    if task in TASK_CHOICES:
        return True
    labels, _owners = _platform_tasks()
    return task in labels


def _all_task_labels() -> dict:
    """内建 + 平台任务的完整标签表。"""
    labels = dict(TASK_LABELS)
    platform_labels, _owners = _platform_tasks()
    for task, label in platform_labels.items():
        labels.setdefault(task, label)
    return labels


def _all_task_choices() -> list[str]:
    """完整任务清单（内建在前，平台任务按字母序）。"""
    platform_labels, _owners = _platform_tasks()
    extra = sorted(t for t in platform_labels if t not in TASK_CHOICES)
    return list(TASK_CHOICES) + extra



def _parse_stop_after(value: str | None):
    """把 ISO 字符串解析成 datetime；空 / 非法返回 None。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except Exception:
        return None


class ScheduleIn(BaseModel):
    name: str = ""
    task: str = "refresh_balances"
    #: 该任务作用于哪个落库平台。平台专属任务（qoder_checkin / loomy_keepalive …）
    #: 必须带上，否则调度器会去默认平台找 runner，返回「未注册此任务」。
    platform: str = ""
    interval_minutes: int = Field(default=60, ge=1, le=5256000)
    timing: Optional[ScheduleTiming] = None
    enabled: int = 1
    stop_after: Optional[str] = None  # ISO 时间字符串（daily_checkin 用）
    # ---- 出口代理与并发（2026-11-06）----
    # 一个出口 IP 上跑几十个号会被上游拉黑；池子几百上千时更必须分散。
    proxy_pool: str = ""            # 用哪组代理节点（空 = 直连）
    concurrency: int = Field(default=0, ge=0, le=64)   # 0 = 按代理槽自动
    time_budget_minutes: int = Field(default=0, ge=0, le=720)   # 0 = 用默认
    stale_minutes: int = Field(default=0, ge=0, le=10080)       # 0 = 用默认


class SchedulePatch(BaseModel):
    name: Optional[str] = None
    task: Optional[str] = None
    platform: Optional[str] = None
    interval_minutes: Optional[int] = Field(default=None, ge=1, le=5256000)
    timing: Optional[ScheduleTiming] = None
    enabled: Optional[int] = None
    stop_after: Optional[str] = None  # ISO 时间字符串（daily_checkin 用）
    proxy_pool: Optional[str] = None
    concurrency: Optional[int] = Field(default=None, ge=0, le=64)
    time_budget_minutes: Optional[int] = Field(default=None, ge=0, le=720)
    stale_minutes: Optional[int] = Field(default=None, ge=0, le=10080)


def _normalize_platform(value: str | None) -> str:
    """对外平台 id -> **落库平台**（trae-cn -> trae）。

    调度器按 `schedule.platform` 去注册表找 gateway，而 gateway 是挂在
    落库平台上的（trae 的国内/国际共用一套），所以这里必须归一，
    否则 `trae-cn` 找不到 gateway，任务静默不执行。
    """
    from admin.platform import registry

    key = str(value or "").strip().lower()
    if not key:
        return registry.DEFAULT_PLATFORM
    spec = registry.get(key)
    if spec is not None:
        return str(spec.storage()).lower()
    return key


def _task_owner(task: str) -> str:
    """该任务由哪个平台提供（内置任务算默认平台）。"""
    try:
        _labels, owners = _platform_tasks()
        owned = owners.get(task) or []
        if owned:
            return owned[0]
    except Exception:  # noqa: BLE001
        pass
    from admin.platform import registry

    return registry.DEFAULT_PLATFORM


@router.get("/tasks")
def list_task_catalog(_: bool = Depends(require_admin)):
    """可选任务清单（含各平台专属任务）。

    前端原来用一张写死的 TASK_LABELS，于是 Qoder/Loomy/Trae 的签到任务
    根本不出现在下拉里 —— 用户以为「定时任务只有 WorkBuddy 的」。
    """
    from admin.platform import registry

    labels = _all_task_labels()
    _platform_labels, owners = _platform_tasks()
    items = []
    for task, label in labels.items():
        owned = owners.get(task) or [registry.DEFAULT_PLATFORM]
        storage = _normalize_platform(owned[0])
        items.append({
            "value": task,
            "label": label,
            "platform": storage,
            "platform_label": _platform_label(storage),
            "platforms": [_normalize_platform(p) for p in owned],
        })
    items.sort(key=lambda item: (item["platform"], item["value"]))
    return {"items": items}


@router.get("")
def list_schedules(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    rows = db.query(Schedule).order_by(Schedule.id.asc()).all()
    now = datetime.utcnow()
    return {"items": [
        {
            "id": s.id,
            "name": s.name,
            "display_name": display_name(s),
            "timing": timing_of(s).dict(),
            "cycle_label": cycle_label(s),
            "task": s.task,
            "task_label": _all_task_labels().get(s.task, s.task),
            # 平台归属：任务只作用于该平台的账号。界面上要能看出这一点，
            # 否则平台多了以后「这条任务到底在刷哪个平台的号」无从判断。
            "platform": str(getattr(s, "platform", "") or "workbuddy"),
            "platform_label": _platform_label(getattr(s, "platform", "")),
            "interval_minutes": s.interval_minutes,
            "enabled": bool(s.enabled),
            "last_run_at": s.last_run_at.isoformat() if s.last_run_at else None,
            "next_run_at": s.next_run_at.isoformat() if s.next_run_at else None,
            "last_result": s.last_result or "",
            "stop_after": s.stop_after.isoformat() if s.stop_after else None,
            # 出口代理与并发：前端要能直接看到「这条任务从哪出去、几个并发」，
            # 否则配了代理也不知道生效没有。
            "proxy_pool": str(getattr(s, "proxy_pool", "") or ""),
            "concurrency": int(getattr(s, "concurrency", 0) or 0),
            "time_budget_minutes": int(getattr(s, "time_budget_minutes", 0) or 0),
            "stale_minutes": int(getattr(s, "stale_minutes", 0) or 0),
            "due_soon": bool(s.enabled and (s.next_run_at is None or s.next_run_at <= now)),
        }
        for s in rows
    ]}


# ---- 全局出口代理与并发（2026-11-07）----
# 需求：定时任务页加一处「全局可生效」的出口/并发配置；单个任务上的
# 同名配置保留不动。优先级：任务显式配置 > 全局默认 > 环境变量 > 内置默认。
# 存 SystemSetting 单键 JSON（schedule:global_proxy），任务执行时才读，
# 天然热生效，无需重启。
_GLOBAL_PROXY_KEY = "schedule:global_proxy"


def _global_proxy_defaults(db: Session) -> dict:
    row = db.query(SystemSetting).filter(SystemSetting.key == _GLOBAL_PROXY_KEY).first()
    data = {}
    if row and row.value:
        try:
            data = json.loads(row.value)
        except Exception:  # noqa: BLE001 - 坏数据按未配置处理
            data = {}
    return {
        "proxy_pool": str(data.get("proxy_pool") or "").strip()[:32],
        "concurrency": max(0, min(64, int(data.get("concurrency") or 0))),
        "time_budget_minutes": max(0, min(720, int(data.get("time_budget_minutes") or 0))),
        "stale_minutes": max(0, min(10080, int(data.get("stale_minutes") or 0))),
    }


@router.get("/global-proxy")
def get_global_proxy(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    return _global_proxy_defaults(db)


@router.put("/global-proxy")
def set_global_proxy(body: SchedulePatch, _: bool = Depends(require_admin),
                     db: Session = Depends(get_db)):
    current = _global_proxy_defaults(db)
    data = {
        "proxy_pool": (str(body.proxy_pool).strip()[:32]
                       if body.proxy_pool is not None else current["proxy_pool"]),
        "concurrency": (max(0, min(64, int(body.concurrency)))
                        if body.concurrency is not None else current["concurrency"]),
        "time_budget_minutes": (max(0, min(720, int(body.time_budget_minutes)))
                                if body.time_budget_minutes is not None
                                else current["time_budget_minutes"]),
        "stale_minutes": (max(0, min(10080, int(body.stale_minutes)))
                          if body.stale_minutes is not None else current["stale_minutes"]),
    }
    row = db.query(SystemSetting).filter(SystemSetting.key == _GLOBAL_PROXY_KEY).first()
    if row is None:
        row = SystemSetting(key=_GLOBAL_PROXY_KEY)
        db.add(row)
    row.value = json.dumps(data, ensure_ascii=False)
    db.commit()
    return {"ok": True, **data}


def _platform_label(value: str | None) -> str:
    """任务平台 -> 展示名（**区分绑定区与双区共用**，2026-11-07）。

    三种情况要分清：
      * 区级对外 id（`qoder-intl` / `trae-cn`）→ 只跑那个区，显示区名
        （「Qoder 国际版」）；
      * **落库平台名**（`qoder` / `trae`）→ 调度器实例化不带区的网关，
        **两个区都跑**（见 scheduler._platform_runner 的说明）——
        标注成「品牌（中国版+国际版）」，否则用户以为只有中国版
        （「定时任务里怎么没看到国际版」的疑问就是这么来的）；
      * 单区平台（codearts / workbuddy / loomy …）→ 直接用 spec.label。

    `trae` 老兜底「Trae」也并进双区分支（它本来就是双区落库平台）。
    """
    from admin.platform import registry

    key = str(value or "").strip().lower()
    if not key:
        return "WorkBuddy"
    spec = registry.get(key)
    # Qoder 中国版的对外 id 就是落库名 `qoder` —— registry 会直接命中，
    # 不能只看命中与否；storage==key 本身 = 落库平台名 → 双区标注。
    if spec is not None and spec.storage() != key:
        return spec.label
    candidates = [sp for sp in registry.all_platforms()
                  if sp.storage() == key]
    if not candidates:
        return key
    if len(candidates) > 1:
        brand = candidates[0].label
        # 品牌名 = 区级 label 去掉区后缀（「Qoder 中国版」→「Qoder」）
        for suffix in ("中国版", "国际版", "国内版"):
            brand = brand.replace(" " + suffix, "").replace(suffix, "")
        realms = " + ".join(
            {"cn": "中国版", "intl": "国际版"}.get(sp.realm, sp.realm or "")
            for sp in candidates)
        return "%s（%s）" % (brand.strip(), realms)
    return candidates[0].label


@router.post("")
def create_schedule(body: ScheduleIn, _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    if not _task_allowed(body.task):
        raise HTTPException(status_code=400, detail="未知任务类型")
    s = Schedule(
        name=body.name or TASK_LABELS.get(body.task, body.task),
        task=body.task,
        platform=_normalize_platform(body.platform or _task_owner(body.task)),
        interval_minutes=max(1, body.interval_minutes),
        enabled=body.enabled,
        stop_after=_parse_stop_after(body.stop_after),
        next_run_at=datetime.utcnow(),
        proxy_pool=str(body.proxy_pool or "").strip()[:32],
        concurrency=max(0, min(64, int(body.concurrency or 0))),
        time_budget_minutes=max(0, min(720, int(body.time_budget_minutes or 0))),
        stale_minutes=max(0, min(10080, int(body.stale_minutes or 0))),
    )
    if body.timing is not None:
        _set_timing(s, body.timing)
    if timing_of(s).mode != "preset":
        s.next_run_at = next_run_at(s, datetime.utcnow())
    db.add(s)
    db.commit()
    db.refresh(s)
    return {"id": s.id, "ok": True}


def _set_timing(schedule, timing):
    schedule.timing_config = timing.json()


@router.patch("/{sid}")
def patch_schedule(sid: int, body: SchedulePatch, _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    s = db.query(Schedule).filter(Schedule.id == sid).first()
    if not s:
        raise HTTPException(status_code=404, detail="任务不存在")
    was_enabled = bool(s.enabled)
    if body.name is not None:
        s.name = clean_display_name(body.name, s.name)
    if body.task is not None:
        if body.task not in TASK_CHOICES:
            raise HTTPException(status_code=400, detail="未知任务类型")
        s.task = body.task
    if body.interval_minutes is not None:
        s.interval_minutes = max(1, body.interval_minutes)
    if body.timing is not None:
        _set_timing(s, body.timing)
    if body.enabled is not None:
        s.enabled = body.enabled
    if body.timing is not None or body.interval_minutes is not None or body.task is not None or (body.enabled and not was_enabled):
        s.next_run_at = next_run_at(s, datetime.utcnow())
    if "stop_after" in body.__fields_set__:
        s.stop_after = _parse_stop_after(body.stop_after)
    # ---- 出口代理与并发 ----
    if body.proxy_pool is not None:
        s.proxy_pool = str(body.proxy_pool or "").strip()[:32]
    if body.concurrency is not None:
        s.concurrency = max(0, min(64, int(body.concurrency)))
    if body.time_budget_minutes is not None:
        s.time_budget_minutes = max(0, min(720, int(body.time_budget_minutes)))
    if body.stale_minutes is not None:
        s.stale_minutes = max(0, min(10080, int(body.stale_minutes)))
    db.commit()
    return {"id": s.id, "ok": True}


@router.post("/{sid}/toggle")
def toggle_schedule(sid: int, _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    s = db.query(Schedule).filter(Schedule.id == sid).first()
    if not s:
        raise HTTPException(status_code=404, detail="任务不存在")
    s.enabled = 0 if s.enabled else 1
    if s.enabled:
        s.next_run_at = next_run_at(s, datetime.utcnow())
    db.commit()
    return {"id": s.id, "enabled": bool(s.enabled)}


@router.post("/{sid}/run")
def run_now(sid: int, _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """立即执行一次（后台「执行」按钮）。

    与调度器写的是同一份 last_result —— 所以必须复用 `_dump_result`，
    不能在这里再写一次 `json.dumps(...)[:500]`：截断会产出非法 JSON，
    前端 `JSON.parse` 失败，用户就看到「一堆 json 数据」（其实是半个）。
    """
    s = db.query(Schedule).filter(Schedule.id == sid).first()
    if not s:
        raise HTTPException(status_code=404, detail="任务不存在")
    now = datetime.utcnow()
    from admin.pool import POOL
    if POOL.waf.active() and s.task != "keepalive_tokens":
        result = {"task": s.task, "ok": True, "deferred": True,
                  "summary": "出口保护期间顺延任务，保护解除后重试"}
        s.last_result = _dump_result(result)
        s.next_run_at = now + timedelta(seconds=max(15, POOL.waf.remaining()))
        db.commit()
        return {"id": s.id, "result": result}
    if s.task == "run_growth_plan":
        return {"id": s.id, "result": start_growth_plan(s, db)}
    try:
        _run = run_task(s.task, db, s)
        s.last_result = _dump_result(_run)
    except Exception as e:
        # 手动执行失败同样要落库，否则界面还显示上一次的成功结果，
        # 用户会以为这次也成功了。
        _run = {"ok": False, "error": str(e)}
        s.last_result = _dump_result(_run)
    s.last_run_at = now
    s.next_run_at = (now + timedelta(minutes=1) if s.task == "keepalive_tokens"
                     and _run.get("retry_pending") else _next_task_run_at(
                         s, now, _run, completed_at=datetime.utcnow()))
    db.commit()
    return {"id": s.id, "result": _run}


@router.delete("/{sid}")
def delete_schedule(sid: int, _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    s = db.query(Schedule).filter(Schedule.id == sid).first()
    if not s:
        raise HTTPException(status_code=404, detail="任务不存在")
    db.delete(s)
    db.commit()
    return {"id": sid, "ok": True}