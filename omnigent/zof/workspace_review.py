"""A saved review request may attach a bounded, tracked patch from its assigned workspace."""

from pathlib import Path

from omnigent.entities.conversation import ConversationItem, MessageData
from omnigent.zof.copilot_client import MAX_MESSAGE_CHARS

DIFF_HEADER = "X-Omnigent-Zof-Workspace-Diff"
DIFF_ERRORS = {
    "unavailable": "The current workspace Git diff is unavailable. Paste a diff to review.",
    "empty": "There are no tracked changes to review in this workspace.",
    "too_large": (
        "The current workspace Git diff is too large for Zof. Paste a smaller diff to review."
    ),
}


def is_saved_workspace_review(item: ConversationItem | None) -> bool:
    if (
        not item
        or not isinstance(item.data, MessageData)
        or item.data.role != "user"
        or item.data.is_meta
    ):
        return False
    blocks = item.data.content
    if len(blocks) != 1 or blocks[0].get("type") != "input_text":
        return False
    text = blocks[0].get("text")
    if not isinstance(text, str):
        return False
    words = " ".join(text.casefold().strip().rstrip(".!?").split())
    return words in {
        "@zof review this",
        "@zof, review this",
        "@zof review this diff",
        "@zof, review this diff",
    }


async def read_workspace_diff(workspace: Path | None) -> tuple[str, str]:
    """Read staged and unstaged tracked changes under the room's explicit working directory."""
    from omnigent.host.workspace_git.runner import (
        Deadline,
        GitError,
        GitProblem,
        GitRepository,
        runs_on_this_host,
    )

    if workspace is None or not workspace.is_absolute() or not runs_on_this_host():
        return "unavailable", ""
    deadline = Deadline(3)
    try:
        repository = await GitRepository.discover(workspace, deadline)
        if repository is None or not workspace.is_relative_to(repository.top_level):
            return "unavailable", ""
        patch = await repository.run(
            [
                "diff",
                "--patch",
                "--relative",
                "--no-color",
                "--no-renames",
                "--ignore-submodules=all",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "HEAD",
                "--",
                ".",
            ],
            deadline=deadline,
            stdout_bytes=MAX_MESSAGE_CHARS,
        )
        return ("ready", patch.decode("utf-8")) if patch else ("empty", "")
    except GitError as exc:
        return ("too_large" if exc.problem == GitProblem.OUTPUT_TOO_LARGE else "unavailable"), ""
    except (OSError, UnicodeDecodeError):
        return "unavailable", ""
