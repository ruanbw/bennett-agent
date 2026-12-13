#!/usr/bin/env python3
"""前端双包共享依赖版本一致性守卫。

本仓库的 client-frontend/ 与 admin-frontend/ 是两个独立的 Vite 前端包：没有 npm/yarn
workspace,tsconfig 是逐字拷贝的两份,连共享依赖的版本一致也只靠人肉对齐——
过去没有任何机制,任何一边升级依赖都会静默漂移,直到两边构建出的组件行为
不一致才被发现。

两件事都要比：

1. `package.json` 里声明的版本范围必须一致。
2. `package-lock.json` 里实际锁定的版本也必须一致。

只比范围是不够的：两边都写 `^19.2.8` 时,一边的 lock 锁 19.3.0、另一边锁 19.3.1,
守卫照样报「一致」,而两个包其实跑在两个版本上——这正是 2026-12 发现的实际漂移
（react 19.3.0/19.3.1、vite 8.3.3/8.3.5、vitest 5.0.3/5.0.5、lucide-react 1.52.0/1.61.0）。

CI 的 client-frontend 与 admin-frontend job 在 `npm ci` 之后各跑一次(同一脚本重复跑开销可忽略),
在「构建还能过」的假象出现前拦住漂移。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import NoReturn

# 脚本在 <仓库根>/scripts/ 下,parents[1] 即仓库根;这样无论从哪个
# working-directory 调用(比如 CI 里 job 默认 working-directory 是 client-frontend/),
# 定位都不依赖调用方当前目录。
REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("client-frontend", "admin-frontend")

#: lock 里顶层依赖的键前缀。嵌套副本的键形如 `a/node_modules/b`,必须排除:
#: 那是某个包的私有副本,不是「两个前端装了什么」。
_LOCK_PREFIX = "node_modules/"

#: 「没法检查」的退出码。与「发现不一致」的 1 分开：前者要修守卫（例如把 lock 提交上来），
#: 后者要对齐版本。`raise SystemExit("文案")` 的退出码是 1，做不到这个区分。
EXIT_UNCHECKABLE = 2


def _uncheckable(message: str) -> NoReturn:
    print(message, file=sys.stderr)
    sys.exit(EXIT_UNCHECKABLE)


def _read_json(path: Path) -> dict:
    """读一个 JSON 文件；不存在/读不了/不是对象都给一条能看懂的报错，而不是 traceback。

    守卫是在 CI 里跑的第一道检查：它自己抛栈只会把真正的原因（比如 lock 没提交）
    埋在最后一行。调用方拿到 SystemExit(2) 就知道「没法检查」，不会误当成「一致」。
    """
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
    except OSError as exc:
        _uncheckable(f"无法读取 {path}：{exc}")
    except json.JSONDecodeError as exc:
        _uncheckable(f"{path} 不是合法 JSON：{exc}")
    if not isinstance(data, dict):
        _uncheckable(f"{path} 的顶层不是对象")
    return data


def load_deps(package_dir: str) -> dict[str, str]:
    """读一个前端包的 dependencies + devDependencies,合并成 {名字: 版本}。"""
    path = REPO_ROOT / package_dir / "package.json"
    data = _read_json(path)
    merged: dict[str, str] = {}
    for section in ("dependencies", "devDependencies"):
        merged.update(data.get(section, {}))
    return merged


def load_locked(package_dir: str) -> dict[str, str]:
    """读一个前端包 package-lock.json 里被锁定的顶层版本,{名字: 实际版本}。

    lock 不存在时返回空字典:那种情况由「缺 lock」单独报错,避免伪造成「版本一致」。
    """
    path = REPO_ROOT / package_dir / "package-lock.json"
    if not path.exists():
        return {}
    data = _read_json(path)
    locked: dict[str, str] = {}
    packages = data.get("packages")
    if not isinstance(packages, dict):
        return {}
    for key, meta in packages.items():
        if not key.startswith(_LOCK_PREFIX) or not isinstance(meta, dict):
            continue
        name = key[len(_LOCK_PREFIX) :]
        if "node_modules/" in name:
            continue
        version = meta.get("version")
        if isinstance(version, str):
            locked[name] = version
    return locked


def main() -> int:
    client, admin = (load_deps(p) for p in PACKAGES)
    shared = sorted(set(client) & set(admin))

    range_mismatches = [(name, client[name], admin[name]) for name in shared if client[name] != admin[name]]

    locked_client = load_locked(PACKAGES[0])
    locked_admin = load_locked(PACKAGES[1])
    locked_mismatches = [
        (name, locked_client[name], locked_admin[name])
        for name in shared
        if name in locked_client and name in locked_admin and locked_client[name] != locked_admin[name]
    ]

    missing_lock = [package for package in PACKAGES if not (REPO_ROOT / package / "package-lock.json").exists()]

    if not range_mismatches and not locked_mismatches and not missing_lock:
        print(f"{len(shared)} 个共享依赖的声明范围与锁定版本一致")
        return 0

    if missing_lock:
        print("缺少 package-lock.json:{}\n".format(", ".join(missing_lock)))
        print("锁定版本无法比对;每个前端包都必须提交自己的 lock。")

    if range_mismatches:
        print(f"发现 {len(range_mismatches)} 个共享依赖的声明范围不一致:\n")
        for name, a, b in range_mismatches:
            print(f"  {name}: client-frontend={a}  admin-frontend={b}")

    if locked_mismatches:
        print(f"发现 {len(locked_mismatches)} 个共享依赖的实际锁定版本不一致:\n")
        for name, a, b in locked_mismatches:
            print(f"  {name}: client-frontend={a}  admin-frontend={b}")

    print("\n请手动对齐两边版本(本仓库无 workspace,一致性靠提交前检查)。")
    print("只改 package-lock.json 不够:声明范围也要一致,否则下次安装又会漂开。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
