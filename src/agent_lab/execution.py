"""One supervised, subscription-backed run per approval."""

import subprocess
import time
from dataclasses import dataclass
from datetime import timedelta

from . import worktree
from .providers import (
    VerificationError,
    command,
    now,
    process,
    verify_providers,
)
from .recommendation import ConfigError, load_config, recommend
from .repositories import Registry
from .tasks import MAX_RETRIES, TaskQueue


@dataclass(frozen=True)
class Proposal:
    task: dict
    provider: str
    timeout: int
    expires: float

    def message(self):
        return (
            f"Send this task to {self.provider} using subscription quota? "
            f"Text response only, {self.timeout}s timeout. Result saved locally. "
            f"Task {self.task['id']} attempt {self.task['retry_count'] + 1}: "
            f"{self.task['description']!a}"
        )


def execution_config():
    """Load settings without exposing local paths to MCP clients."""
    try:
        return load_config()
    except ConfigError as error:
        raise ValueError(
            "Invalid Agent Lab configuration. Check the file in AGENT_LAB_CONFIG."
        ) from error


def provider_health(config=None):
    config = config or execution_config()
    return verify_providers(
        timedelta(minutes=config.freshness.execution_max_age_minutes)
    )


def propose(queue: TaskQueue, task_id: str, timeout: int = 120) -> Proposal:
    if not 1 <= timeout <= 300:
        raise ValueError("Timeout must be between 1 and 300 seconds.")
    task = queue.show(task_id)
    if task["status"] != "pending" or task["retry_count"] > MAX_RETRIES:
        raise ValueError("Only pending tasks within the retry limit can run.")
    if len(task["description"]) > 10000:
        raise ValueError("Task too long for execution.")
    config = execution_config()
    results = provider_health(config)
    quotas = [r.quota for r in results if r.verified]
    if not quotas:
        raise VerificationError(results)
    choice = recommend(task["description"], quotas, config, now()).recommended
    if not choice:
        raise ValueError(
            "Recommendation settings exclude every verified provider. "
            "Check the file in AGENT_LAB_CONFIG."
        )
    return Proposal(task, choice, timeout, time.monotonic() + 120)


def run_provider(args, prompt: bytes, deadline, cancelled=lambda: False):
    """Return a restricted provider's text answer, or None if it gave none.

    Raises TimeoutError when the deadline passes or the run is cancelled.
    """
    with process(args) as child:
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or cancelled():
                raise TimeoutError
            try:
                output, _ = child.communicate(prompt, timeout=min(left, 0.5))
            except subprocess.TimeoutExpired:
                prompt = None
                continue
            if child.returncode == 0 and output.strip():
                return output.decode(errors="replace").strip()
            return None


def run_approved(queue: TaskQueue, proposal: Proposal, *, repository=None) -> dict:
    task = proposal.task
    provider = proposal.provider
    if time.monotonic() > proposal.expires:
        raise ValueError("Approval expired.")
    current = propose(queue, task["id"], proposal.timeout)
    if current.provider != provider or time.monotonic() > proposal.expires:
        raise ValueError("Routing changed or approval expired. Preview again.")
    if repository:
        root, scope, save = repository
        if Registry(queue).verify(scope) != root:
            raise ValueError("Repository changed.")
    args = command(provider)
    queue.start_run(task, provider)
    result = None
    error = "Execution interrupted."
    try:
        deadline = time.monotonic() + proposal.timeout

        def cancelled():
            return queue.show(task["id"])["status"] != "running"

        if repository:
            prompt = worktree.prompt(
                root, scope, task["description"], deadline
            ).encode()
        else:
            prompt = (
                "Produce an advisory text answer only. Do not take external actions.\n"
                + task["description"]
            ).encode()
        if cancelled() or time.monotonic() >= deadline:
            raise TimeoutError
        result = run_provider(args, prompt, deadline, cancelled)
        error = None if result else "Provider failed or returned no answer."
        if result and repository and scope["mode"] == "edit":
            answer, result = result, None
            error = "Repository validation failed."
            if cancelled():
                raise TimeoutError
            with worktree.isolated(root, scope["base"], deadline) as work:
                review = worktree.apply_edits(work, scope, answer, deadline)
                if scope["image"]:
                    try:
                        passed = worktree.run_tests(
                            work, scope["image"], deadline, cancelled
                        )
                    except TimeoutError:
                        raise
                    except OSError:
                        passed = False
                    review["tests"] = (
                        "pytest passed" if passed else "pytest failed or unavailable"
                    )
                else:
                    passed = True
                    review["tests"] = "No test image configured. Project tests not run."
                if cancelled() or time.monotonic() >= deadline:
                    raise TimeoutError
                save(review)
                result = (
                    review["summary"] + "\n" + review["checks"] + " " + review["tests"]
                )
                error = None if passed else review["tests"]
        if result:
            result = result[:64000]
    except (TimeoutError, subprocess.TimeoutExpired):
        error = "Execution timed out."
    except (ValueError, RecursionError):
        error = (
            "Invalid source or edit. Check selected files, exact matches and syntax."
        )
    except (OSError, subprocess.SubprocessError):
        error = "Could not run provider CLI."
    finally:
        finished = queue.finish_run(task["id"], result, error)
    return finished
