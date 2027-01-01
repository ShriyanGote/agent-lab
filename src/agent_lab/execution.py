"""One supervised, subscription-backed run per approval."""

import subprocess
import time
from dataclasses import dataclass

from .providers import available, command, now, process
from .recommendation import load_config, recommend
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


def propose(queue: TaskQueue, task_id: str, timeout: int = 120) -> Proposal:
    if not 1 <= timeout <= 300:
        raise ValueError("Timeout must be between 1 and 300 seconds.")
    task = queue.show(task_id)
    if task["status"] != "pending" or task["retry_count"] > MAX_RETRIES:
        raise ValueError("Only pending tasks within the retry limit can run.")
    if len(task["description"]) > 10000:
        raise ValueError("Task too long for execution.")
    choice = recommend(
        task["description"], available(), load_config(), now()
    ).recommended
    if not choice:
        raise ValueError(
            "No verified provider. Check CLI logins and refresh T3 limits."
        )
    return Proposal(task, choice, timeout, time.monotonic() + 120)


def run_approved(queue: TaskQueue, proposal: Proposal) -> dict:
    task = proposal.task
    provider = proposal.provider
    if time.monotonic() > proposal.expires:
        raise ValueError("Approval expired.")
    current = propose(queue, task["id"], proposal.timeout)
    if current.provider != provider or time.monotonic() > proposal.expires:
        raise ValueError("Routing changed or approval expired. Preview again.")
    args = command(provider)
    queue.start_run(task, provider)
    result = None
    error = "Execution interrupted."
    try:
        with process(args) as child:
            deadline = time.monotonic() + proposal.timeout
            prompt = (
                "Produce an advisory text answer only. Do not take external actions.\n"
                + task["description"]
            ).encode()
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    error = "Execution timed out."
                    break
                try:
                    output, _ = child.communicate(prompt, timeout=min(left, 0.5))
                except subprocess.TimeoutExpired:
                    prompt = None
                    if queue.show(task["id"])["status"] != "running":
                        break
                    continue
                error = "Provider failed or returned no answer."
                if child.returncode == 0 and output.strip():
                    result = output.decode(errors="replace").strip()[:64000]
                    error = None
                break
    except (OSError, subprocess.SubprocessError):
        error = "Could not run provider CLI."
    finally:
        finished = queue.finish_run(task["id"], result, error)
    return finished
