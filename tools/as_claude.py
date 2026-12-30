"""Bir komutu Claude'un GitHub App'iyle koşar: işlem GitHub'da `tezgah-claude[bot]` adıyla görünür.

  python tools/as_claude.py tezgah-ai/<repo> -- gh pr review 12 -R tezgah-ai/<repo> --approve
  python tools/as_claude.py tezgah-ai/<repo> -- git push origin <branch>

Token yalnızca o repo için ve bir saatliğine üretilir; ekrana yazılmaz, yalnızca komutun ortamına verilir. Yetkinin sınırı
roles/apps.yaml'daki izinler, onay yetkisi roles/humans.yaml'daki `delegates` satırıdır.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checks.common.policy import Policy  # noqa: E402
from orchestrator.apptoken import AppTokens  # noqa: E402

ROLE = "claude"


def environment(token: str, base: dict[str, str]) -> dict[str, str]:
    """Operator'ın kayıtlı girişi devreye girmez: git yalnızca bu token'ı kullanır."""
    helper = '!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'
    drop = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")
    return {k: v for k, v in base.items() if k not in drop} | {
        "GH_TOKEN": token, "GITHUB_TOKEN": token, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "", "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": helper}


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] != "--" or argv[0].count("/") != 1:
        print(__doc__)
        return 2
    home = Path(os.environ.get("FACTORY_HOME") or Path.home() / ".factory")
    token = AppTokens(Policy(), home).token(ROLE, argv[0])
    cmd = argv[2:]
    return subprocess.run([shutil.which(cmd[0]) or cmd[0], *cmd[1:]], env=environment(token, dict(os.environ))).returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
