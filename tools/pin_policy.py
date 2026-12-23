"""Bir proje reposunun workflow'larındaki factory-policy action'larını bir commit SHA'sına pin'ler ve PR açar.

  python tools/pin_policy.py tezgah-ai/<repo> [--sha <sha>] [--unpin]

Varsayılan SHA: factory-policy'nin GitHub'daki main'i. `--unpin` yeniden `@main` yazar.
`.github/` insan yoludur: PR insan PR'ıdır; `ci` ve `gate-policy` geçince bir insan merge eder.
Pin'in anlamı: factory-policy'ye giren bir değişiklik projede ancak bu PR merge olunca geçerli olur; geri alma yolu PR'ın revert'idir.
"""
from __future__ import annotations

import argparse
import base64
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checks.common.github import GitHub  # noqa: E402
from checks.common.policy import Policy  # noqa: E402

POLICY_REPO = "factory-policy"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("repo")
    ap.add_argument("--sha")
    ap.add_argument("--unpin", action="store_true")
    a = ap.parse_args()
    gh, policy = GitHub(), Policy()
    org = policy.projects["org"]
    ref = "main" if a.unpin else (a.sha or gh.get(f"repos/{org}/{POLICY_REPO}/branches/main")["commit"]["sha"])
    uses = re.compile(rf"(uses:\s*{re.escape(org)}/{POLICY_REPO}/[^@\s]+)@[^\s#]+(?:[ \t]*#[^\n]*)?")
    new_ref = "@main" if a.unpin else f"@{ref}  # factory-policy main"
    base = gh.get(f"repos/{a.repo}/branches/main")["commit"]["sha"]
    changed = {}
    for f in gh.get(f"repos/{a.repo}/contents/.github/workflows", params={"ref": base}):
        if not f["name"].endswith((".yml", ".yaml")):
            continue
        blob = gh.get(f"repos/{a.repo}/contents/{f['path']}", params={"ref": base})
        text = base64.b64decode(blob["content"]).decode("utf-8")
        out = uses.sub(lambda m: m.group(1) + new_ref, text)
        if out != text:
            changed[f["path"]] = (out, blob["sha"])
    if not changed:
        print("değişiklik yok: workflow'lar zaten bu ref'te")
        return 0
    branch = f"pin-factory-policy-{ref[:7]}"
    gh.post(f"repos/{a.repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": base})
    for path, (text, blob_sha) in changed.items():
        gh.put(f"repos/{a.repo}/contents/{path}", {"message": f"factory-policy pin'i: {ref[:7]} ({path.rsplit('/', 1)[-1]})", "branch": branch,
                                                   "content": base64.b64encode(text.encode("utf-8")).decode(), "sha": blob_sha})
    pr = gh.post(f"repos/{a.repo}/pulls", {"title": f"factory-policy pin'i: {ref[:7]}", "head": branch, "base": "main",
                                           "body": f"Workflow'lardaki factory-policy action'ları `{ref}` ref'ine bağlanır.\n\n"
                                                   f"Karşılaştırma: https://github.com/{org}/{POLICY_REPO}/commits/{ref}\n\nGeri alma yolu: bu PR'ın revert'i.\n"})
    print(f"PR: {pr['html_url']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
