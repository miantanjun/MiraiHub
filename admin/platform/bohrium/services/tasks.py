"""Bohrium 任务：每日 / 每周 / 长期 + 签到 + 保护。

## 上游真实口径（2026-12-15 抓包）

    club 每日任务   GET  club.bohrium.com/api/plaza/tasks
                    POST club.bohrium.com/api/plaza/tasks/claim
                         body {publisher:"bohrium-user-community"}  ← 一键领
                    status: -1 可领 / 0 待完成 / 1 已完成
                    待完成的用「带 queryTaskKey 的一轮对话」上报完成

    新手任务       GET  /platform-gateway/v1/novice_task/list?scene=novice_task_membership
                    POST /platform-gateway/v1/novice_task/done    body = 整个任务对象
                    taskStatus: 0 未做 / 2 待领取
                    stageStatus: 三档会员奖励（completed / received）

    光子余额       GET  /bohrapi/v1/account/user/integral
    套餐额度       GET  /platform-gateway/v1/benefits/quota/info

## 三档周期怎么分（按上游事实，不硬凑）

- **每日**：club 当天任务（taskDate）+ 新手任务里已完成的领取
- **长期**：新手任务整包（`taskDays: 7` 的成长任务与三档会员奖励）
- **每周**：上游**没有**独立周期接口 —— 明确返回 `supported: False`，
  不拿「每日跑一遍」冒充每周（skill 要求：不支持就显式说）

## 保护

1. 任务扫描节流（同账号 20 秒内不重复），避免把任务接口打爆被判异常
2. 每次动作都走带 `queryTaskKey` 的真实对话，不伪造完成
3. 保活/指纹在 `platform_gateway.run_keepalive / run_protect`
"""
from __future__ import annotations

import logging
import time

from sqlalchemy.orm import Session

from admin.platform.bohrium.core import client, endpoints
from admin.platform.bohrium.services import accounts as ba

logger = logging.getLogger("admin.platform.bohrium.tasks")
PLATFORM = endpoints.PLATFORM

#: 同账号两次任务扫描的最小间隔（秒）
TASK_MIN_GAP = 20.0
_last_sweep: dict[int, float] = {}


#: 每类任务「靠什么完成」（上游没有完成接口，只在真实动手后才置位）
TASK_SURFACE = {
    "bohrium_science_space_web": "网页端对话（www.bohrium.com 里新建对话并提问）",
    "bohrium_science_space_client": "桌面客户端（scix:// 深链打开，新建对话并提问）",
    "bohrium_science_space_app": "手机 App（应用商店安装后新建对话）",
    "bohrium_literature_reading": "客户端「文献阅读」上传 PDF 后提问",
    "bohrium_academic_writing": "客户端「学术写作」发送一次写作需求",
}


def _club_sweep(token: str, account_id: int) -> dict:
    """club 每日任务：**只做能做的**（领已达成奖励），并把待办原因说清楚。

    上游 `/platform-gateway/v1/daily-task` 只有 `list` / `claim` 两个动作，
    没有「完成」接口（实测 complete/done/finish/report/mark 全是 404）。
    `status=0` 的任务由产品端自己埋点置位：
      · 客户端/文献阅读/学术写作 → 任务卡片的「去完成」是 `scix://` 深链
      · App → 应用商店深链
      · Web → 网页端真实对话（这一条我们打接口**不会**被记成完成，实测过）
    所以这里不伪造「已完成」，只把 `status=1` 的奖励领掉，其余列成待办。
    """
    try:
        data = client.daily_tasks(token, account_id=account_id)
    except client.UpstreamError as exc:
        # 官方接口不可用时退回 club 域名那套（行为一致）
        try:
            data = client.club_tasks(token, account_id=account_id)
        except client.UpstreamError:
            return {"supported": False, "reason": exc.message[:160]}
    rows = [row for row in (data.get("list") or []) if isinstance(row, dict)]
    task_date = str(data.get("taskDate") or "")
    claimable = [row for row in rows if int(row.get("status") or 0) == -1]
    claimed = 0
    credit = 0
    if claimable:
        try:
            client.claim_daily_tasks(token, account_id=account_id)
            claimed = len(claimable)
            credit = sum(int(row.get("rewardAmount") or 0) for row in claimable)
        except client.UpstreamError as exc:
            logger.info("club 领取失败：%s", exc.message[:120])
    # 领完再读一次，状态才是最新的
    try:
        rows = [row for row in (client.daily_tasks(token, account_id=account_id)
                                .get("list") or rows) if isinstance(row, dict)]
    except client.UpstreamError:
        pass
    done = [row for row in rows if int(row.get("status") or 0) == 1]
    pending = []
    for row in rows:
        if int(row.get("status") or 0) != 0:
            continue
        key = str(row.get("taskKey") or "")
        pending.append({
            "task_key": key,
            "title": str(row.get("titleZh") or row.get("titleEn") or key),
            "reward": int(row.get("rewardAmount") or 0),
            "needs": TASK_SURFACE.get(key, "产品端真实操作"),
        })
    return {"supported": True, "total": len(rows), "claimed": claimed, "credit": credit,
            "done": len(done), "done_reward": sum(int(r.get("rewardAmount") or 0) for r in done),
            "pending": pending, "task_date": task_date}


def _novice_sweep(token: str, account_id: int) -> dict:
    try:
        data = client.novice_tasks(token, account_id=account_id)
    except client.UpstreamError as exc:
        return {"supported": False, "reason": exc.message[:160]}
    tasks = [t for t in (data.get("tasks") or []) if isinstance(t, dict)]
    stages = [s for s in (data.get("stageStatus") or []) if isinstance(s, dict)]
    if not tasks and not stages:
        return {"supported": True, "total": 0, "claimed": 0,
                "reason": "当前没有新手任务"}
    claimed = 0
    for task in tasks:
        if int(task.get("taskStatus") or 0) != 2:
            continue
        try:
            client.complete_novice_task(token, task, account_id=account_id)
            claimed += 1
        except client.UpstreamError as exc:
            logger.info("新手任务领取失败 %s：%s", task.get("taskKey"), exc.message[:120])
    done = sum(1 for t in tasks if int(t.get("taskStatus") or 0) >= 2)
    stages_done = sum(1 for s in stages if s.get("completed") or s.get("received"))
    return {"supported": True, "total": len(tasks), "done": done, "claimed": claimed,
            "stages": len(stages), "stages_done": stages_done,
            "task_days": int(data.get("taskDays") or 0),
            "all_done": bool(data.get("isAllTaskDone"))}


def _sweep(db: Session, account, *, period: str) -> dict:
    now = time.time()
    ident = int(account.id or 0)
    last = _last_sweep.get(ident, 0.0)
    if now - last < TASK_MIN_GAP:
        return {"supported": False,
                "reason": "节流中（%d 秒内不重复扫描）" % int(TASK_MIN_GAP - (now - last))}
    _last_sweep[ident] = now
    data = ba.ensure_token(db, account)
    token = ba.token_of(data)
    if period == "weekly":
        return {"supported": False,
                "reason": "上游没有按周刷新的任务接口（每日/长期已覆盖）"}
    parts: dict = {}
    if period == "daily":
        parts["club"] = _club_sweep(token, ident)
        parts["novice"] = _novice_sweep(token, ident)
    else:  # longterm
        parts["novice"] = _novice_sweep(token, ident)
    return {"period": period, "parts": parts, "summary": _summarize(period, parts)}


def _summarize(period: str, parts: dict) -> str:
    pieces = []
    club = parts.get("club") or {}
    if club.get("claimed"):
        pieces.append("club 领取 %d 个（%d 光子）" % (
            int(club.get("claimed") or 0), int(club.get("credit") or 0)))
    if club.get("done"):
        pieces.append("club 已完成 %d/%d（%d 光子）" % (
            int(club.get("done") or 0), int(club.get("total") or 0),
            int(club.get("done_reward") or 0)))
    if club.get("pending"):
        pieces.append("待产品端完成 %d 个" % len(club.get("pending") or []))
    novice = parts.get("novice") or {}
    if novice.get("claimed"):
        pieces.append("新手任务领取 %d 个" % int(novice.get("claimed") or 0))
    label = {"daily": "每日", "weekly": "每周", "longterm": "长期"}.get(period, period)
    if not pieces:
        return "%s任务：暂无可领项" % label
    return "%s任务：%s" % (label, "、".join(pieces))
