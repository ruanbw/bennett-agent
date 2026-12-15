"""`scripts/setup_secrets.sh` 必须在 macOS 自带的 bash 3.2 下也能跑。

macOS 的 /bin/bash 是 3.2，没有 `mapfile` / `readarray`。脚本曾经用
`mapfile -t SECRET_FILES < <(...)` 读叠加文件里的 secret 清单，于是第一次配密钥就
`mapfile: command not found` 并以 127 退出。

这里既静态盯住 bash 4 才有的内建，也把脚本与一份最小 compose 文件拷到 tmp 真跑一遍
（ROOT 由脚本位置推出来，所以不会碰仓库的 secrets/）。
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "setup_secrets.sh"

COMPOSE = """\
name: setup-secrets-test

secrets:
  auth_secret:
    file: ./secrets/auth_secret
  postgres_password:
    file: ./secrets/postgres_password
  database_url:
    file: ./secrets/database_url
"""


def test_setup_secrets_does_not_use_bash4_only_builtins() -> None:
    code = "\n".join(
        line for line in SCRIPT.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")
    )
    assert not re.search(r"\b(mapfile|readarray)\b", code)


def test_setup_secrets_runs_under_stock_bash_32(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "setup_secrets.sh"
    script.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "docker-compose.secrets.yml").write_text(COMPOSE, encoding="utf-8")

    result = subprocess.run(["/bin/bash", str(script)], cwd=tmp_path, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert "command not found" not in result.stderr
    secrets = tmp_path / "secrets"
    assert {path.name for path in secrets.iterdir()} == {"auth_secret", "postgres_password", "database_url"}
    assert (secrets / "auth_secret").stat().st_mode & 0o777 == 0o600
    password = (secrets / "postgres_password").read_text(encoding="utf-8")
    assert f":{password}@" in (secrets / "database_url").read_text(encoding="utf-8")
