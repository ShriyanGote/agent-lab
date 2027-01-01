"""Local stdio MCP server exposing agent-lab's existing business logic."""

import logging
import sys
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from .recommendation import load_config, recommend
from .t3 import UsageError, collect_usage
from .tasks import TaskNotFoundError, TaskQueue

TaskStatus = Literal["pending", "running", "completed", "failed", "cancelled"]
logger = logging.getLogger(__name__)
mcp = FastMCP(
    "agent-lab",
    instructions=(
        "Inspect provider quotas, rank providers for tasks, and manage the local "
        "persistent task queue. Agent execution is not available."
    ),
)


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _task_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError("task_id must be a valid UUID.") from error


def _validate_description(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("description must not be blank.")
    if len(value) > 10_000:
        raise ValueError("description must be 10000 characters or fewer.")
    return value.strip()


def _recommend(task_description: str) -> dict[str, Any]:
    quotas = collect_usage()
    result = recommend(
        task_description,
        quotas,
        load_config(),
        datetime.now(UTC),
    )
    return result.model_dump(mode="json")


@mcp.tool()
def get_usage() -> dict[str, Any]:
    """Return current provider quota percentages and reset times."""
    try:
        quotas = collect_usage()
        return {
            "ok": True,
            "quotas": [quota.model_dump(mode="json") for quota in quotas],
        }
    except UsageError as error:
        return _error("usage_unavailable", str(error))
    except Exception as error:
        logger.warning("get_usage failed (%s)", type(error).__name__)
        return _error("usage_unavailable", "Could not read provider usage.")


@mcp.tool()
def recommend_agent(task_description: str) -> dict[str, Any]:
    """Return ranked providers, scores, and explanations for a task."""
    try:
        description = _validate_description(task_description)
        return {"ok": True, "recommendation": _recommend(description)}
    except UsageError as error:
        return _error("usage_unavailable", str(error))
    except ValueError as error:
        return _error("invalid_input", str(error))
    except Exception as error:
        logger.warning("recommend_agent failed (%s)", type(error).__name__)
        return _error("recommendation_unavailable", "Could not recommend a provider.")


@mcp.tool()
def create_task(description: str, priority: int = 0) -> dict[str, Any]:
    """Persist a task in the local SQLite queue."""
    try:
        description = _validate_description(description)
        if isinstance(priority, bool) or not isinstance(priority, int):
            return _error("invalid_input", "priority must be an integer.")
        if not -(2**63) <= priority < 2**63:
            return _error("invalid_input", "priority is outside the supported range.")
        return {"ok": True, "task": TaskQueue().add(description, priority)}
    except ValueError as error:
        return _error("invalid_input", str(error))
    except Exception as error:
        logger.warning("create_task failed (%s)", type(error).__name__)
        return _error("storage_error", "Could not create the task.")


@mcp.tool()
def list_tasks(status: TaskStatus | None = None) -> dict[str, Any]:
    """List queued tasks, optionally filtered by status."""
    try:
        return {"ok": True, "tasks": TaskQueue().list(status)}
    except ValueError as error:
        return _error("invalid_input", str(error))
    except Exception as error:
        logger.warning("list_tasks failed (%s)", type(error).__name__)
        return _error("storage_error", "Could not list tasks.")


@mcp.tool()
def get_task(task_id: str) -> dict[str, Any]:
    """Return detailed information for one task UUID."""
    try:
        return {"ok": True, "task": TaskQueue().show(_task_id(task_id))}
    except TaskNotFoundError:
        return _error("task_not_found", "No task exists with that ID.")
    except ValueError as error:
        return _error("invalid_input", str(error))
    except Exception as error:
        logger.warning("get_task failed (%s)", type(error).__name__)
        return _error("storage_error", "Could not read the task.")


@mcp.tool()
def cancel_task(task_id: str) -> dict[str, Any]:
    """Cancel a pending or running task."""
    try:
        return {"ok": True, "task": TaskQueue().cancel(_task_id(task_id))}
    except TaskNotFoundError:
        return _error("task_not_found", "No task exists with that ID.")
    except ValueError as error:
        return _error("invalid_state", str(error))
    except Exception as error:
        logger.warning("cancel_task failed (%s)", type(error).__name__)
        return _error("storage_error", "Could not cancel the task.")


@mcp.tool()
def retry_task(task_id: str) -> dict[str, Any]:
    """Retry a failed or cancelled task."""
    try:
        return {"ok": True, "task": TaskQueue().retry(_task_id(task_id))}
    except TaskNotFoundError:
        return _error("task_not_found", "No task exists with that ID.")
    except ValueError as error:
        return _error("invalid_state", str(error))
    except Exception as error:
        logger.warning("retry_task failed (%s)", type(error).__name__)
        return _error("storage_error", "Could not retry the task.")


@mcp.tool()
def preview_next_task() -> dict[str, Any]:
    """Preview the highest-priority pending task and its provider recommendation."""
    try:
        pending = TaskQueue().list("pending")
        if not pending:
            return {"ok": True, "task": None, "recommendation": None}
        selected = pending[0]
        return {
            "ok": True,
            "task": selected,
            "recommendation": _recommend(selected["description"]),
        }
    except UsageError as error:
        return _error("usage_unavailable", str(error))
    except Exception as error:
        logger.warning("preview_next_task failed (%s)", type(error).__name__)
        return _error("preview_unavailable", "Could not preview the next task.")


def run_stdio() -> None:
    """Run the MCP protocol over stdin/stdout only."""
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    run_stdio()
