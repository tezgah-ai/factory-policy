"""Orchestrator host'undaki git işlemleri. Token yalnızca burada kullanılır; agent workspace'ine girmez.

Her repo için bir önbellek clone'u tutulur. Workspace'e dosyalar `git archive` ile, `.git` olmadan çıkarılır.
"""
from __future__ import annotations

import base64
import functools
import io
import shutil
import subprocess
import threading
import time
import zipfile
from contextlib import nullcontext
from pathlib import Path


class GitError(RuntimeError):
    pass


def networked(fn):
    """Ağa çıkan işlem: orchestrator'ın sırası bırakılır, aynı clone'a aynı anda tek işlem dokunur."""
    @functools.wraps(fn)
    def run(self, *a, **k):
        asked = time.monotonic()
        with self.around(), self.lock:
            if fn.__name__ == "sync" and self._fetch_started >= asked:   # beklerken başka bir iş aynı fetch'i yaptı
                return None
            return fn(self, *a, **k)
    return run


class Repo:
    def __init__(self, full_name: str, home: Path, token: str):
        self.full_name, self._token = full_name, token   # token: str ya da güncel token'ı veren işlev
        self.dir = Path(home) / "repos" / full_name.replace("/", "__")
        self.around, self.lock, self._fetch_started = nullcontext, threading.RLock(), -1.0

    @property
    def token(self) -> str:
        return self._token() if callable(self._token) else self._token

    @property
    def _auth(self) -> list[str]:
        return self._auth_args(self.token)

    @staticmethod
    def _auth_args(token: str) -> list[str]:
        return ["-c", "http.extraheader=AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode(),
                "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false", "-c", "core.longpaths=true", "-c", "credential.helper="]

    def git(self, *args, cwd: Path | None = None, check: bool = True, auth: bool = False, token: str | None = None) -> str:
        cmd = ["git", *((self._auth_args(token) if token else self._auth) if auth else ["-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false", "-c", "core.longpaths=true"]), *args]
        p = subprocess.run(cmd, cwd=cwd or self.dir, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if check and p.returncode != 0:
            raise GitError(f"git {' '.join(args[:3])}: {p.stderr.strip()[-400:].replace(self.token, '***').replace(token or '***', '***')}")
        return p.stdout

    @networked
    def sync(self) -> None:
        started = time.monotonic()
        if not (self.dir / ".git").is_dir():
            self.dir.mkdir(parents=True, exist_ok=True)
            self.git("init", "-q")
            self.git("remote", "add", "origin", f"https://github.com/{self.full_name}.git")
        self.git("fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*", auth=True)
        self._fetch_started = started

    def has_branch(self, branch: str) -> bool:
        return bool(self.git("rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}", check=False).strip())

    def sha(self, ref: str) -> str:
        return self.git("rev-parse", ref).strip()

    def files(self, ref: str) -> list[str]:
        return [f for f in self.git("ls-tree", "-r", "--name-only", "-z", ref).split("\0") if f]

    def export(self, ref: str, dest: Path, keep=lambda path: True) -> list[str]:
        """ref'teki dosyaları `keep` süzgecinden geçirerek dest'e çıkarır. Çıkarılan yolları döndürür."""
        dest.mkdir(parents=True, exist_ok=True)
        p = subprocess.run(["git", "archive", "--format=zip", ref], cwd=self.dir, capture_output=True)
        if p.returncode != 0:
            raise GitError(f"git archive {ref}: {p.stderr.decode('utf-8', 'replace')[:300]}")
        out = []
        with zipfile.ZipFile(io.BytesIO(p.stdout)) as z:
            for info in z.infolist():
                if info.is_dir() or not keep(info.filename):
                    continue
                target = dest / info.filename
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(z.read(info))
                out.append(info.filename)
        return out

    def diff(self, base: str, head: str, paths: list[str] | None = None) -> str:
        return self.git("diff", f"{base}...{head}", "--", *(paths or ["."]))

    def changed_files(self, base: str, head: str) -> list[str]:
        return [f for f in self.git("diff", "--name-only", "-z", f"{base}...{head}").split("\0") if f]

    def contains(self, rev: str, commit: str) -> bool:
        """`commit`, `rev`'in geçmişinde mi. Okunamayan commit: hayır."""
        return subprocess.run(["git", "merge-base", "--is-ancestor", commit, rev], cwd=self.dir, capture_output=True).returncode == 0

    @networked
    def move_back(self, branch: str, sha: str, expected: str | None = None, token: str | None = None) -> None:
        """branch'i daha önceki bir commit'ine döndürür (merge stack'ten çıkan iş). Uzaktaki uç `expected` değilse push reddedilir."""
        self.git("fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", auth=True)
        if (now := self.sha(f"origin/{branch}")) == sha:
            return
        self.git("push", "-q", f"--force-with-lease=refs/heads/{branch}:{expected or now}", "origin", f"{sha}:refs/heads/{branch}", auth=True, token=token)
        self.git("fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", auth=True)

    @networked
    def merge_base_into(self, branch: str, base_ref: str, message: str, author: tuple[str, str], may_conflict, token: str | None = None) -> tuple[str | None, list[str]]:
        """base_ref'i branch'e merge edip push eder -> (sha, conflict'li dosyalar). Conflict'li dosyaların hepsi `may_conflict`'ten
        geçerse işaretleriyle commit'lenir (coder çözer); geçmezse hiçbir şey push edilmez ve sha None döner."""
        wt = self.dir.parent / (self.dir.name + "__wt")
        if wt.exists():
            self.git("worktree", "remove", "--force", str(wt), check=False)
            shutil.rmtree(wt, ignore_errors=True)
        self.git("worktree", "prune")
        self.git("worktree", "add", "-q", "--detach", str(wt), f"origin/{branch}")
        who = ("-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}")
        try:
            self.git(*who, "merge", "-q", "--no-ff", "--no-commit", base_ref, cwd=wt, check=False)
            if not self.git("rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=wt, check=False).strip():
                raise GitError(f"{base_ref} {branch} branch'ine merge edilemedi")
            conflicts = [f for f in self.git("diff", "--name-only", "--diff-filter=U", "-z", cwd=wt).split("\0") if f]
            if not all(may_conflict(f) for f in conflicts):
                return None, conflicts
            self.git("add", "-A", cwd=wt)
            self.git(*who, "commit", "-q", "-m", message, cwd=wt)
            sha = self.git("rev-parse", "HEAD", cwd=wt).strip()
            self.git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=wt, auth=True, token=token)
            self.git("fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", auth=True)
            return sha, conflicts
        finally:
            self.git("worktree", "remove", "--force", str(wt), check=False)
            shutil.rmtree(wt, ignore_errors=True)

    @networked
    def commit_and_push(self, branch: str, base_ref: str, apply, message: str, author: tuple[str, str], token: str | None = None,
                        refresh: bool = False, only: list[str] | None = None) -> str | None:
        """branch'i (yoksa base_ref'ten) bir worktree'de açar, `apply(worktree)` ile değişikliği uygular,
        commit'ler ve push eder. Değişiklik yoksa None döner. `refresh`: önce base_ref branch'e merge edilir. `token` verilirse push o kimlikle yapılır (apps modu: rolün App'i).
        `only`: worktree'ye yalnızca bu yollar açılır ve `apply` yalnızca onlara yazar; öteki dosyalar commit'te olduğu gibi kalır."""
        wt = self.dir.parent / (self.dir.name + "__wt")
        if wt.exists():
            self.git("worktree", "remove", "--force", str(wt), check=False)
            shutil.rmtree(wt, ignore_errors=True)
        self.git("worktree", "prune")
        start = f"origin/{branch}" if self.has_branch(branch) else base_ref
        self.git("worktree", "add", "-q", "--detach", *(["--no-checkout"] if only else []), str(wt), start)
        try:
            if only:
                self.git("sparse-checkout", "set", "--no-cone", *(f"/{x}" for x in only), cwd=wt)
                self.git("read-tree", "-m", "-u", "HEAD", cwd=wt)
            if refresh and start != base_ref:
                self.git("-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}", "merge", "-q", "--no-ff", "--no-commit", base_ref, cwd=wt)
            apply(wt)
            self.git("add", "-A", cwd=wt)
            if not self.git("status", "--porcelain", cwd=wt).strip():
                return None
            self.git("-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}", "commit", "-q", "-m", message, cwd=wt)
            sha = self.git("rev-parse", "HEAD", cwd=wt).strip()
            self.git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=wt, auth=True, token=token)
            self.git("fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", auth=True)
            return sha
        finally:
            self.git("worktree", "remove", "--force", str(wt), check=False)
            shutil.rmtree(wt, ignore_errors=True)
