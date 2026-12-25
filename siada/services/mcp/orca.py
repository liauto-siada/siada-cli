"""Discover host-managed MCP servers through the CLI supplied by an Orca pane."""

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field

from siada.config.mcp_config import MCPServerConfig
from siada.foundation.logging import logger


_ROUTING_KEYS = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LOCALAPPDATA", "USERPROFILE",
    "ORCA_USER_DATA_PATH", "ORCA_WORKSPACE_ID", "ORCA_TERMINAL_HANDLE",
    "ORCA_AGENT_SESSION_ID", "ORCA_RUNTIME_SOURCE_ID",
    "ORCA_RUNTIME_SOURCE_INCARNATION", "ORCA_RUNTIME_SOURCE_PROFILE_PATH",
)


@dataclass(frozen=True)
class OrcaMCP:
    command: str
    env: dict[str, str] = field(repr=False)

    @classmethod
    def from_terminal(cls) -> "OrcaMCP | None":
        """Capture the local pane's launcher and scope before loading project dotenv files."""
        env = os.environ
        if env.get("TERM_PROGRAM") != "Orca" or env.get("TERM") == "dumb" or not env.get("ORCA_TERMINAL_HANDLE"):
            return None
        if env.get("SIADA_ORCA_MCP", "").strip().lower() in {"0", "false", "off", "no"}:
            return None
        # Bot, remote and structured sessions have their own MCP delivery and identity.
        if any(env.get(key) for key in (
            "TMUX", "STY", "ORCA_BOT_TOOLS_TOKEN", "ORCA_ACP_DIRECT_MCP_AGENT", "ORCA_STRUCTURED_SESSION",
            "ORCA_ENVIRONMENT", "ORCA_REMOTE_PAIRING", "ORCA_PAIRING_CODE",
        )):
            return None
        launcher = env.get("ORCA_CLI_COMMAND")
        directory = env.get("ORCA_CLI_BIN_DIR")
        if launcher and os.path.isabs(launcher):
            command = shutil.which(launcher)
        elif directory and os.path.isabs(directory):
            command = shutil.which(os.path.join(directory, "orca"))
        else:
            return None
        if not command:
            return None
        return cls(command, {key: env[key] for key in _ROUTING_KEYS if env.get(key)})

    def discover(self) -> dict[str, MCPServerConfig]:
        """Only read public metadata. Orca checks workspace access on each connection."""
        try:
            result = subprocess.run(
                [self.command, "mcp", "list", "--json"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=3, check=True, env=self.env,
            )
            payload = json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logger.warning(f"Orca MCP discovery unavailable ({type(exc).__name__})")
            return {}
        result_data = payload.get("result") if isinstance(payload, dict) else None
        entries = result_data.get("servers") if isinstance(result_data, dict) else None
        if not isinstance(entries, list):
            logger.warning("Unexpected Orca MCP list response")
            return {}

        servers = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name, server_id = entry.get("name"), entry.get("id")
            disabled = entry.get("agentsOff")
            if not isinstance(disabled, list) or "siada" in disabled:
                continue
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
                continue
            if not isinstance(server_id, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{7,63}", server_id):
                continue
            servers[name] = MCPServerConfig(
                type="stdio", command=self.command, env=self.env.copy(),
                args=["mcp", "connect", server_id, "--agent", "siada"],
            )
        return servers