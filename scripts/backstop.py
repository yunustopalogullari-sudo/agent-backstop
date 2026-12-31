#!/usr/bin/env python3
"""agent-backstop: four mechanical checks for work done by AI coding agents.

  snapshot / list / diff / restore   undo what a shell command did to the files
  hook pre-bash / hook stop          the Claude Code hooks
  scan                               placeholders and sample data left in files
  presend                            is this the right file, and does it open?

Python 3.9+, standard library only, no network access.
Exit codes: 0 ok, 1 usage error, 2 a check failed.
"""
import argparse
import datetime
import fnmatch
import glob
import hashlib
import html
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import zipfile
import zlib

VERSION = "0.1.0"
REF_PREFIX = "refs/backstop/"
ID_RE = re.compile(r"^\d{8}T\d{6}Z-\d+$")
KEEP = 100
COPY_DIR = ".backstop"
CONFIG_NAME = ".backstop.json"
IGNORE_NAME = ".backstopignore"
DERIVED_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", COPY_DIR}
DEFAULTS = {
    "verify": None,           # command the stop hook runs; no command = no stop check
    "timeout": 120,           # seconds for the verify command
    "max_blocks": 2,          # how often in a row the stop hook may block
    "snapshot_seconds": 3,    # time budget of the pre-bash hook
    "max_files": 50000,       # the pre-bash hook gives up above this many files
    "max_file_mb": 50,        # larger untracked files are left out of snapshots
}


class BackstopError(Exception):
    """A problem worth telling the user about, in one sentence."""


class UsageError(BackstopError):
    pass


class BudgetExceeded(BackstopError):
    pass


class Deadline:
    def __init__(self, seconds):
        self.seconds = seconds
        self.end = None if seconds is None else time.monotonic() + seconds

    def left(self):
        if self.end is None:
            return None
        left = self.end - time.monotonic()
        if left <= 0:
            raise BudgetExceeded("took longer than %g s" % self.seconds)
        return left


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def load_config(start, top):
    """Nearest .backstop.json from `start` up to `top`. Returns (config, folder)."""
    config, folder = dict(DEFAULTS), None
    here = start
    while True:
        path = os.path.join(here, CONFIG_NAME)
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError) as exc:
                raise BackstopError("%s cannot be read: %s" % (path, exc))
            if not isinstance(data, dict):
                raise BackstopError("%s must contain a JSON object" % path)
            for key, default in DEFAULTS.items():
                if key not in data:
                    continue
                value = data[key]
                if default is not None and (isinstance(value, bool)
                                            or not isinstance(value, (int, float)) or value < 0):
                    raise BackstopError("%s: \"%s\" must be a number" % (path, key))
                config[key] = value
            folder = here
            break
        parent = os.path.dirname(here)
        if here == top or parent == here:
            break
        here = parent
    return config, folder


# --------------------------------------------------------------------------
# Git snapshots
# --------------------------------------------------------------------------

GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_PREFIX",
                "GIT_NAMESPACE", "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS",
                "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS", "GIT_EXTERNAL_DIFF")
# No repository hooks, no background monitor, no split index: a snapshot must
# not trigger anything and must not write next to the user's own index. Without
# core.sparseCheckout=false, git would refuse files outside the sparse area.
GIT_BASE = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
            "-c", "core.splitIndex=false", "-c", "core.safecrlf=false",
            "-c", "core.sparseCheckout=false",
            "-c", "advice.addEmbeddedRepo=false", "-c", "core.quotePath=false"]


def git_env(extra=None):
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_DROP}
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
                "GIT_AUTHOR_NAME": "agent-backstop", "GIT_AUTHOR_EMAIL": "backstop@localhost",
                "GIT_COMMITTER_NAME": "agent-backstop",
                "GIT_COMMITTER_EMAIL": "backstop@localhost"})
    env.update(extra or {})
    return env


def run_git(args, cwd, env=None, stdin=None, deadline=None, check=True):
    deadline = deadline or Deadline(None)
    try:
        proc = subprocess.run(GIT_BASE + args, cwd=cwd, env=env or git_env(),
                              input=stdin if stdin is not None else b"",
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=deadline.left())
    except subprocess.TimeoutExpired:
        raise BudgetExceeded("took longer than %g s" % deadline.seconds)
    except FileNotFoundError:
        raise BackstopError("git is not installed, or the folder no longer exists")
    if check and proc.returncode != 0:
        lines = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise BackstopError("git %s failed: %s" % (args[0], lines[0] if lines else "no message"))
    return proc


def split_z(data):
    return [os.fsdecode(p) for p in data.split(b"\0") if p]


def join_z(paths):
    return b"".join(os.fsencode(p) + b"\0" for p in paths)


def snapshot_key(ident):
    stamp, number = ident.rsplit("-", 1)
    return stamp, int(number)


def new_id_stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def id_time(ident):
    parsed = datetime.datetime.strptime(ident.split("-")[0], "%Y%m%dT%H%M%SZ")
    return parsed.replace(tzinfo=datetime.timezone.utc)


class Repo:
    """A git working tree. Nothing here writes to the user's index or branches."""

    def __init__(self, cwd, deadline=None):
        proc = run_git(["rev-parse", "--show-toplevel", "--absolute-git-dir", "--git-common-dir",
                        "--git-path", "index", "--git-path", "objects"],
                       cwd, deadline=deadline)
        lines = [os.fsdecode(x) for x in proc.stdout.split(b"\n")]
        if len(lines) < 5 or not lines[0]:
            raise BackstopError("this git repository has no working tree")
        self.top = lines[0]
        self.git_dir = os.path.realpath(lines[1])
        common, index, objects = (os.path.normpath(os.path.join(cwd, p)) for p in lines[2:5])
        self.index, self.objects = index, objects
        same = self.git_dir == os.path.realpath(common)
        # The id survives a move of the folder, unlike its path.
        self.worktree = "main" if same else os.path.basename(self.git_dir)

    def snapshots(self, deadline=None, all_worktrees=False):
        fmt = "%1f".join(["%(refname)", "%(objectname)", "%(tree)", "%(parent)",
                          "%(contents:subject)", "%(contents:body)"]) + "%1e"
        out = run_git(["for-each-ref", "--format=" + fmt, REF_PREFIX], self.top,
                      deadline=deadline).stdout.decode("utf-8", "replace")
        found = []
        for record in out.split("\x1e"):
            fields = record.lstrip("\n").split("\x1f")
            if len(fields) != 6:
                continue
            ident = fields[0][len(REF_PREFIX):]
            if not ID_RE.match(ident):
                continue
            tree_owner = re.search(r"^Worktree: (.*)$", fields[5], re.M)
            found.append({"id": ident, "commit": fields[1], "tree": fields[2],
                          "head": fields[3].split(" ")[0] if fields[3] else "",
                          "reason": fields[4],
                          "worktree": tree_owner.group(1) if tree_owner else "main"})
        found.sort(key=lambda s: snapshot_key(s["id"]))
        if not all_worktrees:
            found = [s for s in found if s["worktree"] == self.worktree]
        return found


class TreeWriter:
    """Writes the current files as a git tree through a temporary index.

    With scratch=True new objects go to a temporary folder as well, so that
    `list`, `diff`, `restore --dry-run` and the stop check leave no trace.
    """

    def __init__(self, repo, deadline=None, scratch=False, max_files=None, max_file_mb=50,
                 force=()):
        self.repo = repo
        self.deadline = deadline or Deadline(None)
        self.scratch = scratch
        self.max_files = max_files
        self.max_bytes = max_file_mb * 1024 * 1024
        self.force = list(force)
        self.warnings = []
        self.files = 0
        self.tree = None

    def __enter__(self):
        self.tmp = tempfile.mkdtemp(prefix="backstop-")
        try:
            self._build()
        except BaseException:
            shutil.rmtree(self.tmp, ignore_errors=True)
            raise
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, args, **kwargs):
        return run_git(args, self.repo.top, env=self.env, deadline=self.deadline, **kwargs)

    def _build(self):
        index = os.path.join(self.tmp, "index")
        if os.path.exists(self.repo.index):
            # copy2 keeps the modification time. Git needs it to notice files
            # changed in the same instant the index was written.
            shutil.copy2(self.repo.index, index)
        extra = {"GIT_INDEX_FILE": index}
        if self.scratch:
            objects = os.path.join(self.tmp, "objects")
            os.mkdir(objects)
            real = self.repo.objects
            if ":" in real or real.startswith('"'):
                real = '"%s"' % real.replace("\\", "\\\\").replace('"', '\\"')
            extra["GIT_OBJECT_DIRECTORY"] = objects
            extra["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = real
        self.env = git_env(extra)

        tracked = split_z(self.git(["ls-files", "-v", "-z"]).stdout)
        untracked = split_z(self.git(["ls-files", "-o", "--exclude-standard", "-z"]).stdout)
        self.files = len(tracked) + len(untracked)
        if self.max_files is not None and self.files > self.max_files:
            raise BudgetExceeded("%d files, more than the limit of %d"
                                 % (self.files, self.max_files))

        # Files marked assume-unchanged or skip-worktree would be passed over
        # silently although they may hold local edits.
        hidden = [e[2:] for e in tracked if (e[0].islower() or e[0] == "S")
                  and os.path.lexists(os.path.join(self.repo.top, e[2:]))]
        if hidden:
            for flag in ("--no-assume-unchanged", "--no-skip-worktree"):
                self.git(["update-index", flag, "-z", "--stdin"], stdin=join_z(hidden))

        excluded = []
        for path in untracked:
            if path.endswith("/"):
                excluded.append(path.rstrip("/"))
                self.warnings.append("nested git repository not included: " + path)
                continue
            try:
                size = os.lstat(os.path.join(self.repo.top, path)).st_size
            except OSError:
                continue
            if size > self.max_bytes and path not in self.force:
                excluded.append(path)
                self.warnings.append("larger than %d MB, not included: %s"
                                     % (self.max_bytes // 1048576, path))
        specs = [":/"] + [":(top,exclude,literal)" + p for p in excluded]
        proc = self.git(["add", "-A", "--ignore-errors", "--pathspec-from-file=-",
                         "--pathspec-file-nul"], stdin=join_z(specs), check=False)
        if proc.returncode != 0:
            errors = [x for x in proc.stderr.decode("utf-8", "replace").splitlines()
                      if x.startswith(("error:", "fatal:"))]
            if any(x.startswith("fatal:") for x in errors) and not any(
                    "adding files failed" in x for x in errors):
                raise BackstopError("git add failed: " + errors[0])
            self.warnings += ["not included: " + x.split(":", 1)[1].strip()
                              for x in errors[:5]] or ["git add reported a problem"]
        self.files -= len(excluded)
        if self.force:
            self.git(["update-index", "--add", "-z", "--stdin"], stdin=join_z(self.force))
        self.tree = self.git(["write-tree"]).stdout.decode().strip()

    def changes(self, old_tree):
        """[(status, path, old_mode, new_mode)] from old_tree to the current files."""
        out = self.git(["diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev",
                        old_tree, self.tree]).stdout
        parts = split_z(out)
        result = []
        for meta, path in zip(parts[0::2], parts[1::2]):
            old_mode, new_mode, _, _, status = meta.lstrip(":").split(" ")
            result.append((status[0], path, old_mode, new_mode))
        return result


def redact(text):
    """Reasons are stored in the repository; do not store obvious credentials."""
    text = re.sub(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{8,}", r"\1 ***", text)
    text = re.sub(r"(?i)([\w-]*(?:password|passwd|secret|token|api[_-]?key)[\w-]*\s*[=:]\s*)"
                  r"(\"[^\"]*\"|'[^']*'|[^\s\"']+)", r"\1***", text)
    text = re.sub(r"(://[^/\s:@]+:)[^@\s/]+@", r"\1***@", text)
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text[:117] + "..." if len(text) > 120 else text


def git_snapshot(repo, reason, deadline=None, max_files=None, max_file_mb=50, force=(),
                 protect=()):
    with TreeWriter(repo, deadline, max_files=max_files, max_file_mb=max_file_mb,
                    force=force) as writer:
        existing = repo.snapshots(deadline, all_worktrees=True)
        mine = [s for s in existing if s["worktree"] == repo.worktree]
        info = {"tree": writer.tree, "files": writer.files, "warnings": writer.warnings}
        if mine and mine[-1]["tree"] == writer.tree:
            info.update(id=mine[-1]["id"], created=False, reason=mine[-1]["reason"])
            return info
        head = run_git(["rev-parse", "-q", "--verify", "HEAD^{commit}"], repo.top,
                       deadline=deadline, check=False).stdout.decode().strip()
        reason = redact(reason or "") or "manual"
        message = "%s\n\nWorktree: %s\n" % (reason, repo.worktree)
        args = ["commit-tree", writer.tree] + (["-p", head] if head else [])
        commit = run_git(args, repo.top, stdin=os.fsencode(message),
                         deadline=deadline).stdout.decode().strip()
        stamp = new_id_stamp()
        taken = [snapshot_key(s["id"])[1] for s in existing if s["id"].startswith(stamp)]
        number = max(taken or [0]) + 1
        for attempt in range(number, number + 20):
            ident = "%s-%d" % (stamp, attempt)
            # The empty old value makes git refuse if another process was first.
            done = run_git(["update-ref", REF_PREFIX + ident, commit, ""], repo.top,
                           deadline=deadline, check=False)
            if done.returncode == 0:
                break
        else:
            raise BackstopError("the snapshot reference could not be written")
        info.update(id=ident, created=True, reason=reason)
        total = len(existing) + 1
        old = [s["id"] for s in existing if s["id"] not in protect][:max(0, total - KEEP)]
        if old:
            lines = "".join("delete %s%s\n" % (REF_PREFIX, i) for i in old)
            run_git(["update-ref", "--stdin"], repo.top, stdin=lines.encode(), check=False)
        return info


# --------------------------------------------------------------------------
# Snapshots outside git: plain copies in .backstop/<id>/
# --------------------------------------------------------------------------

def file_digest(path):
    if os.path.islink(path):
        return "link:" + os.readlink(path)
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class CopyStore:
    def __init__(self, cwd):
        here = os.path.realpath(cwd)
        self.top = here
        while os.path.dirname(here) != here:
            if os.path.isdir(os.path.join(here, COPY_DIR)):
                self.top = here
                break
            here = os.path.dirname(here)
        self.store = os.path.join(self.top, COPY_DIR)

    def snapshots(self):
        found = []
        try:
            names = os.listdir(self.store)
        except OSError:
            return []
        for name in names:
            if not ID_RE.match(name):
                continue
            try:
                with open(os.path.join(self.store, name, "manifest.json"),
                          encoding="utf-8") as fh:
                    data = json.load(fh)
                data["files"].items()
            except (OSError, ValueError, KeyError, AttributeError):
                continue
            data["id"] = name
            found.append(data)
        return sorted(found, key=lambda s: snapshot_key(s["id"]))

    def expand(self, paths, deadline, warnings):
        """Existing files below top named by `paths`, folders walked."""
        result = []
        for path in paths:
            path = real_parent(path)
            rel = relative_to(path, self.top)
            if rel is None:
                warnings.append("outside this folder, not copied: " + path)
                continue
            if rel.split(os.sep)[0] == COPY_DIR or not os.path.lexists(path):
                continue
            if os.path.isdir(path) and not os.path.islink(path):
                if os.path.basename(path) in DERIVED_DIRS:
                    warnings.append("not copied: " + rel)
                    continue
                for base, dirs, files in os.walk(path):
                    deadline.left()
                    dirs[:] = [d for d in dirs if d not in DERIVED_DIRS]
                    result += [os.path.join(base, f) for f in files]
                    result += [os.path.join(base, d) for d in dirs
                               if os.path.islink(os.path.join(base, d))]
            else:
                result.append(path)
        return sorted(set(result))

    def snapshot(self, paths, reason, deadline=None, max_file_mb=50, max_files=None):
        deadline = deadline or Deadline(None)
        warnings, manifest = [], {}
        files = self.expand(paths, deadline, warnings)
        if max_files is not None and len(files) > max_files:
            raise BudgetExceeded("%d files, more than the limit of %d" % (len(files), max_files))
        wanted = []
        for path in files:
            rel = os.path.relpath(path, self.top)
            info = os.lstat(path)
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                continue
            if info.st_size > max_file_mb * 1048576:
                warnings.append("larger than %d MB, not copied: %s" % (max_file_mb, rel))
                continue
            wanted.append((path, rel))
        if not wanted:
            return {"id": None, "created": False, "files": 0, "warnings": warnings}
        for path, rel in wanted:
            deadline.left()
            manifest[rel] = file_digest(path)
        existing = self.snapshots()
        if existing and existing[-1]["files"] == manifest:
            return {"id": existing[-1]["id"], "created": False, "files": len(manifest),
                    "reason": existing[-1].get("reason", ""), "warnings": warnings}
        os.makedirs(self.store, exist_ok=True)
        ignore = os.path.join(self.store, ".gitignore")
        if not os.path.exists(ignore):
            with open(ignore, "w", encoding="utf-8") as fh:
                fh.write("*\n")
        work = tempfile.mkdtemp(prefix="partial-", dir=self.store)
        try:
            for path, rel in wanted:
                deadline.left()
                target = os.path.join(work, "files", rel)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(path, target, follow_symlinks=False)
            reason = redact(reason or "") or "manual"
            with open(os.path.join(work, "manifest.json"), "w", encoding="utf-8") as fh:
                json.dump({"reason": reason, "files": manifest}, fh, indent=1)
            stamp = new_id_stamp()
            taken = [snapshot_key(s["id"])[1] for s in existing if s["id"].startswith(stamp)]
            number = max(taken or [0]) + 1
            while os.path.lexists(os.path.join(self.store, "%s-%d" % (stamp, number))):
                number += 1
            ident = "%s-%d" % (stamp, number)
            os.rename(work, os.path.join(self.store, ident))
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
        for old in self.snapshots()[:-KEEP]:
            shutil.rmtree(os.path.join(self.store, old["id"]), ignore_errors=True)
        return {"id": ident, "created": True, "files": len(manifest), "reason": reason,
                "warnings": warnings}

    def changes(self, snap):
        result = []
        for rel, digest in sorted(snap["files"].items()):
            path = os.path.join(self.top, rel)
            if not os.path.lexists(path):
                result.append(("D", rel))
            elif os.path.isdir(path) and not os.path.islink(path):
                result.append(("T", rel))
            elif file_digest(path) != digest:
                result.append(("M", rel))
        return result


# --------------------------------------------------------------------------
# Path helpers
# --------------------------------------------------------------------------

def real_parent(path):
    """Absolute path with symlinks resolved in the folders but not in the name."""
    path = os.path.abspath(path)
    parent, name = os.path.split(path)
    return os.path.join(os.path.realpath(parent), name) if name else path


def relative_to(path, top):
    """Path relative to top, '.' for top itself, None when outside."""
    if path == top:
        return "."
    prefix = top.rstrip(os.sep) + os.sep
    return path[len(prefix):] if path.startswith(prefix) else None


def nfc(text):
    return unicodedata.normalize("NFC", text)


def path_filter(paths, top):
    """Turn PATH arguments into (label, matcher) pairs."""
    top = os.path.realpath(top)
    result = []
    for path in paths:
        rel = relative_to(real_parent(path), top)
        if rel is None and os.path.realpath(path) == top:
            rel = "."
        if rel is None:
            raise UsageError("outside the project: " + path)
        rel = nfc(rel)
        if rel == ".":
            result.append((path, lambda p: True))
        else:
            result.append((path, lambda p, r=rel: nfc(p) == r or nfc(p).startswith(r + "/")))
    return result


def open_store(cwd, deadline=None):
    """Repo inside a git working tree, CopyStore anywhere else."""
    here = os.path.realpath(cwd)
    while True:
        if os.path.lexists(os.path.join(here, ".git")):
            return Repo(cwd, deadline)
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    probe = run_git(["rev-parse", "--is-inside-git-dir"], cwd, deadline=deadline, check=False)
    if probe.returncode == 0:
        return Repo(cwd, deadline)
    return CopyStore(cwd)


# --------------------------------------------------------------------------
# snapshot / list / diff / restore commands
# --------------------------------------------------------------------------

def emit(args, data, text):
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    elif text:
        print(text)


def cmd_snapshot(args):
    store = open_store(os.getcwd())
    config, _ = load_config(os.path.realpath(os.getcwd()), os.path.realpath(store.top))
    if isinstance(store, Repo):
        if args.paths:
            raise UsageError("--paths is for folders outside git; here the whole tree is recorded")
        info = git_snapshot(store, args.reason, max_file_mb=config["max_file_mb"])
    else:
        if not args.paths:
            raise UsageError("not a git repository: name the files to copy with --paths")
        info = store.snapshot(args.paths, args.reason, max_file_mb=config["max_file_mb"])
    lines = []
    if info["created"]:
        lines.append("snapshot %s  (%d files)" % (info["id"], info["files"]))
    elif info["id"]:
        lines.append("unchanged since snapshot %s, nothing new recorded" % info["id"])
    else:
        lines.append("no snapshot: none of the named files could be copied")
    lines += ["  note: " + w for w in info["warnings"]]
    emit(args, info, "\n".join(lines))
    return 0 if info["id"] else 2


def find_snapshot(snaps, ident):
    if ident == "latest" and snaps:
        return snaps[-1]
    hits = [s for s in snaps if s["id"] == ident]
    if not hits and len(ident) >= 4:
        hits = [s for s in snaps if s["id"].startswith(ident)]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise UsageError("%s matches %d snapshots, give the full id" % (ident, len(hits)))
    raise UsageError("no snapshot %s (see: backstop.py list)" % ident)


def cmd_list(args):
    store = open_store(os.getcwd())
    rows, others = [], 0
    if isinstance(store, Repo):
        every = store.snapshots(all_worktrees=True)
        snaps = every if args.all else [s for s in every if s["worktree"] == store.worktree]
        others = len(every) - len(snaps)
        shown = snaps[::-1][:args.limit]
        if shown:
            with TreeWriter(store, scratch=True) as writer:
                for snap in shown:
                    rows.append(dict(snap, differs=len(writer.changes(snap["tree"]))))
    else:
        snaps = store.snapshots()
        for snap in snaps[::-1][:args.limit]:
            rows.append({"id": snap["id"], "reason": snap.get("reason", ""),
                         "differs": len(store.changes(snap))})
    for row in rows:
        row["time"] = id_time(row["id"]).isoformat()
    if not rows:
        text = "no snapshots here yet"
    else:
        width = max(len(r["id"]) for r in rows)
        lines = ["%-*s  %-16s  %7s  %s" % (width, "ID", "LOCAL TIME", "DIFFERS", "REASON")]
        for row in rows:
            lines.append("%-*s  %-16s  %7d  %s" % (
                width, row["id"], id_time(row["id"]).astimezone().strftime("%Y-%m-%d %H:%M"),
                row["differs"], row["reason"]))
        if len(snaps) > len(rows):
            lines.append("%d older, show them with --limit" % (len(snaps) - len(rows)))
        text = "\n".join(lines)
    if others:
        text += "\n%d from other worktrees, show them with --all" % others
    emit(args, {"snapshots": rows, "other_worktrees": others}, text)
    return 0


STATUS_WORD = {"A": "created", "D": "deleted", "M": "changed", "T": "type changed"}


def cmd_diff(args):
    store = open_store(os.getcwd())
    filters = path_filter(args.paths, store.top)

    def wanted(path):
        return not filters or any(match(path) for _, match in filters)

    patch = ""
    if isinstance(store, Repo):
        snap = find_snapshot(store.snapshots(all_worktrees=True), args.id)
        with TreeWriter(store, scratch=True) as writer:
            changes = [(s, p) for s, p, _, _ in writer.changes(snap["tree"]) if wanted(p)]
            if args.patch and changes:
                specs = [":(top,literal)" + p for _, p in changes]
                patch = writer.git(["diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                                    "--no-color", snap["tree"], writer.tree, "--"]
                                   + (specs if filters else [])).stdout.decode("utf-8", "replace")
    else:
        if args.patch:
            raise UsageError("--patch needs a git repository")
        snap = find_snapshot(store.snapshots(), args.id)
        changes = [(s, p) for s, p in store.changes(snap) if wanted(p)]
    lines = ["%-12s  %s" % (STATUS_WORD.get(s, s), p) for s, p in changes]
    text = "since %s:\n%s" % (snap["id"], "\n".join(lines)) if lines else \
        "nothing changed since %s" % snap["id"]
    if patch:
        text += "\n\n" + patch.rstrip("\n")
    data = {"id": snap["id"], "changes": [{"status": STATUS_WORD.get(s, s), "path": p}
                                          for s, p in changes]}
    if args.patch:
        data["patch"] = patch
    emit(args, data, text)
    return 0


def blocked_by(top, rel, deleting):
    """Why `rel` cannot be written without destroying something else, or None."""
    parts = rel.split("/")
    for depth in range(1, len(parts)):
        parent = "/".join(parts[:depth])
        full = os.path.join(top, parent)
        if os.path.islink(full) or (os.path.lexists(full) and not os.path.isdir(full)):
            if parent not in deleting:
                return "%s is now a file or link" % parent
    full = os.path.join(top, rel)
    if os.path.isdir(full) and not os.path.islink(full):
        for base, dirs, files in os.walk(full):
            for name in files + [d for d in dirs if os.path.islink(os.path.join(base, d))]:
                if os.path.relpath(os.path.join(base, name), top) not in deleting:
                    return "it is now a folder with other files in it"
    return None


def remove_empty_parents(top, rel):
    parent = os.path.dirname(rel)
    while parent:
        try:
            os.rmdir(os.path.join(top, parent))
        except OSError:
            return
        parent = os.path.dirname(parent)


def restore_git(repo, args):
    snap = find_snapshot(repo.snapshots(all_worktrees=True), args.id)
    filters = path_filter(args.paths, repo.top)

    def wanted(path):
        return not filters or any(match(path) for _, match in filters)

    with TreeWriter(repo, scratch=True) as writer:
        changes = [c for c in writer.changes(snap["tree"]) if wanted(c[1])]
        in_snapshot = split_z(writer.git(["ls-tree", "-r", "-z", "--name-only",
                                          snap["tree"]]).stdout)
        now = set(split_z(writer.git(["ls-tree", "-r", "-z", "--name-only",
                                      writer.tree]).stdout))
    for label, match in filters:
        if not any(match(p) for p in in_snapshot) and not any(match(p) for p in now):
            raise UsageError("%s is neither in the snapshot nor in the project" % label)

    write = [p for s, p, old, _ in changes if s != "A" and old != "160000"]
    new = [p for s, p, _, mode in changes if s == "A" and mode != "160000"]
    delete = new if args.delete_new else []
    problems, ready = [], []
    for path in write:
        why = blocked_by(repo.top, path, set(delete))
        if why:
            problems.append({"path": path, "why": why})
        else:
            ready.append(path)
    plan = {"id": snap["id"], "restore": ready, "delete": delete,
            "left_alone": [] if args.delete_new else new, "not_restored": problems,
            "dry_run": bool(args.dry_run), "undo_id": None}
    head = run_git(["rev-parse", "-q", "--verify", "HEAD^{commit}"], repo.top,
                   check=False).stdout.decode().strip()
    if snap["head"] and head and snap["head"] != head:
        plan["head_then"] = snap["head"]
    if args.dry_run or not (ready or delete):
        return plan

    # First save the present state. Files that git ignores today, or that have
    # grown past the size limit, must be saved too if they will be overwritten.
    force = [p for p in ready if p not in now and os.path.lexists(os.path.join(repo.top, p))
             and not os.path.isdir(os.path.join(repo.top, p))]
    safety = git_snapshot(repo, "before restore of " + snap["id"], force=force,
                          protect=(snap["id"],))
    plan["undo_id"] = safety["id"]
    plan["recreated"] = [p for p in ready if not os.path.lexists(os.path.join(repo.top, p))]
    saved = set(split_z(run_git(["ls-tree", "-r", "-z", "--name-only", safety["tree"]],
                                repo.top).stdout))
    for path in list(ready) + list(delete):
        full = os.path.join(repo.top, path)
        if os.path.lexists(full) and not os.path.isdir(full) and path not in saved:
            raise BackstopError("stopped, nothing changed: the current version of %s "
                                "could not be saved first" % path)
    for path in delete:
        try:
            os.unlink(os.path.join(repo.top, path))
        except FileNotFoundError:
            pass
        remove_empty_parents(repo.top, path)
    if ready:
        tmp = tempfile.mkdtemp(prefix="backstop-")
        try:
            env = git_env({"GIT_INDEX_FILE": os.path.join(tmp, "index")})
            run_git(["read-tree", snap["tree"]], repo.top, env=env)
            run_git(["checkout-index", "-f", "-z", "--stdin"], repo.top, env=env,
                    stdin=join_z(ready))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    # Compare again instead of assuming that the write worked.
    with TreeWriter(repo, scratch=True, force=[
            p for p in ready if os.path.lexists(os.path.join(repo.top, p))]) as writer:
        still = {p for _, p, _, _ in writer.changes(snap["tree"])}
    for path in [p for p in ready + delete if p in still]:
        problems.append({"path": path, "why": "still differs after the restore"})
    return plan


def restore_copy(store, args):
    snap = find_snapshot(store.snapshots(), args.id)
    filters = path_filter(args.paths, store.top)
    for label, match in filters:
        if not any(match(p) for p in snap["files"]):
            raise UsageError("%s is not in the snapshot" % label)
    changes = [p for _, p in store.changes(snap)
               if not filters or any(match(p) for _, match in filters)]
    problems, ready = [], []
    for rel in changes:
        why = blocked_by(store.top, rel, set())
        if why or relative_to(os.path.normpath(os.path.join(store.top, rel)), store.top) is None:
            problems.append({"path": rel, "why": why or "outside the folder"})
        else:
            ready.append(rel)
    plan = {"id": snap["id"], "restore": ready, "delete": [], "left_alone": [],
            "not_restored": problems, "dry_run": bool(args.dry_run), "undo_id": None}
    if args.delete_new:
        plan["note"] = "outside git only named files are copied, so new files are not known"
    if args.dry_run or not ready:
        return plan
    present = [os.path.join(store.top, p) for p in ready
               if os.path.lexists(os.path.join(store.top, p))]
    source = os.path.join(store.store, snap["id"], "files")
    work = tempfile.mkdtemp(prefix="partial-", dir=store.store)
    try:
        # Read everything out of the snapshot before the safety copy prunes.
        for number, rel in enumerate(ready):
            shutil.copy2(os.path.join(source, rel), os.path.join(work, str(number)),
                         follow_symlinks=False)
        if present:
            safety = store.snapshot(present, "before restore of " + snap["id"],
                                    max_file_mb=1 << 20)
            if safety["files"] != len(present):
                raise BackstopError("stopped, nothing changed: the current files could not "
                                    "be saved first")
            plan["undo_id"] = safety["id"]
        for number, rel in enumerate(ready):
            target = os.path.join(store.top, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.replace(os.path.join(work, str(number)), target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    still = {p for _, p in store.changes(snap)}
    problems += [{"path": p, "why": "still differs after the restore"}
                 for p in ready if p in still]
    return plan


def cmd_restore(args):
    store = open_store(os.getcwd())
    plan = (restore_git if isinstance(store, Repo) else restore_copy)(store, args)
    dry = plan["dry_run"]
    lines = []

    def block(title, paths):
        if paths:
            lines.append("%s (%d):" % (title, len(paths)))
            lines.extend("  " + p for p in paths[:20])
            if len(paths) > 20:
                lines.append("  ... and %d more" % (len(paths) - 20))

    block("would restore" if dry else "restored", plan["restore"])
    block("would delete" if dry else "deleted", plan["delete"])
    block("new since the snapshot, left alone (--delete-new removes them)", plan["left_alone"])
    block("NOT restored", ["%s: %s" % (p["path"], p["why"]) for p in plan["not_restored"]])
    if not (plan["restore"] or plan["delete"] or plan["not_restored"]):
        lines.insert(0, "nothing to restore, the files match %s" % plan["id"])
    if plan.get("note"):
        lines.append("note: " + plan["note"])
    if plan.get("head_then"):
        lines.append("note: HEAD was %s then; commits and branches are not moved"
                     % plan["head_then"][:12])
    if dry:
        lines.append("dry run, nothing was changed")
    elif plan["undo_id"]:
        extra = " --delete-new" if plan.get("recreated") else ""
        lines.append("undo this restore: backstop.py restore %s%s" % (plan["undo_id"], extra))
    emit(args, plan, "\n".join(lines))
    return 2 if plan["not_restored"] else 0


# --------------------------------------------------------------------------
# Reading shell commands
#
# A small lexer, not a shell. It has two users with opposite needs: the
# read-only test must answer "no" whenever something is unclear, and the ask
# list must answer "yes" only when something is clear.
# --------------------------------------------------------------------------

VAR_OPEN, VAR_CLOSE = "\x00", "\x01"   # an expansion is stored as \0NAME\1
VAR_RE = re.compile("\x00([^\x01]*)\x01")


class Word:
    def __init__(self, text, tilde=False):
        self.text = text
        self.tilde = tilde

    def resolve(self, variables):
        return VAR_RE.sub(lambda m: variables.get(m.group(1), m.group(0)), self.text)


class Command:
    def __init__(self, pipe):
        self.words = []
        self.redirects = []     # (operator, Word)
        self.stdin_text = []    # here-documents and here-strings
        self.pipe = pipe


class ShellParser:
    def __init__(self, source):
        self.src = source
        self.commands = []
        self.unclear = False
        self.pipe = 0
        self.heredocs = []
        self.parse()

    def matching_paren(self, start):
        """Index of the ')' that closes a '(' whose content begins at start."""
        depth, i, src = 1, start, self.src
        while i < len(src):
            c = src[i]
            if c == "\\":
                i += 1
            elif c == "'":
                i = src.find("'", i + 1)
                if i < 0:
                    break
            elif c == '"':
                i += 1
                while i < len(src) and src[i] != '"':
                    i += 2 if src[i] == "\\" else 1
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    return i
            i += 1
        self.unclear = True
        return len(src)

    def nested(self, source):
        inner = ShellParser(source)
        self.unclear = self.unclear or inner.unclear
        for command in inner.commands:
            command.pipe = ("nested", len(self.commands), command.pipe)
            self.commands.append(command)

    def expansion(self, i):
        """Read an expansion at src[i] == '$' or '`'. Returns (stored text, next index)."""
        src = self.src
        if src[i] == "`":
            end = src.find("`", i + 1)
            if end < 0:
                self.unclear = True
                end = len(src)
            self.nested(src[i + 1:end])
            return VAR_OPEN + VAR_CLOSE, end + 1
        if src.startswith("$((", i):
            return VAR_OPEN + VAR_CLOSE, self.matching_paren(i + 2) + 1
        if src.startswith("$(", i):
            end = self.matching_paren(i + 2)
            self.nested(src[i + 2:end])
            return VAR_OPEN + VAR_CLOSE, end + 1
        if src.startswith("${", i):
            end = src.find("}", i)
            if end < 0:
                self.unclear = True
                return VAR_OPEN + VAR_CLOSE, len(src)
            name = src[i + 2:end]
            if "$(" in name or "`" in name:
                self.unclear = True
            return VAR_OPEN + (name if name.isidentifier() else "") + VAR_CLOSE, end + 1
        match = re.compile(r"\$([A-Za-z_]\w*|[0-9@*#?$!-])").match(src, i)
        if match:
            return VAR_OPEN + match.group(1) + VAR_CLOSE, match.end()
        return "$", i + 1

    def parse(self):
        src = self.src
        self.current = Command(self.pipe)
        self.buf, self.has_word, self.quoted, self.tilde = [], False, False, False
        self.pending = None
        i = 0
        while i < len(src):
            c = src[i]
            if c == "\\":
                if i + 1 < len(src) and src[i + 1] != "\n":
                    self.buf.append(src[i + 1])
                    self.has_word = self.quoted = True
                i += 2
            elif c == "'":
                end = src.find("'", i + 1)
                if end < 0:
                    self.unclear = True
                    end = len(src)
                self.buf.append(src[i + 1:end])
                self.has_word = self.quoted = True
                i = end + 1
            elif c == '"':
                self.has_word = self.quoted = True
                i += 1
                while i < len(src) and src[i] != '"':
                    if src[i] == "\\" and i + 1 < len(src) and src[i + 1] in '"\\$`\n':
                        self.buf.append("" if src[i + 1] == "\n" else src[i + 1])
                        i += 2
                    elif src[i] in "$`":
                        text, i = self.expansion(i)
                        self.buf.append(text)
                    else:
                        self.buf.append(src[i])
                        i += 1
                if i >= len(src):
                    self.unclear = True
                i += 1
            elif c in "$`":
                text, i = self.expansion(i)
                self.buf.append(text)
                self.has_word = True
            elif c == "#" and not self.has_word:
                end = src.find("\n", i)
                i = len(src) if end < 0 else end
            elif c in " \t\r":
                self.end_word()
                i += 1
            elif c == "\n":
                self.end_command()
                i = self.read_heredocs(i + 1)
            elif c in "<>" or src.startswith("&>", i):
                i = self.redirect(i)
            elif c in ";&|()":
                self.end_word()
                if c == "|" and not src.startswith("||", i):
                    self.end_command(same_pipe=True)
                    i += 2 if src.startswith("|&", i) else 1
                else:
                    if c == "(" and self.current.words:
                        self.unclear = True      # function definition, array, glob
                    self.end_command()
                    i += 2 if src[i:i + 2] in ("&&", "||", ";;") else 1
            else:
                if c == "~" and not self.has_word:
                    self.tilde = True
                self.buf.append(c)
                self.has_word = True
                i += 1
        self.end_command()
        if self.heredocs:
            self.unclear = True

    def redirect(self, i):
        src = self.src
        if self.has_word and not self.quoted and "".join(self.buf).isdigit():
            self.buf, self.has_word = [], False    # the 2 in 2>
        self.end_word()
        if src.startswith(("<(", ">("), i):
            end = self.matching_paren(i + 2)
            self.nested(src[i + 2:end])
            self.buf.append(VAR_OPEN + VAR_CLOSE)
            self.has_word = True
            return end + 1
        op = next(o for o in ("&>>", "&>", "<<<", "<<-", "<<", "<>", "<&", "<",
                              ">>", ">&", ">|", ">") if src.startswith(o, i))
        self.pending = op
        return i + len(op)

    def end_word(self):
        if not self.has_word:
            return
        word = Word("".join(self.buf), self.tilde)
        self.buf, self.has_word, self.quoted, self.tilde = [], False, False, False
        op, self.pending = self.pending, None
        if op is None:
            self.current.words.append(word)
        elif op in ("<<", "<<-"):
            self.heredocs.append((word.text, op == "<<-", self.current))
        elif op == "<<<":
            self.current.stdin_text.append(word.text)
        else:
            self.current.redirects.append((op, word))

    def end_command(self, same_pipe=False):
        self.end_word()
        if self.pending:
            self.unclear, self.pending = True, None
        if self.current.words or self.current.redirects:
            self.commands.append(self.current)
        if not same_pipe:
            self.pipe += 1
        self.current = Command(self.pipe)

    def read_heredocs(self, i):
        for mark, strip, command in self.heredocs:
            body = []
            while True:
                if i >= len(self.src):
                    self.unclear = True
                    break
                end = self.src.find("\n", i)
                end = len(self.src) if end < 0 else end
                line = self.src[i:end]
                i = end + 1
                if (line.lstrip("\t") if strip else line) == mark:
                    break
                body.append(line)
            command.stdin_text.append("\n".join(body))
        self.heredocs = []
        return i


KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "fi", "done",
            "time", "coproc"}
WRAPPERS = {  # wrapper -> options that take a value
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-U"}, "doas": {"-u"}, "env": {"-u", "-C", "-S"},
    "nohup": set(), "command": set(), "builtin": set(), "exec": {"-a"}, "nice": {"-n"},
    "ionice": {"-c", "-n"}, "stdbuf": {"-i", "-o", "-e"}, "caffeinate": {"-t"},
    "timeout": {"-s", "-k"}, "gtimeout": {"-s", "-k"}, "noglob": set(),
    "xargs": {"-n", "-I", "-P", "-L", "-d", "-s", "-E", "-a"},
}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
ASSIGN_RE = re.compile(r"^([A-Za-z_]\w*)=(.*)$", re.S)


class Simple:
    """One program call with wrappers removed."""

    def __init__(self, name, args, command, cwd, variables):
        self.name, self.args = name, args
        self.command, self.cwd, self.variables = command, cwd, dict(variables)

    def texts(self):
        return [a.resolve(self.variables) for a in self.args]


def flatten(source, cwd, variables=None, depth=0):
    """Returns ([Simple], unclear)."""
    parser = ShellParser(source)
    unclear = parser.unclear
    variables = dict(variables or {"HOME": os.path.expanduser("~")})
    variables.setdefault("PWD", cwd)
    if os.environ.get("TMPDIR"):
        variables.setdefault("TMPDIR", os.environ["TMPDIR"].rstrip("/"))
    result = []
    for command in parser.commands:
        words = list(command.words)
        while words and words[0].text in KEYWORDS:
            words.pop(0)
        assigned = {}
        while words and ASSIGN_RE.match(words[0].text):
            name, value = ASSIGN_RE.match(words.pop(0).resolve(variables)).groups()
            assigned[name] = value
        if not words:
            for name, value in assigned.items():
                if VAR_OPEN in value:
                    variables.pop(name, None)
                else:
                    variables[name] = value
            result.append(Simple("", [], command, cwd, variables))
            continue
        while len(words) > 1:
            name = os.path.basename(words[0].text)
            if name not in WRAPPERS or (name == "command" and words[1].text in ("-v", "-V")):
                break
            rest, valued = words[1:], WRAPPERS[name]
            while rest and rest[0].text.startswith("-") and len(rest[0].text) > 1:
                option = rest.pop(0).text
                if option == "--":
                    break
                if option in valued and rest:
                    rest.pop(0)
            if name in ("timeout", "gtimeout") and rest:
                rest.pop(0)
            while name in ("env", "sudo") and rest and ASSIGN_RE.match(rest[0].text):
                rest.pop(0)
            if not rest:
                break
            words = rest
        name, args = os.path.basename(words[0].resolve(variables)), words[1:]
        inner = None
        if name in SHELLS:
            for pos, word in enumerate(args):
                if re.match(r"^-[a-z]*c$", word.text):
                    inner = args[pos + 1].resolve(variables) if pos + 1 < len(args) else ""
                    break
                if not word.text.startswith("-"):
                    break
            if inner is None and command.stdin_text:
                inner = "\n".join(command.stdin_text)
        elif name == "eval":
            inner = " ".join(a.resolve(variables) for a in args)
        if inner is not None and depth < 4:
            inner = VAR_RE.sub(lambda m: "$" + (m.group(1) or "_"), inner)
            more, vague = flatten(inner, cwd, variables, depth + 1)
            result += more
            unclear = unclear or vague
            if command.redirects:
                result.append(Simple("", [], command, cwd, variables))
            continue
        result.append(Simple(name, args, command, cwd, variables))
        if name in ("cd", "pushd"):
            target = [a for a in args if not a.text.startswith("-")]
            if not args:
                cwd = variables.get("HOME", cwd)
            elif target and cwd is not None:
                text = expand_tilde(target[0], variables)
                cwd = None if VAR_OPEN in text else os.path.normpath(os.path.join(cwd, text))
            else:
                cwd = None
            if cwd:
                variables["PWD"] = cwd
            else:
                variables.pop("PWD", None)
    return result, unclear


def expand_tilde(word, variables):
    text = word.resolve(variables)
    if word.tilde and (text == "~" or text.startswith("~/")):
        return variables.get("HOME", "~") + text[1:]
    if word.tilde:
        return os.path.expanduser(text)
    return text


# --- read-only commands ---------------------------------------------------

READ_ONLY = set("""
ls cat head tail grep egrep fgrep rg wc pwd echo printf which type whereis whatis file stat du df
date whoami id uname hostname printenv ps pgrep lsof diff cmp cut tr column jq true false test [ [[
: sleep basename dirname realpath readlink md5 md5sum shasum sha1sum sha256sum strings nl tac rev
fold comm paste seq cd pushd popd dirs exit wait man nproc sw_vers uptime tput break continue return
""".split())
READ_ONLY_GIT = set("""
status log diff show rev-parse ls-files ls-tree ls-remote cat-file blame annotate describe shortlog
grep merge-base rev-list for-each-ref check-ignore check-attr count-objects show-ref name-rev
whatchanged cherry range-diff diff-tree diff-index diff-files var version help
""".split())


def git_subcommand(args):
    """Split `git` arguments into (folder from -C, subcommand, rest, plain)."""
    folder, plain, i = None, True, 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-C" and i + 1 < len(args):
            folder = args[i + 1]
            i += 2
        elif args[i] in ("-c", "--git-dir", "--work-tree", "--namespace"):
            plain = False
            i += 2
        else:
            if args[i] not in ("--no-pager", "-P", "--version", "--help", "--no-optional-locks"):
                plain = False
            i += 1
    if i >= len(args):
        return folder, "", [], plain
    return folder, args[i], args[i + 1:], plain


def simple_is_read_only(simple):
    for op, target in simple.command.redirects:
        if op.startswith("<") and op != "<>":
            continue
        text = target.text
        if text == "/dev/null" or (op == ">&" and re.match(r"^(\d+|-)$", text)):
            continue
        return False
    name, args = simple.name, simple.texts()
    if name in ("", "for", "in", "command", "set", "unset", "export"):
        return True
    if args in (["--version"], ["--help"], ["-V"]):
        return "/" not in simple.command.words[0].text
    if name in READ_ONLY:
        return not (name == "rg" and any(a.startswith("--pre") for a in args))
    if name == "sort":
        return not any(re.match(r"^(-[A-Za-z]*o|--output)", a) for a in args)
    if name == "uniq":
        return len([a for a in args if not a.startswith("-")]) <= 1
    if name == "tree":
        return "-o" not in args
    if name == "find":
        return not any(re.match(r"^-(delete|exec|execdir|ok|okdir|fprint0?|fprintf|fls)$", a)
                       for a in args)
    if name == "sed":
        scripts = [a for a in args if not a.startswith("-")]
        return "-n" in args and bool(scripts) and bool(re.match(r"^[\d,$;p ]+$", scripts[0])) \
            and all(a in ("-n", "-E", "-r") for a in args if a.startswith("-"))
    if name == "git":
        _, sub, rest, plain = git_subcommand(args)
        if not plain or any(a.startswith(("--output", "--ext-diff", "--textconv", "-O",
                                          "--open-files")) for a in rest):
            return False
        if sub in READ_ONLY_GIT or not sub:
            return True
        if sub == "branch":
            return all(a in ("-a", "-r", "-v", "-vv", "--list", "--show-current", "--all",
                             "--remotes") for a in rest)
        if sub == "tag":
            return not rest or rest[0] in ("-l", "--list")
        if sub == "remote":
            return not rest or rest[0] in ("-v", "show", "get-url")
        if sub == "stash":
            return bool(rest) and rest[0] in ("list", "show")
        if sub == "worktree":
            return bool(rest) and rest[0] == "list"
        if sub == "reflog":
            return not rest or rest[0] == "show"
        if sub == "config":
            return bool(rest) and rest[0] in ("--get", "--get-all", "--list", "-l", "get", "list")
    return False


def is_read_only(simples, unclear):
    return not unclear and all(simple_is_read_only(s) for s in simples)


# --- commands to ask about ------------------------------------------------

DB_CLIENTS = {"psql", "mysql", "mariadb", "sqlite3", "sqlite", "sqlcmd", "duckdb",
              "clickhouse-client", "cockroach", "sqlplus", "bq"}
SQL_RE = re.compile(r"\b(?:DROP\s+(?:DATABASE|TABLE|SCHEMA)|TRUNCATE(?:\s+TABLE)?\s+[\w\"`\[])",
                    re.I)
DEVICE_RE = re.compile(r"^/dev/(?:r?disk|sd|hd|vd|xvd|nvme|mmcblk|mapper/|md)")


def temp_folders():
    folders = {"/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp",
               os.path.realpath(tempfile.gettempdir())}
    if os.environ.get("TMPDIR"):
        folders.add(os.path.realpath(os.environ["TMPDIR"]))
    return folders


def outside_reason(word, simple, root, git_dir):
    """Why deleting `word` recursively reaches beyond a snapshot, or None."""
    text = expand_tilde(word, simple.variables)
    shown = VAR_RE.sub(lambda m: "$" + (m.group(1) or "(...)"), text)
    if VAR_OPEN in text:
        if re.match("^\x00[^\x01]*\x01/(\\*|\\.\\*)?$", text):
            return "%s is the whole disk if the variable is empty" % shown
        return None
    if not text:
        return None
    if not text.startswith("/") and simple.cwd is None:
        return None
    full = os.path.normpath(os.path.join(simple.cwd or "/", text))
    parts = full.split("/")
    pattern = None
    for pos, part in enumerate(parts):
        if re.search(r"[*?\[]", part):
            pattern = part
            full = "/".join(parts[:pos]) or "/"
            break
    full = real_parent(full) if full != "/" else "/"
    if full == root or os.path.realpath(full) == root:
        if pattern is None:
            return "%s is the whole project, including its git history and snapshots" % shown
        if pattern.startswith(".") and fnmatch.fnmatch(".git", pattern) and git_dir:
            return "%s includes .git, where the snapshots are stored" % shown
        return None
    if git_dir and (full == git_dir or full == os.path.join(root, ".git")):
        return "%s holds the git history and the snapshots" % shown
    if relative_to(full, root) is not None:
        return None
    if relative_to(root, full) is None:
        for folder in temp_folders():
            inside = relative_to(full, folder)
            if inside is not None and inside != ".":
                return None
    return "%s is outside the project, a snapshot does not cover it" % shown


def current_branch(cwd):
    proc = run_git(["symbolic-ref", "-q", "--short", "HEAD"], cwd, deadline=Deadline(1),
                   check=False)
    return proc.stdout.decode("utf-8", "replace").strip()


def push_reason(simple, folder, rest):
    force, everything, places, i = False, False, [], 0
    while i < len(rest):
        arg = rest[i]
        if arg in ("-o", "--push-option", "--repo", "--receive-pack", "--exec"):
            i += 1
        elif arg.startswith("--"):
            if arg == "--force" or arg.startswith("--force-with-lease"):
                force = True
            elif arg == "--mirror":
                force = everything = True
            elif arg in ("--all", "--branches"):
                everything = True
        elif arg.startswith("-"):
            force = force or "f" in arg
        else:
            places.append(arg)
        i += 1
    remote, refs = (places[0] if places else "origin"), places[1:]
    if not force and not any(r.startswith("+") for r in refs):
        return None
    cwd = simple.cwd or os.getcwd()
    if folder and VAR_OPEN not in folder:
        cwd = os.path.join(cwd, os.path.expanduser(folder))
    default = {"main", "master"}
    try:
        proc = run_git(["symbolic-ref", "-q", "--short", "refs/remotes/%s/HEAD" % remote], cwd,
                       deadline=Deadline(1), check=False)
        name = proc.stdout.decode("utf-8", "replace").strip()
        if "/" in name:
            default.add(name.split("/", 1)[1])
        here = current_branch(cwd)
    except BackstopError:
        here = ""
    if everything:
        return "it overwrites every branch on %s" % remote
    for ref in refs or [here]:
        if not force and not ref.startswith("+"):
            continue
        dest = ref.lstrip("+").split(":")[-1]
        if dest.startswith("refs/heads/"):
            dest = dest[len("refs/heads/"):]
        if dest in ("HEAD", "@") or VAR_OPEN in dest:
            dest = here
        if dest in default:
            return "it overwrites the history of %s on %s" % (dest, remote)
    return None


def ask_reason(simples, root, git_dir=None):
    """A sentence if the user should confirm the command, else None."""
    for simple in simples:
        name, args = simple.name, simple.texts()
        for op, target in simple.command.redirects:
            if ">" in op and DEVICE_RE.match(target.text):
                return "This writes directly to the disk %s." % target.text
        if name == "rm":
            flags, targets, only_paths = "", [], False
            for word, text in zip(simple.args, args):
                if text == "--" and not only_paths:
                    only_paths = True
                elif text.startswith("--") and not only_paths:
                    flags += "r" if text == "--recursive" else ""
                elif text.startswith("-") and len(text) > 1 and not only_paths:
                    flags += text[1:]
                else:
                    targets.append(word)
            if "r" in flags or "R" in flags:
                for word in targets:
                    why = outside_reason(word, simple, root, git_dir)
                    if why:
                        return "Recursive delete: %s." % why
        elif name == "find":
            removes = "-delete" in args or any(
                a in ("-exec", "-execdir") and args[i + 1:i + 2] in (["rm"], ["/bin/rm"])
                for i, a in enumerate(args))
            if removes:
                for word, text in zip(simple.args, args):
                    if text.startswith(("-", "(", "!")):
                        break
                    why = outside_reason(word, simple, root, git_dir)
                    # `find . -name '*.pyc' -delete` is ordinary work.
                    if why and ("outside" in why or "whole disk" in why or args[1:] == ["-delete"]):
                        return "Recursive delete: %s." % why
        elif name == "git":
            folder, sub, rest, _ = git_subcommand(args)
            if sub == "push":
                why = push_reason(simple, folder, rest)
                if why:
                    return "Force push: %s." % why
            elif sub == "clean":
                short = "".join(a[1:] for a in rest if re.match(r"^-[a-zA-Z]+$", a))
                if ("f" in short or "--force" in rest) and re.search("[xX]", short) \
                        and "n" not in short and "--dry-run" not in rest:
                    return ("git clean -x also deletes ignored files such as .env, "
                            "and snapshots do not contain ignored files.")
        elif name == "diskutil":
            joined = " ".join(args).lower()
            if re.match(r"(erase|partitiondisk|zerodisk|randomdisk|secureerase|reformat"
                        r"|(ap|apfs) (delete|erase))", joined):
                return "This erases or repartitions a disk."
        elif name == "mkfs" or name.startswith(("mkfs.", "newfs_")):
            return "This formats a disk."
        elif name == "wipefs" and any(a in ("-a", "--all", "-af", "-fa") for a in args):
            return "This wipes a disk."
        elif name == "dd":
            for arg in args:
                if arg.startswith("of=") and DEVICE_RE.match(arg[3:]):
                    return "This writes directly to the disk %s." % arg[3:]
        elif name == "dropdb" or (name == "mysqladmin" and "drop" in args):
            return "This deletes a database."
        client = name in DB_CLIENTS or (
            name in ("docker", "podman", "kubectl", "docker-compose", "ssh")
            and any(os.path.basename(p) in DB_CLIENTS for a in args for p in a.split()))
        if client:
            texts = args + simple.command.stdin_text
            for other in simples:
                if other is not simple and other.command.pipe == simple.command.pipe:
                    texts += other.texts() + other.command.stdin_text
            for text in texts:
                hit = SQL_RE.search(text)
                if hit:
                    words = " ".join(hit.group(0).upper().split()[:2])
                    return "Database: %s cannot be undone with a file snapshot." % (
                        "TRUNCATE" if words.startswith("TRUNCATE") else words)
    return None


def paths_in(simples):
    """Existing files a command names. Used only where there is no git."""
    found = []
    for simple in simples:
        if simple_is_read_only(simple) or simple.cwd is None:
            continue
        words = list(simple.args) + [t for op, t in simple.command.redirects if ">" in op]
        for word in words:
            text = expand_tilde(word, simple.variables)
            if VAR_OPEN in text:
                continue
            for candidate in {text, text.split("=", 1)[-1]}:
                if not candidate or candidate.startswith("-"):
                    continue
                full = os.path.join(simple.cwd, candidate)
                hits = glob.glob(full)[:500] if re.search(r"[*?\[]", full) else []
                found += [p for p in hits + [full] if os.path.lexists(p)]
    return found


# --------------------------------------------------------------------------
# Hooks
# --------------------------------------------------------------------------

def state_file(name):
    base = os.environ.get("BACKSTOP_STATE_DIR") or os.environ.get("CLAUDE_PLUGIN_DATA")
    if not base:
        cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
        base = os.path.join(cache, "agent-backstop")
    return os.path.join(base, hashlib.sha256(os.fsencode(name)).hexdigest()[:20] + ".json")


def load_state(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def first_time(session, what):
    """True once per session and topic, so that a notice is not repeated."""
    path = state_file("notices")
    state = load_state(path)
    key = "%s|%s" % (session, what)
    seen = [k for k in state.get("seen", []) if isinstance(k, str)]
    if key in seen:
        return False
    save_state(path, {"seen": (seen + [key])[-200:]})
    return True


def no_snapshot_output(why):
    text = "backstop: no snapshot was taken before this command (%s)." % why
    return {"systemMessage": text,
            "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext":
                                   text + " Changes it makes cannot be restored with backstop."}}


def hook_pre_bash(data):
    if data.get("tool_name", "Bash") != "Bash":
        return None
    tool_input = data.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command.strip():
        return None
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else os.getcwd()
    simples, unclear = flatten(command, cwd)
    if is_read_only(simples, unclear):
        return None

    output, store, problem = {}, None, None
    deadline = Deadline(DEFAULTS["snapshot_seconds"])
    try:
        store = open_store(cwd, deadline)
        config, _ = load_config(os.path.realpath(cwd), os.path.realpath(store.top))
        deadline.seconds = config["snapshot_seconds"]
        deadline.end += config["snapshot_seconds"] - DEFAULTS["snapshot_seconds"]
        limits = {"max_files": config["max_files"], "max_file_mb": config["max_file_mb"]}
        if isinstance(store, Repo):
            info = git_snapshot(store, command, deadline, **limits)
        else:
            info = store.snapshot(paths_in(simples), command, deadline, **limits)
            if not info["id"] and first_time(data.get("session_id"), "nogit:" + store.top):
                problem = "this folder is not a git repository and the command names no " \
                          "existing file here; said once per session"
    except BackstopError as exc:
        problem = str(exc)
    except (OSError, ValueError, shutil.Error) as exc:
        problem = "%s: %s" % (type(exc).__name__, exc)
    if problem:
        output = no_snapshot_output(problem)

    if store is not None:
        root = os.path.realpath(store.top)
        git_dir = store.git_dir if isinstance(store, Repo) else None
    else:
        root, git_dir = os.path.realpath(cwd), None
    reason = ask_reason(simples, root, git_dir)
    if reason:
        specific = output.setdefault("hookSpecificOutput", {"hookEventName": "PreToolUse"})
        specific["permissionDecision"] = "ask"
        specific["permissionDecisionReason"] = "agent-backstop: %s Run it?" % reason
    return output or None


def folder_fingerprint(top):
    """Stand-in for a tree hash where there is no git: names, sizes, times."""
    digest = hashlib.sha256()
    for base, dirs, files in os.walk(top):
        dirs[:] = sorted(d for d in dirs if d not in DERIVED_DIRS)
        for name in sorted(files):
            path = os.path.join(base, name)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            digest.update(os.fsencode("%s\0%d\0%d\0" % (path, info.st_size, info.st_mtime_ns)))
    return digest.hexdigest()


def current_tree(store):
    try:
        if isinstance(store, Repo):
            with TreeWriter(store, Deadline(60), scratch=True) as writer:
                return writer.tree
        return folder_fingerprint(store.top)
    except (BackstopError, OSError):
        return None


def run_verify(command, folder, timeout):
    """Returns (passed, summary, last lines)."""
    started = time.monotonic()
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(command, shell=isinstance(command, str), cwd=folder,
                                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=True)
        try:
            code = proc.wait(timeout=timeout)
            summary = "exit code %d after %.1f s" % (code, time.monotonic() - started)
        except subprocess.TimeoutExpired:
            code, summary = None, "stopped after the %g s timeout" % timeout
            try:
                os.killpg(proc.pid, signal.SIGKILL)   # its children as well
            except (OSError, AttributeError):
                proc.kill()
            proc.wait()
        size = out.seek(0, os.SEEK_END)
        out.seek(max(0, size - 200000))
        tail = out.read().decode("utf-8", "replace").splitlines()[-40:]
    return code == 0, summary, "\n".join(tail)[-7000:]


def hook_stop(data):
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else os.getcwd()
    store = open_store(cwd, Deadline(20))
    config, folder = load_config(os.path.realpath(cwd), os.path.realpath(store.top))
    command = config["verify"]
    if not command:
        return None
    if not (isinstance(command, str) or (isinstance(command, list)
                                         and all(isinstance(c, str) for c in command))):
        raise BackstopError("%s: \"verify\" must be a command" % CONFIG_NAME)
    shown = command if isinstance(command, str) else " ".join(command)

    path = state_file(folder)
    state = load_state(path)
    session = str(data.get("session_id"))
    active = bool(data.get("stop_hook_active"))
    sessions = state.get("blocks") if isinstance(state.get("blocks"), dict) else {}
    # stop_hook_active is false when the user started a new turn: count afresh.
    count = sessions.pop(session, 0) if active else 0
    sessions.pop(session, None)

    tree = current_tree(store)
    if tree and state.get("passed") == [tree, shown]:
        return None
    passed, summary, tail = run_verify(command, folder, min(config["timeout"], 570))
    state["blocks"] = dict(list(sessions.items())[-20:])
    if passed:
        # Hash again: the command may have written files of its own.
        state["passed"] = [current_tree(store), shown]
        state.pop("gave_up", None)
        save_state(path, state)
        return {"systemMessage": "backstop: `%s` passed (%s)." % (shown, summary)}

    known = tree is not None and state.get("gave_up") == [tree, shown] and not active
    if count < config["max_blocks"] and not known:
        state["blocks"][session] = count + 1
        # Without a stored count the limit could not be kept, so do not block twice.
        if save_state(path, state) or not active:
            return {"decision": "block", "reason":
                    "Not verified: `%s` failed (%s). Fix the cause, or tell the user plainly "
                    "that it still fails. Last lines of output:\n%s" % (shown, summary, tail)}
    state["gave_up"] = [tree, shown]
    save_state(path, state)
    return {"systemMessage": "backstop: verification is STILL FAILING: `%s` (%s). The agent was "
                             "allowed to stop; do not treat the work as done." % (shown, summary)}


def cmd_hook(args):
    """Hooks must never get in the way: every internal error ends in exit 0."""
    output = None
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
        if isinstance(data, dict):
            output = (hook_pre_bash if args.event == "pre-bash" else hook_stop)(data)
    except BackstopError as exc:
        output = {"systemMessage": "backstop: %s" % exc}
    except Exception as exc:          # noqa: B902 - deliberate, see above
        print("backstop: internal error: %r" % exc, file=sys.stderr)
        if args.event == "pre-bash":
            output = no_snapshot_output("internal error")
    if output:
        print(json.dumps(output))
    return 0


# --------------------------------------------------------------------------
# Reading documents
# --------------------------------------------------------------------------

TEXT_EXT = {".md", ".markdown", ".mdx", ".txt", ".text", ".rst", ".adoc", ".html", ".htm",
            ".xhtml", ".csv", ".tsv", ".tex", ".eml", ".vcf", ".ics", ".srt", ".vtt", ".svg"}
HTML_EXT = {".html", ".htm", ".xhtml", ".svg"}
MARKDOWN_EXT = {".md", ".markdown", ".mdx"}
OFFICE_EXT = {".docx": "word/document.xml", ".docm": "word/document.xml",
              ".dotx": "word/document.xml", ".xlsx": "xl/workbook.xml",
              ".xlsm": "xl/workbook.xml", ".pptx": "ppt/presentation.xml",
              ".odt": "content.xml", ".ods": "content.xml", ".odp": "content.xml"}
IMAGE_EXT = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".gif": "GIF", ".webp": "WebP",
             ".bmp": "BMP", ".tif": "TIFF", ".tiff": "TIFF"}
SKIP_DIRS = {"node_modules", ".git", "vendor", "dist", ".venv", "venv", "__pycache__", COPY_DIR,
             ".next", ".cache"}
MAX_TEXT = 20 * 1024 * 1024
ZIP_ERRORS = (OSError, zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, EOFError)


class Line:
    __slots__ = ("number", "where", "text", "low", "spans")

    def __init__(self, number, where, text, low=False, spans=()):
        self.number, self.where, self.text = number, where, text
        self.low, self.spans = low, spans       # low severity: whole line, or parts of it


def decode(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


def blank(match):
    return re.sub(r"[^\n]", " ", match.group(0))


def html_lines(text):
    # Scripts and styles are code; structured data (JSON-LD) is content.
    text = re.sub(r"(?is)<script\b(?![^>]*ld\+json)[^>]*>.*?</script\s*>", blank, text)
    text = re.sub(r"(?is)<style\b[^>]*>.*?</style\s*>", blank, text)
    # placeholder="Your name" in a form field is supposed to be there.
    text = re.sub(r"(?is)\bplaceholder\s*=\s*(\"[^\"]*\"|'[^']*')", blank, text)
    comments = [m.span() for m in re.finditer(r"(?s)<!--.*?-->", text)]
    result, offset = [], 0
    for number, raw in enumerate(text.split("\n"), 1):
        spans = [(max(a - offset, 0), b - offset) for a, b in comments
                 if a < offset + len(raw) and b > offset]
        plain = html.unescape(raw).replace("\n", " ")
        if plain == raw:
            result.append(Line(number, "line %d" % number, raw, spans=spans))
        else:       # positions have moved, so the whole line counts as comment or not
            low = any(a <= len(raw) - len(raw.lstrip()) and b >= len(raw.rstrip())
                      for a, b in spans)
            result.append(Line(number, "line %d" % number, plain, low=low))
        offset += len(raw) + 1
    return result


def markdown_lines(text):
    result, fence = [], None
    for number, raw in enumerate(text.split("\n"), 1):
        mark = re.match(r"^\s*(?:>\s*)*(`{3,}|~{3,})", raw)
        if fence:
            result.append(Line(number, "line %d" % number, raw, low=True))
            if mark and mark.group(1).startswith(fence):
                fence = None
            continue
        if mark:
            fence = mark.group(1)
        spans = [m.span() for m in re.finditer(r"(`+)(?!`).+?(?<!`)\1(?!`)", raw)]
        result.append(Line(number, "line %d" % number, raw, low=bool(mark), spans=spans))
    return result


def read_member(archive, name):
    with archive.open(name) as fh:
        data = fh.read(MAX_TEXT + 1)      # limits what a zip bomb can do
    if len(data) > MAX_TEXT:
        raise BackstopError("%s inside the file is too large" % name)
    return data.decode("utf-8", "replace")


def xml_text(fragment, tag):
    """Text of all <tag> elements in order. Word splits one word into many runs."""
    pieces = re.findall(r"<%s(?:\s[^>]*)?>(.*?)</%s>" % (tag, tag), fragment, re.S)
    return html.unescape("".join(pieces))


def natural(name):
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", name)]


def paragraphs(xml, para, run, label):
    result = []
    for number, chunk in enumerate(re.split(r"</%s>" % para, xml)[:-1], 1):
        chunk = re.sub(r"<w:(?:tab|br)\b[^>]*/>|<a:br\b[^>]*/>", "<%s> </%s>" % (run, run), chunk)
        text = xml_text(chunk, run)
        if text.strip():
            result.append(Line(number, "%sparagraph %d" % (label, number), text))
    return result


def office_lines(path, ext):
    result = []
    with zipfile.ZipFile(path) as archive:
        names = sorted(archive.namelist(), key=natural)
        if ext in (".docx", ".docm", ".dotx"):
            for name in names:
                match = re.match(r"^word/(document|header\d*|footer\d*|footnotes|endnotes|"
                                 r"comments)\.xml$", name)
                if match:
                    part = match.group(1)
                    label = "" if part == "document" else part + " "
                    result += paragraphs(read_member(archive, name), "w:p", "w:t", label)
        elif ext == ".pptx":
            for name in names:
                match = re.match(r"^ppt/(?:slides|notesSlides)/((?:slide|notesSlide)\d+)\.xml$",
                                 name)
                if match:
                    result += paragraphs(read_member(archive, name), "a:p", "a:t",
                                         match.group(1) + " ")
        elif ext in (".xlsx", ".xlsm"):
            result = sheet_lines(archive, names)
        else:
            xml = read_member(archive, "content.xml")
            for number, chunk in enumerate(re.split(r"</text:(?:p|h)>", xml)[:-1], 1):
                start = max(chunk.rfind("<text:p"), chunk.rfind("<text:h"))
                text = html.unescape(re.sub(r"<[^>]*>", "", chunk[start:] if start >= 0 else ""))
                if text.strip():
                    result.append(Line(number, "paragraph %d" % number, text))
    return result


def sheet_lines(archive, names):
    shared = []
    if "xl/sharedStrings.xml" in names:
        xml = read_member(archive, "xl/sharedStrings.xml")
        shared = [xml_text(item, "t") for item in re.split(r"</si>", xml)[:-1]]
    titles = {}
    try:
        rels = read_member(archive, "xl/_rels/workbook.xml.rels")
        targets = {}
        for rel in re.findall(r"<Relationship\b[^>]*>", rels):
            ident, target = re.search(r'\bId="([^"]*)"', rel), re.search(r'Target="([^"]*)"', rel)
            if ident and target:
                targets[ident.group(1)] = target.group(1).lstrip("/").replace("xl/", "", 1)
        for sheet in re.findall(r"<sheet\b[^>]*>", read_member(archive, "xl/workbook.xml")):
            title = re.search(r'\bname="([^"]*)"', sheet)
            ident = re.search(r'r:id="([^"]*)"', sheet)
            if title and ident:
                titles["xl/" + targets.get(ident.group(1), "")] = html.unescape(title.group(1))
    except KeyError:
        pass
    result = []
    for name in names:
        if not re.match(r"^xl/worksheets/[^/]+\.xml$", name):
            continue
        title = titles.get(name, os.path.basename(name)[:-4])
        for attrs, body in re.findall(r"<c\b([^>]*?)(?<!/)>(.*?)</c>",
                                      read_member(archive, name), re.S):
            cell = re.search(r'\br="([A-Z]+)(\d+)"', attrs)
            kind = re.search(r'\bt="(\w+)"', attrs)
            value = re.search(r"<v[^>]*>(.*?)</v>", body, re.S)
            if kind and kind.group(1) == "s" and value:
                index = int(value.group(1)) if value.group(1).strip().isdigit() else -1
                text = shared[index] if 0 <= index < len(shared) else ""
            elif kind and kind.group(1) == "inlineStr":
                text = xml_text(body, "t")
            else:
                text = html.unescape(value.group(1)) if value else ""
            if text.strip():
                ref = cell.group(1) + cell.group(2) if cell else "?"
                result.append(Line(int(cell.group(2)) if cell else 0, "%s!%s" % (title, ref), text))
    return result


def pdf_lines(path):
    tool = shutil.which("pdftotext")
    if not tool:
        raise BackstopError("pdftotext is not installed")
    try:
        proc = subprocess.run([tool, "-layout", "-enc", "UTF-8", os.path.abspath(path), "-"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60)
    except (subprocess.TimeoutExpired, OSError):
        raise BackstopError("pdftotext did not finish")
    if proc.returncode != 0:
        raise BackstopError("pdftotext could not read it")
    text = proc.stdout.decode("utf-8", "replace")
    if not text.strip():
        raise BackstopError("it contains no text, perhaps only images")
    result = []
    for page, content in enumerate(text.split("\f"), 1):
        for number, line in enumerate(content.split("\n"), 1):
            result.append(Line(number, "page %d line %d" % (page, number), line))
    return result


def read_lines(path):
    """All text of a file as Line objects. BackstopError says why it cannot be read."""
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".pdf":
            return pdf_lines(path)
        if ext in OFFICE_EXT:
            return office_lines(path, ext)
        if os.path.getsize(path) > MAX_TEXT:
            raise BackstopError("larger than 20 MB")
        with open(path, "rb") as fh:
            data = fh.read()
    except ZIP_ERRORS + (KeyError, ValueError) as exc:
        raise BackstopError("cannot be read: %s" % exc)
    if b"\0" in data[:8192] and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise BackstopError("not a text file")
    text = decode(data).replace("\r\n", "\n").replace("\r", "\n")
    if ext in HTML_EXT:
        return html_lines(text)
    if ext in MARKDOWN_EXT:
        return markdown_lines(text)
    return [Line(n, "line %d" % n, t) for n, t in enumerate(text.split("\n"), 1)]


# --------------------------------------------------------------------------
# Placeholder patterns
# --------------------------------------------------------------------------

FIELD = r"""(?:
  your | ihre?n? | deine? | insert | enter | bitte | hier | here | siz(?:in)? | votre
 | (?:first|last|full|company|client|customer|user|file|project|product)?[ _-]?name | names?
 | surname | vorname | nachname | firmenname | kundenname | isim | ad[ıi]? | soyad[ıi]?
 | nom | pr[ée]nom | nombre
 | e-?mail(?:[ _-]?(?:address|adresse))? | address | adresse | adres | anschrift | direcci[óo]n
 | phone(?:[ _-]?number)? | telefon(?:nummer)? | tel | fax | mobil(?:nummer)? | t[ée]l[ée]phone
 | date | datum | tarih | fecha | time | uhrzeit
 | company | firma | unternehmen | şirket | soci[ée]t[ée] | empresa
 | inhaber(?:in)? | owner | gesch[äa]ftsf[üu]hrer(?:in)? | ceo
 | city | stadt | ort | plz | zip(?:[ _-]?code)? | postleitzahl | stra(?:ß|ss)e | street
 | hausnummer | country | land | state
 | amount | betrag | summe | total | price | preis | tutar | fiyat | montant | importe
 | (?:invoice|order|customer|tax)[ _-]?(?:number|no|id) | rechnungsnummer | kundennummer
 | ust-?id(?:nr)?(?:-?nr)?\.? | steuernummer | vat(?:[ _-]?(?:id|number))? | iban | bic
 | client | customer | kunde | recipient | empf[äa]nger | sender | absender
 | title | titel | job[ _-]title | position | logo | url | link | website | placeholder | platzhalter
)"""
FIELD_RE = re.compile(r"(?<!\w)" + FIELD + r"(?!\w)", re.I | re.X)
FILLER_RE = re.compile(r"^(?:[\s/,.&:+_-]|\b(?:the|of|and|or|und|oder|der|die|das|des|goes|to|ve|et|"
                       r"y|de|la|le|full|here|hier|einf[üu]gen|eintragen|erg[äa]nzen|text|new|neue?r?)\b"
                       r"|\d)*$", re.I)


# "[USt-IdNr. gemäß § 27a UStG]": a field name followed by the paragraph it comes from.
LEGAL_TAIL_RE = re.compile(r"(?i)\b(?:gem(?:äß|aess|\.)|nach|laut|according\s+to|pursuant\s+to|per)\s+"
                           r"(?:§+|art\.?|section|sec\.)\s*[\w. ]{1,25}$")


def is_field(match):
    """True when a bracket holds nothing but names of form fields."""
    inner = match.group(1).strip()
    if re.match(r"(?i)^e-?mail\W*protected$", inner):
        return False
    if not FIELD_RE.search(inner) or len(inner.split()) > 6:
        return False
    if re.match(r"(?i)^(?:your|ihre?n?|deine?|insert|enter|bitte|votre)\b", inner):
        return True
    rest = LEGAL_TAIL_RE.sub(" ", FIELD_RE.sub(" ", inner))
    return bool(FILLER_RE.match(rest))


def not_an_element(match):
    """<customer-card> is a web component, <customer name> is not."""
    inner = match.group(1)
    return bool(re.search(r"[ _]", inner)
                or re.match(r"(?i)(?:your|my|ihre?|insert|enter)-", inner))


def not_a_round_number(match):
    return not re.match(r"^[1-9]\d{0,2}(?:[ .,]?\d{3})+$", match.group(0).strip())


def not_acme_protocol(match):
    after = match.string[match.end():match.end() + 12]
    return not re.match(r"(?i)\.sh|[ -](?:protocol|client|challenge|server|v2|certif|account)", after)


SIGNATURE_RE = re.compile(r"(?i)unterschrift|signature|signed|imza|ort,|datum|\bdate\b|firma")
_LEAD = r"(?<![\w.,#])(?:\+?\(?\d{1,5}\)?[ /()-]{1,3}){0,3}"

# (category, severity, regex, extra test)
PATTERNS = [
    ("bracket", "normal", re.compile(
        r"(?<![\w\]!\\$])\[([^\[\]\n]{2,60})\](?!\(|\[|:\s*(?:\S+://|[/<#.]|mailto:))"),
     is_field),
    ("bracket", "normal", re.compile(
        r"<((?:your|my|ihre?|deine?|insert|enter|company|client|customer|recipient|first|last|full)"
        r"[ _-][\w äöüß/_-]{2,40})>", re.I), not_an_element),
    ("template", "normal", re.compile(r"(?<!\$)\{\{[^{}\n]{1,80}\}\}"), None),
    ("template", "normal", re.compile(r"\$\{[A-Za-z_][\w.]{0,60}\}"), None),
    ("lorem", "normal", re.compile(r"\blorem[ -]?ipsum\b|\bdolor sit amet\b", re.I), None),
    ("identity", "normal", re.compile(
        r"\b(?:(?:Max|Erika|Maximilian|Maria)\s+)?Muster(?:mann|frau|stra(?:ß|ss)e|str(?=\.)|"
        r"weg|stadt|firma|kunde)\b|\bMuster(?:\s+|-)?(?:GmbH|AG)\b", re.I), None),
    ("identity", "normal", re.compile(r"\b(?:John|Jane)\s+Doe\b", re.I), None),
    ("identity", "normal", re.compile(r"\b(?:Acme|ACME)\b"), not_acme_protocol),
    ("identity", "normal", re.compile(r"\bfoo[ -]?bar\b", re.I), None),
    ("identity", "low", re.compile(r"\b(?:Jean Dupont|Mario Rossi|Juan P[ée]rez|Jan Jansen)\b"),
     None),
    ("domain", "normal", re.compile(
        r"(?<![\w-])(?:[\w.+-]+@)?(?:[\w-]+\.)*(?:example\.(?:com|org|net)|"
        r"your-?(?:domain|company|site)\.[a-z]{2,}|domain\.tld|(?:beispiel|musterfirma)\.de)"
        r"(?![\w-])", re.I), None),
    ("domain", "normal", re.compile(r"(?<![\w.+-])test@[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}\b", re.I),
     None),
    ("number", "normal", re.compile(
        _LEAD + r"0?1[ -]?2[ -]?3[ -]?4[ -]?5[ -]?6(?:[ -]?7(?:[ -]?8(?:[ -]?9(?:[ -]?0)?)?)?)?"
        r"(?!\w|[.,]\d)"), None),
    ("number", "normal", re.compile(_LEAD + r"(?:0{3,}[ /-]0{3,}(?:[ -]?0+)*|0{6,})(?!\w|[.,]\d)"),
     not_a_round_number),
    ("number", "normal", re.compile(r"(?<!\d)555[ -]01\d\d(?!\d)"), None),
    ("number", "normal", re.compile(r"\b[A-Z]{2}00(?:[ ]?[0-9A-Z]{4}){2,7}(?:[ ]?[0-9A-Z]{1,3})?\b"),
     None),
    ("number", "normal", re.compile(
        r"\b[A-Z]{2}\d\d ?(?:1234 ?5678 ?9012|3704 ?0044 ?0532 ?0130 ?00)[\d ]*|"
        r"\b(?:DE|ATU) ?123456789\b"), None),
    ("todo", "normal", re.compile(r"(?<![\w-])(?:TODO|FIXME|TBD|TBC|X{3,})(?![\w-])"), None),
    ("todo", "normal", re.compile(
        r"\bbitte\s+(?:ausf[üu]llen|erg[äa]nzen|eintragen)\b|"
        r"\bto\s+be\s+(?:filled|completed|determined|added|confirmed)\b|"
        r"\bwird\s+noch\s+(?:erg[äa]nzt|nachgereicht)\b|\bdoldurulacak\b|\b[àa]\s+compl[ée]ter\b",
        re.I), None),
    ("placeholder", "normal", re.compile(r"\bPLACEHOLDER\b|\bPLATZHALTER\b"), None),
    ("placeholder", "normal", re.compile(
        r"\bplaceholder[ _-](?:text|image|copy|content|logo)\b|\bplatzhalter(?:text|bild)\b|"
        r"\bblindtext\b|\b(?:insert|enter|add)\s+(?:[\w-]+\s+){1,3}here\b|"
        r"\byour\s+(?:text|name|logo|content|company|title|image|address)\s+(?:name\s+)?"
        r"(?:goes\s+)?here\b", re.I), None),
    ("fill", "normal", re.compile(r"(?<![\w?!])\?{3,}(?![\w?])"), None),
    ("fill", "normal", re.compile(r"(?<![\w_])_{5,}(?![\w_])"), None),
]


def find_placeholders(lines):
    findings = []

    def add(line, match, category, severity):
        a, b = match.span()
        context = " ".join(line.text[max(0, a - 25):b + 25].split())
        found.append((a, {"line": line.number, "where": line.where,
                          "match": match.group(0).strip(), "context": context,
                          "category": category, "severity": severity}))

    for line in lines:
        if "backstop: ignore" in line.text or not line.text.strip():
            continue
        taken, found = [], []
        for category, severity, regex, test in PATTERNS:
            for match in regex.finditer(line.text):
                a, b = match.span()
                if any(a < y and b > x for x, y in taken) or (test and not test(match)):
                    continue
                taken.append((a, b))
                in_code = line.low or any(x <= a and b <= y for x, y in line.spans)
                # "Signature: ______" is a line to write on, not a forgotten field.
                to_sign = match.group(0).startswith("_____") and SIGNATURE_RE.search(line.text)
                add(line, match, category, "low" if in_code or to_sign else severity)
        findings += [f for _, f in sorted(found, key=lambda item: item[0])]
    return findings


class IgnoreList:
    """.backstopignore: one glob per line, relative to the folder of the file."""

    def __init__(self, folders):
        self.rules = []
        for folder in folders:
            try:
                with open(os.path.join(folder, IGNORE_NAME), encoding="utf-8") as fh:
                    lines = fh.read().splitlines()
            except OSError:
                continue
            for line in lines:
                line = line.strip()
                if line and not line.startswith("#"):
                    self.rules.append((folder, line))

    def match(self, path):
        for folder, rule in self.rules:
            rel = relative_to(path, folder)
            if rel is None or rel == ".":
                continue
            parts = rel.split(os.sep)
            clean = rule.strip("/")
            if "/" in rule.rstrip("/"):
                heads = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
            else:
                heads = parts
            if rule.endswith("/"):
                heads = heads[:-1] if not os.path.isdir(path) else heads
            if any(fnmatch.fnmatch(h, clean) for h in heads):
                return True
        return False


def collect_files(paths, include_code):
    """Returns ([(path, shown)], number of skipped code files)."""
    result, skipped = [], 0
    for given in paths:
        if not os.path.lexists(given):
            raise UsageError("no such file or folder: " + given)
        full = os.path.realpath(given)
        folders, here = [], full if os.path.isdir(full) else os.path.dirname(full)
        while True:
            folders.append(here)
            if os.path.lexists(os.path.join(here, ".git")) or os.path.dirname(here) == here:
                break
            here = os.path.dirname(here)
        ignore = IgnoreList(folders)
        if not os.path.isdir(full):
            if not ignore.match(full):
                result.append((full, given))
            continue
        for base, dirs, files in os.walk(full):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS
                             and not ignore.match(os.path.join(base, d)))
            for name in sorted(files):
                path = os.path.join(base, name)
                if name in (IGNORE_NAME, CONFIG_NAME) or ignore.match(path) \
                        or not os.path.isfile(path):
                    continue
                ext = os.path.splitext(name)[1].lower()
                known = ext in TEXT_EXT or ext in OFFICE_EXT or ext == ".pdf"
                if known or (include_code and ext not in IMAGE_EXT):
                    result.append((path, os.path.join(given, os.path.relpath(path, full))))
                else:
                    skipped += 1
    return result, skipped


def scan_file(path):
    return find_placeholders(read_lines(path))


def cmd_scan(args):
    files, skipped = collect_files(args.paths, args.include_code)
    findings, unread = [], []
    for path, shown in files:
        try:
            findings += [dict(file=shown, **f) for f in scan_file(path)]
        except BackstopError as exc:
            unread.append({"file": shown, "why": str(exc)})
    normal = [f for f in findings if f["severity"] == "normal"]
    low = [f for f in findings if f["severity"] == "low"]
    lines = []
    for f in normal + (low if args.show_low else []):
        place = "%s:%d" % (f["file"], f["line"]) if f["where"].startswith("line ") \
            else "%s (%s)" % (f["file"], f["where"])
        lines.append("%s  %s%s  %s" % (place, f["category"],
                                       " (low)" if f["severity"] == "low" else "", f["match"]))
        if f["context"] != f["match"]:
            lines.append("    ... %s ..." % f["context"])
    lines += ["not scanned: %s (%s)" % (u["file"], u["why"]) for u in unread]
    summary = "%d placeholder%s in %d file%s" % (
        len(normal), "" if len(normal) == 1 else "s", len(files) - len(unread),
        "" if len(files) - len(unread) == 1 else "s")
    if low and not args.show_low:
        summary += ", %d of low severity (--show-low)" % len(low)
    if skipped:
        summary += ", %d other file%s skipped" % (skipped, "" if skipped == 1 else "s")
    lines.append(summary)
    emit(args, {"findings": findings, "not_scanned": unread, "files": len(files) - len(unread),
                "skipped": skipped, "ok": not normal}, "\n".join(lines))
    return 2 if normal else 0


# --------------------------------------------------------------------------
# presend
# --------------------------------------------------------------------------

def sniff_image(head):
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if head.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "WebP"
    if head.startswith(b"BM"):
        return "BMP"
    if head.startswith((b"II*\0", b"MM\0*")):
        return "TIFF"
    return None


def check_opens(path, ext):
    """Returns (status, message)."""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        head = fh.read(1024)
        fh.seek(max(0, size - 65536))
        tail = fh.read()
    if ext in OFFICE_EXT:
        try:
            with zipfile.ZipFile(path) as archive:
                broken = archive.testzip()
                if broken:
                    return "FAIL", "damaged: %s inside it cannot be unpacked" % broken
                if OFFICE_EXT[ext] not in archive.namelist():
                    return "FAIL", "not a real %s file: %s is missing" % (ext, OFFICE_EXT[ext])
        except ZIP_ERRORS as exc:
            return "FAIL", "does not open as %s: %s" % (ext, exc)
        return "OK", "opens as %s" % ext
    if ext == ".pdf":
        if b"%PDF" not in head:
            return "FAIL", "not a PDF: the %PDF header is missing"
        if b"%%EOF" not in tail:
            return "FAIL", "PDF is cut off: the end marker is missing"
        tool = shutil.which("pdfinfo")
        if not tool:
            return "OK", "PDF header and end marker present (pages not counted, no pdfinfo)"
        try:
            proc = subprocess.run([tool, os.path.abspath(path)], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return "WARN", "pdfinfo did not finish"
        pages = re.search(rb"^Pages:\s+(\d+)", proc.stdout, re.M)
        if proc.returncode != 0 or not pages:
            return "FAIL", "PDF does not open (pdfinfo reports an error)"
        count = int(pages.group(1))
        return ("OK" if count else "FAIL"), "PDF, %d page%s" % (count, "" if count == 1 else "s")
    if ext in IMAGE_EXT:
        kind = sniff_image(head)
        if kind is None:
            return "FAIL", "not a readable image"
        if kind != IMAGE_EXT[ext]:
            return "FAIL", "named %s but contains a %s image" % (ext, kind)
        if (kind == "PNG" and b"IEND" not in tail) or (kind == "JPEG" and b"\xff\xd9" not in tail):
            return "FAIL", "%s image is cut off" % kind
        return "OK", "%s image" % kind
    if ext == ".zip":
        try:
            with zipfile.ZipFile(path) as archive:
                broken = archive.testzip()
                count = len(archive.namelist())
        except ZIP_ERRORS as exc:
            return "FAIL", "archive does not open: %s" % exc
        if broken:
            return "FAIL", "damaged: " + broken
        return "OK", "archive with %d entries" % count
    if ext in TEXT_EXT:
        return "OK", "text file"
    return "WARN", "no opening check for %s files, open it yourself" % (ext or "this kind of")


VERSION_WORDS = (r"final|neu|new|copy|kopie|latest|draft|entwurf|corrected|korrigiert|signed|"
                 r"unterschrieben|son|yeni|old|alt")
DATE_RE = re.compile(r"(?<!\d)(?:(20\d\d)[-_.]?(0[1-9]|1[0-2])[-_.]?([0-2]\d|3[01])|"
                     r"([0-2]\d|3[01])[-_.](0[1-9]|1[0-2])[-_.](20\d\d))(?!\d)")
TAIL_RE = re.compile(r"[\s_.-]*(?:\(\s*(?P<paren>\d{1,2})\s*\)|"
                     r"(?<![a-z])(?:v|ver|version|rev)[\s_.-]?(?P<v>\d+(?:\.\d+)*)|"
                     r"(?<![a-z])(?P<word>%s)[\s_.-]?(?P<wn>\d*)|"
                     r"[\s_-](?P<n>\d))$" % VERSION_WORDS)


def name_family(stem):
    """('offer', version) so that offer-v2, offer_final2 and offer compare."""
    stem = nfc(stem).lower()
    date, version = (), []
    found = DATE_RE.search(stem)
    if found:
        y, m, d, d2, m2, y2 = found.groups()
        date = (int(y or y2), int(m or m2), int(d or d2))
        stem = stem[:found.start()] + stem[found.end():]
    while True:
        tail = TAIL_RE.search(stem)
        if not tail or not stem[:tail.start()].strip(" _.-"):
            break
        text = tail.group("v") or tail.group("paren") or tail.group("n") or tail.group("wn")
        if text:
            version = [int(p) for p in text.split(".")] + version
        stem = stem[:tail.start()]
    return re.sub(r"[\s_.-]+", " ", stem).strip(), date, tuple(version)


def newer_siblings(path):
    folder, name = os.path.split(os.path.abspath(path))
    stem, ext = os.path.splitext(name)
    family, date, version = name_family(stem)
    mine = os.path.getmtime(path)
    documents = set(OFFICE_EXT) | {".pdf"}
    result = []
    for other in sorted(os.listdir(folder)):
        full = os.path.join(folder, other)
        other_stem, other_ext = os.path.splitext(other)
        if other == name or other.startswith((".", "~$")) or not os.path.isfile(full):
            continue
        same_kind = other_ext.lower() == ext.lower() or (
            ext.lower() in documents and other_ext.lower() in documents)
        if not same_kind:
            continue
        other_family, other_date, other_version = name_family(other_stem)
        if other_family != family or not family:
            continue
        why = []
        if other_date and date and other_date > date:
            why.append("later date in the name")
        if other_version > version and (other_version or version):
            why.append("higher version")
        if os.path.getmtime(full) > mine + 1:
            why.append("modified later")
        if why:
            result.append((other, ", ".join(why)))
    return result


SALUTE_RE = re.compile(
    r"(?:^|(?<=[\s,>\"]))(?:Dear|Hello|Hi|Sehr\s+geehrte[rn]?|Liebe[rs]?|Hallo|Guten\s+Tag|Sayın|"
    r"Merhaba|Bonjour|Ch[eè]re?|Estimad[oa])\s+((?:[^\W\d_][\w'.&-]*\s*){1,5})")
TITLES = {"mr", "mrs", "ms", "miss", "dr", "prof", "herr", "herrn", "frau", "bay", "bayan", "bey",
          "hanım", "m", "mme", "sr", "sra", "monsieur", "madame"}
GENERIC = {"sir", "madam", "damen", "herren", "team", "customer", "customers", "kunde", "kunden",
           "kundin", "client", "colleagues", "all", "everyone", "there", "yetkili", "müşterimiz",
           "hiring", "manager", "world", "friends", "zusammen", "kollegen", "kolleginnen"}


def name_tokens(text):
    return {t for t in re.findall(r"[^\W\d_]+", nfc(text).casefold()) if t not in TITLES}


def wrong_salutations(lines, recipients):
    allowed = set().union(*(name_tokens(r) for r in recipients))
    result = []
    for line in lines:
        text = re.sub(r"<[^>]*>", " ", line.text)
        for match in SALUTE_RE.finditer(text):
            names = []
            for word in match.group(1).split():
                bare = word.strip(".,;:!")
                if bare.casefold() in TITLES:
                    continue
                if not bare[:1].isupper():
                    break
                names.append(bare)
                if word[-1:] in ",;:!":
                    break
            tokens = name_tokens(" ".join(names))
            if tokens and not tokens & GENERIC and not tokens & allowed:
                result.append((line.where, " ".join(names)))
    return result


def squash(text):
    return " ".join(nfc(text).casefold().split())


def check_file(path, args):
    checks = []

    def add(status, name, message):
        checks.append({"status": status, "check": name, "message": message})

    if not os.path.isfile(path):
        add("FAIL", "exists", "no such file" if not os.path.exists(path) else "not a file")
        return checks
    info = os.stat(path)
    when = datetime.datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M")
    if info.st_size == 0:
        add("FAIL", "size", "the file is empty")
        return checks
    size = "%d bytes" % info.st_size if info.st_size < 10240 else (
        "%d KB" % (info.st_size // 1024) if info.st_size < 10485760
        else "%.1f MB" % (info.st_size / 1048576))
    add("OK", "size", "%s, modified %s" % (size, when))
    ext = os.path.splitext(path)[1].lower()
    try:
        status, message = check_opens(path, ext)
    except OSError as exc:
        status, message = "FAIL", "cannot be read: %s" % exc
    add(status, "opens", message)
    for other, why in newer_siblings(path)[:5]:
        add("WARN", "latest", "is this the latest? %s: %s" % (other, why))

    lines = None
    if status != "FAIL":
        try:
            lines = read_lines(path)
        except BackstopError as exc:
            if ext not in IMAGE_EXT:
                add("WARN", "text", "placeholders not checked: %s" % exc)
    if lines is not None:
        found = [f for f in find_placeholders(lines) if f["severity"] == "normal"]
        for f in found[:10]:
            add("FAIL", "placeholder", "%s at %s" % (f["match"], f["where"]))
        if len(found) > 10:
            add("FAIL", "placeholder", "%d more (run scan)" % (len(found) - 10))
        if not found:
            add("OK", "placeholder", "none found")
    name = os.path.basename(path)
    body = ""
    if lines is not None:
        joined = " ".join(line.text for line in lines)
        body = squash(joined)
        if ext in HTML_EXT:
            body += " " + squash(re.sub(r"<[^>]*>", "", joined))
    for wanted in args.expect:
        if lines is None:
            add("FAIL", "expect", "\"%s\" could not be checked, no text can be read" % wanted)
        elif squash(wanted) in body:
            add("OK", "expect", "\"%s\" is there" % wanted)
        else:
            add("FAIL", "expect", "\"%s\" is missing" % wanted)
    for banned in args.forbid:
        if squash(banned) in squash(name):
            add("FAIL", "forbid", "\"%s\" is in the file name" % banned)
        if lines is None:
            add("FAIL", "forbid", "\"%s\" could not be checked, no text can be read" % banned)
        elif squash(banned) in body:
            where = next((x.where for x in lines if squash(banned) in squash(x.text)), "the text")
            add("FAIL", "forbid", "\"%s\" found at %s" % (banned, where))
        else:
            add("OK", "forbid", "\"%s\" does not appear" % banned)
    if args.recipient and lines is not None:
        wrong = wrong_salutations(lines, args.recipient)
        for where, other in wrong[:5]:
            add("FAIL", "recipient", "addressed to \"%s\" at %s" % (other, where))
        if not wrong:
            everywhere = body + " " + squash(name)
            missing = [r for r in args.recipient if squash(r) not in everywhere]
            if missing:
                add("WARN", "recipient", "\"%s\" does not appear in the file" % missing[0])
            else:
                add("OK", "recipient", "no other name after a salutation")
    elif args.recipient:
        add("WARN", "recipient", "could not be checked, no text can be read")
    return checks


def cmd_presend(args):
    report, lines = [], []
    for path in args.files:
        checks = check_file(path, args)
        states = [c["status"] for c in checks]
        verdict = "FAIL" if "FAIL" in states else "WARN" if "WARN" in states else "OK"
        report.append({"file": path, "verdict": verdict, "checks": checks})
        lines.append(path)
        lines += ["  %-4s  %-11s  %s" % (c["status"], c["check"], c["message"]) for c in checks]
    verdicts = [r["verdict"] for r in report]
    final = "FAIL" if "FAIL" in verdicts else "WARN" if "WARN" in verdicts else "OK"
    text = {"FAIL": "do not send yet", "WARN": "look at the warnings, then open the file",
            "OK": "checks passed; now open the file the way the recipient will"}[final]
    lines.append("%s: %s" % (final, text))
    emit(args, {"verdict": final, "files": report}, "\n".join(lines))
    return 2 if final == "FAIL" else 0


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(1, "backstop.py: %s\n" % message)


def build_parser():
    parser = Parser(prog="backstop.py", description="Snapshots, verification, placeholder scan "
                    "and pre-send check for work done by AI coding agents.")
    parser.add_argument("--version", action="version", version="agent-backstop " + VERSION)
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", parser_class=Parser)
    sub.required = True

    def add(name, func, text):
        item = sub.add_parser(name, help=text, description=text)
        item.set_defaults(func=func)
        item.add_argument("--json", action="store_true", help="machine-readable output")
        return item

    item = add("snapshot", cmd_snapshot, "record the current files")
    item.add_argument("--reason", default="", help="note shown by list")
    item.add_argument("--paths", nargs="+", metavar="PATH", help="files to copy outside git")
    item = add("list", cmd_list, "show snapshots, newest first")
    item.add_argument("--limit", type=int, default=20, help="how many to show (default 20)")
    item.add_argument("--all", action="store_true", help="include other worktrees")
    item = add("diff", cmd_diff, "what changed since a snapshot")
    item.add_argument("id", metavar="ID", help="snapshot id, a unique beginning of it, or latest")
    item.add_argument("paths", nargs="*", metavar="PATH")
    item.add_argument("--patch", action="store_true", help="show the changed lines")
    item = add("restore", cmd_restore, "bring files back from a snapshot")
    item.add_argument("id", metavar="ID", help="snapshot id, a unique beginning of it, or latest")
    item.add_argument("paths", nargs="*", metavar="PATH")
    item.add_argument("--dry-run", action="store_true", help="show the plan, change nothing")
    item.add_argument("--delete-new", action="store_true",
                      help="also delete files that did not exist in the snapshot")
    item = add("hook", cmd_hook, "Claude Code hooks, JSON on stdin")
    item.add_argument("event", choices=["pre-bash", "stop"])
    item = add("scan", cmd_scan, "find placeholders and sample data")
    item.add_argument("paths", nargs="+", metavar="PATH")
    item.add_argument("--include-code", action="store_true", help="scan code and data files too")
    item.add_argument("--show-low", action="store_true", help="list low severity findings")
    item = add("presend", cmd_presend, "check files before they are sent")
    item.add_argument("files", nargs="+", metavar="FILE")
    item.add_argument("--recipient", action="append", default=[], metavar="NAME",
                      help="who it is for; repeat for a person and a company")
    item.add_argument("--expect", action="append", default=[], metavar="TEXT",
                      help="text that must be in the file")
    item.add_argument("--forbid", action="append", default=[], metavar="TEXT",
                      help="text that must not be in the file")
    return parser


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except UsageError as exc:
        print("backstop.py: %s" % exc, file=sys.stderr)
        return 1
    except BackstopError as exc:
        print("backstop.py: %s" % exc, file=sys.stderr)
        return 2
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


if __name__ == "__main__":
    sys.exit(main())
