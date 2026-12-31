"""Tests for scripts/backstop.py. No network; everything happens in temporary folders."""
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "backstop.py")
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location("backstop", SCRIPT)
backstop = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backstop)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="backstop-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        self.dir = os.path.join(self.tmp, "project")
        os.mkdir(self.home)
        os.mkdir(self.dir)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("GIT_", "CLAUDE_", "XDG_"))}
        self.env.update(HOME=self.home, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        BACKSTOP_STATE_DIR=os.path.join(self.tmp, "state"),
                        PYTHONDONTWRITEBYTECODE="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@localhost",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@localhost")

    def path(self, *parts):
        return os.path.join(self.dir, *parts)

    def write(self, name, content="x\n", mode="w"):
        full = self.path(name)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        if isinstance(content, bytes):
            mode = "wb"
        with open(full, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as fh:
            fh.write(content)
        return full

    def read(self, name):
        with open(self.path(name), encoding="utf-8") as fh:
            return fh.read()

    def git(self, *args, cwd=None, check=True):
        proc = subprocess.run(["git"] + list(args), cwd=cwd or self.dir, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if check and proc.returncode:
            self.fail("git %s: %s" % (args, proc.stderr.decode()))
        return proc.stdout

    def cli(self, *args, cwd=None, stdin=None, code=0, env=None):
        proc = subprocess.run([sys.executable, SCRIPT] + list(args), cwd=cwd or self.dir,
                              env=dict(self.env, **(env or {})),
                              input=stdin.encode() if stdin is not None else b"",
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8")
        if code is not None:
            self.assertEqual(proc.returncode, code, out + err)
        self.err = err
        return out

    def json(self, *args, **kwargs):
        return json.loads(self.cli(*args, "--json", **kwargs))

    def init(self, commit=True):
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        # no background gc/maintenance: it races with tests that damage the repository
        self.git("config", "gc.auto", "0")
        self.git("config", "maintenance.auto", "false")
        if commit:
            self.write("a.txt", "one\n")
            self.write("dir/b.txt", "two\n")
            self.write(".gitignore", "*.log\nsecret/\n")
            self.git("add", "-A")
            self.git("commit", "-qm", "first")


class SnapshotRestoreTests(Base):
    def round_trip(self, cwd=None):
        """Change, delete and create files, restore, and compare everything."""
        cwd = cwd or self.dir
        top = os.path.realpath(os.fsdecode(self.git("rev-parse", "--show-toplevel",
                                                    cwd=cwd)).strip())
        names = {"kept file ü.txt": "unicode\n", "plain.txt": "plain\n", "sub/deep/c.txt": "c\n"}
        for name, content in names.items():
            full = os.path.join(top, name)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(content)
        before = self.state(top)
        snap = self.json("snapshot", "--reason", "test", cwd=cwd)
        self.assertTrue(snap["created"])
        self.assertEqual(self.state(top), before, "snapshot changed the repository state")

        os.unlink(os.path.join(top, "kept file ü.txt"))
        shutil.rmtree(os.path.join(top, "sub"))
        with open(os.path.join(top, "plain.txt"), "w") as fh:
            fh.write("overwritten\n")
        with open(os.path.join(top, "new.txt"), "w") as fh:
            fh.write("new\n")

        damaged = self.state(top)
        plan = self.json("restore", snap["id"], "--dry-run", cwd=cwd)
        self.assertEqual(sorted(plan["restore"]), sorted(names))
        self.assertEqual(plan["left_alone"], ["new.txt"])
        self.assertEqual(self.state(top), damaged, "dry run changed something")

        result = self.json("restore", snap["id"], cwd=cwd)
        self.assertEqual(result["not_restored"], [])
        for name, content in names.items():
            with open(os.path.join(top, name), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), content)
        self.assertTrue(os.path.exists(os.path.join(top, "new.txt")))
        os.unlink(os.path.join(top, "new.txt"))
        self.assertEqual(self.state(top)[:3], before[:3])

        # The restore itself can be undone.
        self.json("restore", result["undo_id"], "--delete-new", cwd=cwd)
        self.assertFalse(os.path.exists(os.path.join(top, "sub")))
        with open(os.path.join(top, "new.txt")) as fh:
            self.assertEqual(fh.read(), "new\n")
        return snap

    def state(self, top):
        """Everything a snapshot must leave alone, as bytes."""
        index = os.path.join(top, os.fsdecode(self.git("rev-parse", "--git-path", "index",
                                                       cwd=top)).strip())
        data = b""
        if os.path.exists(index):
            with open(index, "rb") as fh:
                data = fh.read()
            data += str(os.stat(index).st_mtime_ns).encode()
        env = dict(self.env, GIT_OPTIONAL_LOCKS="0")
        status = subprocess.run(["git", "status", "--porcelain", "-z"], cwd=top, env=env,
                                stdout=subprocess.PIPE).stdout
        branches = self.git("for-each-ref", "refs/heads", "refs/tags", "refs/stash", cwd=top)
        head = self.git("rev-parse", "-q", "--verify", "HEAD", cwd=top, check=False)
        return (status, self.git("stash", "list", cwd=top), branches + head, data)

    def test_clean_repository(self):
        self.init()
        self.round_trip()

    def test_no_commits_yet(self):
        self.init(commit=False)
        self.round_trip()

    def test_no_commits_but_staged(self):
        self.init(commit=False)
        self.write("staged.txt", "staged\n")
        self.git("add", "staged.txt")
        self.round_trip()

    def test_staged_changes_and_stash(self):
        self.init()
        self.write("a.txt", "stashed\n")
        self.git("stash")
        self.write("a.txt", "staged\n")
        self.git("add", "a.txt")
        self.write("a.txt", "staged, then edited\n")
        self.git("rm", "-q", "--cached", "dir/b.txt")
        self.round_trip()
        self.assertEqual(self.read("a.txt"), "staged, then edited\n")

    def test_during_a_merge_conflict(self):
        self.init()
        self.git("checkout", "-qb", "other")
        self.write("a.txt", "theirs\n")
        self.git("commit", "-qam", "theirs")
        self.git("checkout", "-q", "main")
        self.write("a.txt", "ours\n")
        self.git("commit", "-qam", "ours")
        self.git("merge", "other", check=False)
        self.assertIn(b"UU a.txt", self.git("status", "--porcelain"))
        self.round_trip()
        self.assertIn(b"UU a.txt", self.git("status", "--porcelain"))
        self.assertIn("<<<<<<<", self.read("a.txt"))

    def test_detached_head(self):
        self.init()
        self.git("checkout", "-q", "--detach")
        self.round_trip()

    def test_from_a_subdirectory(self):
        self.init()
        self.round_trip(cwd=self.path("dir"))

    def test_linked_worktree(self):
        self.init()
        linked = os.path.join(self.tmp, "linked")
        self.git("worktree", "add", "-q", linked, "-b", "side")
        self.round_trip(cwd=linked)
        self.assertEqual(self.json("list")["snapshots"], [])
        self.assertGreater(self.json("list")["other_worktrees"], 0)

    def test_git_reset_hard_is_undone(self):
        self.init()
        self.write("a.txt", "work of an afternoon\n")
        snap = self.json("snapshot")
        self.git("reset", "-q", "--hard")
        self.assertEqual(self.read("a.txt"), "one\n")
        self.cli("restore", snap["id"])
        self.assertEqual(self.read("a.txt"), "work of an afternoon\n")

    def test_snapshot_parent_keeps_the_commit(self):
        self.init()
        head = self.git("rev-parse", "HEAD").strip()
        snap = self.json("snapshot")
        parent = self.git("rev-parse", "refs/backstop/%s^" % snap["id"]).strip()
        self.assertEqual(parent, head)

    def test_single_path_and_path_from_subdirectory(self):
        self.init()
        snap = self.json("snapshot")
        self.write("a.txt", "bad\n")
        self.write("dir/b.txt", "bad\n")
        self.cli("restore", snap["id"], "b.txt", cwd=self.path("dir"))
        self.assertEqual((self.read("a.txt"), self.read("dir/b.txt")), ("bad\n", "two\n"))
        self.cli("restore", snap["id"], self.path("a.txt"))
        self.assertEqual(self.read("a.txt"), "one\n")

    def test_same_size_edit_right_after_git_add(self):
        # The case in which a copied index would wrongly look up to date.
        self.init()
        for number in range(5):
            self.write("a.txt", "v%d-\n" % number)
            self.git("add", "a.txt")
            self.write("a.txt", "w%d-\n" % number)
            snap = self.json("snapshot")
            stored = self.git("show", "refs/backstop/%s:a.txt" % snap["id"])
            self.assertEqual(stored, b"w%d-\n" % number)

    def test_tracked_but_ignored_and_assume_unchanged_files(self):
        self.init()
        self.write("kept.log", "tracked\n")
        self.git("add", "-f", "kept.log")
        self.git("commit", "-qm", "log")
        self.git("update-index", "--assume-unchanged", "a.txt")
        self.write("a.txt", "local edit\n")
        snap = self.json("snapshot")
        ref = "refs/backstop/" + snap["id"]
        self.assertEqual(self.git("show", ref + ":kept.log"), b"tracked\n")
        self.assertEqual(self.git("show", ref + ":a.txt"), b"local edit\n")

    def test_symlink_and_executable_bit(self):
        self.init()
        os.symlink("a.txt", self.path("link"))
        self.write("run.sh", "#!/bin/sh\n")
        os.chmod(self.path("run.sh"), 0o755)
        snap = self.json("snapshot")
        os.unlink(self.path("link"))
        os.unlink(self.path("run.sh"))
        self.cli("restore", snap["id"])
        self.assertEqual(os.readlink(self.path("link")), "a.txt")
        self.assertTrue(os.stat(self.path("run.sh")).st_mode & stat.S_IXUSR)

    def test_ignored_files_are_not_recorded(self):
        self.init()
        self.write("secret/key", "k\n")
        snap = self.json("snapshot")
        names = self.git("ls-tree", "-r", "--name-only", "refs/backstop/" + snap["id"])
        self.assertNotIn(b"secret", names)

    def sparse(self, *flags):
        self.init()
        self.write("e/e.txt", "hidden\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "e")
        self.git("sparse-checkout", "set", "--cone", *flags, "dir")
        self.assertFalse(os.path.exists(self.path("e/e.txt")))
        self.write("e/new.txt", "outside the sparse area\n")
        snap = self.round_trip()
        names = self.git("ls-tree", "-r", "--name-only", "refs/backstop/" + snap["id"])
        self.assertIn(b"e/e.txt", names)
        self.assertIn(b"e/new.txt", names)
        self.assertFalse(os.path.exists(self.path("e/e.txt")))

    def test_sparse_checkout(self):
        self.sparse()

    def test_sparse_index(self):
        self.sparse("--sparse-index")

    def test_nested_repository_and_large_file_are_reported(self):
        self.init()
        self.write(".backstop.json", '{"max_file_mb": 0.001}')
        self.write("big.bin", b"x" * 5000)
        os.mkdir(self.path("nested"))
        self.git("init", "-q", cwd=self.path("nested"))
        self.write("nested/file.txt")
        snap = self.json("snapshot")
        self.assertEqual(len(snap["warnings"]), 2, snap)
        names = self.git("ls-tree", "-r", "--name-only", "refs/backstop/" + snap["id"])
        self.assertNotIn(b"nested", names)
        self.assertNotIn(b"big.bin", names)

    def test_file_ignored_since_the_snapshot_is_saved_before_overwriting(self):
        self.init()
        self.write("notes.txt", "old\n")
        snap = self.json("snapshot")
        self.write(".gitignore", "notes.txt\n")
        self.write("notes.txt", "newer, now ignored\n")
        result = self.json("restore", snap["id"], "notes.txt")
        self.assertEqual(self.read("notes.txt"), "old\n")
        kept = self.git("show", "refs/backstop/%s:notes.txt" % result["undo_id"])
        self.assertEqual(kept, b"newer, now ignored\n")

    def test_folder_in_the_way_is_not_destroyed(self):
        self.init()
        snap = self.json("snapshot")
        os.unlink(self.path("a.txt"))
        self.write("a.txt/precious.log", "ignored file\n")
        result = self.json("restore", snap["id"], code=2)
        self.assertEqual([p["path"] for p in result["not_restored"]], ["a.txt"])
        self.assertEqual(self.read("a.txt/precious.log"), "ignored file\n")

    def test_link_in_the_way_is_not_followed(self):
        self.init()
        outside = os.path.join(self.tmp, "outside")
        os.mkdir(outside)
        with open(os.path.join(outside, "b.txt"), "w") as fh:
            fh.write("not ours\n")
        snap = self.json("snapshot")
        shutil.rmtree(self.path("dir"))
        os.symlink(outside, self.path("dir"))
        self.json("restore", snap["id"], code=2)
        with open(os.path.join(outside, "b.txt")) as fh:
            self.assertEqual(fh.read(), "not ours\n")

    def test_dedupe(self):
        self.init()
        first = self.json("snapshot")
        second = self.json("snapshot")
        self.assertFalse(second["created"])
        self.assertEqual(first["id"], second["id"])
        self.write("a.txt", "changed\n")
        self.assertTrue(self.json("snapshot")["created"])
        self.assertEqual(len(self.json("list")["snapshots"]), 2)

    def test_pruning_keeps_the_newest_100(self):
        self.init()
        head = self.git("rev-parse", "HEAD").decode().strip()
        for number in range(1, 105):
            self.git("update-ref", "refs/backstop/20200101T000000Z-%d" % number, head)
        self.git("update-ref", "refs/backstop/not-ours", head)
        self.write("a.txt", "changed\n")
        snap = self.json("snapshot")
        refs = self.git("for-each-ref", "--format=%(refname)", "refs/backstop").decode().split()
        ids = [r[len("refs/backstop/"):] for r in refs]
        self.assertIn("not-ours", ids)
        ids.remove("not-ours")
        self.assertEqual(len(ids), 100)
        self.assertIn(snap["id"], ids)
        self.assertNotIn("20200101T000000Z-5", ids)
        self.assertIn("20200101T000000Z-6", ids)

    def test_oldest_snapshot_can_be_restored_when_the_store_is_full(self):
        self.init()
        head = self.git("rev-parse", "HEAD").decode().strip()
        for number in range(1, 101):
            self.git("update-ref", "refs/backstop/20200101T000000Z-%d" % number, head)
        self.write("a.txt", "changed\n")
        self.cli("restore", "20200101T000000Z-1")
        self.assertEqual(self.read("a.txt"), "one\n")
        self.git("rev-parse", "--verify", "refs/backstop/20200101T000000Z-1")

    def test_list_and_diff(self):
        self.init()
        snap = self.json("snapshot", "--reason", "before cleanup")
        self.write("a.txt", "changed\n")
        os.unlink(self.path("dir/b.txt"))
        self.write("c.txt")
        row = self.json("list")["snapshots"][0]
        self.assertEqual((row["reason"], row["differs"]), ("before cleanup", 3))
        changes = {c["path"]: c["status"] for c in self.json("diff", snap["id"])["changes"]}
        self.assertEqual(changes, {"a.txt": "changed", "dir/b.txt": "deleted",
                                   "c.txt": "created"})
        self.assertIn("+changed", self.cli("diff", "latest", "a.txt", "--patch"))
        self.assertNotIn("c.txt", self.cli("diff", "latest", "a.txt", "--patch"))

    def test_read_commands_write_no_objects(self):
        self.init()
        snap = self.json("snapshot")
        self.write("a.txt", "never stored\n")
        before = self.git("count-objects", "-v")
        self.cli("list")
        self.cli("diff", snap["id"], "--patch")
        self.cli("restore", snap["id"], "--dry-run")
        self.assertEqual(self.git("count-objects", "-v"), before)

    def test_usage_errors(self):
        self.init()
        self.cli("restore", "20200101T000000Z-1", code=1)
        self.cli("restore", "../../heads/main", code=1)
        self.json("snapshot")
        self.cli("restore", "latest", "../outside", code=1)
        self.cli("restore", "latest", "never-existed.txt", code=1)
        self.cli("nonsense", code=1)
        self.cli(code=1)

    def test_repository_hooks_do_not_run(self):
        self.init()
        hook = self.path(".git/hooks/post-index-change")
        os.makedirs(os.path.dirname(hook), exist_ok=True)
        with open(hook, "w") as fh:
            fh.write("#!/bin/sh\ntouch hook-ran\n")
        os.chmod(hook, 0o755)
        self.write("a.txt", "changed\n")
        self.json("snapshot")
        self.assertFalse(os.path.exists(self.path("hook-ran")))

    def test_credentials_are_not_stored_in_the_reason(self):
        text = backstop.redact("curl -H 'Authorization: Bearer abcdef123456' "
                               "https://user:hunter2@host/ API_KEY=s3cr3t --password=pw")
        for secret in ("abcdef123456", "hunter2", "s3cr3t", "=pw"):
            self.assertNotIn(secret, text)


class CopyModeTests(Base):
    def test_round_trip(self):
        self.write("my file ü.txt", "one\n")
        self.write("dir/b.txt", "two\n")
        self.write("other.txt", "not named\n")
        self.cli("snapshot", code=1)
        snap = self.json("snapshot", "--paths", "my file ü.txt", "dir")
        self.assertEqual(snap["files"], 2)
        self.assertFalse(self.json("snapshot", "--paths", "my file ü.txt", "dir")["created"])
        os.unlink(self.path("my file ü.txt"))
        self.write("dir/b.txt", "bad\n")
        self.assertEqual(self.json("list")["snapshots"][0]["differs"], 2)
        plan = self.json("restore", snap["id"], "--dry-run")
        self.assertEqual(len(plan["restore"]), 2)
        self.assertFalse(os.path.exists(self.path("my file ü.txt")))
        result = self.json("restore", snap["id"])
        self.assertEqual(self.read("my file ü.txt"), "one\n")
        self.assertEqual(self.read("dir/b.txt"), "two\n")
        self.json("restore", result["undo_id"])
        self.assertEqual(self.read("dir/b.txt"), "bad\n")

    def test_size_cap_and_outside_paths_are_reported(self):
        self.write(".backstop.json", '{"max_file_mb": 0.001}')
        self.write("big.bin", b"x" * 5000)
        self.write("small.txt")
        outside = os.path.join(self.tmp, "outside.txt")
        with open(outside, "w") as fh:
            fh.write("x")
        snap = self.json("snapshot", "--paths", "big.bin", "small.txt", outside)
        self.assertEqual(snap["files"], 1)
        self.assertEqual(len(snap["warnings"]), 2)

    def test_old_copies_are_pruned(self):
        self.write("a.txt", "0")
        with mock.patch.object(backstop, "KEEP", 3):
            store = backstop.CopyStore(self.dir)
            for number in range(6):
                self.write("a.txt", str(number))
                store.snapshot([self.path("a.txt")], "n%d" % number)
            self.assertEqual([s["reason"] for s in store.snapshots()], ["n3", "n4", "n5"])


class ShellReadingTests(unittest.TestCase):
    ROOT = "/work/project"

    def read_only(self, command):
        return backstop.is_read_only(*backstop.flatten(command, self.ROOT))

    def ask(self, command, root=None):
        with mock.patch.dict(os.environ, {"HOME": "/home/dev"}):
            simples, _ = backstop.flatten(command, root or self.ROOT)
            return backstop.ask_reason(simples, root or self.ROOT, (root or self.ROOT) + "/.git")

    def test_read_only_commands(self):
        for command in (
                "ls -la", "cat a.txt | grep -n 'x > y' | head -5", "git status", "git log --oneline",
                "git -C sub diff HEAD~1", "git diff 2>&1", "grep -r foo . 2>/dev/null",
                "cd src && ls", "find . -name '*.py' | wc -l", "sed -n '1,20p' a.txt",
                "LC_ALL=C sort a.txt | uniq -c", "for f in a b; do cat $f; done",
                "node --version", "git branch --show-current", "git stash list", "echo 'rm -rf /'",
                "[ -f a.txt ] && echo yes", "ls # rm a.txt", "command -v python3"):
            self.assertTrue(self.read_only(command), command)

    def test_commands_that_may_change_files(self):
        for command in (
                "rm a.txt", "sed -i 's/a/b/' a.txt", "echo hi > a.txt", "echo hi >> a.txt",
                "cat <<EOF > a.txt\nhello\nEOF", "git reset --hard", "git checkout .",
                "git clean -fd", "git stash", "rsync -a --delete a/ b/", "mv a b", "python x.py",
                "npm test", "ls\nrm a.txt", "ls; rm a.txt", "ls && rm a.txt", "ls || rm a",
                "ls & rm a", "echo $(rm a.txt)", "echo `rm a.txt`", "find . -name x -delete",
                "find . -exec rm {} +", "sort -o a.txt a.txt", "cat a | tee b", "ls | xargs rm",
                "bash -c 'rm a'", "sudo rm a", "env X=1 rm a", "git diff --output=a.txt",
                "echo 'unfinished", "cat <<EOF\nnever closed", "uniq a.txt b.txt", "x() { ls; }",
                "git branch -D old", "timeout 5 rm a", "if true; then rm a; fi", "ls &> out.txt",
                "eval 'rm a'", "git -c alias.x=y status", "./ls-script --version", "awk 1 a"):
            self.assertFalse(self.read_only(command), command)

    def test_ask_hits(self):
        for command in (
                "rm -rf /", "rm -rf /*", "rm -rf ~", "rm -rf ~/", "rm -fr ~/Documents",
                "rm -r -f ..", "rm -rf ../other", "rm -rf $HOME/x", 'rm -rf "$HOME"',
                "rm --recursive --force /opt/data", "sudo rm -rf /var/lib/x",
                "cd .. && rm -rf other", "rm -rf build/../../x", "rm -rf ../*",
                'rm -rf "$UNSET"/*', "D=/opt/x; rm -rf $D", "bash -c 'rm -rf ~'",
                "ls && rm -rf /opt/data", "rm -rf .git", "rm -rf .", "rm -rf /work/project",
                "rm -rf .*", "echo $(rm -rf ~)", "find ~ -name '*.x' -delete",
                "find /opt -type f -exec rm {} +", "find . -delete", "rm -rf /tmp", "rm -rf /tmp/*",
                "git push --force origin main", "git push -f origin master",
                "git push --force-with-lease origin HEAD:main", "git push origin +main",
                "git push --force-with-lease=main origin main", "git push --mirror",
                "git push -fu origin refs/heads/main", "git push --force --all",
                "git clean -fdx", "git clean -xdf",
                "diskutil eraseDisk JHFS+ X disk2", "diskutil apfs deleteContainer disk3",
                "mkfs.ext4 /dev/sdb1", "mkfs -t ext4 /dev/sdb1", "newfs_apfs disk2",
                "dd if=x.img of=/dev/disk2 bs=1m", "sudo dd if=/dev/zero of=/dev/sda",
                "cat x.img > /dev/sda",
                "psql -c 'DROP TABLE users'", "mysql -e 'drop database shop'",
                "echo 'DROP TABLE users;' | psql db", "psql db <<EOF\nDROP TABLE users;\nEOF",
                "sqlite3 app.db 'DROP TABLE IF EXISTS t'", "psql -c 'TRUNCATE users'",
                "mysql -e 'TRUNCATE TABLE users'", "psql <<< 'drop schema x cascade'",
                "docker exec -i db psql -c 'DROP TABLE t'",
                "docker exec db sh -c \"psql -c 'DROP TABLE t'\"", "dropdb shop"):
            self.assertIsNotNone(self.ask(command), command)

    def test_ask_near_misses(self):
        for command in (
                "rm -rf node_modules", "rm -rf ./build", "rm -rf /work/project/dist", "rm -rf *",
                "rm -rf ./*", "rm -rf build/*", "cd sub && rm -rf ../build", "rm a.txt",
                "rm ../a.txt", "rm -rf $BUILD_DIR", "D=build; rm -rf $D", "rm -rf /tmp/scratch-1",
                "echo 'rm -rf /'", "git commit -m 'rm -rf ~'", "grep -r 'rm -rf /' .",
                "cat <<EOF > notes.md\nrm -rf /\nDROP TABLE users;\nEOF", "rm -rf -- -odd-name",
                "find . -name '*.pyc' -delete", "find ~ -name x", "rm -rf .cache .pytest_cache",
                "git push", "git push origin main", "git push --force origin feature",
                "git push --force-with-lease origin fix/main", "git push -u origin main",
                "git push origin main --force-if-includes", "git clean -fd", "git clean -ndx",
                "diskutil list", "diskutil info disk2", "dd if=/dev/zero of=file.img",
                "dd if=x of=/dev/null", "ls /dev/disk2", "echo mkfs",
                "psql -c 'SELECT 1'", "psql -c 'select * from truncate_log'",
                "grep -r 'DROP TABLE' migrations/", "truncate -s 0 app.log",
                "psql -c 'SELECT 1' && grep 'DROP TABLE' x.sql",
                "echo 'DROP TABLE x' > down.sql", "docker compose up"):
            self.assertIsNone(self.ask(command), command)


class HookPreBashTests(Base):
    def hook(self, command, cwd=None, code=0, **extra):
        data = {"session_id": "abc123", "transcript_path": "/x/y.jsonl", "cwd": cwd or self.dir,
                "permission_mode": "default", "hook_event_name": "PreToolUse",
                "tool_name": "Bash", "tool_use_id": "toolu_01",
                "tool_input": {"command": command, "description": "d", "timeout": 120000}}
        data.update(extra)
        out = self.cli("hook", "pre-bash", stdin=json.dumps(data), cwd=self.tmp, code=code)
        return json.loads(out) if out else None

    def count(self):
        return len(self.json("list")["snapshots"])

    def test_read_only_takes_no_snapshot(self):
        self.init()
        self.assertIsNone(self.hook("git status && ls -la"))
        self.assertEqual(self.count(), 0)

    def test_mutating_command_is_recorded_silently(self):
        self.init()
        self.write("draft.txt", "untracked\n")
        self.assertIsNone(self.hook("rm draft.txt"))
        os.unlink(self.path("draft.txt"))
        self.assertEqual(self.json("list")["snapshots"][0]["reason"], "rm draft.txt")
        self.cli("restore", "latest")
        self.assertEqual(self.read("draft.txt"), "untracked\n")

    def test_inside_the_project_is_allowed(self):
        self.init()
        for command in ("rm -rf node_modules", "rm -rf ./build"):
            self.assertIsNone(self.hook(command))
        self.assertEqual(self.count(), 1)

    def test_ask_uses_the_documented_fields_and_still_snapshots(self):
        self.init()
        out = self.hook("rm -rf /opt/somewhere")["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("/opt/somewhere", out["permissionDecisionReason"])
        self.assertEqual(self.count(), 1)

    def test_force_push_uses_the_current_branch(self):
        self.init()
        self.assertIn("main", json.dumps(self.hook("git push --force")))
        self.assertIsNotNone(self.hook('git push -f origin "$(git branch --show-current)"'))
        self.git("checkout", "-qb", "feature")
        self.assertIsNone(self.hook("git push --force"))
        self.git("update-ref", "refs/remotes/origin/trunk", "HEAD")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        self.assertIsNotNone(self.hook("git push --force origin trunk"))

    def test_other_tools_and_odd_input(self):
        self.init()
        self.assertIsNone(self.hook("rm a.txt", tool_name="Read"))
        self.assertIsNone(self.hook("rm a.txt", tool_input={}))
        self.assertIsNone(self.hook("rm a.txt", tool_input=None))
        self.assertIsNone(self.hook("", tool_input={"command": 5}))
        self.assertEqual(self.count(), 0)

    def test_malformed_json_exits_0(self):
        for text in ("", "not json", "{", "[]", "null", "\x00\xff"):
            out = self.cli("hook", "pre-bash", stdin=text, code=0)
            self.assertNotIn("permissionDecision", out)
            self.cli("hook", "stop", stdin=text, code=0)

    def test_broken_repository_exits_0_and_says_so(self):
        self.init()
        shutil.rmtree(self.path(".git/objects"), ignore_errors=True)
        self.write(".git/HEAD", "garbage")
        out = self.hook("rm a.txt")
        self.assertIn("no snapshot was taken", out["systemMessage"])
        self.assertIn("no snapshot was taken", out["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("permissionDecision", out["hookSpecificOutput"])

    def test_missing_folder_exits_0(self):
        self.assertIsNotNone(self.hook("rm a.txt", cwd=os.path.join(self.tmp, "gone")))

    def test_broken_index_exits_0(self):
        self.init()
        self.write(".git/index", "garbage")
        self.assertIn("no snapshot", self.hook("rm a.txt")["systemMessage"])

    def test_file_limit_and_time_budget(self):
        self.init()
        self.write(".backstop.json", '{"max_files": 2}')
        self.assertIn("limit of 2", self.hook("rm a.txt")["systemMessage"])
        self.write(".backstop.json", '{"snapshot_seconds": 0.0001}')
        self.assertIn("took longer", self.hook("rm a.txt")["systemMessage"])
        self.write(".backstop.json", "{broken")
        self.assertIn(".backstop.json", self.hook("rm a.txt")["systemMessage"])

    def test_outside_git_copies_the_named_files(self):
        self.write("a b.txt", "one\n")
        self.write("c1.md", "c\n")
        self.assertIsNone(self.hook("rm 'a b.txt' c*.md"))
        os.unlink(self.path("a b.txt"))
        os.unlink(self.path("c1.md"))
        self.cli("restore", "latest")
        self.assertEqual((self.read("a b.txt"), self.read("c1.md")), ("one\n", "c\n"))
        self.assertIsNone(self.hook("echo new > c1.md"))
        self.assertEqual(self.json("list")["snapshots"][0]["reason"], "echo new > c1.md")

    def test_outside_git_notice_appears_once_per_session(self):
        self.assertIn("not a git repository", self.hook("make all")["systemMessage"])
        self.assertIsNone(self.hook("make all"))
        self.assertIsNotNone(self.hook("make all", session_id="another"))


class HookStopTests(Base):
    def stop(self, active=False, session="s1"):
        data = {"session_id": session, "transcript_path": "~/t.jsonl", "cwd": self.dir,
                "permission_mode": "default", "hook_event_name": "Stop",
                "stop_hook_active": active, "last_assistant_message": "Done!",
                "background_tasks": [], "session_crons": []}
        out = self.cli("hook", "stop", stdin=json.dumps(data), cwd=self.tmp)
        return json.loads(out) if out else None

    def config(self, **values):
        self.write(".backstop.json", json.dumps(values))

    def runs(self):
        path = os.path.join(self.tmp, "runs")
        if not os.path.exists(path):
            return 0
        with open(path) as fh:
            return len(fh.read())

    def counted(self, command):
        return "printf x >> '%s'; %s" % (os.path.join(self.tmp, "runs"), command)

    def test_no_config_is_silent(self):
        self.init()
        self.assertIsNone(self.stop())
        self.config(timeout=5)
        self.assertIsNone(self.stop())

    def test_passing_run_is_recorded_until_a_file_changes(self):
        self.init()
        self.config(verify=self.counted("true"))
        self.assertIn("passed", self.stop()["systemMessage"])
        self.assertIsNone(self.stop())
        self.assertEqual(self.runs(), 1)
        self.write("a.txt", "changed\n")
        self.assertIn("passed", self.stop()["systemMessage"])
        self.assertEqual(self.runs(), 2)

    def test_command_that_writes_files_does_not_rerun_forever(self):
        self.init()
        self.config(verify=self.counted("date > report.txt"))
        self.stop()
        self.assertIsNone(self.stop())

    def test_failure_blocks_with_the_last_lines(self):
        self.init()
        self.config(verify="i=0; while [ $i -lt 100 ]; do i=$((i+1)); echo line-$i; done; exit 3")
        out = self.stop()
        self.assertEqual(out["decision"], "block")
        self.assertIn("exit code 3", out["reason"])
        self.assertIn("line-100", out["reason"])
        self.assertIn("line-61\n", out["reason"])
        self.assertNotIn("line-60\n", out["reason"])

    def test_max_blocks(self):
        self.init()
        self.config(verify="false")
        self.assertEqual(self.stop()["decision"], "block")
        self.assertEqual(self.stop(active=True)["decision"], "block")
        out = self.stop(active=True)
        self.assertNotIn("decision", out)
        self.assertIn("STILL FAILING", out["systemMessage"])
        # Same files, new turn: report, but do not start another round.
        self.assertNotIn("decision", self.stop())
        self.write("a.txt", "changed\n")
        self.assertEqual(self.stop()["decision"], "block")

    def test_max_blocks_from_config(self):
        self.init()
        self.config(verify="false", max_blocks=0)
        self.assertNotIn("decision", self.stop())
        self.config(verify="false", max_blocks=1)
        self.assertEqual(self.stop()["decision"], "block")
        self.assertNotIn("decision", self.stop(active=True))

    def test_loop_field_wins_when_the_count_cannot_be_stored(self):
        self.init()
        self.config(verify="false")
        with open(os.path.join(self.tmp, "state"), "w") as fh:
            fh.write("a file where the folder should be")
        self.assertEqual(self.stop()["decision"], "block")
        self.assertNotIn("decision", self.stop(active=True))

    def test_fixed_after_block(self):
        self.init()
        self.config(verify="grep -q fixed a.txt")
        self.assertEqual(self.stop()["decision"], "block")
        self.write("a.txt", "fixed\n")
        self.assertIn("passed", self.stop(active=True)["systemMessage"])

    def test_timeout_stops_children_too(self):
        self.init()
        self.config(verify="echo started; (sleep 3; touch late) & sleep 30", timeout=1)
        started = time.time()
        out = self.stop()
        self.assertLess(time.time() - started, 10)
        self.assertIn("1 s timeout", out["reason"])
        self.assertIn("started", out["reason"])
        time.sleep(3)
        self.assertFalse(os.path.exists(self.path("late")))

    def test_outside_git_and_broken_config(self):
        self.config(verify=self.counted("true"))
        self.assertIn("passed", self.stop()["systemMessage"])
        self.assertIsNone(self.stop())
        self.write("new.txt")
        self.assertIsNotNone(self.stop())
        self.write(".backstop.json", "{oops")
        self.assertIn("cannot be read", self.stop()["systemMessage"])
        self.config(verify=5)
        self.assertNotIn("decision", self.stop())


def make_zip(path, members):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)


def make_docx(path, paragraphs):
    body = "".join("<w:p>%s</w:p>" % "".join("<w:r><w:t xml:space=\"preserve\">%s</w:t></w:r>" % r
                                             for r in ([p] if isinstance(p, str) else p))
                   for p in paragraphs)
    make_zip(path, {"[Content_Types].xml": "<Types/>",
                    "word/document.xml": "<w:document><w:body>%s</w:body></w:document>" % body})


def make_xlsx(path):
    make_zip(path, {
        "xl/workbook.xml": '<workbook><sheets><sheet name="Prices &amp; more" sheetId="1" '
                           'r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships><Relationship Id="rId1" '
                                      'Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/sharedStrings.xml": "<sst><si><t>Item</t></si><si><r><t>Lorem </t></r>"
                                "<r><t>ipsum</t></r></si></sst>",
        "xl/worksheets/sheet1.xml":
            '<worksheet><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" s="1"/>'
            '<c r="C1"><v>1290.5</v></c></row><row r="3"><c r="B3" t="s"><v>1</v></c>'
            '<c r="C3" t="inlineStr"><is><t>TODO</t></is></c></row></sheetData></worksheet>'})


class ScanPatternTests(unittest.TestCase):
    def found(self, text, ext=".txt"):
        reader = {".md": backstop.markdown_lines, ".html": backstop.html_lines}.get(
            ext, lambda t: [backstop.Line(n, "line %d" % n, x)
                            for n, x in enumerate(t.split("\n"), 1)])
        return [(f["category"], f["severity"]) for f in backstop.find_placeholders(reader(text))]

    CASES = {
        "bracket": (["Owner: [Inhaber]", "Mail: [E-Mail-Adresse]", "Dear [Name],", "[Your Company]",
                     "[COMPANY NAME]", "[First name] [Last name]", "Hi <your company>",
                     "[Straße, PLZ Ort]", "[Ad Soyad]", "[insert date here]", "[Name]: please sign",
                     "[USt-IdNr. gemäß § 27a UStG]", "[VAT ID according to section 27a]"],
                    ["[1]", "[x] done", "see [name](https://a.de)", "items[name]", "user[email]",
                     "[our terms of use]", "[email protected]", "[name]: https://a.de",
                     "<address>", "<customer-card>", "[sic]", "a < b and c > d", "[Company profile]",
                     "[gemäß § 5 DDG]"]),
        "template": (["Hello {{name}}", "Hello {{ customer.name }}", "Path ${HOME} here"],
                     ["{name}", "$5 {a}", "costs $20", "${{ matrix.os }}", "{{}}"]),
        "lorem": (["Lorem ipsum dolor", "LOREM IPSUM", "dolor sit amet"],
                  ["Lorem Smith", "the dolor", "ipsum"]),
        "identity": (["Max Mustermann", "Erika Musterfrau", "Musterstraße 1", "Musterstr. 5",
                      "Muster GmbH", "John Doe", "jane doe", "Acme Inc.", "Foo Bar", "foobar"],
                     ["Max Müller", "Musterung", "John Dover", "ACME protocol", "acme.sh",
                      "food bar", "Mustermannheim", "das Muster"]),
        "domain": (["info@example.com", "www.example.org", "test@firma.de", "yourdomain.com",
                    "your-company.com", "beispiel.de"],
                   ["myexample.com", "contest@firma.de", "latest@firma.de", "example.community",
                    "an example. Common", "example-company.fr", "zum Beispiel. Der"]),
        "number": (["Tel. 000-0000", "+49 000 000000", "Tel: 0711 123456", "+49 711 1234567",
                    "Call 123-456-7890", "555-0123", "DE00 0000 0000 0000 0000 00",
                    "DE12 1234 5678 9012 3456 78", "DE89 3704 0044 0532 0130 00", "VAT DE123456789",
                    "00000000"],
                   ["1 000 000 EUR", "1000000", "2 500 000 000", "10.000.000", "0.123456",
                    "#000000", "+49 711 482913", "DE44 5001 0517 5407 3249 31", "order 8123456",
                    "00:00:00", "2000-01-01", "1555-01234", "DE811907980", "a000000b", "0,000000"]),
        "todo": (["TODO: price", "FIXME", "Price TBD", "XXX", "Bitte ausfüllen", "to be confirmed",
                  "wird noch ergänzt", "doldurulacak"],
                 ["todo el mundo", "to-do list", "XXL", "XX", "TODOS", "bitte schön",
                  "to be honest"]),
        "placeholder": (["PLACEHOLDER", "placeholder text", "Blindtext", "Your text here",
                         "insert your logo here"],
                        ["a placeholder in the code", "your friends are here", "insert the key"]),
        "fill": (["Price: ???", "Total: ________ EUR"],
                 ["What???", "really??", "snake_case", "____", "__init__", "a_____b"]),
    }

    def test_categories(self):
        for category, (hits, misses) in self.CASES.items():
            for text in hits:
                self.assertIn((category, "normal"), self.found(text), text)
            for text in misses:
                self.assertEqual(self.found(text), [], text)

    def test_low_severity(self):
        self.assertEqual(self.found("Signature: ____________"), [("fill", "low")])
        self.assertEqual(self.found("Mario Rossi"), [("identity", "low")])
        self.assertEqual(self.found("```\ncurl example.com\n```", ".md"), [("domain", "low")])
        self.assertEqual(self.found("Run `curl example.com` now", ".md"), [("domain", "low")])
        self.assertEqual(self.found("Write to info@example.com", ".md"), [("domain", "normal")])
        self.assertEqual(self.found("```\nx\n```\nexample.com", ".md"), [("domain", "normal")])

    def test_html(self):
        page = """<style>.a[name] { }</style>
<script>
var x = "${VAR}"; // TODO
</script>
<input placeholder="Your name" name="user[email]">
<!-- TODO: later -->
<p>Musterstra&szlig;e 1</p>
<p>&lt;your company&gt;</p>
<script type="application/ld+json">{"email": "info@example.com"}</script>"""
        lines = [(f["line"], f["category"], f["severity"])
                 for f in backstop.find_placeholders(backstop.html_lines(page))]
        self.assertEqual(lines, [(6, "todo", "low"), (7, "identity", "normal"),
                                 (8, "bracket", "normal"), (9, "domain", "normal")])

    def test_inline_ignore(self):
        self.assertEqual(self.found("Lorem ipsum <!-- backstop: ignore -->"), [])


class ScanFileTests(Base):
    def test_exit_codes_and_report(self):
        self.write("ok.md", "All good.\n")
        self.assertIn("0 placeholders in 1 file", self.cli("scan", "."))
        self.write("imprint.html", "<p>\nOwner: [Inhaber]</p>\n")
        out = self.cli("scan", ".", code=2)
        self.assertIn("imprint.html:2  bracket  [Inhaber]", out)
        data = self.json("scan", ".", code=2)
        self.assertEqual((data["findings"][0]["line"], data["ok"]), (2, False))
        self.cli("scan", "missing.md", code=1)

    def test_code_and_folders_are_skipped(self):
        self.write("app.py", "# TODO\n")
        self.write("node_modules/x/README.md", "TODO\n")
        self.write("dist/index.html", "TODO\n")
        self.write("vendor/a.md", "TODO\n")
        self.assertEqual(self.json("scan", ".")["skipped"], 1)
        self.assertEqual(len(self.json("scan", ".", "--include-code", code=2)["findings"]), 1)
        self.cli("scan", "app.py", code=2)      # named explicitly

    def test_backstopignore(self):
        for name in ("templates/a.md", "docs/deep/b.md", "c.draft.md", "d.md"):
            self.write(name, "TODO\n")
        self.write(".backstopignore", "# comment\ntemplates/\ndocs/deep\n*.draft.md\n")
        for args, cwd in ((["."], None), ([self.dir], self.tmp)):
            files = [f["file"] for f in self.json("scan", *args, cwd=cwd, code=2)["findings"]]
            self.assertEqual([os.path.basename(f) for f in files], ["d.md"])
        self.cli("scan", "templates/a.md")

    def test_docx_with_split_runs(self):
        make_docx(self.path("offer.docx"), ["Offer", ["Dear Max Muster", "mann,"], "Total &amp; tax"])
        data = self.json("scan", "offer.docx", code=2)
        self.assertEqual([(f["match"], f["where"]) for f in data["findings"]],
                         [("Max Mustermann", "paragraph 2")])
        make_docx(self.path("offer.docx"), ["Offer", "Dear Ms Weber,"])
        self.cli("scan", "offer.docx")

    def test_xlsx(self):
        make_xlsx(self.path("list.xlsx"))
        data = self.json("scan", "list.xlsx", code=2)
        self.assertEqual([(f["match"], f["where"]) for f in data["findings"]],
                         [("Lorem ipsum", "Prices & more!B3"), ("TODO", "Prices & more!C3")])

    def test_pptx(self):
        make_zip(self.path("deck.pptx"), {
            "ppt/presentation.xml": "<p/>",
            "ppt/slides/slide2.xml": "<p:sld><a:p><a:r><a:t>Click: TBD</a:t></a:r></a:p></p:sld>"})
        data = self.json("scan", "deck.pptx", code=2)
        self.assertEqual(data["findings"][0]["where"], "slide2 paragraph 1")

    def test_unreadable_files_are_named(self):
        self.write("broken.docx", "not a zip")
        self.write("doc.pdf", "%PDF-1.4\n")
        data = self.json("scan", ".", env={"PATH": "/nonexistent"})
        self.assertEqual([u["file"] for u in data["not_scanned"]], ["./broken.docx", "./doc.pdf"])
        self.assertIn("pdftotext", data["not_scanned"][1]["why"])

    def test_other_encodings(self):
        self.write("a.txt", "Musterstraße".encode("cp1252"))
        self.write("b.txt", "Musterstraße".encode("utf-16"))
        self.assertEqual(len(self.json("scan", ".", code=2)["findings"]), 2)


def make_pdf(text):
    """A one-page PDF with a correct cross-reference table."""
    stream = b"BT /F1 12 Tf 72 700 Td (" + text.encode("latin-1") + b") Tj ET"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
               b"/Resources << /Font << /F1 5 0 R >> >> >>",
               b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    start = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % start


class PresendTests(Base):
    def check(self, *args, code=0):
        data = self.json("presend", *args, code=code)
        return data, {(c["status"], c["check"]) for f in data["files"] for c in f["checks"]}

    def test_missing_empty_and_corrupt(self):
        self.assertIn(("FAIL", "exists"), self.check("none.pdf", code=2)[1])
        self.write("empty.pdf", "")
        self.assertIn(("FAIL", "size"), self.check("empty.pdf", code=2)[1])
        for name, content in (("a.docx", b"PK nonsense"), ("b.pdf", b"<html>error page</html>"),
                              ("c.pdf", make_pdf("Hello")[:300]), ("d.png", b"GIF89a....."),
                              ("e.png", b"\x89PNG\r\n\x1a\n cut off"), ("f.jpg", b"text"),
                              ("g.zip", b"text")):
            self.write(name, content)
            self.assertIn(("FAIL", "opens"), self.check(name, code=2)[1], name)
        make_zip(self.path("h.docx"), {"readme.txt": "a zip, but not a document"})
        self.assertIn(("FAIL", "opens"), self.check("h.docx", code=2)[1])

    def test_damaged_member_in_docx(self):
        make_docx(self.path("a.docx"), ["Hello " * 500])
        with open(self.path("a.docx"), "rb") as fh:
            data = bytearray(fh.read())
        spot = data.index(b"word/document.xml") + 25
        data[spot:spot + 4] = b"\xff\xff\xff\xff"
        self.write("a.docx", bytes(data))
        self.assertIn(("FAIL", "opens"), self.check("a.docx", code=2)[1])

    def test_good_files(self):
        make_docx(self.path("offer.docx"), ["Dear Ms Weber,", "Total: 1.290,00 EUR"])
        data, checks = self.check("offer.docx", "--recipient", "Anna Weber",
                                  "--expect", "1.290,00\u00a0eur", "--forbid", "Schmidt")
        self.assertEqual(checks, {("OK", c) for c in ("size", "opens", "placeholder", "expect",
                                                      "forbid")} | {("WARN", "recipient")})
        _, checks = self.check("offer.docx", "--recipient", "Weber")
        self.assertIn(("OK", "recipient"), checks)
        self.write("pic.gif", b"GIF89a" + b"\0" * 20)
        self.assertIn(("OK", "opens"), self.check("pic.gif")[1])

    @unittest.skipUnless(shutil.which("pdftotext") and shutil.which("pdfinfo"), "needs poppler")
    def test_pdf_with_poppler(self):
        self.write("a.pdf", make_pdf("Offer for Nordlicht, total 1290"))
        data, checks = self.check("a.pdf", "--expect", "total 1290")
        self.assertIn(("OK", "expect"), checks)
        self.assertIn("1 page", json.dumps(data))
        self.write("b.pdf", make_pdf("Offer for John Doe"))
        self.assertIn(("FAIL", "placeholder"), self.check("b.pdf", code=2)[1])

    def test_expect_and_forbid(self):
        self.write("a.html", "<p>Total <b>12</b>90 EUR for Nordlicht</p>")
        self.assertIn(("OK", "expect"), self.check("a.html", "--expect", "1290 EUR")[1])
        self.assertIn(("FAIL", "expect"), self.check("a.html", "--expect", "1390", code=2)[1])
        self.assertIn(("FAIL", "forbid"), self.check("a.html", "--forbid", "nordlicht", code=2)[1])
        self.write("offer-schmidt.txt", "neutral\n")
        self.assertIn(("FAIL", "forbid"),
                      self.check("offer-schmidt.txt", "--forbid", "Schmidt", code=2)[1])
        self.write("p.gif", b"GIF89a" + b"\0" * 20)     # not checkable is not a pass
        self.assertIn(("FAIL", "expect"), self.check("p.gif", "--expect", "x", code=2)[1])

    def test_wrong_recipient(self):
        cases = (("Dear Mr Smith,", "Weber", True), ("Dear Mr Weber,", "Weber", False),
                 ("Sehr geehrte Frau Schulz,", "Weber", True),
                 ("Sehr geehrte Damen und Herren,", "Weber", False),
                 ("Sayın Ayşe Demir,", "Mehmet Kaya", True), ("Sayın Mehmet Bey,", "Mehmet", False),
                 ("Hello Anna, how are you?", "Weber", True), ("Dear customer,", "Weber", False),
                 ("Dear Sir or Madam,", "Weber", False), ("Hello world", "Weber", False),
                 ("say hello to them", "Weber", False), ("Hello Weber", "WEBER", False))
        for text, recipient, wrong in cases:
            lines = [backstop.Line(1, "line 1", text)]
            self.assertEqual(bool(backstop.wrong_salutations(lines, [recipient])), wrong, text)
        self.write("a.txt", "Dear Mr Smith,\n")
        out = self.cli("presend", "a.txt", "--recipient", "Weber", code=2)
        self.assertIn('addressed to "Smith" at line 1', out)

    def test_newer_sibling(self):
        now = time.time()

        def siblings(name, *others):
            folder = tempfile.mkdtemp(dir=self.dir)
            for offset, other in enumerate((name,) + others):
                full = os.path.join(folder, other)
                with open(full, "w") as fh:
                    fh.write("x")
                os.utime(full, (now, now))
            return [n for n, _ in backstop.newer_siblings(os.path.join(folder, name))]

        self.assertEqual(siblings("offer-v2.pdf", "offer-v3.pdf", "offer-v1.pdf"),
                         ["offer-v3.pdf"])
        self.assertEqual(siblings("offer-v3.pdf", "offer-v2.pdf"), [])
        self.assertEqual(siblings("offer-v9.pdf", "offer-v10.pdf"), ["offer-v10.pdf"])
        self.assertEqual(siblings("offer-final.pdf", "offer-final2.pdf"), ["offer-final2.pdf"])
        self.assertEqual(siblings("offer.pdf", "offer (1).pdf"), ["offer (1).pdf"])
        self.assertEqual(siblings("offer_2026-01-05.pdf", "offer_2026-02-01.pdf"),
                         ["offer_2026-02-01.pdf"])
        self.assertEqual(siblings("offer-v2.pdf", "invoice-v3.pdf", "offer-v3.txt"), [])
        self.assertEqual(siblings("invoice-101.pdf", "invoice-102.pdf"), [])

    def test_sibling_modified_later_is_a_warning(self):
        self.write("offer.txt", "old\n")
        os.utime(self.path("offer.txt"), (1, 1))
        self.write("offer_final.txt", "new\n")
        data, checks = self.check("offer.txt")
        self.assertIn(("WARN", "latest"), checks)
        self.assertEqual(data["verdict"], "WARN")


class PackageTests(unittest.TestCase):
    def load(self, *parts):
        with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
            return json.load(fh)

    def test_versions_agree(self):
        plugin = self.load(".claude-plugin", "plugin.json")
        market = self.load(".claude-plugin", "marketplace.json")
        self.assertEqual(plugin["version"], backstop.VERSION)
        self.assertEqual(market["metadata"]["version"], backstop.VERSION)
        self.assertEqual(market["plugins"][0]["name"], plugin["name"])

    def test_hooks_point_at_the_script(self):
        hooks = self.load("hooks", "hooks.json")["hooks"]
        self.assertEqual(set(hooks), {"PreToolUse", "Stop"})
        for event, name in (("PreToolUse", "pre-bash"), ("Stop", "stop")):
            handler = hooks[event][0]["hooks"][0]
            self.assertEqual(handler["args"], ["${CLAUDE_PLUGIN_ROOT}/scripts/backstop.py",
                                               "hook", name])

    def test_skills_are_short_and_described(self):
        for name in ("snapshot-and-restore", "verify-before-done", "no-placeholders",
                     "pre-send-check"):
            with open(os.path.join(ROOT, "skills", name, "SKILL.md"), encoding="utf-8") as fh:
                text = fh.read()
            self.assertTrue(text.startswith("---\nname: %s\ndescription: " % name))
            self.assertLess(text.count("\n"), 80)


if __name__ == "__main__":
    unittest.main()
