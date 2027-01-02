"""Evaluate completed repository edits with owner-configured checks.

Checks run only in containers, against a copy of the base commit with the stored
patch applied. Nothing here runs project code on the host, retries a task,
creates a branch or approves anything.
"""

import hashlib
import json
import os
import re
import tempfile
import time
import tomllib
from contextlib import closing
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    model_validator,
)

from . import worktree
from .approvals import Inbox
from .repositories import Registry, git, writable_files
from .tasks import TaskQueue

Kind = Literal["tests", "lint", "format", "types"]
KINDS: tuple[Kind, ...] = ("tests", "lint", "format", "types")
MAX_SUMMARY = 2000
Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,47}$")]

# The only programs a profile can run, by purpose. Each may follow `uv run`.
_ALLOWED: dict[Kind, tuple[tuple[str, ...], ...]] = {
    "tests": (("pytest",), ("python", "-m", "pytest"), ("python", "-m", "unittest")),
    "lint": (("ruff", "check"),),
    "format": (("ruff", "format", "--check"), ("black", "--check")),
    "types": (("mypy",), ("pyright",)),
}
# Options that make a check succeed without checking, or change files.
_REFUSED = frozenset(
    "--exit-zero -e --fix --fix-only --unsafe-fixes --add-noqa --collect-only --co "
    "--help -h --version -V".split()
)
_ARGUMENT = re.compile(r"[A-Za-z0-9_.,:=+/-]{1,200}")
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|.)")
_CHECK_FILES = frozenset(
    "conftest.py pyproject.toml uv.lock ruff.toml pytest.ini setup.cfg setup.py "
    "tox.ini mypy.ini pyrightconfig.json".split()
)


_MESSAGES = {
    "passed": "All required checks passed.",
    "not_configured": "UNEVALUATED: this repository has no validation profile.",
    "failed": "A required check failed.",
    "timed_out": "A required check timed out.",
    "incomplete": "A required check was skipped or unavailable.",
    "stale": "The evaluation is out of date. Run it again.",
    "interrupted": "The evaluation was interrupted. Run it again.",
    "running": "The evaluation is still running. Wait for it to finish.",
    "not_evaluated": "This patch has not been evaluated. Run the evaluation first.",
}
# A person can accept these after seeing the results. The rest have no result.
OVERRIDABLE = frozenset({"failed", "timed_out", "incomplete"})


def explain(status: str) -> str:
    return _MESSAGES.get(status, "Unknown evaluation status.")


class EvaluationCancelled(Exception):
    """The evaluation was stopped before it had a result."""


@dataclass(frozen=True)
class Gate:
    """Exactly what a branch decision is based on. Any change invalidates it."""

    status: str
    evaluation_id: str | None
    base: str
    patch_sha256: str
    profile_sha256: str | None

    @property
    def allowed(self) -> bool:
        return self.status in ("passed", "not_configured")

    @property
    def overridable(self) -> bool:
        return self.status in OVERRIDABLE

    @property
    def message(self) -> str:
        return explain(self.status)


def process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


class _Settings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Check(_Settings):
    name: Name
    kind: Kind
    command: list[str] = Field(min_length=1, max_length=32)
    timeout: StrictInt = Field(ge=1, le=900)

    @model_validator(mode="after")
    def _allowlisted(self) -> Self:
        command = self.command[2:] if self.command[:2] == ["uv", "run"] else None
        command = command or self.command
        base = next(
            (b for b in _ALLOWED[self.kind] if tuple(command[: len(b)]) == b), None
        )
        if base is None:
            raise ValueError(f"command is not allowed for {self.kind} checks")
        for argument in command[len(base) :]:
            if (
                not _ARGUMENT.fullmatch(argument)
                or argument.split("=")[0] in _REFUSED
                or ".." in re.split("[/=]", argument)
                or re.search("(^|=)/", argument)
            ):
                raise ValueError("command has an argument that is not allowed")
        return self


class Profile(_Settings):
    name: Name
    timeout: StrictInt = Field(ge=1, le=1800)
    required: list[Kind] = Field(min_length=1)
    checks: list[Check] = Field(min_length=1, max_length=12)
    executable_tmp: StrictBool = False

    @model_validator(mode="after")
    def _unique(self) -> Self:
        names = [check.name for check in self.checks]
        if len(set(names)) != len(names) or len(set(self.required)) != len(
            self.required
        ):
            raise ValueError("check names and required kinds must be unique")
        return self


def parse_profile(text: str) -> Profile:
    try:
        return Profile.model_validate(tomllib.loads(text))
    except ValidationError as error:
        details = "; ".join(
            f"{'.'.join(map(str, e['loc'])) or 'profile'}: {e['msg']}"
            for e in error.errors()
        )
        raise ValueError(f"Invalid validation profile: {details}") from error
    except ValueError as error:
        raise ValueError(f"Invalid validation profile TOML: {error}") from error


def builtin_profiles() -> dict[str, Profile]:
    folder = files("agent_lab").joinpath("profiles")
    return {
        item.name.removesuffix(".toml"): parse_profile(item.read_text(encoding="utf-8"))
        for item in folder.iterdir()
        if item.name.endswith(".toml")
    }


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def overall(checks: list[dict]) -> str:
    """Only return passed when every required check actually passed."""
    statuses = [c["status"] for c in checks if c["required"]]
    for status in ("failed", "timed_out"):
        if status in statuses:
            return status
    if statuses and set(statuses) == {"passed"}:
        return "passed"
    return "incomplete"


def clean(output: bytes) -> str:
    """Return the printable end of untrusted output."""
    text = _ANSI.sub("", output.decode(errors="replace"))
    text = "".join(c for c in text if c.isprintable() or c == "\n").strip()
    return text[-MAX_SUMMARY:]


def affects_checks(path: str) -> bool:
    """Whether a changed file can alter what the checks verify."""
    pure = PurePosixPath(path)
    return (
        pure.name in _CHECK_FILES
        or pure.name.startswith("test_")
        or pure.stem.endswith("_test")
        or bool({"tests", "test"} & set(pure.parts[:-1]))
    )


def _outcome(check: Check, required: bool, status: str, summary: str = "", **extra):
    return {
        "name": check.name,
        "kind": check.kind,
        "required": required,
        "command": check.command,
        "status": status,
        "exit_code": None,
        "duration": 0.0,
        "summary": summary,
        **extra,
    }


def _run_check(src, image, profile, check, seconds, cancelled):
    required = check.kind in profile.required
    started = time.monotonic()
    run = worktree.run_sandboxed(
        src,
        image,
        check.command,
        started + seconds,
        cancelled,
        executable_tmp=profile.executable_tmp,
    )
    summary = clean(run.output)
    if run.stopped == "timeout":
        status = "timed_out"
        summary = f"Stopped after {seconds:.0f} seconds.\n{summary}".strip()
    elif run.stopped == "output":
        status = "failed"
        summary = f"Stopped for producing too much output.\n{summary}"
    elif run.exit_code == 0:
        status = "passed"
        summary = summary.rsplit("\n", 1)[-1][:200]
    elif run.exit_code in (125, 126, 127):
        # Docker could not start the container, or the image lacks the command.
        status = "unavailable"
        summary = f"The container or command could not start.\n{summary}".strip()
    else:
        status = "failed"
        if run.exit_code == 137:
            summary = f"Killed, possibly by the memory limit.\n{summary}".strip()
    return _outcome(
        check,
        required,
        status,
        summary[:MAX_SUMMARY],
        exit_code=run.exit_code,
        duration=round(time.monotonic() - started, 2),
    )


def apply_patch(work: Path, scope: dict, review: dict, deadline: float) -> None:
    """Apply the stored patch, rechecking its files against the write scope."""
    git(
        work,
        "apply",
        "--index",
        "--whitespace=error",
        "-",
        data=review["patch"].encode(),
        deadline=deadline,
    )
    raw = git(
        work, "diff", "--cached", "--raw", "--no-renames", "-z", deadline=deadline
    )
    fields = raw.decode().rstrip("\0").split("\0")
    changes = dict(zip(fields[1::2], fields[::2], strict=True))
    if sorted(changes) != sorted(review["files"]) or not set(changes) <= set(
        writable_files(scope)
    ):
        raise ValueError("Patch scope mismatch.")
    # The second field is the new mode. Refuse deletions, symlinks and submodules.
    if any(c.split()[1] not in ("100644", "100755") for c in changes.values()):
        raise ValueError("Only regular files can be evaluated.")


class Evaluations:
    """Stored profiles and results. Only the owner's CLI configures profiles."""

    def __init__(self, queue: TaskQueue):
        self.queue = queue
        self.inbox = Inbox(queue)
        self.registry = Registry(queue)
        with closing(queue._connect()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS evaluation_profiles(
                registration TEXT PRIMARY KEY, profile TEXT NOT NULL,
                image TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS evaluations(
                id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL REFERENCES approvals(id),
                task_id TEXT NOT NULL REFERENCES tasks(id),
                base TEXT NOT NULL, patch_sha256 TEXT NOT NULL,
                profile TEXT NOT NULL, profile_sha256 TEXT NOT NULL,
                image TEXT NOT NULL, status TEXT NOT NULL, checks TEXT NOT NULL,
                affects_checks TEXT NOT NULL, created REAL NOT NULL,
                duration REAL NOT NULL, pid INTEGER NOT NULL,
                expires REAL NOT NULL)""")
            db.execute("""CREATE INDEX IF NOT EXISTS evaluations_request
                ON evaluations(request_id)""")

    def _registration(self, name: str) -> str:
        for entry in self.registry.entries():
            if entry["name"] == name:
                return entry["registration"]
        raise ValueError("Unknown repository.")

    def configure(self, repository: str, profile: Profile, image: str) -> None:
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
            raise ValueError("Use a pinned local Docker image ID.")
        with closing(self.queue._connect()) as db:
            db.execute(
                "INSERT OR REPLACE INTO evaluation_profiles VALUES (?,?,?)",
                (self._registration(repository), profile.model_dump_json(), image),
            )

    def disable(self, repository: str) -> None:
        with closing(self.queue._connect()) as db:
            if not db.execute(
                "DELETE FROM evaluation_profiles WHERE registration=?",
                (self._registration(repository),),
            ).rowcount:
                raise ValueError("No validation profile is configured.")

    def _profile(self, registration: str):
        """Return the current profile, its image and a hash covering both."""
        if all(e["registration"] != registration for e in self.registry.entries()):
            return None  # A removed repository's profile no longer applies.
        with closing(self.queue._connect()) as db:
            row = db.execute(
                "SELECT * FROM evaluation_profiles WHERE registration=?",
                (registration,),
            ).fetchone()
        if row is None:
            return None
        # Validate again, so an edited row cannot bypass the allowlist.
        profile = Profile.model_validate_json(row["profile"])
        digest = sha256(json.dumps([row["profile"], row["image"]]))
        return profile, row["image"], digest

    def request(self, request_id: str):
        with closing(self.queue._connect()) as db:
            row = db.execute(
                "SELECT * FROM approvals WHERE id=?", (request_id,)
            ).fetchone()
        scope = json.loads(row["scope"]) if row and row["scope"] else None
        if (
            not scope
            or scope["mode"] != "edit"
            or row["state"] != "completed"
            or row["decision"] != "human"
        ):
            raise ValueError("Only completed repository edits can be evaluated.")
        return row, scope, self.inbox.review(request_id)

    @staticmethod
    def _newest(db, request_id: str):
        return db.execute(
            "SELECT * FROM evaluations WHERE request_id=? ORDER BY rowid DESC LIMIT 1",
            (request_id,),
        ).fetchone()

    @staticmethod
    def _status(saved) -> str:
        """Return the stored status, unless its own checks do not support it."""
        if saved["status"] == "running":
            live = time.time() < saved["expires"] and process_alive(saved["pid"])
            return "running" if live else "interrupted"
        if saved["status"] == "passed":
            return overall(json.loads(saved["checks"]))
        return saved["status"]

    def evaluate(self, request_id: str, cancelled=lambda: False) -> dict:
        """Run every configured check once and save the result.

        The row is claimed first, so an earlier pass stops counting while a new
        evaluation runs, and two evaluations of one request cannot overlap.
        """
        row, scope, review = self.request(request_id)
        configured = self._profile(scope["registration"])
        if configured is None:
            raise ValueError("No validation profile is configured for this repository.")
        profile, image, digest = configured
        worktree.remove_expired_containers()
        evaluation_id = str(uuid4())
        created, started = time.time(), time.monotonic()
        with closing(self.queue._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            newest = self._newest(db, request_id)
            if newest and self._status(newest) == "running":
                raise ValueError("An evaluation of this request is already running.")
            db.execute(
                "INSERT INTO evaluations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    evaluation_id,
                    request_id,
                    row["task_id"],
                    scope["base"],
                    sha256(review["patch"]),
                    profile.name,
                    digest,
                    image,
                    "running",
                    "[]",
                    json.dumps([f for f in review["files"] if affects_checks(f)]),
                    created,
                    0.0,
                    os.getpid(),
                    # Allow for container cleanup after the last check.
                    created + profile.timeout + 120,
                ),
            )
            db.commit()
        status, checks = "interrupted", []
        try:
            checks = self._run(profile, image, scope, review, cancelled)
            if cancelled():
                raise EvaluationCancelled
            checks += self._unconfigured(profile)
            status = overall(checks)
        finally:
            with closing(self.queue._connect()) as db:
                db.execute(
                    "UPDATE evaluations SET status=?,checks=?,duration=? WHERE id=?",
                    (
                        status,
                        json.dumps(checks),
                        round(time.monotonic() - started, 2),
                        evaluation_id,
                    ),
                )
        return self.result(request_id)

    @staticmethod
    def _unconfigured(profile) -> list[dict]:
        checks = []
        for kind in KINDS:
            if all(check.kind != kind for check in profile.checks):
                checks.append(
                    {
                        "name": kind.capitalize(),
                        "kind": kind,
                        "required": kind in profile.required,
                        "command": None,
                        "status": "skipped",
                        "exit_code": None,
                        "duration": 0.0,
                        "summary": "Not configured in the validation profile.",
                    }
                )
        return checks

    def _run(self, profile, image, scope, review, cancelled) -> list[dict]:
        deadline = time.monotonic() + profile.timeout
        results = []
        problem = None
        try:
            root = self.registry.verify(scope)
            with (
                worktree.isolated(root, scope["base"], deadline) as work,
                tempfile.TemporaryDirectory() as tmp,
            ):
                apply_patch(work, scope, review, deadline)
                src = Path(tmp).resolve() / "src"
                worktree.container_copy(work, src)
                if not worktree.image_available(image):
                    raise ValueError("Docker or the configured image is unavailable.")
                for check in profile.checks:
                    left = deadline - time.monotonic()
                    if cancelled() or left <= 0:
                        break
                    results.append(
                        _run_check(
                            src,
                            image,
                            profile,
                            check,
                            min(left, check.timeout),
                            cancelled,
                        )
                    )
        except TimeoutError:
            problem = "Preparing the isolated checkout timed out."
        except ValueError as error:
            problem = str(error)
        except OSError:
            problem = "Could not prepare the isolated checkout or start Docker."
        for check in profile.checks[len(results) :]:
            status = "unavailable" if problem else "skipped"
            reason = problem or "The evaluation time limit was reached."
            required = check.kind in profile.required
            results.append(_outcome(check, required, status, reason))
        return results

    def result(self, request_id: str) -> dict:
        """Return the newest result, marked stale unless it matches the current edit."""
        row, scope, review = self.request(request_id)
        configured = self._profile(scope["registration"])
        with closing(self.queue._connect()) as db:
            saved = self._newest(db, request_id)
        if saved is None:
            status = "not_evaluated" if configured else "not_configured"
            return {
                "request_id": request_id,
                "task_id": row["task_id"],
                "status": status,
                "message": explain(status),
                "checks": [],
            }
        result = dict(saved)
        del result["pid"], result["expires"]
        result["status"] = self._status(saved)
        result["checks"] = json.loads(saved["checks"])
        result["affects_checks"] = json.loads(saved["affects_checks"])
        reason = None
        if saved["patch_sha256"] != sha256(review["patch"]):
            reason = "The patch changed after this evaluation."
        elif saved["base"] != scope["base"]:
            reason = "The base commit changed after this evaluation."
        elif configured is None or saved["profile_sha256"] != configured[2]:
            reason = "The repository, profile or image changed after this evaluation."
        if reason:
            result.update(
                status="stale", previous_status=result["status"], stale_reason=reason
            )
        result["message"] = explain(result["status"])
        return result

    def gate(self, request_id: str) -> Gate:
        """Return the current evaluation identity for a branch decision."""
        _, scope, review = self.request(request_id)
        configured = self._profile(scope["registration"])
        result = self.result(request_id)
        return Gate(
            result["status"],
            result.get("id"),
            scope["base"],
            sha256(review["patch"]),
            configured[2] if configured else None,
        )

    def brief(self, request_id: str) -> dict | None:
        """Return the result without check output, or None if there is no edit."""
        try:
            result = self.result(request_id)
        except ValueError:
            return None
        result["checks"] = [
            {k: v for k, v in check.items() if k != "summary"}
            for check in result["checks"]
        ]
        return result

    def waiting(self, since: float) -> list[str]:
        """Return edits approved since a time that have a profile but no result."""
        with closing(self.queue._connect()) as db:
            rows = db.execute(
                """SELECT id FROM approvals WHERE state='completed'
                AND decision='human' AND scope IS NOT NULL AND decided>=?
                ORDER BY decided""",
                (since,),
            ).fetchall()
        pending = []
        for row in rows:
            result = self.brief(row["id"])
            if result and result["status"] == "not_evaluated":
                pending.append(row["id"])
        return pending


def describe(result: dict) -> str:
    """Format a result for the terminal. Check output is escaped."""
    lines = [f"Evaluation: {result['status']}. {result['message']}"]
    if result.get("stale_reason"):
        lines.append(f"{result['stale_reason']} It was {result['previous_status']}.")
    for check in result["checks"]:
        code = "-" if check["exit_code"] is None else check["exit_code"]
        need = "required" if check["required"] else "optional"
        lines.append(
            f"  {check['name']} ({need}): {check['status']}, "
            f"exit {code}, {check['duration']:g}s"
        )
        if check["status"] != "passed":
            lines += [
                "    " + ascii(line)[1:-1] for line in check["summary"].split("\n")
            ]
    if result.get("affects_checks"):
        names = ", ".join(result["affects_checks"])
        lines.append(f"This patch changes tests or check settings: {names}")
    return "\n".join(lines)


def configure(commands) -> None:
    parser = commands.add_parser("eval", help="Evaluate completed repository edits")
    actions = parser.add_subparsers(dest="action", required=True)
    setup = actions.add_parser("configure", help="Set a repository's checks")
    setup.add_argument("repository")
    source = setup.add_mutually_exclusive_group(required=True)
    source.add_argument("--profile", help="Name of a built-in profile")
    source.add_argument("--file", type=Path, help="Path to your own TOML profile")
    setup.add_argument("--image", required=True, help="Local image ID (sha256:...)")
    actions.add_parser("disable").add_argument("repository")
    for action in ("run", "show"):
        command = actions.add_parser(action)
        command.add_argument("request_id")
        command.add_argument("--json", action="store_true", dest="as_json")


def run_cli(args) -> int:
    evaluations = Evaluations(TaskQueue())
    if args.action == "configure":
        if args.file:
            try:
                profile = parse_profile(args.file.read_text(encoding="utf-8"))
            except OSError as error:
                raise ValueError(f"Could not read {args.file}.") from error
        else:
            profile = builtin_profiles().get(args.profile)
            if profile is None:
                raise ValueError(
                    f"Unknown profile. Built in: {', '.join(builtin_profiles())}"
                )
        evaluations.configure(args.repository, profile, args.image)
        print(f"Evaluating edits to {args.repository} with {profile.name}.")
        return 0
    if args.action == "disable":
        evaluations.disable(args.repository)
        return 0
    if args.action == "run":
        result = evaluations.evaluate(args.request_id)
    else:
        result = evaluations.result(args.request_id)
    print(json.dumps(result, indent=2) if args.as_json else describe(result))
    return 0 if result["status"] == "passed" else 1
