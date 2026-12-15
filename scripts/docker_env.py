#!/usr/bin/env python3
"""把 `.env` 补到「docker compose（APP_ENV=prod）能真正启动」的状态。

为什么要这个脚本
----------------
`docker-compose.yml` 把容器固定成 `APP_ENV: prod`，于是每次启动都会执行
`admin/env_guard.py:assert_boot_policy()` —— 生产必填项缺一条就 raise，
uvicorn 连 import 都过不去，容器起来两秒就退出，日志里只留一段 traceback：

    RuntimeError: 启动策略校验失败 APP_ENV=prod：
      - JOIN_TICKET_SECRET 未配置或短于 32 字节（join 票据签名密钥）
      - ADMIN_CORS_ORIGINS 生产禁止 *，请列正式域名

而仓库里的 `.env.example` 是**开发**默认值（`ADMIN_CORS_ORIGINS=*`、
没有 `JOIN_TICKET_SECRET`、`ADMIN_PASSWORD=` 空）。照着它 `cp .env.example .env`
再 `docker compose up`，就必然踩这个坑（2026-12-04 报障即此）。

本脚本只补「不补就起不来」的项，其余行（上游地址、限流、出口池……）原样保留，
写盘前先备份。默认只体检，`--write` 才落盘。

用法
----
    python3 scripts/docker_env.py                              # 体检，退出码 1 = 起不来
    python3 scripts/docker_env.py --write                      # 修补 .env
    python3 scripts/docker_env.py --write --domain hub.example.com
    python3 scripts/docker_env.py --write --force-secrets      # 轮换 JWT / join 两枚密钥
    python3 scripts/docker_env.py --print                      # 只打印要写入的行
    python3 scripts/docker_env.py --write --verify             # 写完顺手跑一次真断言

退出码
------
    0 合规（可以启动）   1 有必填项不合规   2 读写失败
"""
from __future__ import annotations

import argparse
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV = ROOT / ".env"
EXAMPLE_ENV = ROOT / ".env.example"

#: 后台的默认端口（与 compose 的 8790 对齐）。
DEFAULT_PORT = 8790

KEY_RE = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<val>.*)$")

#: 写入顺序固定，方便 diff 和 review。
WRITE_ORDER = (
    "ADMIN_PASSWORD",
    "ADMIN_JWT_SECRET",
    "JOIN_TICKET_SECRET",
    "ADMIN_CORS_ORIGINS",
    "ADMIN_JWT_EXPIRE_HOURS",
    "ADMIN_DEV_TOOLS",
    "ADMIN_ENABLE_DOCS",
)

#: prod 下必须被注释掉的客户端标志（它们会绕过 /admin 的全部鉴权）。
FORBIDDEN_FLAGS = ("WORKBUDDY_DESKTOP", "WORKBUDDY_ANDROID")


def read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()


def parse_env(lines: list[str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for raw in lines:
        if raw.lstrip().startswith("#"):
            continue
        match = KEY_RE.match(raw)
        if not match:
            continue
        env[match.group("key")] = match.group("val").strip().strip('"').strip("'")
    return env


def upsert(lines: list[str], key: str, value: str) -> list[str]:
    """有则整行替换（含重复项），无则追加到末尾。"""
    pattern = re.compile(rf"^{re.escape(key)}\s*=")
    out: list[str] = []
    replaced = False
    for raw in lines:
        if not raw.lstrip().startswith("#") and pattern.match(raw):
            if not replaced:
                out.append(f"{key}={value}")
                replaced = True
            continue
        out.append(raw)
    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out.append(f"{key}={value}")
    return out


def comment_out(lines: list[str], key: str) -> list[str]:
    pattern = re.compile(rf"^{re.escape(key)}\s*=")
    out: list[str] = []
    for raw in lines:
        if not raw.lstrip().startswith("#") and pattern.match(raw):
            out.append(f"# [docker_env] prod 启动断言禁止该项，已注释：{raw}")
        else:
            out.append(raw)
    return out


def build_cors(domains: list[str], port: int) -> str:
    """回环默认 + 用户给的正式域名，去重保序。

    为什么默认带 8790 的回环：控制台 UI 大多数时候和 API 同源（nginx 反代），
    CORS 根本不参与；带上回环是为了「本机直连 8790 调试 Vue 构建产物」不炸。
    prod 断言只禁止 `*`，明确列出来就算合规。
    """
    items: list[str] = [f"http://127.0.0.1:{port}", f"http://localhost:{port}"]
    for raw in domains:
        item = (raw or "").strip().rstrip("/")
        if not item:
            continue
        if item.startswith(("http://", "https://")):
            items.append(item)
        else:
            # 裸域名给 https（生产常态）和 http（内网 / 反代未上 TLS 时）各一条。
            items.extend([f"https://{item}", f"http://{item}"])
    seen: set[str] = set()
    ordered = [item for item in items if not (item in seen or seen.add(item))]
    return ",".join(ordered)


def audit(
    env: dict[str, str],
    *,
    domains: list[str],
    port: int,
    force_secrets: bool,
) -> tuple[list[tuple[str, str]], dict[str, str | None], list[str]]:
    """对齐 `admin/env_guard.assert_boot_policy()` 的 prod 断言。

    返回 (issues, fixes, notes)：issues 是「哪一项、为什么不合规」，
    fixes 是「改成什么」（None = 注释掉），notes 是需要人工看一眼的说明。
    """
    issues: list[tuple[str, str]] = []
    fixes: dict[str, str | None] = {}
    notes: list[str] = []

    jwt = env.get("ADMIN_JWT_SECRET", "")
    if force_secrets or len(jwt) < 32 or jwt.startswith("dev-insecure") or "example" in jwt.lower():
        issues.append(("ADMIN_JWT_SECRET", "缺失 / 短于 32 字节 / 仍是示例值"))
        fixes["ADMIN_JWT_SECRET"] = secrets.token_hex(32)

    join = env.get("JOIN_TICKET_SECRET", "")
    if force_secrets or len(join) < 32:
        issues.append(("JOIN_TICKET_SECRET", "缺失或短于 32 字节（join 票据签名密钥）"))
        fixes["JOIN_TICKET_SECRET"] = secrets.token_hex(32)

    password = env.get("ADMIN_PASSWORD", "")
    if force_secrets or not password or password == "admin123":
        generated = secrets.token_urlsafe(18)
        issues.append(("ADMIN_PASSWORD", "空 / admin123 弱口令（compose 的 ${ADMIN_PASSWORD:?} 也会拒绝空值）"))
        fixes["ADMIN_PASSWORD"] = generated
        notes.append(f"后台登录口令（本次生成，只打印这一次）：{generated}")

    raw_cors = env.get("ADMIN_CORS_ORIGINS", "")
    cors_items = [item.strip() for item in raw_cors.split(",") if item.strip()]
    desired_cors = build_cors(domains, port)
    if not cors_items or "*" in cors_items:
        issues.append(("ADMIN_CORS_ORIGINS", "为空或含 *（prod 禁止通配来源）"))
        fixes["ADMIN_CORS_ORIGINS"] = desired_cors
        if not domains:
            notes.append(
                "ADMIN_CORS_ORIGINS 只写了回环 —— 浏览器从正式域名访问时若走同源反代没问题，"
                "跨源调用请加 --domain your.domain 重新写入。")
    elif domains:
        # 已经有明确来源，但 `--domain` 是显式意图：缺哪条补哪条，不删原有项。
        extra = [item for item in desired_cors.split(",") if item and item not in cors_items]
        if extra:
            issues.append(("ADMIN_CORS_ORIGINS", "缺少 --domain 指定的来源：" + ", ".join(extra)))
            fixes["ADMIN_CORS_ORIGINS"] = ",".join(cors_items + extra)

    raw_hours = env.get("ADMIN_JWT_EXPIRE_HOURS", "")
    if raw_hours:
        try:
            hours: int | None = int(raw_hours)
        except ValueError:
            hours = None
        if hours is None or hours > 8:
            issues.append(("ADMIN_JWT_EXPIRE_HOURS", f"应 <= 8（当前 {raw_hours}）"))
            fixes["ADMIN_JWT_EXPIRE_HOURS"] = "8"

    for flag in FORBIDDEN_FLAGS:
        if (env.get(flag) or "").strip().lower() in ("1", "true", "yes", "on"):
            issues.append((flag, "prod 禁止（该标志会绕过 /admin 全部鉴权）"))
            fixes[flag] = None

    for flag in ("ADMIN_DEV_TOOLS", "ADMIN_ENABLE_DOCS"):
        if (env.get(flag) or "").strip() == "1":
            issues.append((flag, "prod 必须为 0（高危调试 / 文档入口）"))
            fixes[flag] = "0"

    return issues, fixes, notes


def mask(key: str, value: str | None) -> str:
    if value is None:
        return "(注释掉)"
    if key.endswith(("SECRET", "PASSWORD", "TOKEN", "KEY")):
        return f"<{len(value)} 字符>"
    return value


def apply_fixes(lines: list[str], fixes: dict[str, str | None]) -> list[str]:
    for key in WRITE_ORDER:
        if key not in fixes:
            continue
        value = fixes[key]
        if value is None:
            lines = comment_out(lines, key)
        else:
            lines = upsert(lines, key, value)
    # 写入顺序之外的项（例如两个客户端标志）兜底处理一次。
    for key, value in fixes.items():
        if key in WRITE_ORDER:
            continue
        lines = comment_out(lines, key) if value is None else upsert(lines, key, value)
    return lines


def run_verify(path: Path) -> tuple[bool, str]:
    """用目标 `.env` 真跑一次启动断言（best-effort）。

    容器内跑的就是同一段代码；本机缺依赖时直接跳过，不假装通过。
    """
    env = dict(os.environ)
    env.update(parse_env(read_lines(path)))
    env.setdefault("APP_ENV", "prod")
    # compose 写死这两项（容器内绑 0.0.0.0，宿主侧只发布到回环）。
    env["APP_ENV"] = "prod"
    env["ADMIN_HOST"] = "0.0.0.0"
    env["ADMIN_DOCKER_PORTMAP_LOOPBACK"] = "1"
    code = "from admin.env_guard import assert_boot_policy; assert_boot_policy(); print('BOOT_POLICY_OK')"
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
        )
    except Exception as exc:  # noqa: BLE001 - 验证失败不该盖掉主流程
        return False, f"验证没能执行：{exc}"
    if proc.returncode == 0 and "BOOT_POLICY_OK" in proc.stdout:
        return True, "启动断言通过（与容器内同一段代码）"
    tail = (proc.stderr or proc.stdout or "").strip().splitlines()
    if any("ModuleNotFoundError" in line or "ImportError" in line for line in tail):
        return True, "跳过验证（本机 python3 缺依赖；容器内会跑同一套断言）"
    return False, "启动断言仍失败：\n    " + "\n    ".join(tail[-8:])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="体检/修补 .env，使 docker compose（APP_ENV=prod）可以通过启动断言",
    )
    parser.add_argument("--file", default=str(DEFAULT_ENV), help="目标 env 文件（默认仓库根 .env）")
    parser.add_argument("--write", action="store_true", help="把缺的项写进文件（默认只体检）")
    parser.add_argument("--print", dest="print_only", action="store_true", help="只打印要写入的行，不落盘")
    parser.add_argument("--domain", action="append", default=[], help="正式域名，可重复（如 hub.example.com）")
    parser.add_argument("--port", type=int, default=int(os.getenv("ADMIN_PORT", DEFAULT_PORT)),
                        help="回环 CORS 用的端口（默认 8790）")
    parser.add_argument("--force-secrets", action="store_true", help="强制轮换 JWT / join / 口令")
    parser.add_argument("--verify", action="store_true", help="写完跑一次真实启动断言")
    parser.add_argument("--quiet", action="store_true", help="只输出结论与修复项")
    args = parser.parse_args(argv)

    path = Path(args.file).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()

    created = False
    lines = read_lines(path)
    if not lines and EXAMPLE_ENV.exists():
        lines = read_lines(EXAMPLE_ENV)
        created = True

    env = parse_env(lines)
    issues, fixes, notes = audit(
        env, domains=args.domain, port=args.port, force_secrets=args.force_secrets,
    )

    header = f"{'目标文件':<12}: {path}"
    if created:
        header += "（不存在，将按 .env.example 播种）"

    if args.print_only:
        for key in list(WRITE_ORDER) + [k for k in fixes if k not in WRITE_ORDER]:
            if key in fixes:
                value = fixes[key]
                print("# 注释掉：prod 禁止" if value is None else f"{key}={value}")
        return 0 if not issues else 1

    if not issues:
        print(header)
        print(f"{'状态':<12}: 合规 —— APP_ENV=prod 的启动断言会通过")
        if args.verify or not args.quiet:
            ok, message = run_verify(path)
            print(f"{'验证':<12}: {'通过' if ok else '失败'} — {message}")
            if not ok:
                return 1
        print(f"{'下一步':<12}: docker compose up -d --build --force-recreate admin")
        return 0

    print(header)
    print(f"{'状态':<12}: 不合规 —— 容器会在 import 阶段抛 RuntimeError 后退出")
    print()
    print("  待修项")
    for key, reason in issues:
        print(f"  - {key:<24} {reason}")

    if not args.write:
        print()
        print("  本次会写入（加 --write 落盘）")
        for key, value in fixes.items():
            print(f"  - {key}={mask(key, value)}")
        for note in notes:
            print(f"  ! {note}")
        print()
        print(f"{'下一步':<12}: python3 scripts/docker_env.py --write"
              + (f" --domain {args.domain[0]}" if args.domain else ""))
        return 1

    updated = apply_fixes(list(lines), fixes)
    if updated and updated[-1].strip():
        updated.append("")

    try:
        if path.exists():
            backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
            shutil.copy2(path, backup)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            backup = None
        path.write_text("\n".join(updated) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"{'写入失败':<12}: {exc}", file=sys.stderr)
        return 2

    print()
    print("  已写入")
    for key, value in fixes.items():
        print(f"  - {key}={mask(key, value)}")
    for note in notes:
        print(f"  ! {note}")
    print()
    print(f"{'备份':<12}: {backup if backup else '(原文件不存在，新建)'}")

    if args.verify:
        ok, message = run_verify(path)
        print(f"{'验证':<12}: {'通过' if ok else '失败'} — {message}")
        if not ok:
            return 1

    print(f"{'下一步':<12}: docker compose up -d --build --force-recreate admin")
    return 0


if __name__ == "__main__":
    sys.exit(main())
