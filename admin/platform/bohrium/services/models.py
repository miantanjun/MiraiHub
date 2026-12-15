"""把模型网关目录 + 桌面端倍率写进 `model_configs`。

## 为什么必须落库

`shared.credits_for()` 是按 `model_configs.credit_multiplier` 算积分的：
库里没有该平台的行 → 倍率 0 → 每条账 `credits=0.0`，前端「积分」列一片空。
所以「模型能调」不等于「账能记」，这一步是把两件事接起来。

## 倍率从哪来

模型网关 `/models` 只给能力不给价格。官方口径在桌面端目录：

    GET /bohrapi/v1/sigma-search/api/v1/scix/llm/models?tag=shrimp-brain-v2
        → data[].presentation.usageMultiplier    （0.11 ~ 2.48）

用**显示名**对齐（两边同名，如 "DeepSeek V4.1 Flash 1214"），匹配不上
按 1.0 估算并在 note 里标注，绝不默认 0（0 会被当成「免费模型」）。
"""
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from admin.models import ModelConfig
from admin.platform.bohrium.core import client, endpoints
from admin.platform.bohrium.services import accounts as ba

logger = logging.getLogger("admin.platform.bohrium.models")
PLATFORM = endpoints.PLATFORM

DEFAULT_MULTIPLIER = 1.0


def _multiplier_of(model: dict, multipliers: dict[str, float]) -> tuple[float, bool]:
    name = str(model.get("name") or "").strip()
    model_id = str(model.get("id") or "").strip()
    for key in (name, model_id):
        if key and key in multipliers:
            return float(multipliers[key]), True
    # 同名不同代（`deepseek-v4.1-flash` vs `DeepSeek V4.1 Flash 1214`）：
    # 做一次包含匹配，取**最长命中**的那个倍率，避免整代模型都掉到 1.0。
    haystacks = [value for value in (name, model_id) if value]
    best: tuple[float, bool] = (DEFAULT_MULTIPLIER, False)
    score = 0
    for key, value in multipliers.items():
        low = key.lower()
        for hay in haystacks:
            text = hay.lower()
            if low in text or text in low:
                common = min(len(low), len(text))
                if common > score:
                    score = common
                    best = (float(value), True)
    return best


def sync_model_configs(db: Session, *, token: str = "", models: list[dict] | None = None,
                       account_id: int = 0) -> dict:
    """拉一次目录 + 倍率，写进 `model_configs`（幂等 upsert）。"""
    multipliers: dict[str, float] = {}
    if token:
        multipliers = client.fetch_multipliers(token, account_id=account_id)
    rows = models if models is not None else []
    if not rows:
        return {"ok": False, "error": "没有模型目录", "synced": 0}
    created = updated = matched = 0
    for model in rows:
        model_id = str(model.get("id") or "").strip()
        if not model_id:
            continue
        multiplier, hit = _multiplier_of(model, multipliers)
        matched += 1 if hit else 0
        row = (db.query(ModelConfig)
               .filter(ModelConfig.platform == PLATFORM,
                       ModelConfig.model_id == model_id).first())
        if row is None:
            row = ModelConfig(platform=PLATFORM, model_id=model_id, level="system")
            db.add(row)
            created += 1
        else:
            updated += 1
        row.enabled = 1
        row.credit_multiplier = multiplier
        row.note = ("倍率 %.2f（%s）" % (multiplier, "官方目录" if hit else "未匹配，按 1.0 估算"))[:255]
        row.description = str(model.get("name") or model_id)[:2000]
    db.commit()
    logger.info("Bohrium 模型配置同步：新增 %d，更新 %d，命中倍率 %d/%d",
                created, updated, matched, len(rows))
    return {"ok": True, "synced": len(rows), "created": created, "updated": updated,
            "matched_multiplier": matched, "multipliers": len(multipliers)}


def sync_from_pool(db: Session) -> dict:
    """用号池里的第一个可用账号跑一次同步（定时任务入口）。"""
    for account in ba.accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        try:
            data = ba.ensure_token(db, account)
            token = ba.token_of(data)
            gateway_key = ba.ensure_key(db, account)
            models = client.fetch_models(gateway_key, account_id=int(account.id or 0))
            result = sync_model_configs(db, token=token, models=models,
                                        account_id=int(account.id or 0))
            result["account_id"] = int(account.id or 0)
            return result
        except client.UpstreamError as exc:
            logger.info("Bohrium 模型同步失败 acc=%s：%s", account.id, exc.message[:120])
            continue
    return {"ok": False, "error": "号池没有可用账号", "synced": 0}
