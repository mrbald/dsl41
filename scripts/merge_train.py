#!/usr/bin/env python3
"""Run the accepted merge queue. Python 3.12+, git, wt, gh and uv are required.

Usage: TRAIN_RECORDS=/absolute/outside/path python scripts/merge_train.py
       python scripts/merge_train.py --recover
       python scripts/merge_train.py --enqueue /outside/entry.json

Create queue.json in TRAIN_RECORDS before starting, for example:
{"entries": [{"branch": "slice", "accepted_commit": "FULL_COMMIT_ID",
              "accepted_base": "FULL_BASE_COMMIT_ID",
              "body": "bodies/slice.md", "blocking_ruling": false}]}
An entry attests independent acceptance of exactly that commit and no open
blocking ruling. Keep PR bodies here too; the first line supplies the title.
Use --enqueue to append a JSON entry while running. Direct edits require a stopped
train. Appends preserve the existing entries; a queue lock prevents lost appends.
The train removes only its verified merged first entry, preserving later entries.

owner.json binds records to the git common directory and remote repository.
state.json is a durable write journal and machine-readable status; retain it on
failure. log.jsonl records commands and their results. Do not hand-edit the
journal. A second train, even with another records directory, is refused.
Lock refusals write state-<pid>.json, preserving the running train's journal.
Without a safe records directory, bootstrap refusals report JSON on stderr.
TRAIN_NOTIFY optionally names an executable (no shell or arguments); each stop
or merge is sent as one JSON line on stdin. Notification failures are ignored.

Only one unambiguous git remote is supported. The default branch and repository
identity come from gh. wt's inventory is cross-checked against git. The train
rebases, checks, publishes the accepted head, opens one PR, waits for CI, and
checks the accepted candidate and tested base. It never deletes a branch. Clean
rebases carry acceptance only when every commit, in order, has identical exact
blob/mode changes, message and author. No whitespace normalization or patch IDs
are used. The original acceptance and each old/new head/base are journalled.
Unproved equivalence pauses: copy the candidate head and base from state.json into
accepted_commit and accepted_base in queue.json after independent acceptance. Every conflict
resolution additionally requires integration_reviewed_commit equal to that SHA.
Then restart. Only local tips are rebased. For a stale published tip, stop
and follow the successor procedure in docs/agents/coordination.md. A successor
entry names the old PR in "supersedes": {"number": 123, "branch": "old",
"head": "FULL_COMMIT_ID"}. It must be closed before publication.
Conflicts abort and restore the local tip. Resolve locally, obtain independent
acceptance and record the exact accepted head, base and integration_reviewed_commit
in queue.json. Restart normally. Only the train publishes, without force.
A withdrawn pending entry clears its local journal state without publishing it.

Before gates and again before landing, the API must prove strict admin
protection and the exact eight GitHub Actions bindings, or the train stops with
atomic-base-guard-unavailable.
The train lands the tested head by git push REMOTE HEAD:refs/heads/BASE, never
forced, after a fetch proves the remote base an ancestor of HEAD. The commit on the
base is the commit CI passed on, with the same hash (DL-515). A base that moved
before the push, or a push refused because the base moved, is base-moved: rebase,
gates and CI repeat for the tip only (DL-442). Any other refusal stops the train
and keeps the intent for --recover. Delivery is the fetched base containing HEAD and the PR
reading MERGED with HEAD as its merge commit. GitHub marks the PR a few seconds
after the push, so the train reads it every --poll-interval seconds for up to
--merged-timeout seconds, then stops with merged-timeout; a restart resumes.
No forced push, administrator bypass, auto-merge or gh pr merge is attempted.
Only PRs whose branches are queued participate in the one-open-PR rule.

A failed read of GitHub or the remote (gh repo view, pr list, pr view and api GET;
git fetch and ls-remote) runs again after --retry-pause seconds, three attempts in
all; log.jsonl records each attempt. A write (git push, gh pr create) runs once.
An uncertain push/create/landing is journalled before sending. On restart remote
state must prove completion. --recover also permits retry when remote state
proves no delivery (an absent branch, no PR, or a base without HEAD while the
same PR is still OPEN).
Unexpected remote changes stop. Recovery also completes an interrupted queue pop.
After a verified merge only that entry's clean, unlocked, linked worktree may
be removed, via wt remove --discard-ignored. Failure evidence is retained.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NoReturn, cast
from urllib.parse import quote

MARKER = re.compile(rb"^(?:<{7}|>{7}|\|{7}|={7})(?:\s|$)", re.MULTILINE)
# DL-603: bind each required context to the GitHub Actions app, including on docs PRs.
ACTIONS_APP_ID = 15368
REQUIRED = {
    "gitleaks",
    "classify",
    "docs",
    "test (3.12)",
    "test (3.13)",
    "goldens",
    "coverage",
    "explore-page",
}
DOC_SKIPS = {
    "test (3.12)",
    "test (3.13)",
    "goldens",
    "coverage",
    "explore-page",
    "workflow-examples",
}
GIT_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)
READ_ATTEMPTS = 3


class Stop(Exception):
    def __init__(self, reason: str, detail: str = "", exit_status: int | None = None):
        self.reason, self.detail = reason, detail
        self.exit_status = exit_status


def require(condition: object, reason: str, detail: str = "") -> None:
    if not condition:
        raise Stop(reason, detail)


def read_json(path: Path) -> Any:
    return json.loads(path.read_bytes())


def atomic_json(path: Path, value: Any) -> None:
    require(not path.is_symlink(), "records-symlink", path.name)
    fd, name = tempfile.mkstemp(prefix=".train-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def docs_only(paths: list[str]) -> bool:
    # DL-434: both sides of a rename count; an empty diff proves nothing.
    return bool(paths) and all(
        p in {"README.md", "CLAUDE.md", "TODO.md"}
        or p.endswith(".md")
        and p.startswith(("docs/", "examples/", ".claude/skills/"))
        for p in paths
    )


def command(
    cmd: tuple[str, ...],
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """A stopped command leaves no running member of its process group (rule 46)."""
    with subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        start_new_session=True,
        stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        try:
            stdout, stderr = process.communicate(input_bytes, timeout=timeout)
        except BaseException as exc:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = process.communicate()
            if isinstance(exc, subprocess.TimeoutExpired):
                exc.stdout, exc.stderr = stdout, stderr
            raise
        return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)


class Train:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.env = {k: v for k, v in os.environ.items() if k not in (*GIT_ENV, "VIRTUAL_ENV")}
        self.env.update(GIT_EDITOR="true", GIT_TERMINAL_PROMPT="0")
        self.root = Path.cwd().resolve()
        self.records: Path | None = None
        self.start_records: Path | None = None
        self.state: dict[str, Any] = {}
        self.locks: list[Any] = []

    def event(self, **value: Any) -> None:
        if self.records:
            with (self.records / "log.jsonl").open("a") as stream:
                stream.write(json.dumps({"time": time.time(), **value}) + "\n")

    def notify(self, event: str, **values: Any) -> None:
        line = json.dumps({"event": event, **values}) + "\n"
        executable = self.env.get("TRAIN_NOTIFY")
        if executable:
            try:
                command((executable,), self.root, self.env, 5, line.encode())
            except (OSError, subprocess.TimeoutExpired):
                pass

    def save(self, **values: Any) -> None:
        self.state.update(values)
        if self.records:
            atomic_json(self.records / "state.json", self.state)

    def run(
        self,
        *cmd: str,
        cwd: Path | None = None,
        ok: tuple[int, ...] = (0,),
        read: bool = False,
    ) -> bytes:
        # DL-515: a failed read runs again, three attempts in all; a write runs once.
        attempt = 1
        while True:
            try:
                return self.attempt(cmd, cwd or self.root, ok, attempt if read else None)
            except Stop as exc:
                if not read or exc.reason != "command-failed" or attempt == READ_ATTEMPTS:
                    raise
            attempt += 1
            time.sleep(self.args.retry_pause)

    def attempt(
        self, cmd: tuple[str, ...], cwd: Path, ok: tuple[int, ...], attempt: int | None
    ) -> bytes:
        numbered = {} if attempt is None else {"attempt": attempt}
        try:
            result = command(cmd, cwd, self.env, self.args.command_timeout)
        except subprocess.TimeoutExpired as exc:
            self.event(
                command=cmd,
                status=None,
                stdout=(exc.stdout or b"").decode(errors="replace"),
                stderr=(exc.stderr or b"").decode(errors="replace"),
                **numbered,
            )
            output = (
                f"output: {self.records / 'log.jsonl'}" if self.records else "records unavailable"
            )
            raise Stop(
                "command-failed", f"{cmd}: timed out after {exc.timeout}s; {output}"
            ) from exc
        except OSError as exc:
            raise Stop("command-failed", f"{cmd[0]}: {exc}") from exc
        self.event(
            command=cmd,
            status=result.returncode,
            stdout=result.stdout.decode(errors="replace"),
            stderr=result.stderr.decode(errors="replace"),
            **numbered,
        )
        if result.returncode not in ok:
            raise Stop("command-failed", f"{cmd}: exit {result.returncode}", result.returncode)
        return result.stdout

    def git(self, *args: str, cwd: Path | None = None, read: bool = False) -> bytes:
        return self.run("git", *args, cwd=cwd, read=read)

    def gh(self, *args: str) -> Any:
        # DL-515: every caller is a read, pr list or pr view.
        return json.loads(self.run("gh", "--repo", self.slug, *args, read=True))

    def api(self, endpoint: str) -> Any:
        host, repository = self.slug.split("/", 1)
        return json.loads(
            self.run("gh", "api", "--hostname", host, f"repos/{repository}/{endpoint}", read=True)
        )

    def fetch(self) -> None:
        self.git("fetch", "--", self.remote, read=True)

    def is_ancestor(self, older: str, newer: str) -> bool:
        try:
            self.git("merge-base", "--is-ancestor", older, newer)
        except Stop as exc:
            if exc.exit_status != 1:
                raise
            return False
        return True

    def lock(self, path: Path) -> None:
        stream = path.open("a+")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            stream.close()
            raise Stop("already-running") from exc
        self.locks.append(stream)

    @contextmanager
    def queue_lock(self) -> Iterator[None]:
        assert self.records
        path = self.records / "queue.lock"
        require(not path.is_symlink(), "records-symlink", path.name)
        with path.open("a+") as stream:
            deadline = time.monotonic() + self.args.command_timeout
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    require(time.monotonic() < deadline, "queue-locked")
                    time.sleep(0.01)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def inventory(self) -> list[dict[str, Any]]:
        listing = json.loads(self.run("wt", "--json", "list"))
        require(listing.get("ok") is True and listing.get("schema") == 1, "worktree-inventory")
        trees = cast(list[dict[str, Any]], listing["result"])
        actual: dict[str, str] = {}
        for block in self.git("worktree", "list", "--porcelain", "-z").decode().split("\0\0"):
            fields = dict(line.split(" ", 1) for line in block.split("\0") if " " in line)
            if "worktree" in fields:
                actual[str(Path(fields["worktree"]).resolve())] = fields.get("branch", "")
        require(len(trees) == len(actual), "worktree-inventory")
        for tree in trees:
            path = str(Path(tree["path"]).resolve())
            require(
                path in actual
                and actual[path]
                == (f"refs/heads/{tree['branch']}" if tree["branch"] is not None else ""),
                "worktree-inventory",
            )
        return trees

    def setup(self) -> None:
        self.root = Path(self.git("rev-parse", "--show-toplevel").decode().strip()).resolve()
        common = Path(
            self.git("rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()
        ).resolve()
        name = self.env.get("TRAIN_RECORDS")
        require(name and Path(name).is_absolute(), "records-unset-or-relative")
        assert name is not None
        records = Path(name).resolve()
        trees = self.inventory()
        require(
            not any(records.is_relative_to(Path(t["path"]).resolve()) for t in trees),
            "records-inside-checkout",
        )
        records.mkdir(parents=True, exist_ok=True)
        for item in (
            "queue.json",
            "state.json",
            "owner.json",
            "log.jsonl",
            "train.lock",
            "queue.lock",
        ):
            require(not (records / item).is_symlink(), "records-symlink", item)
        self.start_records = records
        if not self.args.enqueue:
            self.lock(records / "train.lock")
            # A common-dir lock also excludes a second records directory (rule 46).
            self.lock(common / "merge-train.lock")
        self.records = records
        if not self.args.enqueue and (records / "state.json").exists():
            state = read_json(records / "state.json")
            require(isinstance(state, dict), "invalid-state")
            self.state = state
        remotes = self.git("remote").decode().splitlines()
        require(len(remotes) == 1, "ambiguous-remote")
        self.remote = remotes[0]
        url = self.git("remote", "get-url", self.remote).decode().strip()
        match = re.fullmatch(r"(?:https?://|ssh://git@|git@)([^/:]+)[/:](.+?)(?:\.git)?", url)
        require(match is not None, "remote-url")
        assert match
        self.slug = f"{match[1]}/{match[2]}"
        repo = json.loads(
            self.run(
                "gh",
                "repo",
                "view",
                self.slug,
                "--json",
                "nameWithOwner,url,defaultBranchRef,deleteBranchOnMerge",
                read=True,
            )
        )
        require(
            repo["nameWithOwner"].casefold() == match[2].casefold(), "remote-repository-mismatch"
        )
        require(repo["deleteBranchOnMerge"] is False, "branch-auto-delete")
        self.base = repo["defaultBranchRef"]["name"]
        self.git("check-ref-format", "--branch", self.base)
        owner = {"common_dir": str(common), "repository": repo["url"], "remote": url}
        if (records / "owner.json").exists():
            require(read_json(records / "owner.json") == owner, "records-owner")
        else:
            require(not self.state, "records-owner-missing")
            atomic_json(records / "owner.json", owner)

    def queue(self) -> tuple[bytes, dict[str, Any]]:
        assert self.records
        raw = (self.records / "queue.json").read_bytes()
        data = json.loads(raw)
        self.validate_queue(data)
        return raw, data

    def validate_queue(self, data: dict[str, Any]) -> None:
        assert self.records
        require(isinstance(data, dict) and isinstance(data.get("entries"), list), "invalid-queue")
        seen = set()
        for entry in data["entries"]:
            require(isinstance(entry, dict), "invalid-entry")
            branch, head = entry.get("branch"), entry.get("accepted_commit", "")
            require(
                isinstance(branch, str) and branch not in seen and branch != self.base,
                "invalid-branch",
            )
            self.git("check-ref-format", "--branch", branch)
            seen.add(branch)
            if "supersedes" in entry:
                prior = entry["supersedes"]
                require(
                    isinstance(prior, dict)
                    and type(prior.get("number")) is int
                    and prior["number"] > 0
                    and isinstance(prior.get("branch"), str)
                    and prior["branch"] not in ("", branch, self.base)
                    and isinstance(prior.get("head"), str)
                    and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", prior["head"]) is not None,
                    "invalid-predecessor",
                )
            require(
                isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head),
                "acceptance-missing",
            )
            require(
                isinstance(entry.get("accepted_base"), str)
                and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", entry["accepted_base"]),
                "acceptance-base-missing",
            )
            require(entry.get("blocking_ruling") is False, "blocking-ruling")
            body = entry.get("body")
            require(isinstance(body, str) and not Path(body).is_absolute(), "body-path")
            path = (self.records / body).resolve()
            require(path.is_relative_to(self.records) and path.is_file(), "body-path")
            require(path.read_text().strip(), "body-empty")
            require(path.read_text().splitlines()[0].lstrip("# "), "body-title-empty")

    def unchanged(self, raw: bytes) -> None:
        assert self.records
        expected = json.loads(raw)
        _, current = self.queue()
        require(
            {k: v for k, v in current.items() if k != "entries"}
            == {k: v for k, v in expected.items() if k != "entries"}
            and current["entries"][: len(expected["entries"])] == expected["entries"],
            "queue-changed",
        )

    def head(self, entry: dict[str, Any]) -> str:
        candidate = self.state.get("candidate")
        if candidate and candidate["entry"]["branch"] == entry["branch"]:
            return str(candidate["head"])
        return str(entry["accepted_commit"])

    def remote_head(self, entry: dict[str, Any]) -> str | None:
        remote = self.git(
            "ls-remote", "--heads", self.remote, f"refs/heads/{entry['branch']}", read=True
        )
        return remote.split()[0].decode() if remote else None

    def worktree(self, entry: dict[str, Any], *, expected_head: str | None = None) -> Path:
        matches = [t for t in self.inventory() if t["branch"] == entry["branch"]]
        require(len(matches) == 1, "worktree-missing")
        tree = matches[0]
        path = Path(tree["path"]).resolve()
        require(
            not any(tree[k] for k in ("is_main", "locked", "prunable", "bare")),
            "worktree-protected",
        )
        require(
            path != self.root and not Path.cwd().resolve().is_relative_to(path), "worktree-active"
        )
        require(
            not self.git("status", "--porcelain", "--untracked-files=all", cwd=path),
            "worktree-dirty",
        )
        require(
            self.git("rev-parse", "HEAD", cwd=path).decode().strip()
            == (expected_head or self.head(entry)),
            "local-head-stale",
        )
        return path

    def signatures(self, path: Path, base: str, head: str) -> list[tuple[bytes, ...]] | None:
        commits = (
            self.git("rev-list", "--reverse", f"{base}..{head}", cwd=path).decode().splitlines()
        )
        signatures: list[tuple[bytes, ...]] = []
        parent = base
        for commit in commits:
            parents = (
                self.git("rev-list", "--parents", "-n", "1", commit, cwd=path).decode().split()
            )
            if parents[1:] != [parent]:
                return None
            raw = self.git("cat-file", "commit", commit, cwd=path)
            header, _, message = raw.partition(b"\n\n")
            author = next(line for line in header.splitlines() if line.startswith(b"author "))
            delta = self.git(
                "diff-tree",
                "--raw",
                "-z",
                "--no-abbrev",
                "--no-renames",
                "--no-commit-id",
                parent,
                commit,
                cwd=path,
            )
            signatures.append((delta, author, message))
            parent = commit
        return signatures if signatures else None

    def require_ancestor(self, base: str, head: str, *, cwd: Path | None = None) -> None:
        try:
            self.git("merge-base", "--is-ancestor", base, head, cwd=cwd)
        except Stop as exc:
            if exc.reason != "command-failed":
                raise
            raise Stop(
                "rebase-ancestry-unproven",
                f"cannot prove {base} is an ancestor of {head}: {exc.detail}",
            ) from exc

    def accepted_candidate(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        pending = self.state.get("rebase_pending")
        if pending:
            require(pending["entry"]["branch"] == entry["branch"], "candidate-owner-changed")
            require(
                entry["accepted_commit"] != pending["old_head"]
                and entry.get("integration_reviewed_commit") == entry["accepted_commit"],
                "integration-review-required",
                pending["detail"],
            )
            self.require_ancestor(pending["base"], entry["accepted_base"])
            self.require_ancestor(entry["accepted_base"], entry["accepted_commit"])
            remote = self.remote_head(entry)
            require(remote is None and pending["remote_head"] is None, "remote-head-changed")
            self.worktree(entry, expected_head=entry["accepted_commit"])
            self.save(
                candidate={
                    **pending,
                    "entry": entry,
                    "acceptance": entry,
                    "head": entry["accepted_commit"],
                    "base": entry["accepted_base"],
                    "remote_head": remote,
                    "review_required": False,
                },
                rebase_pending=None,
            )
            self.event(event="integration-reviewed", **self.state["candidate"])
        candidate = self.state.get("candidate")
        if not candidate:
            return None
        require(candidate["entry"]["branch"] == entry["branch"], "candidate-owner-changed")
        if candidate["review_required"]:
            require(
                entry["accepted_commit"] == candidate["head"]
                and entry["accepted_base"] == candidate["base"],
                "integration-review-required"
                if candidate["conflict"]
                else "rebase-review-required",
                f"accept head {candidate['head']} on base {candidate['base']} in queue.json",
            )
            require(
                not candidate["conflict"]
                or entry.get("integration_reviewed_commit") == candidate["head"],
                "integration-review-required",
            )
            candidate = {**candidate, "entry": entry, "review_required": False, "acceptance": entry}
            self.save(candidate=candidate)
            self.event(event="rebase-review-accepted", acceptance=entry)
        else:
            require(candidate["entry"] == entry, "candidate-owner-changed")
        return cast(dict[str, Any], candidate)

    def rebase_conflict(self, path: Path, candidate: dict[str, Any]) -> NoReturn:
        # DL-442: the implementer owns conflict resolution and its integration receipt.
        conflicts = [
            os.fsdecode(p)
            for p in self.git("diff", "--name-only", "--diff-filter=U", "-z", cwd=path).split(b"\0")
            if p
        ]
        require(conflicts, "command-failed", "rebase failed without merge conflicts")
        detail = (
            f"implementer: cd {shlex.quote(str(path))}; git fetch {shlex.quote(self.remote)}; "
            f"git rebase --autostash {shlex.quote(f'{self.remote}/{self.base}')}; "
            "resolve or report to the operator; run git diff --check and, for Markdown, "
            "uv run pytest -q tests/test_docs_hygiene.py; inspect git diff --name-only "
            "--diff-filter=U at each conflicting commit, resolve and git add -- each resolved path; "
            "git diff --cached --check; git rebase --continue; repeat for every conflict. "
            "Keep the tip local. Then "
            "obtain integration-delta review of git rev-parse HEAD on git rev-parse "
            f"{shlex.quote(f'{self.remote}/{self.base}')}; "
            "set accepted_commit, accepted_base and integration_reviewed_commit "
            "in queue.json before restarting the train normally"
        )
        self.save(
            rebase_pending={
                **candidate,
                "conflict": True,
                "review_required": True,
                "detail": detail,
                "conflicting_paths": conflicts,
            }
        )
        raise Stop("rebase-conflict", detail)

    def rebase(self, entry: dict[str, Any], path: Path, base: str) -> None:
        current = self.accepted_candidate(entry)
        old_head = current["head"] if current else entry["accepted_commit"]
        old_base = current["base"] if current else entry["accepted_base"]
        self.require_ancestor(old_base, old_head, cwd=path)
        remote_head = current["remote_head"] if current else self.remote_head(entry)
        require(self.remote_head(entry) == remote_head, "remote-head-changed")
        require(remote_head in (None, old_head), "remote-head-stale")
        if remote_head is not None and old_base != base:
            if self.is_ancestor(old_head, base):
                raise Stop("already-on-base", "verify prior delivery before creating a successor")
            raise Stop(
                "successor-required",
                "published tip is stale; keep it and use the successor procedure in coordination rule 5",
            )
        if current and base == old_base:
            return
        original = current["original_acceptance"] if current else entry
        candidate = {
            "entry": entry,
            "original_acceptance": original,
            "acceptance": current["acceptance"] if current else entry,
            "old_head": old_head,
            "old_base": old_base,
            "head": old_head,
            "base": base,
            "remote_head": remote_head,
            "conflict": False,
            "review_required": False,
            "equivalent": False,
        }
        self.save(candidate=candidate, tested=None, ci=None)
        if base == old_base:
            return
        try:
            try:
                self.git(
                    "rebase",
                    "--autostash",
                    "--merge",
                    "--no-update-refs",
                    "--reapply-cherry-picks",
                    "--empty=keep",
                    "--onto",
                    base,
                    old_base,
                    cwd=path,
                )
            except Stop as exc:
                if exc.exit_status != 1:
                    raise
                self.rebase_conflict(path, candidate)
            head = self.git("rev-parse", "HEAD", cwd=path).decode().strip()
        except BaseException:
            # A failed rebase restores its branch before any later inventory (rule 46).
            rebase_dir = (
                self.git("rev-parse", "--git-path", "rebase-merge", cwd=path).decode().strip()
            )
            if (path / rebase_dir).exists():
                self.git("rebase", "--abort", cwd=path)
            require(
                self.git("rev-parse", "HEAD", cwd=path).decode().strip() == old_head,
                "rebase-restore-failed",
            )
            self.save(candidate=current)
            raise
        old = self.signatures(path, old_base, old_head)
        new = self.signatures(path, base, head)
        equivalent = old is not None and old == new
        candidate.update(
            head=head,
            equivalent=equivalent,
            review_required=not equivalent,
            range_proof={
                "old": [hashlib.sha256(b"\0".join(s)).hexdigest() for s in old or []],
                "new": [hashlib.sha256(b"\0".join(s)).hexdigest() for s in new or []],
            },
        )
        self.save(candidate=candidate)
        self.event(event="rebased", **candidate)
        self.accepted_candidate(entry)

    def no_markers(self, path: Path) -> None:
        for name in self.git("ls-files", "-z", cwd=path).split(b"\0"):
            if name:
                file = path / os.fsdecode(name)
                contents = (
                    os.fsencode(os.readlink(file)) if file.is_symlink() else file.read_bytes()
                )
                require(not MARKER.search(contents), "conflict-marker", os.fsdecode(name))

    def prepare(self, entry: dict[str, Any], raw: bytes) -> bool:
        self.protection()
        self.predecessor(entry)
        self.accepted_candidate(entry)
        path = self.worktree(entry)
        self.fetch()
        base = self.git("rev-parse", f"refs/remotes/{self.remote}/{self.base}").decode().strip()
        self.rebase(entry, path, base)
        self.no_markers(path)
        paths = [
            p.decode()
            for p in self.git(
                "diff", "--name-only", "--no-renames", "-z", f"{base}...HEAD", cwd=path
            ).split(b"\0")
            if p
        ]
        classification = (
            self.run(
                "uv",
                "run",
                "python",
                "scripts/prepush_checks.py",
                "--classify",
                "--base",
                base,
                cwd=path,
            )
            .decode()
            .strip()
        )
        docs = docs_only(paths)
        require(classification == ("code=false" if docs else "code=true"), "classification-invalid")
        self.run(
            "uv",
            "run",
            "python",
            "scripts/prepush_checks.py",
            "--base",
            base,
            *(("--docs",) if docs else ()),
            cwd=path,
        )
        if not docs:
            self.run("uv", "run", "pytest", "-q", "-n", "4", "--dist", "loadfile", cwd=path)
        else:
            for cmd in (
                ("ruff", "check", "src", "tests", "examples"),
                ("ruff", "format", "--check", "src", "tests", "scripts", "examples"),
                ("mypy",),
            ):
                self.run("uv", "run", *cmd, cwd=path)
        require(
            not self.git("status", "--porcelain", "--untracked-files=all", cwd=path),
            "gates-dirtied-worktree",
        )
        require(
            self.git("rev-parse", "HEAD", cwd=path).decode().strip() == self.head(entry),
            "local-head-stale",
        )
        self.unchanged(raw)
        self.save(tested={"head": self.head(entry), "base": base})
        return docs

    def prs(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        prs = self.gh(
            "pr",
            "list",
            "--state",
            "all",
            "--head",
            entry["branch"],
            "--base",
            self.base,
            "--json",
            "number,headRefOid,state",
        )
        return cast(list[dict[str, Any]], prs)

    def view(self, number: int, entry: dict[str, Any]) -> dict[str, Any]:
        pr = self.gh(
            "pr",
            "view",
            str(number),
            "--json",
            "number,state,headRefOid,headRefName,baseRefName,baseRefOid,isCrossRepository,isDraft,"
            "reviewDecision,statusCheckRollup,mergeCommit",
        )
        require(
            pr["headRefName"] == entry["branch"]
            and pr["baseRefName"] == self.base
            and pr["isCrossRepository"] is False,
            "pr-identity",
        )
        require(pr["headRefOid"] == self.head(entry), "pr-head-stale")
        return cast(dict[str, Any], pr)

    def intent(self, kind: str, entry: dict[str, Any], raw: bytes, **values: Any) -> None:
        self.save(
            status="working",
            intent={
                "kind": kind,
                "entry": entry,
                "queue": json.loads(raw),
                "head": self.head(entry),
                **values,
            },
        )

    def predecessor(self, entry: dict[str, Any]) -> None:
        prior = entry.get("supersedes")
        if prior is None:
            return
        pr = self.gh(
            "pr",
            "view",
            str(prior["number"]),
            "--json",
            "number,state,headRefOid,headRefName,baseRefName,isCrossRepository",
        )
        require(
            pr["number"] == prior["number"]
            and pr["state"] == "CLOSED"
            and pr["headRefName"] == prior["branch"]
            and pr["headRefOid"] == prior["head"]
            and pr["baseRefName"] == self.base
            and pr["isCrossRepository"] is False
            and self.remote_head(prior) == prior["head"],
            "predecessor-unverified",
        )

    def publish(self, entry: dict[str, Any], raw: bytes) -> int:
        self.predecessor(entry)
        prs = self.prs(entry)
        require(len(prs) <= 1, "ambiguous-pr")
        self.queued_prs_only(prs[0]["number"] if prs else None)
        candidate = self.state["candidate"]
        remote = self.remote_head(entry)
        head = self.head(entry)
        require(remote == candidate["remote_head"], "remote-head-changed")
        if prs:
            require(prs[0]["headRefOid"] == remote, "pr-head-stale")
        require(remote in (None, head), "successor-required")
        if remote is None:
            self.unchanged(raw)
            self.intent("push", entry, raw, remote_before=remote)
            self.git(
                "push",
                self.remote,
                f"{head}:refs/heads/{entry['branch']}",
            )
            require(self.remote_head(entry) == head, "push-unverified")
            candidate["remote_head"] = head
            self.save(candidate=candidate, intent=None)
        if not prs:
            assert self.records
            body = self.records / entry["body"]
            self.unchanged(raw)
            self.intent("create", entry, raw)
            self.run(
                "gh",
                "--repo",
                self.slug,
                "pr",
                "create",
                "--base",
                self.base,
                "--head",
                entry["branch"],
                "--title",
                body.read_text().splitlines()[0].lstrip("# "),
                "--body-file",
                str(body),
            )
            prs = self.prs(entry)
            require(len(prs) == 1, "pr-create-unverified")
            self.view(prs[0]["number"], entry)
            self.save(intent=None)
        self.view(prs[0]["number"], entry)
        self.queued_prs_only(prs[0]["number"])
        return int(prs[0]["number"])

    def queued_prs_only(self, number: int | None) -> None:
        _, queue = self.queue()
        branches = {entry["branch"] for entry in queue["entries"]}
        opens = self.gh("pr", "list", "--state", "open", "--json", "number,headRefName")
        require(
            all(p["number"] == number or p["headRefName"] not in branches for p in opens),
            "other-queued-pr",
        )

    def protection(self) -> None:
        reason = "atomic-base-guard-unavailable"
        try:
            policy = self.api(f"branches/{quote(self.base, safe='')}/protection")
        except (Stop, ValueError) as exc:
            raise Stop(reason, "cannot read server-side branch protection") from exc
        require(isinstance(policy, dict), reason, "invalid server-side protection")
        admins = policy.get("enforce_admins")
        required = policy.get("required_status_checks")
        require(
            isinstance(admins, dict) and admins.get("enabled") is True,
            reason,
            "server-side admin enforcement missing",
        )
        require(
            isinstance(required, dict) and required.get("strict") is True,
            reason,
            "server-side strict checks missing",
        )
        checks = required.get("checks")
        require(isinstance(checks, list), reason, "missing check bindings")
        names = []
        for check in checks:
            require(
                isinstance(check, dict) and isinstance(check.get("context"), str),
                reason,
                "invalid check binding",
            )
            name = check["context"]
            require(
                type(check.get("app_id")) is int and check["app_id"] == ACTIONS_APP_ID,
                reason,
                f"wrong producer for {name}",
            )
            names.append(name)
        require(
            sorted(names) == sorted(REQUIRED),
            reason,
            f"expected {sorted(REQUIRED)}, got {sorted(names)}",
        )
        contexts = required.get("contexts", [])
        require(
            isinstance(contexts, list)
            and all(isinstance(c, str) for c in contexts)
            and (not contexts or sorted(contexts) == sorted(REQUIRED)),
            reason,
            "inconsistent contexts",
        )

    def verify_producers(self, pr: dict[str, Any]) -> None:
        # DL-603: the same SHA can have push checks as well as PR checks.
        head = pr["headRefOid"]
        result = self.api(f"commits/{head}/check-runs?filter=all&per_page=100")
        rows = result["check_runs"]
        require(
            isinstance(rows, list) and result["total_count"] == len(rows), "check-runs-incomplete"
        )
        runs = set()
        for check in pr["statusCheckRollup"]:
            name = check["name"]
            if name not in REQUIRED:
                continue
            url = check.get("detailsUrl")
            match = re.fullmatch(
                rf"https://{re.escape(self.slug)}/actions/runs/(\d+)/job/(\d+)", url or ""
            )
            require(match is not None, "check-unverified", name)
            run_id, job_id = map(int, match.groups())
            matches = [r for r in rows if r["id"] == job_id]
            require(len(matches) == 1, "check-unverified", name)
            row = matches[0]
            require(
                row["name"] == name
                and row["head_sha"] == head
                and row["details_url"] == url
                and (row.get("app") or {}).get("id") == ACTIONS_APP_ID
                and row["status"] == "completed"
                and row["conclusion"] == check["conclusion"].lower(),
                "check-unverified",
                name,
            )
            runs.add(run_id)
        for run_id in sorted(runs):
            run = self.api(f"actions/runs/{run_id}")
            require(
                run["id"] == run_id
                and run["event"] == "pull_request"
                and run["head_sha"] == head
                and run["head_branch"] == pr["headRefName"],
                "check-unverified",
                f"run {run_id}",
            )

    def green(self, number: int, entry: dict[str, Any], docs: bool) -> None:
        deadline = time.monotonic() + self.args.check_timeout
        while True:
            pr = self.view(number, entry)
            require(pr["state"] == "OPEN" and not pr["isDraft"], "pr-not-open")
            require(pr["reviewDecision"] in ("", "APPROVED"), "review-not-accepted")
            require(pr["baseRefOid"] == self.state["tested"]["base"], "base-moved")
            checks = pr["statusCheckRollup"]
            require(isinstance(checks, list), "checks-invalid")
            names = [c.get("name") for c in checks]
            require(len(names) == len(set(names)), "checks-duplicate")
            pending = not REQUIRED <= set(names)
            for check in checks:
                require(check.get("__typename") == "CheckRun", "check-unrecognized")
                if check.get("status") in {
                    "QUEUED",
                    "IN_PROGRESS",
                    "PENDING",
                    "WAITING",
                    "REQUESTED",
                }:
                    pending = True
                    continue
                require(check.get("status") == "COMPLETED", "check-unrecognized")
                conclusion = check.get("conclusion")
                require(
                    conclusion == "SUCCESS"
                    or conclusion == "SKIPPED"
                    and docs
                    and check["name"] in DOC_SKIPS,
                    "check-not-green",
                    str(check),
                )
            if not pending:
                self.verify_producers(pr)
                self.save(
                    ci=dict(self.state["tested"]),
                    green_checks=sorted(checks, key=lambda c: c["name"]),
                )
                return
            require(time.monotonic() < deadline, "checks-timeout")
            time.sleep(min(self.args.poll_interval, max(0, deadline - time.monotonic())))

    def landed(self, head: str) -> bool:
        self.fetch()
        return self.is_ancestor(head, f"refs/remotes/{self.remote}/{self.base}")

    def verified_merge(self, number: int, entry: dict[str, Any]) -> None:
        # DL-515: the fetched base contains the tested head, and the PR reads MERGED at it.
        head = self.head(entry)
        require(
            self.landed(head),
            "merge-unverified",
            f"{self.remote}/{self.base} does not contain {head}",
        )
        deadline = time.monotonic() + self.args.merged_timeout
        while True:
            pr = self.view(number, entry)
            if pr["state"] == "MERGED":
                require(
                    (pr.get("mergeCommit") or {}).get("oid") == head,
                    "merge-unverified",
                    f"pull request {number} merge commit {pr.get('mergeCommit')} is not {head}",
                )
                return
            require(
                time.monotonic() < deadline,
                "merged-timeout",
                f"{head} is on {self.base}, but pull request {number} reads {pr['state']} "
                f"after {self.args.merged_timeout}s; restart the train once it reads MERGED",
            )
            time.sleep(min(self.args.poll_interval, max(0, deadline - time.monotonic())))

    def finish(self, number: int, entry: dict[str, Any], raw: bytes, queue: dict[str, Any]) -> None:
        self.verified_merge(number, entry)
        self.unchanged(raw)
        matches = [t for t in self.inventory() if t["branch"] == entry["branch"]]
        if matches:
            path = self.worktree(entry)
            # Recheck immediately before removal; wt also enforces its own clean/lock checks.
            require(
                Path(self.run("wt", "path", entry["branch"]).decode().strip()).resolve() == path,
                "cleanup-identity",
            )
            self.run("wt", "remove", "--discard-ignored", entry["branch"])
            require(
                not any(t["branch"] == entry["branch"] for t in self.inventory()),
                "cleanup-unverified",
            )
        with self.queue_lock():
            self.unchanged(raw)
            _, latest = self.queue()
            remaining = {**latest, "entries": latest["entries"][1:]}
            self.intent("pop", entry, raw, pr=number, remaining=remaining)
            assert self.records
            atomic_json(self.records / "queue.json", remaining)
            self.save(
                status="merged", reason=None, intent=None, candidate=None, tested=None, ci=None
            )
        self.event(event="merged", branch=entry["branch"], pr=number)
        self.notify("merged", branch=entry["branch"], pr=number)

    def reconcile(self) -> bool:
        intent = self.state.get("intent")
        if not intent:
            return False
        entry = intent["entry"]
        raw, queue = self.queue()
        kind = intent["kind"]
        if kind == "pop":
            self.verified_merge(intent["pr"], entry)
            if queue["entries"] and queue["entries"][0] == entry:
                self.finish(intent["pr"], entry, raw, queue)
            else:
                self.unchanged(json.dumps(intent["remaining"]).encode())
                self.save(
                    status="merged", reason=None, intent=None, candidate=None, tested=None, ci=None
                )
                self.notify("merged", branch=entry["branch"], pr=intent["pr"])
            return True
        self.unchanged(json.dumps(intent["queue"]).encode())
        require(queue["entries"] and queue["entries"][0] == entry, "queue-owner-changed")
        if kind == "push":
            remote = self.remote_head(entry)
            if remote == intent["head"]:
                candidate = self.state["candidate"]
                candidate["remote_head"] = remote
                self.save(candidate=candidate)
            else:
                require(remote == intent["remote_before"], "remote-head-changed")
                require(self.args.recover, "recovery-required", "run with --recover")
        elif kind == "create":
            prs = self.prs(entry)
            require(len(prs) <= 1, "ambiguous-pr")
            if prs:
                self.view(prs[0]["number"], entry)
            else:
                require(self.args.recover, "recovery-required", "run with --recover")
        else:
            require(kind == "merge", "invalid-intent")
            # DL-515: the fetched base decides whether the landing push was delivered.
            if self.landed(intent["head"]):
                self.finish(intent["pr"], entry, raw, queue)
                return True
            pr = self.view(intent["pr"], entry)
            require(pr["state"] == "OPEN", "pr-not-open")
            require(self.args.recover, "recovery-required", "run with --recover")
        self.event(event="write-reconciled", kind=kind, recovered=self.args.recover)
        self.save(intent=None)
        return False

    def merge(self, number: int, entry: dict[str, Any], raw: bytes) -> None:
        require(
            self.state.get("ci") == self.state.get("tested")
            and self.state["ci"]["head"] == self.head(entry),
            "ci-candidate-mismatch",
        )
        self.protection()
        self.predecessor(entry)
        pr = self.view(number, entry)
        require(pr["state"] == "OPEN" and not pr["isDraft"], "pr-not-open")
        require(pr["reviewDecision"] in ("", "APPROVED"), "review-not-accepted")
        require(
            sorted(pr["statusCheckRollup"], key=lambda c: c["name"]) == self.state["green_checks"],
            "checks-changed",
            "check identities or results changed; run the train again",
        )
        tested_base = self.state["ci"]["base"]
        require(pr["baseRefOid"] == tested_base, "base-moved")
        # DL-515: the tested head lands by a fast-forward push, never forced.
        head = self.head(entry)
        ref = f"refs/remotes/{self.remote}/{self.base}"
        self.fetch()
        remote_base = self.git("rev-parse", ref).decode().strip()
        require(remote_base == tested_base, "base-moved", f"{self.base} moved to {remote_base}")
        self.require_ancestor(tested_base, head)
        self.unchanged(raw)
        self.intent("merge", entry, raw, pr=number)
        try:
            self.git("push", self.remote, f"{head}:refs/heads/{self.base}")
        except Stop as exc:
            if exc.exit_status is None:
                raise
            # Rule 46: only proven non-delivery at the pinned head permits a new attempt.
            self.fetch()
            remote_base = self.git("rev-parse", ref).decode().strip()
            if remote_base != tested_base and not self.is_ancestor(head, ref):
                self.save(intent=None)
                raise Stop(
                    "base-moved", f"the push was refused: {self.base} moved to {remote_base}"
                ) from None
            raise

    def enqueue(self) -> None:
        assert self.records
        entry = read_json(Path(self.args.enqueue))
        with self.queue_lock():
            _, queue = self.queue()
            proposed = {**queue, "entries": [*queue["entries"], entry]}
            self.validate_queue(proposed)
            atomic_json(self.records / "queue.json", proposed)
        self.event(event="enqueued", branch=entry["branch"])

    def execute(self) -> None:
        self.setup()
        if self.args.enqueue:
            self.enqueue()
            return
        while True:
            if self.reconcile():
                continue
            raw, queue = self.queue()
            pending = self.state.get("rebase_pending")
            if pending:
                branch = pending["entry"]["branch"]
                if not any(e["branch"] == branch for e in queue["entries"]):
                    self.event(event="conflict-entry-withdrawn", pending=pending)
                    self.save(
                        rebase_pending=None,
                        candidate=None,
                        tested=None,
                        ci=None,
                        branch=None,
                        detail=None,
                    )
                else:
                    require(
                        queue["entries"][0]["branch"] == branch,
                        "pending-conflict-not-tip",
                        f"restore {branch} to the queue tip to resume review, or withdraw its entry",
                    )
            if not queue["entries"]:
                require(not self.state.get("intent"), "queue-owner-changed")
                self.save(status="idle", reason=None)
                return
            entry = queue["entries"][0]
            self.save(status="working", reason=None, branch=entry["branch"])
            docs = self.prepare(entry, raw)
            number = self.publish(entry, raw)
            try:
                self.green(number, entry, docs)
                self.unchanged(raw)
                self.merge(number, entry, raw)
            except Stop as exc:
                if exc.reason != "base-moved":
                    raise
                self.event(event="base-moved", tested=self.state["tested"])
                self.save(tested=None, ci=None)
                continue
            self.finish(number, entry, raw, queue)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--command-timeout", type=float, default=1800, help="seconds per command")
    parser.add_argument(
        "--check-timeout", type=float, default=7200, help="seconds waiting for CI (default: 7200)"
    )
    parser.add_argument(
        "--poll-interval", type=float, default=10, help="seconds between CI and MERGED reads"
    )
    parser.add_argument(
        "--merged-timeout",
        type=float,
        default=120,
        help="seconds after the push waiting for the PR to read MERGED (default: 120)",
    )
    parser.add_argument(
        "--retry-pause",
        type=float,
        default=5,
        help="seconds before a failed read runs again; 0 allowed (default: 5)",
    )
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument(
        "--recover", action="store_true", help="reconcile before retrying a failed write"
    )
    recovery.add_argument(
        "--enqueue", metavar="ENTRY_JSON", help="append one entry under the queue lock"
    )
    args = parser.parse_args()
    if not all(
        math.isfinite(value) and value > 0
        for value in (
            args.command_timeout,
            args.check_timeout,
            args.poll_interval,
            args.merged_timeout,
        )
    ):
        parser.error("timeouts must be positive and finite")
    if not (math.isfinite(args.retry_pause) and args.retry_pause >= 0):
        parser.error("the retry pause must be zero or more and finite")
    train = Train(args)

    def interrupted(signum: int, frame: Any) -> None:
        raise Stop("interrupted", str(signum))

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        train.execute()
        return 0
    except Exception as exc:
        reason = exc.reason if isinstance(exc, Stop) else "invalid-data-or-io"
        detail = exc.detail if isinstance(exc, Stop) else str(exc)
        try:
            if reason == "already-running" and train.start_records:
                atomic_json(
                    train.start_records / f"state-{os.getpid()}.json",
                    {"status": "stopped", "reason": reason, "detail": detail},
                )
            if args.enqueue and train.records:
                atomic_json(
                    train.records / f"state-{os.getpid()}.json",
                    {"status": "stopped", "reason": reason, "detail": detail},
                )
            else:
                train.save(status="stopped", reason=reason, detail=detail)
            train.event(event="stopped", reason=reason, detail=detail)
        finally:
            train.notify("stopped", reason=reason)
            print(
                json.dumps({"status": "stopped", "reason": reason, "detail": detail}),
                file=sys.stderr,
            )
        return 1
    finally:
        for stream in train.locks:
            stream.close()


if __name__ == "__main__":
    sys.exit(main())
