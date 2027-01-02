"""Owner-managed repositories and immutable file selections."""

import getpass
import hashlib
import json
import os
import re
import subprocess
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from .tasks import TaskQueue

MAX_FILES = 12
MAX_BYTES = 96000
# Read-only context can be larger than a set of files to edit.
MAX_READ_FILES = 100
MAX_READ_BYTES = 300000
EXTENSIONS = frozenset(
    "py pyi c cc cpp h hpp rs go swift java js jsx ts tsx css html "
    "md txt json toml yaml yml sql lua".split()
)


def git(root, *args, data=None, deadline=None, env=None):
    """Never inherit a caller's active index, hooks or Git environment."""
    seconds = 20 if deadline is None else min(20, deadline - time.monotonic())
    if seconds <= 0:
        raise TimeoutError
    try:
        return subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.autocrlf=false",
                "-c",
                "protocol.allow=never",
                "-c",
                "protocol.file.allow=always",
                *args,
            ],
            cwd=root,
            input=data,
            capture_output=True,
            check=True,
            timeout=seconds,
            env={
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_LITERAL_PATHSPECS": "1",
                **(env or {}),
            },
        ).stdout
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(
            "Git operation failed. Check the registered repository and commit."
        ) from exc


def safe_path(name: str):
    if (
        not isinstance(name, str)
        or len(name) > 220
        or any(
            not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_+.-]*", part)
            or part.endswith(".")
            for part in name.split("/")
        )
        or re.search(
            r"secret|credential|password|private[_.-]?key|id_rsa|^env\.", name, re.I
        )
    ):
        raise ValueError("Use simple relative paths without hidden or sensitive files.")
    return name


def covered(path, roots):
    """Whether path is one of the roots or inside one."""
    return any(path == root or path.startswith(root + "/") for root in roots)


def eligible(path):
    try:
        return Path(safe_path(path)).suffix[1:] in EXTENSIONS
    except ValueError:
        return False


def require_new(root, base, path):
    """Refuse a new file under anything that is not a real directory."""
    parts = path.split("/")
    for depth in range(1, len(parts) + 1):
        row = git(root, "ls-tree", "-z", base, "--", "/".join(parts[:depth]))
        if not row:
            return
        if not row.startswith(b"040000 tree ") or depth == len(parts):
            raise ValueError("New file conflicts with an existing path or symlink.")


def write_roots(entry):
    """Return the registration's writable paths, always within its readable ones."""
    allowed = json.loads(entry["allowed"])
    if entry["writable"] is not None:
        return [p for p in json.loads(entry["writable"]) if covered(p, allowed)]
    return allowed if entry["editable"] else []


def writable_files(scope):
    """Return the files a request may change. Older scopes share one path list."""
    if scope["mode"] != "edit":
        return []
    return [p for p in scope.get("write_paths", scope["paths"]) if p in scope["paths"]]


class Registry:
    def __init__(self, queue: TaskQueue):
        self.queue = queue
        with closing(queue._connect()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS repositories(
                name TEXT PRIMARY KEY, registration TEXT NOT NULL, root TEXT UNIQUE,
                allowed TEXT NOT NULL, editable INTEGER NOT NULL, image TEXT)""")
            db.execute("BEGIN IMMEDIATE")
            columns = {r["name"] for r in db.execute("PRAGMA table_info(repositories)")}
            if "writable" not in columns:
                db.execute("ALTER TABLE repositories ADD COLUMN writable TEXT")
            db.commit()

    def add(self, name, path, allowed, editable=False, image=None, writable=None):
        """Register a repository. Editable makes every allowed path writable."""
        if not re.fullmatch("[a-z][a-z0-9_-]{0,47}", name):
            raise ValueError("Invalid alias.")
        if image and not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
            raise ValueError("Use a pinned local Docker image ID.")
        root = Path(path).expanduser().resolve()
        if Path(git(root, "rev-parse", "--show-toplevel").decode().strip()) != root:
            raise ValueError("Register the Git root, not a subdirectory.")
        if not allowed:
            raise ValueError("Specify at least one allowed file or directory.")
        allowed = sorted({safe_path(a.rstrip("/")) for a in allowed})
        if writable:
            if editable:
                raise ValueError("Use either --edit or --write, not both.")
            writable = sorted({safe_path(w.rstrip("/")) for w in writable})
            if not all(covered(w, allowed) for w in writable):
                raise ValueError("Every --write path must be within an --allow path.")
        with closing(self.queue._connect()) as db:
            if not db.execute(
                """INSERT OR IGNORE INTO repositories
                (name,registration,root,allowed,editable,image,writable)
                VALUES (?,?,?,?,?,?,?)""",
                (
                    name,
                    str(uuid4()),
                    str(root),
                    json.dumps(allowed),
                    # Stays 0 with separate write paths, so that a process
                    # still running older code refuses edits.
                    int(editable),
                    image,
                    json.dumps(writable) if writable else None,
                ),
            ).rowcount:
                raise ValueError(
                    "Already registered. Remove first to change permissions."
                )

    def remove(self, name):
        with closing(self.queue._connect()) as db:
            if not db.execute(
                "DELETE FROM repositories WHERE name=?", (name,)
            ).rowcount:
                raise ValueError("Unknown repository.")

    def entries(self):
        with closing(self.queue._connect()) as db:
            return [
                dict(r) for r in db.execute("SELECT * FROM repositories ORDER BY name")
            ]

    def resolve(self, scope):
        for entry in self.entries():
            if (
                entry["name"] == scope["repository"]
                and entry["registration"] == scope["registration"]
            ):
                return Path(entry["root"])
        raise ValueError("Repository registration changed. Submit again.")

    def _authorized(self, name, edit):
        """Return the entry with its root, HEAD commit and path permissions."""
        entry = next((r for r in self.entries() if r["name"] == name), None)
        if not entry or (edit and not write_roots(entry)):
            raise ValueError("Repository or access mode not authorized.")
        root = Path(entry["root"])
        base = git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        return entry, root, base, json.loads(entry["allowed"]), write_roots(entry)

    def selection(self, name, mode, paths):
        """Select files that share one scope: all read-only, or all editable."""
        if mode not in ("read", "edit"):
            raise ValueError("Repository or access mode not authorized.")
        edit = mode == "edit"
        entry, root, base, readable, writable = self._authorized(name, edit)
        if not 1 <= len(paths) <= MAX_FILES:
            raise ValueError(f"Select 1 to {MAX_FILES} files.")
        total = 0
        additions = []
        seen = set()
        for path in paths:
            safe_path(path)
            if (
                Path(path).suffix[1:] not in EXTENSIONS
                or not covered(path, readable)
                or path.lower() in seen
            ):
                raise ValueError("File not allowed or duplicated.")
            if edit and not covered(path, writable):
                raise ValueError(
                    "File is read-only. Use read_paths for it and list only "
                    "writable files in write_paths."
                )
            seen.add(path.lower())
            row = git(root, "ls-tree", "-z", base, "--", path)
            if not row:
                if not edit:
                    raise ValueError("Read requests require tracked files.")
                additions.append(path)
                continue
            if not row.startswith((b"100644 blob ", b"100755 blob ")):
                raise ValueError("Only regular text files are supported.")
            total += int(git(root, "cat-file", "-s", f"{base}:{path}"))
        if total > MAX_BYTES:
            raise ValueError("Select fewer files (96 KB maximum).")
        return {
            "repository": name,
            "registration": entry["registration"],
            "mode": mode,
            "paths": sorted(paths),
            "new": sorted(additions),
            "base": base,
            "image": entry["image"] if edit else None,
        }

    def split_selection(self, name, read_paths, write_paths=()):
        """Select files or directories to read and, separately, files to edit."""
        edit = bool(write_paths)
        entry, root, base, readable, writable = self._authorized(name, edit)
        if not 1 <= len(read_paths) <= MAX_FILES or len(write_paths) > MAX_FILES:
            raise ValueError(f"Use 1 to {MAX_FILES} read_paths and write_paths.")
        reads = sorted({safe_path(p.removesuffix("/")) for p in read_paths})
        files = {}
        missing = set()
        skipped = set()
        for entry_path in reads:
            if not covered(entry_path, readable):
                raise ValueError("Read path not allowed.")
            rows = git(root, "ls-tree", "-r", "-l", "-z", base, "--", entry_path)
            if not rows:
                missing.add(entry_path)
            for row in rows.decode(errors="replace").rstrip("\0").split("\0"):
                if not row:
                    continue
                meta, path = row.split("\t", 1)
                kind, _, _, size = meta.split()
                if kind in ("100644", "100755") and eligible(path):
                    files[path] = int(size)
                elif path == entry_path:
                    raise ValueError("Only regular text files are supported.")
                else:
                    skipped.add(path)
        for path in write_paths:
            if not eligible(path):
                raise ValueError("write_paths must list individual text files.")
            if not covered(path, writable):
                raise ValueError("Write path not authorized.")
            if not covered(path, reads):
                raise ValueError("Every write path must also be in read_paths.")
            if path not in files:
                require_new(root, base, path)
        additions = sorted(set(write_paths) - set(files))
        if missing - set(additions):
            raise ValueError("Read paths must be tracked files or directories.")
        paths = sorted({*files, *additions})
        if len({p.lower() for p in paths}) != len(paths) or len(
            set(write_paths)
        ) != len(write_paths):
            raise ValueError("File not allowed or duplicated.")
        if not paths:
            raise ValueError("No supported text files in read_paths.")
        if len(paths) > MAX_READ_FILES or sum(files.values()) > MAX_READ_BYTES:
            raise ValueError(
                f"Select fewer files ({MAX_READ_FILES} files and "
                f"{MAX_READ_BYTES // 1000} KB maximum)."
            )
        return {
            "repository": name,
            "registration": entry["registration"],
            "mode": "edit" if edit else "read",
            "paths": paths,
            "new": additions,
            "base": base,
            "image": entry["image"] if edit else None,
            "read_paths": reads,
            "write_paths": sorted(write_paths),
            "skipped": len(skipped),
        }

    def verify(self, scope):
        root = self.resolve(scope)
        # Requests made before split scopes existed have neither key.
        if "read_paths" in scope or "write_paths" in scope:
            current = self.split_selection(
                scope["repository"],
                scope.get("read_paths", []),
                scope.get("write_paths", []),
            )
        else:
            current = self.selection(scope["repository"], scope["mode"], scope["paths"])
        if current != scope:
            raise ValueError("HEAD or permissions changed. Request a new review.")
        return root


class BranchAudit:
    """A record of every branch decision. Saved before the branch is created."""

    def __init__(self, queue):
        self.queue = queue
        with closing(queue._connect()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS branch_audit(
                id TEXT PRIMARY KEY, request_id TEXT NOT NULL,
                task_id TEXT NOT NULL, base TEXT NOT NULL,
                patch_sha256 TEXT NOT NULL, profile_sha256 TEXT,
                evaluation_id TEXT, evaluation_status TEXT NOT NULL,
                override INTEGER NOT NULL, reason TEXT, user TEXT NOT NULL,
                created REAL NOT NULL, outcome TEXT NOT NULL)""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS branch_audit_keep
                BEFORE DELETE ON branch_audit
                BEGIN SELECT RAISE(ABORT, 'Audit records are permanent'); END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS branch_audit_fixed
                BEFORE UPDATE ON branch_audit
                WHEN OLD.outcome != 'authorized' OR NEW.id != OLD.id
                OR NEW.request_id != OLD.request_id OR NEW.override != OLD.override
                OR NEW.reason IS NOT OLD.reason OR NEW.user != OLD.user
                OR NEW.evaluation_status != OLD.evaluation_status
                BEGIN SELECT RAISE(ABORT, 'Audit records are permanent'); END""")

    def authorize(self, row, gate, reason):
        audit_id = str(uuid4())
        with closing(self.queue._connect()) as db:
            db.execute(
                "INSERT INTO branch_audit VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    audit_id,
                    row["id"],
                    row["task_id"],
                    gate.base,
                    gate.patch_sha256,
                    gate.profile_sha256,
                    gate.evaluation_id,
                    gate.status,
                    int(reason is not None),
                    reason,
                    getpass.getuser(),
                    time.time(),
                    "authorized",
                ),
            )
        return audit_id

    def finish(self, audit_id, outcome):
        with closing(self.queue._connect()) as db:
            db.execute(
                "UPDATE branch_audit SET outcome=? WHERE id=?", (outcome, audit_id)
            )

    def entries(self, request_id=None):
        with closing(self.queue._connect()) as db:
            rows = db.execute(
                "SELECT * FROM branch_audit WHERE ? IS NULL OR request_id=? "
                "ORDER BY rowid",
                (request_id, request_id),
            )
            return [{**dict(r), "override": bool(r["override"])} for r in rows]


def override_reason(text):
    text = text.strip() if isinstance(text, str) else ""
    if not 10 <= len(text) <= 500 or not text.isprintable():
        raise ValueError("An override needs a one-line reason of 10 to 500 characters.")
    return text


def branch(queue, request_id, confirm, override=None):
    """Rebuild the reviewed patch using a private Git index. Never checkout or push.

    A configured profile must have passed for this exact patch. Only the local CLI
    supplies override, which asks a person for a reason after showing the results.
    """
    import tempfile

    from .approvals import Inbox
    from .evaluation import Evaluations

    inbox = Inbox(queue)
    with closing(queue._connect()) as db:
        row = db.execute(
            "SELECT * FROM approvals WHERE id=? AND state='completed' "
            "AND decision='human'",
            (request_id,),
        ).fetchone()
    if not row or not row["scope"]:
        raise ValueError("Only a completed repository review can create a branch.")
    review = inbox.review(request_id)
    scope = json.loads(row["scope"])
    registry, evaluations, audit = (
        Registry(queue),
        Evaluations(queue),
        BranchAudit(queue),
    )
    root = registry.verify(scope)
    ref = "refs/heads/agent-lab/" + request_id
    gate = evaluations.gate(request_id)
    reason = None
    if not gate.allowed:
        if not gate.overridable or override is None:
            raise ValueError(f"Branch blocked. {gate.message}")
        reason = override_reason(override(gate))
    if not confirm(ref, scope, review):
        raise ValueError("Branch creation declined.")

    def recheck():
        registry.verify(scope)
        if (
            evaluations.gate(request_id) != gate
            or hashlib.sha256(review["patch"].encode()).hexdigest() != gate.patch_sha256
        ):
            raise ValueError("The patch or its evaluation changed. Review it again.")

    recheck()
    with tempfile.TemporaryDirectory() as tmp:
        env = {
            "GIT_INDEX_FILE": str(Path(tmp) / "index"),
            "GIT_AUTHOR_NAME": "Agent Lab",
            "GIT_COMMITTER_NAME": "Agent Lab",
            "GIT_AUTHOR_EMAIL": "agent-lab@localhost",
            "GIT_COMMITTER_EMAIL": "agent-lab@localhost",
        }
        git(root, "read-tree", scope["base"], env=env)
        git(
            root,
            "apply",
            "--cached",
            "--whitespace=error",
            "-",
            env=env,
            data=review["patch"].encode(),
        )
        paths = (
            git(
                root,
                "diff",
                "--cached",
                "--name-only",
                "--no-renames",
                "-z",
                scope["base"],
                env=env,
            )
            .decode()
            .rstrip("\0")
            .split("\0")
        )
        if paths != review["files"] or not set(paths) <= set(writable_files(scope)):
            raise ValueError("Patch scope mismatch.")
        tree = git(root, "write-tree", env=env).decode().strip()
        commit = (
            git(
                root,
                "commit-tree",
                tree,
                "-p",
                scope["base"],
                "-m",
                "Apply reviewed Agent Lab change " + request_id,
                env=env,
            )
            .decode()
            .strip()
        )
        audit_id = audit.authorize(row, gate, reason)
        outcome = "failed"
        try:
            # Nothing but creating the branch happens after this check.
            recheck()
            git(root, "update-ref", ref, commit, "")
            outcome = "created"
        finally:
            audit.finish(audit_id, outcome)
    return ref


def configure(commands):
    parser = commands.add_parser(
        "repo", help="Manage trusted projects and review patches"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add")
    add.add_argument("name")
    add.add_argument("path", type=Path)
    add.add_argument(
        "--allow",
        "--read",
        action="append",
        required=True,
        help="File or directory tasks can read (repeatable)",
    )
    edits = add.add_mutually_exclusive_group()
    edits.add_argument(
        "--write",
        action="append",
        help="File or directory tasks can also edit (repeatable)",
    )
    edits.add_argument(
        "--edit", action="store_true", help="Make every allowed path editable"
    )
    add.add_argument("--image", help="Pinned local pytest image ID (sha256:...)")
    actions.add_parser("list")
    actions.add_parser("remove").add_argument("name")
    actions.add_parser("review").add_argument("request_id")
    create = actions.add_parser("branch")
    create.add_argument("request_id")
    create.add_argument(
        "--override",
        action="store_true",
        help="Accept a failed, incomplete or timed-out evaluation, with a reason",
    )
    history = actions.add_parser("audit", help="Show branch decisions")
    history.add_argument("request_id", nargs="?")


def run_cli(args):
    import sys

    from . import ai_review
    from .ai_review import AIReviews
    from .approvals import Inbox
    from .evaluation import Evaluations, describe

    queue = TaskQueue()
    registry = Registry(queue)
    if args.action == "add":
        registry.add(
            args.name, args.path, args.allow, args.edit, args.image, args.write
        )
    elif args.action == "remove":
        registry.remove(args.name)
    elif args.action == "list":
        entries = [
            {
                "name": r["name"],
                "root": r["root"],
                "read_paths": json.loads(r["allowed"]),
                "write_paths": write_roots(r),
                "image": r["image"],
            }
            for r in registry.entries()
        ]
        print(json.dumps(entries, indent=2))
    elif args.action == "review":
        print(json.dumps(Inbox(queue).review(args.request_id), indent=2))
    elif args.action == "audit":
        print(json.dumps(BranchAudit(queue).entries(args.request_id), indent=2))
    else:

        def override(gate):
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                raise ValueError("An override requires an interactive terminal.")
            print(describe(Evaluations(queue).result(args.request_id)))
            reason = override_reason(input("Reason for overriding (saved): "))
            phrase = "OVERRIDE " + gate.patch_sha256[:8]
            if input(f"Type {phrase} to accept this result: ") != phrase:
                raise ValueError("Override declined.")
            return reason

        def confirm(ref, scope, review):
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                return False
            print(json.dumps(scope, indent=2))
            print(review["checks"], review["tests"])
            print(describe(Evaluations(queue).result(args.request_id)))
            print(ai_review.describe(AIReviews(queue).result(args.request_id)))
            for line in review["patch"].split("\n"):
                print(ascii(line)[1:-1])
            return input(f"Create {ref} locally? Type BRANCH: ") == "BRANCH"

        print(
            branch(queue, args.request_id, confirm, override if args.override else None)
        )
