"""Read-only release information for the browser UI; installing is native-only."""
from functools import lru_cache
import tempfile
import os
import secrets
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse
from admin.security import require_admin
from desktop.common import ROOT, VERSION, RELEASES_URL

router = APIRouter(prefix="/api/app", tags=["releases"])


@router.get("/version")
def version():
    return {"version": VERSION, "releases_url": RELEASES_URL}


@router.get("/network", dependencies=[Depends(require_admin)])
def network(request: Request):
    from admin.network import lan_ipv4
    server = request.scope.get("server") or ("", 8790)
    return {"lan_ips": lan_ipv4(), "port": server[1]}


@router.get("/request-timings", dependencies=[Depends(require_admin)])
def request_timings():
    if os.getenv("WORKBUDDY_ANDROID") != "1":
        raise HTTPException(status_code=404)
    from admin.request_metrics import snapshot
    return snapshot()


@router.get("/icon")
def icon():
    return FileResponse(ROOT / "desktop/assets/app.svg", media_type="image/svg+xml")


@router.get("/desktop-ready")
def desktop_ready(x_desktop_boot: str = Header(default="")):
    expected = os.getenv("WB_DESKTOP_BOOT", "")
    if not expected or not secrets.compare_digest(expected, x_desktop_boot):
        raise HTTPException(status_code=404)
    return {"ready": True}


@lru_cache(maxsize=1)
def service():
    # The server version never downloads or installs executables.
    # Existing source environments may not yet have update-only dependencies.
    # A missing version parser must not prevent the API gateway from starting.
    try:
        from desktop.updates import UpdateService
    except ModuleNotFoundError as exc:
        name = exc.name or ""
        if name == "desktop" or name.startswith("desktop."):
            # 生产镜像按白名单构建，**不包含** desktop/updates.py 与 runtime.py
            # —— 那两个模块带着"下载并执行安装包"的能力。生产不应该有自我
            # 更新的通道，升级走镜像替换（可回滚、可审计）。
            raise HTTPException(
                status_code=503,
                detail="当前部署不包含客户端更新模块（生产镜像按最小面构建，请用镜像升级）",
            ) from exc
        if name != "packaging" and not name.startswith("packaging."):
            raise
        raise HTTPException(
            status_code=503,
            detail="检查更新不可用：缺少 packaging，请用运行服务的 Python 执行 python -m pip install -r requirements.txt",
        ) from exc
    return UpdateService(_cache_dir())


def _cache_dir() -> Path:
    """发布清单缓存目录：**持久目录优先，%TEMP% 只做兜底**。

    ## 为什么不能直接用 `tempfile.gettempdir()`

    `service()` 是 `lru_cache(maxsize=1)`，整个进程只构造一次，构造时
    `base.mkdir()` 也只跑一次。而 `%TEMP%` 是会被系统在运行时清掉的
    （Windows 存储感知 / 磁盘清理 / 安全软件）—— 目录一没，之后每次
    `check()` 写缓存都抛
    `[Errno 2] No such file or directory: 'C:\\\\Users\\\\ADMINI~1\\\\AppData\\\\Local\\\\Temp\\\\workbuddy2api-releases\\\\releases-cache-windows.tmp'`，
    用户看到的就是「检查更新失败：[Errno 2] …」。

    改成客户端数据目录下的 `cache/`：与账号库同处一个持久卷，重启不丢、
    升级不丢；`UpdateService` 自己也每次写前补 mkdir（双保险）。
    拿不到数据目录（极端权限问题）时仍然退回 `%TEMP%`。
    """
    try:
        from desktop.common import data_dir

        cache = Path(data_dir()) / "cache"
        cache.mkdir(parents=True, exist_ok=True)
        return cache
    except Exception:  # noqa: BLE001 - 兜底到临时目录，检查更新仍要能用
        base = Path(tempfile.gettempdir()) / "workbuddy2api-releases"
        base.mkdir(parents=True, exist_ok=True)
        return base


@router.get("/releases", dependencies=[Depends(require_admin)])
def releases():
    return _releases_cached()


#: 「检查更新」要打 api.github.com（国内经常 3~10s 甚至超时），而这个端点会被
#: 维护页首屏与外壳的静默轮询反复调用 —— 每次都真实出网是把上游延迟直接
#: 叠加到页面加载上。进程内 TTL 缓存：新鲜期内零出网；过期才同步刷新；
#: 刷新失败（断网/GitHub 抖动）回退旧数据，页面照常渲染。
_RELEASES_TTL = 300.0
_RELEASES_CACHE: dict = {"at": 0.0, "data": None}
_RELEASES_LOCK = threading.Lock()


def _releases_cached() -> dict:
    now = time.monotonic()
    with _RELEASES_LOCK:
        cached = _RELEASES_CACHE["data"]
        fresh = cached is not None and (now - _RELEASES_CACHE["at"]) < _RELEASES_TTL
    if fresh:
        return cached
    try:
        data = service().check()
    except HTTPException:
        raise  # 部署缺更新模块等永久性错误，不缓存
    except Exception as exc:  # noqa: BLE001 - 出网失败回退旧数据
        with _RELEASES_LOCK:
            stale = _RELEASES_CACHE["data"]
        if stale is not None:
            return {**stale, "error": f"检查更新失败（已展示 {int((now - _RELEASES_CACHE['at']) // 60)} 分钟前的缓存）：{exc}"}
        raise HTTPException(status_code=502, detail=f"获取发布清单失败：{exc}") from exc
    with _RELEASES_LOCK:
        _RELEASES_CACHE["at"] = time.monotonic()
        _RELEASES_CACHE["data"] = data
    return data