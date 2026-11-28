"""The access perimeter (docs/access-model.md, DL-146).

Three tiers at the perimeter; the engine, oracle and journal stay authz-free. The module holds
the tier enum, the principal, the role-map loader (ss4), the closed verb table (ss10), the
perimeter journal (ss6) and the swappable policy holder (ss7). `runner_control.ControlServer`
calls it; nothing below the control plane imports it.

Everything fails closed: a configured map that is missing or invalid refuses at load, an
unmapped principal is denied, a `cmd` outside the closed table is denied (the verb inside a
listed cmd is the dispatcher's, ss10), and a peer without a resolvable credential is refused at
accept (ss3).
"""

from __future__ import annotations

import grp
import hashlib
import json
import os
import pwd
import socket as socket_mod
import stat as stat_lib
import struct
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import IntEnum
from pathlib import Path
from typing import Any

from dsl41.canon import is_scalar_string, is_wire_int
from dsl41.runner_procid import fsync_dir
from dsl41.time_watchdog import time_watchdog

__all__ = [
    "AccessControl",
    "AccessError",
    "Principal",
    "Tier",
    "load_policy",
    "peer_credentials",
    "peer_principal",
    "required_tier",
]


def peer_credentials(
    sock: socket_mod.socket, *, include_pid: bool = False
) -> tuple[int | None, int | None]:
    """The socket peer's (pid, uid); absent credentials are None (DL-496, access-model ss3).

    Linux returns both from SO_PEERCRED. macOS reads LOCAL_PEERCRED for the uid and,
    when requested, LOCAL_PEERPID for the pid. The uid gate does not need a peer pid.
    """
    if hasattr(socket_mod, "SO_PEERCRED"):  # Linux
        data = sock.getsockopt(
            socket_mod.SOL_SOCKET, socket_mod.SO_PEERCRED, struct.calcsize("iII")
        )
        pid, uid, _gid = struct.unpack("iII", data)
        return int(pid), int(uid)
    if sys.platform == "darwin":
        sol_local, local_peercred = 0, 0x001
        # struct xucred: u_int cr_version; uid_t cr_uid; short cr_ngroups;
        # gid_t cr_groups[16] -> 76 bytes; cr_uid is the second u_int
        raw = sock.getsockopt(sol_local, local_peercred, 76)
        _version, cr_uid = struct.unpack("=II", raw[:8])
        pid = None
        if include_pid:
            pid = struct.unpack("i", sock.getsockopt(sol_local, 0x002, struct.calcsize("i")))[0]
        return pid, int(cr_uid)
    return None, None  # pragma: no cover -- POSIX-only tier


def peer_uid(sock: socket_mod.socket) -> int | None:
    """The peer uid for the same-uid gate, without requiring its pid (access-model ss3)."""
    return peer_credentials(sock)[1]


class AccessError(Exception):
    """A role map that cannot be loaded, or a perimeter that cannot be armed. Startup refuses;
    a configured path never falls back to owner-wide authority (access-model ss4)."""


class Tier(IntEnum):
    """read < ops < adm, strictly nested (access-model ss1); `granted >= required` is the
    authorization check."""

    READ = 0
    OPS = 1
    ADM = 2


_TIER_BY_NAME = {"read": Tier.READ, "ops": Tier.OPS, "adm": Tier.ADM}


@dataclass(frozen=True)
class Principal:
    """(realm, name, groups), for a connection or one `as` request (DL-499). The realm keeps
    a web `root` from matching the OS `root` (ss1)."""

    realm: str
    name: str
    groups: frozenset[str]

    @property
    def spelling(self) -> str:
        """The actor spelling that replaces `claimed_actor` in journaled records (ss3)."""
        return f"{self.realm}/{self.name}"


def validate_person(value: object) -> Principal:
    """Check the gate and UI's person spelling without coercion (DL-499, ss9)."""
    if not isinstance(value, dict) or value.keys() != {"user", "roles"}:
        raise ValueError("person must be an object with exactly user and roles (access-model ss9)")
    user, roles = value["user"], value["roles"]
    if not isinstance(user, str) or not user.strip() or not is_scalar_string(user):
        raise ValueError("user must be a non-blank scalar string (access-model ss9)")
    if not isinstance(roles, list) or any(
        not isinstance(role, str) or not role.strip() or not is_scalar_string(role)
        for role in roles
    ):
        raise ValueError("roles must be a list of non-blank scalar strings (access-model ss9)")
    return Principal("app", user, frozenset(roles))


@dataclass(frozen=True)
class Policy:
    """One immutable role-map snapshot (ss7); a request decides under exactly one."""

    bindings: dict[str, Tier]
    unmapped: Tier | None  # None = deny
    socket_group: str | None
    #: `socket_group` resolved against this host once, at load (DL-152), with one refusal for an
    #: unknown group. None exactly when `socket_group` is.
    socket_gid: int | None
    generation: int
    digest: str

    def resolve(self, principal: Principal) -> Tier | None:
        """access-model ss4 order: exact user row, else the highest matching group row, else
        `unmapped`. None is denied."""
        user_row = self.bindings.get(f"user:{principal.realm}/{principal.name}")
        if user_row is not None:
            return user_row
        group_rows = [
            tier
            for group in principal.groups
            if (tier := self.bindings.get(f"group:{principal.realm}/{group}")) is not None
        ]
        if group_rows:
            return max(group_rows)
        return self.unmapped


def _subject_valid(subject: str) -> bool:
    kind, sep, rest = subject.partition(":")
    if not sep or kind not in ("user", "group"):
        return False
    realm, sep, name = rest.partition("/")
    return bool(sep) and bool(realm) and bool(name) and "*" not in subject


#: ss4/DL-149: past this the loader refuses rather than reading on; the reload handler runs on
#: the event loop.
_MAP_BYTES_CEILING = 1 << 20


def _resolve_socket_group(path: Path, socket_group: str | None) -> int | None:
    """The map's `socket_group` as a gid, or None when it names none.

    It resolves once, at load (DL-152); the arming grant and the socket bind take the gid. A
    group this host does not know is a load refusal."""
    if socket_group is None:
        return None
    try:
        with time_watchdog(f"looking up the group {socket_group}"):
            return grp.getgrnam(socket_group).gr_gid
    except KeyError:
        raise AccessError(
            f"access map {path}: socket_group {socket_group!r} is not a group this host knows"
        ) from None


def load_policy(path: Path, *, generation: int) -> Policy:
    """Load and validate the strict-TOML role map (access-model ss4).

    Refuses with `AccessError`: a missing or unreadable file, a symlink, a group- or
    other-writable file or one owned by someone else, a descriptor I/O failure mid-read, a file
    over the 1 MiB ceiling, an unknown key, an unknown tier, a duplicate subject, a wildcard, a
    subject without a realm, and a `socket_group` this host does not know. The caller turns it
    into a startup refusal or a kept-old-policy reload receipt (ss7)."""
    try:
        parent = os.lstat(path.parent)
    except OSError as exc:
        raise AccessError(f"access map {path}: cannot stat parent: {exc}") from exc
    if stat_lib.S_ISLNK(parent.st_mode):
        # O_NOFOLLOW guards only the final component; a symlinked parent could be redirected
        raise AccessError(f"access map {path}: parent directory is a symlink")
    if parent.st_uid not in (os.geteuid(), 0):
        raise AccessError(
            f"access map {path}: parent directory owned by uid {parent.st_uid},"
            " not this process or root"
        )
    if parent.st_mode & 0o022:
        raise AccessError(
            f"access map {path}: parent directory mode"
            f" {oct(parent.st_mode & 0o777)} is group- or other-writable --"
            " an ops user could swap the map by renaming over it"
        )
    try:
        # O_NONBLOCK: a FIFO at this path must refuse, not park startup
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise AccessError(f"access map {path}: cannot open: {exc}") from exc
    try:
        try:
            stat = os.fstat(fd)
            if not stat_lib.S_ISREG(stat.st_mode):
                raise AccessError(f"access map {path}: not a regular file")
            if stat.st_uid != os.geteuid():
                raise AccessError(
                    f"access map {path}: owned by uid {stat.st_uid}, not this process"
                )
            if stat.st_mode & 0o022:
                raise AccessError(
                    f"access map {path}: mode {oct(stat.st_mode & 0o777)} is group- or"
                    " other-writable; policy must be owner-writable only"
                )
            # read to EOF (DL-149): a prefix that ends at valid TOML must never install
            chunks: list[bytes] = []
            total = 0
            while chunk := os.read(fd, 1 << 16):
                total += len(chunk)
                if total > _MAP_BYTES_CEILING:
                    raise AccessError(f"access map {path}: over the 1 MiB ceiling")
                chunks.append(chunk)
            raw = b"".join(chunks)
        finally:
            os.close(fd)
    except OSError as exc:
        # descriptor I/O is a refusal (DL-149), so reload writes a policy_reload_failed receipt
        raise AccessError(f"access map {path}: descriptor I/O failed: {exc}") from exc
    try:
        table = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        # ValueError covers TOMLDecodeError, UnicodeDecodeError and a huge integer literal;
        # RecursionError is deep nesting. Reload refuses and never raises (ss7, DL-149)
        raise AccessError(f"access map {path}: not valid TOML: {exc}") from exc

    known_top = {"format_version", "unmapped", "socket_group", "binding"}
    unknown = set(table) - known_top
    if unknown:
        raise AccessError(f"access map {path}: unknown keys {sorted(unknown)}")
    version = table.get("format_version")
    if not is_wire_int(version) or version != 1:
        # bool and 1.0 both compare == 1; strict TOML means strict types
        raise AccessError(f"access map {path}: format_version must be the integer 1")
    unmapped_raw = table.get("unmapped", "deny")
    if unmapped_raw not in ("deny", "read"):
        raise AccessError(f"access map {path}: unmapped must be 'deny' or 'read'")
    socket_group = table.get("socket_group")
    if socket_group is not None and (not isinstance(socket_group, str) or not socket_group):
        raise AccessError(f"access map {path}: socket_group must be a non-empty string")

    bindings: dict[str, Tier] = {}
    rows = table.get("binding", [])
    if not isinstance(rows, list):
        raise AccessError(f"access map {path}: binding must be an array of tables")
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) != {"subject", "tier"}:
            raise AccessError(f"access map {path}: binding {i}: exactly subject and tier")
        subject, tier_name = row["subject"], row["tier"]
        if not isinstance(subject, str) or not _subject_valid(subject):
            raise AccessError(
                f"access map {path}: binding {i}: subject {subject!r} must be"
                " user:<realm>/<name> or group:<realm>/<name>, no wildcards"
            )
        if not isinstance(tier_name, str) or tier_name not in _TIER_BY_NAME:
            raise AccessError(f"access map {path}: binding {i}: unknown tier {tier_name!r}")
        if subject in bindings:
            raise AccessError(f"access map {path}: duplicate subject {subject!r}")
        bindings[subject] = _TIER_BY_NAME[tier_name]

    # last: the only check that asks the host, so a broken map never costs an NSS lookup (DL-152)
    socket_gid = _resolve_socket_group(path, socket_group)
    return Policy(
        bindings=bindings,
        unmapped=None if unmapped_raw == "deny" else Tier.READ,
        socket_group=socket_group,
        socket_gid=socket_gid,
        generation=generation,
        digest="sha256:" + hashlib.sha256(raw).hexdigest(),
    )


def peer_principal(sock: socket_mod.socket) -> Principal | None:
    """The kernel-authenticated peer as a Principal, or None where the credential is absent or
    has no passwd entry; the caller refuses the connection on None (ss3)."""
    try:
        uid = peer_uid(sock)
    except OSError:
        return None  # getsockopt failed: no credential is no entry
    if uid is None:
        return None
    with time_watchdog(f"looking up the groups of uid {uid}"):
        try:
            pw = pwd.getpwuid(uid)
            gids = os.getgrouplist(pw.pw_name, pw.pw_gid)
        except (KeyError, OSError):
            return None
        groups = set()
        for gid in gids:
            try:
                groups.add(grp.getgrgid(gid).gr_name)
            except KeyError:
                continue  # a gid with no name cannot match a named row
    return Principal(realm="os", name=pw.pw_name, groups=frozenset(groups))


# --------------------------------------------------------------- verb table

#: access-model ss10: the closed table, cmd -> required tier. `sendevent` is OPS whatever its
#: verb; the dispatcher splits the verbs. `engine_stop` alone is ADM (DL-429, DL-567). A cmd absent
#: here is denied.
REQUIRED_TIER: dict[str, Tier] = {
    "status": Tier.READ,
    "trace": Tier.READ,
    "transitions": Tier.READ,
    # a job's past runs, read as `transitions` is (DL-540)
    "history": Tier.READ,
    "explain": Tier.READ,
    "spec": Tier.READ,
    "deps": Tier.READ,
    "timers": Tier.READ,
    "plan": Tier.READ,
    "global": Tier.READ,
    "globals": Tier.READ,
    "subscribe": Tier.READ,
    "sendevent": Tier.OPS,
    # drains the engine and ends the process (spec-wiring 2b)
    "engine_stop": Tier.ADM,
    # what `reread` diffs against: the running catalog, its settings, rev and statuses
    "catalog": Tier.READ,
    # applies a stored plan, stopping the running jobs it changes (spec-reload); OPS (DL-567)
    "update": Tier.OPS,
    "reread": Tier.OPS,
}


def required_tier(cmd: object) -> Tier | None:
    """The tier `cmd` needs, or None for a cmd outside the closed table (default deny, ss10)."""
    if not isinstance(cmd, str):
        return None
    return REQUIRED_TIER.get(cmd)


# --------------------------------------------------------- perimeter journal


class PerimeterJournal:
    """Append-only `<run_root>/perimeter.jsonl` (access-model ss6) with its own `access_seq`,
    not the engine index: a denial is not an engine input and replay must not see policy.
    Denials are synced before they are answered; a storage failure still denies."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._seq = self._recover_seq(path)
        #: a write that failed mid-line left a torn fragment; the next write starts a new line
        self._dirty = False
        #: no directory fsync has made the name durable yet. Set at open when the file exists,
        #: by an unsynced create, and by a synced one whose directory fsync failed; cleared by
        #: the next successful directory fsync
        self._name_pending = path.exists()

    @staticmethod
    def _recover_seq(path: Path) -> int:
        """The last complete record's access_seq, so a resumed engine continues the series (a
        repeated audit key is a duplicate record). A torn tail is skipped, a missing file starts
        at 0, and an unreadable file raises `AccessError`."""
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return 0
        except OSError as exc:
            # an unreadable journal must not restart at 1: a repeated key is a forged identity
            raise AccessError(f"perimeter journal {path}: cannot recover seq: {exc}") from exc
        if raw and not raw.endswith(b"\n"):
            # heal a torn tail so the next append starts a fresh line
            try:
                with open(path, "ab") as handle:
                    handle.write(b"\n")
            except OSError:
                pass  # the next write() will report its own failure
        lines = raw.splitlines()
        for line in reversed(lines):
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
                continue  # the torn tail of a crashed writer
            if not isinstance(record, dict):
                continue  # valid JSON, but no record: ss6 reads records only
            seq = record.get("access_seq")
            # `true` is not a sequence number and the series starts at 1 (DL-151)
            if is_wire_int(seq) and seq > 0:
                return seq
        return 0

    def write(self, rec: str, *, sync: bool, **fields: Any) -> bool:
        """True when the record landed (and, for sync, reached the disk). Reload is gated on this
        answer (ss7); denial callers ignore it."""
        self._seq += 1
        record = {
            "rec": rec,
            "access_seq": self._seq,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **fields,
        }
        line = json.dumps(record, sort_keys=True) + "\n"
        try:
            fd, created = self._open_append()
            if created:
                self._name_pending = True  # set before any write can fail
            try:
                payload = line.encode("utf-8")
                if self._dirty:
                    payload = b"\n" + payload  # seal the torn fragment first
                view = memoryview(payload)
                while view:  # a short write must not pass the receipt gate
                    wrote = os.write(fd, view)
                    if wrote <= 0:
                        raise OSError("zero-byte write")
                    self._dirty = True  # bytes are out; a failure now tears the line
                    view = view[wrote:]
                self._dirty = False  # the line is whole even if the fsync below fails
                if sync:
                    os.fsync(fd)
            finally:
                os.close(fd)
            if sync and self._name_pending:
                # without a directory fsync the name can vanish on power loss and access_seq
                # would restart (DL-137's one spelling; DL-151); the first synced append after
                # an unsynced create pays it
                fsync_dir(self.path.parent)
                self._name_pending = False
        except OSError:
            return False  # ss6: a storage failure still denies; the decision stands
        return True

    def _open_append(self) -> tuple[int, bool]:
        """(fd, created). O_EXCL tells a create without a stat; only a created journal owes its
        parent an fsync. Mode 0600 from birth, since the armed run root is group-traversable
        (ss8)."""
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL
        try:
            return os.open(self.path, flags, 0o600), True
        except FileExistsError:
            return os.open(self.path, os.O_WRONLY | os.O_APPEND, 0o600), False


# ------------------------------------------------------------ the perimeter


@dataclass
class AccessControl:
    """The armed perimeter: the map path, the current policy snapshot and the receipt journal.
    `ControlServer` holds one, or None for the owner-only model. Reload (ss7) swaps `policy` for
    a validated snapshot and keeps the old one on any failure."""

    map_path: Path
    policy: Policy
    journal: PerimeterJournal
    #: live subscribe streams, writer -> (principal, handler task), so reload closes the streams
    #: that lost read and wakes the handler parked on queue.get() (ss7)
    streams: dict[Any, tuple[Principal, Any]] = field(default_factory=dict)

    @classmethod
    def arm(cls, map_path: Path, run_root: Path) -> AccessControl:
        """Load generation 1 and open the journal, or raise AccessError (ss4)."""
        policy = load_policy(map_path, generation=1)
        journal = PerimeterJournal(run_root / "perimeter.jsonl")
        control = cls(map_path=map_path, policy=policy, journal=journal)
        if not journal.write(
            "policy_loaded",
            sync=True,
            generation=policy.generation,
            digest=policy.digest,
            bindings=len(policy.bindings),
        ):
            # ss7: a policy change that cannot be receipted does not happen
            raise AccessError(f"cannot sync the arming receipt to {journal.path}")
        if policy.socket_gid is not None:
            # access-model ss8: grant execute-only traversal on the 0700 run root to the socket
            # group. The root fenced its children (logs/ and runs/ are born 0755), so every
            # direct child is first tightened to owner-only. Log visibility for a group is an
            # operator grant (ss9), never the perimeter's. The loader resolved the gid (DL-152).
            try:
                for child in run_root.iterdir():
                    os.chmod(child, 0o700 if child.is_dir() else 0o600)
                os.chown(run_root, -1, policy.socket_gid)
                os.chmod(run_root, 0o710)
            except OSError as exc:
                raise AccessError(
                    f"cannot open the run root to group {policy.socket_group!r}: {exc}"
                ) from exc
        return control

    def decide(self, principal: Principal, cmd: object, verb: object) -> tuple[bool, str]:
        """One authorization decision under one policy snapshot (ss5): (allowed, refusal prose).
        Privileged verbs and denials write a receipt; denial receipts are synced."""
        policy = self.policy  # one snapshot for the whole decision
        required = required_tier(cmd)
        granted = policy.resolve(principal)
        # the receipt carries a bounded label, never request data (ss6)
        action = cmd[:64] if isinstance(cmd, str) else "<non-string-cmd>"
        if isinstance(verb, str):
            action = f"{action}:{verb[:64]}"
        if required is None or granted is None or granted < required:
            self.journal.write(
                "access_denied",
                sync=True,
                realm=principal.realm,
                principal=principal.name,
                action=action,
                required_tier=required.name.lower() if required is not None else None,
                granted_tier=granted.name.lower() if granted is not None else None,
                policy_generation=policy.generation,
                policy_digest=policy.digest,
            )
            need = required.name.lower() if required is not None else "no listed"
            have = granted.name.lower() if granted is not None else "no"
            return False, (f"{principal.spelling} holds {have} tier; {action} needs {need} tier")
        if required >= Tier.OPS:
            self.journal.write(
                "privileged_admitted",
                sync=False,
                realm=principal.realm,
                principal=principal.name,
                action=action,
                required_tier=required.name.lower(),
                granted_tier=granted.name.lower(),
                policy_generation=policy.generation,
                policy_digest=policy.digest,
            )
        return True, ""

    def reload(self) -> None:
        """SIGHUP handler body (ss7): validate the candidate, install it atomically and revoke
        the live subscribe streams that lost read; on failure keep the old policy. Never
        raises."""
        try:
            fresh = load_policy(self.map_path, generation=self.policy.generation + 1)
        except AccessError as exc:
            self.journal.write(
                "policy_reload_failed",
                sync=True,
                generation=self.policy.generation,
                error=str(exc),
            )
            return
        if (fresh.socket_group, fresh.socket_gid) != (
            self.policy.socket_group,
            self.policy.socket_gid,
        ):
            # ss7: the group and modes are applied at arming, so a reload naming another group
            # is refused whole. The gid is part of the group (DL-152): a re-numbered group
            # would leave a policy naming a gid nothing was chowned to
            self.journal.write(
                "policy_reload_failed",
                sync=True,
                generation=self.policy.generation,
                error="socket_group is fixed at arming, name and gid alike;"
                " restart the engine to change it",
            )
            return
        if not self.journal.write(
            "policy_loaded",
            sync=True,
            generation=fresh.generation,
            digest=fresh.digest,
            bindings=len(fresh.bindings),
        ):
            # ss7: install is receipt-gated; the old snapshot stays active
            self.journal.write(
                "policy_reload_failed",
                sync=True,
                generation=self.policy.generation,
                # the policy_loaded line may have landed before its fsync failed
                orphaned_generation=fresh.generation,
                error="cannot sync the policy_loaded receipt",
            )
            return
        self.policy = fresh
        for writer, (principal, task) in list(self.streams.items()):
            granted = fresh.resolve(principal)
            if granted is None:  # lost read: close, with a receipt
                self.journal.write(
                    "stream_revoked",
                    sync=True,
                    realm=principal.realm,
                    principal=principal.name,
                    action="subscribe",
                    required_tier="read",
                    granted_tier=None,
                    policy_generation=fresh.generation,
                    policy_digest=fresh.digest,
                )
                self.streams.pop(writer, None)
                try:
                    writer.close()
                except Exception:  # noqa: BLE001 -- a dead transport is already revoked
                    pass
                if task is not None:
                    # the handler is parked on queue.get(); only this wakes it
                    task.cancel()
