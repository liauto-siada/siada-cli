"""Shared default working directory for browser coding clients."""

from pathlib import Path

from siada.foundation.constants import SIADA_DIR_NAME


def get_default_code_workspace() -> Path:
    """Create and return the default workspace for browser and web sessions."""
    workspace = Path.home() / SIADA_DIR_NAME / "workspace" / "code_space"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace.resolve()