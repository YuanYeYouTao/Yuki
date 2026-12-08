"""Give an assembled chat another Work deployment, as a different container would build."""

from dataclasses import replace
from typing import Any

from yuki.runtime.work_control import WorkDeployment


def redeploy(chat: Any, **changes: Any) -> WorkDeployment:
    """Replace what later activations of this chat receive; earlier ones keep their own."""
    deployment = replace(chat.work_deployment, **changes)
    chat.work_deployment = deployment
    chat.runtime.main_turns._invocations.deployment = deployment
    return deployment
