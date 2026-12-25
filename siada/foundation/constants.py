from pathlib import Path

# Siada directory name constant
SIADA_DIR_NAME = ".siada-cli"

# Siada home directory - the default configuration and data directory
SIADA_HOME = Path.home() / SIADA_DIR_NAME

CHECKPOINT_INIT_TIMEOUT = 60  # timeout for checkpoint initialization (seconds)

# Timeout for a single POST attempt to the LLM backend (seconds).
LLM_API_POST_TIMEOUT = 600 * 2  # 20 minutes

# Marker set on the siada-cli process spawned by the chrome-acp browser
# proxy. The agent stays "coder"; only the X-Siada-Event-Type analytics
# header is remapped for the main coding agent (CodeGenAgent ->
# BrowserCodeGenAgent) so server-side analytics can separate browser traffic.
SIADA_BROWSER_LAUNCH_ENV = "SIADA_BROWSER_LAUNCH"
