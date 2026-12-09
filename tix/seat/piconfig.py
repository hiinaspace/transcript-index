"""Write a self-contained pi config dir that points pi at the seat server.

pi reads its whole config from $PI_CODING_AGENT_DIR (default ~/.pi/agent). We write a models.json
with one provider, `seat`, speaking openai-completions to the loopback server, and a settings.json
that turns off update checks and telemetry. The dummy key is a literal, never a real credential.
"""

from __future__ import annotations

import json
import os
import shlex
import tempfile
from pathlib import Path

DEFAULT_PORT = 8791
MODEL = "seat"


def _private_dir(dest: Path) -> Path:
    """An absolute directory that is ours alone: created 0700, or an existing one that is a real
    directory (not a link) owned by this user and closed to others. Files in it are replaced, never
    written through a link."""
    dest = Path(os.path.abspath(dest))
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = os.lstat(dest)
    if os.path.islink(dest) or st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise SystemExit(
            f"tix seat: {dest} is not a private directory of yours; pick another --dir"
        )
    return dest


def _put(path: Path, text: str) -> None:
    if path.is_symlink():
        path.unlink()
    path.write_text(text)


def default_dir() -> Path:
    return Path(tempfile.gettempdir()) / f"tix-seat-pi-{os.getuid()}"


def write(dest: Path, port: int = DEFAULT_PORT, model: str = MODEL) -> dict:
    dest = _private_dir(dest)
    models = {
        "providers": {
            "seat": {
                "baseUrl": f"http://127.0.0.1:{port}/v1",
                "api": "openai-completions",
                "apiKey": "seat-dummy-key",
                "compat": {
                    "supportsDeveloperRole": False,
                    "supportsReasoningEffort": False,
                    "supportsUsageInStreaming": True,
                },
                "models": [
                    {
                        "id": model,
                        "name": "Human in the seat",
                        "reasoning": False,
                        "input": ["text"],
                        "contextWindow": 200000,
                        "maxTokens": 16000,
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                    }
                ],
            }
        }
    }
    _put(dest / "models.json", json.dumps(models, indent=2) + "\n")
    settings = {"defaultProvider": "seat", "defaultModel": model, "quietStartup": True}
    _put(dest / "settings.json", json.dumps(settings, indent=2) + "\n")
    cmd = (
        f"PI_CODING_AGENT_DIR={shlex.quote(str(dest))} PI_OFFLINE=1 PI_SKIP_VERSION_CHECK=1 PI_TELEMETRY=0 "
        f"pi --provider seat --model {model}"
    )
    return {"dir": str(dest), "port": port, "command": cmd}


# ---------------------------------------------------------------- Codex CLI

CODEX_MODEL = (
    "gpt-5.5"  # a slug Codex ships metadata for, so it sends its full tool set (apply_patch...)
)


def codex_default_dir() -> Path:
    """A private dir; prefers the per-user runtime dir because Codex refuses to put helper
    binaries under the system temp dir and warns about it."""
    rt = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(rt) if rt and os.access(rt, os.W_OK) else Path(tempfile.gettempdir())
    return base / f"tix-seat-codex-{os.getuid()}"


def write_codex(dest: Path, port: int = DEFAULT_PORT, model: str = CODEX_MODEL) -> dict:
    """Write a CODEX_HOME whose only provider is the seat server. No auth.json, so the real
    login is never used; sandbox and approval settings are left at Codex's own defaults."""
    dest = _private_dir(dest)
    toml = f'''# written by `tix seat codex-config`; nothing here is a real credential
model = "{model}"
model_provider = "seat"
check_for_update_on_startup = false

[analytics]
enabled = false

[feedback]
enabled = false

[model_providers.seat]
name = "Seat (human in the model's chair)"
base_url = "http://127.0.0.1:{port}/v1"
env_key = "SEAT_API_KEY"
wire_api = "responses"
# the seat keeps the stream alive with events while a request or reply is held; this is the
# backstop if it ever cannot (Codex's default is 5 minutes of silence)
stream_idle_timeout_ms = 3600000
'''
    _put(dest / "config.toml", toml)
    env = f"CODEX_HOME={shlex.quote(str(dest))} SEAT_API_KEY=seat-dummy-key"
    return {
        "dir": str(dest),
        "port": port,
        "model": model,
        "interactive": f"{env} codex",
        "exec": f'{env} codex exec --skip-git-repo-check "your prompt" </dev/null',
    }
