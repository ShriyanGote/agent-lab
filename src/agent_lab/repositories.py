"""Owner-managed repositories and immutable file selections."""

import json
import os
import re
import subprocess
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from .tasks import TaskQueue

MAX_BYTES = 96000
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


class Registry:
    def __init__(self, queue: TaskQueue):
        self.queue = queue
        with closing(queue._connect()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS repositories(
                name TEXT PRIMARY KEY, registration TEXT NOT NULL, root TEXT UNIQUE,
                allowed TEXT NOT NULL, editable INTEGER NOT NULL, image TEXT)""")

    def add(self, name, path, allowed, editable=False, image=None):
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
        with closing(self.queue._connect()) as db:
            if not db.execute(
                "INSERT OR IGNORE INTO repositories VALUES (?,?,?,?,?,?)",
                (
                    name,
                    str(uuid4()),
                    str(root),
                    json.dumps(allowed),
                    int(editable),
                    image,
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

    def selection(self, name, mode, paths):
        entry = next((r for r in self.entries() if r["name"] == name), None)
        if (
            not entry
            or mode not in ("read", "edit")
            or (mode == "edit" and not entry["editable"])
        ):
            raise ValueError("Repository or access mode not authorized.")
        if not 1 <= len(paths) <= 12:
            raise ValueError("Select 1 to 12 files.")
        root = Path(entry["root"])
        base = git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        allowed = json.loads(entry["allowed"])
        total = 0
        additions = []
        seen = set()
        for path in paths:
            safe_path(path)
            if (
                Path(path).suffix[1:] not in EXTENSIONS
                or not any(path == a or path.startswith(a + "/") for a in allowed)
                or path.lower() in seen
            ):
                raise ValueError("File not allowed or duplicated.")
            seen.add(path.lower())
            row = git(root, "ls-tree", "-z", base, "--", path)
            if not row:
                if mode == "read":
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
            "image": entry["image"] if mode == "edit" else None,
        }

    def verify(self, scope):
        root = self.resolve(scope)
        if self.selection(scope["repository"], scope["mode"], scope["paths"]) != scope:
            raise ValueError("HEAD or permissions changed. Request a new review.")
        return root


def branch(queue, request_id, confirm):
    """Rebuild the reviewed patch using a private Git index. Never checkout or push."""
    import tempfile

    from .approvals import Inbox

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
    root = Registry(queue).verify(scope)
    ref = "refs/heads/agent-lab/" + request_id
    if not confirm(ref, scope, review):
        raise ValueError("Branch creation declined.")
    Registry(queue).verify(scope)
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
        if paths != review["files"] or not set(paths) <= set(scope["paths"]):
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
        git(root, "update-ref", ref, commit, "")
    return ref


def configure(commands):
    parser = commands.add_parser(
        "repo", help="Manage trusted projects and review patches"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add")
    add.add_argument("name")
    add.add_argument("path", type=Path)
    add.add_argument("--allow", action="append", required=True)
    add.add_argument("--edit", action="store_true")
    add.add_argument("--image", help="Pinned local pytest image ID (sha256:...)")
    actions.add_parser("list")
    actions.add_parser("remove").add_argument("name")
    for action in ("review", "branch"):
        actions.add_parser(action).add_argument("request_id")


def run_cli(args):
    import sys

    from .approvals import Inbox

    queue = TaskQueue()
    registry = Registry(queue)
    if args.action == "add":
        registry.add(args.name, args.path, args.allow, args.edit, args.image)
    elif args.action == "remove":
        registry.remove(args.name)
    elif args.action == "list":
        print(json.dumps(registry.entries(), indent=2))
    elif args.action == "review":
        print(json.dumps(Inbox(queue).review(args.request_id), indent=2))
    else:

        def confirm(ref, scope, review):
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                return False
            print(json.dumps(scope, indent=2))
            print(review["checks"], review["tests"])
            for line in review["patch"].split("\n"):
                print(ascii(line)[1:-1])
            return input(f"Create {ref} locally? Type BRANCH: ") == "BRANCH"

        print(branch(queue, args.request_id, confirm))
