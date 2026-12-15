from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
METADATA = json.loads((ROOT / "desktop/version.json").read_text(encoding="utf-8"))
VERSION = METADATA["version"]
REPOSITORY = METADATA["repository"]
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases"


def data_dir() -> Path:
    """客户端数据目录（账号库、日志、运行时都在这里）。

    三端各自的惯例位置，**Windows 的默认值保持原样**（老用户升级后
    不能因为路径变了而「账号全丢」）：

        Windows   %LOCALAPPDATA%\\WorkBuddy2API
        macOS     ~/Library/Application Support/MiraiHub
        Linux     $XDG_DATA_HOME/miraihub（默认 ~/.local/share/miraihub）

    `WORKBUDDY_DESKTOP_DATA` 仍然优先级最高（便携版 / 迁移盘用）。
    """
    override = os.environ.get("WORKBUDDY_DESKTOP_DATA")
    if override:
        path = Path(override)
    elif sys.platform == "darwin":
        path = Path.home() / "Library" / "Application Support" / "MiraiHub"
    elif os.name == "nt":
        path = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "WorkBuddy2API"
    else:
        path = Path(os.environ.get("XDG_DATA_HOME",
                                   str(Path.home() / ".local" / "share"))) / "miraihub"
    path.mkdir(parents=True, exist_ok=True)
    return path


def atomic_json(path: Path, value: dict) -> None:
    """同目录临时文件 + 原子替换：读者只会看到完整的旧版或完整的新版。

    ## 为什么不再用 `path.with_suffix('.tmp')`

    以前固定写 `<同名>.tmp` 再 replace。两个问题：

    1. **目录被清理后整条链路就废了**。缓存目录放在 `%TEMP%` 下，Windows
       的存储感知 / 磁盘清理会在运行时把它删掉，而调用方（`UpdateService`）
       只在构造时 mkdir 过一次 —— 之后每次写都是
       `[Errno 2] No such file or directory: ...releases-cache-windows.tmp`。
       用户看到的就是「检查更新失败：[Errno 2] ...」。
       这里每次都补一次 `parents=True` 的 mkdir。
    2. **固定文件名会被并发写串**。桌面壳（pywebview 进程）与本地服务
       （uvicorn 进程）会同时更新同一份缓存，两个写入方抢同一个 `.tmp`：
       后到的 replace 拿到的是别人的文件（Windows 上还会 WinError 32）。
       改成带 pid/线程后缀的独占临时文件，互不相干。

    写入失败向上抛（调用方自己决定是不是致命），但**绝不留下半截文件**。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = f".{os.getpid()}.{threading.get_ident()}.tmp"
    temp = path.with_name(path.name + suffix)
    try:
        data = json.dumps(value, ensure_ascii=False, indent=2)
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
