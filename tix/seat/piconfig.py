"""Write a self-contained pi config dir that points pi at the seat server.

pi reads its whole config from $PI_CODING_AGENT_DIR (default ~/.pi/agent). We write a models.json
with one provider, `seat`, speaking openai-completions to the loopback server, and a settings.json
that turns off update checks and telemetry. The dummy key is a literal, never a real credential.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

DEFAULT_PORT = 8791
MODEL = "seat"


def default_dir() -> Path:
    return Path(tempfile.gettempdir()) / f"tix-seat-pi-{os.getuid()}"


def write(dest: Path, port: int = DEFAULT_PORT, model: str = MODEL) -> dict:
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    models = {"providers": {"seat": {
        "baseUrl": f"http://127.0.0.1:{port}/v1",
        "api": "openai-completions",
        "apiKey": "seat-dummy-key",
        "compat": {"supportsDeveloperRole": False, "supportsReasoningEffort": False,
                   "supportsUsageInStreaming": True},
        "models": [{"id": model, "name": "Human in the seat", "reasoning": False,
                    "input": ["text"], "contextWindow": 200000, "maxTokens": 16000,
                    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}}],
    }}}
    (dest / "models.json").write_text(json.dumps(models, indent=2) + "\n")
    settings = {"defaultProvider": "seat", "defaultModel": model, "quietStartup": True}
    (dest / "settings.json").write_text(json.dumps(settings, indent=2) + "\n")
    cmd = (f"PI_CODING_AGENT_DIR={dest} PI_OFFLINE=1 PI_SKIP_VERSION_CHECK=1 PI_TELEMETRY=0 "
           f"pi --provider seat --model {model}")
    return {"dir": str(dest), "port": port, "command": cmd}
