"""Read and update the .env file without losing comments or other lines.

The ops commands read .env here and never load it into os.environ: docker compose
prefers the process environment to .env, so a loaded copy would hide changes such
as a new tunnel address.
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"


def read_env(path: Path = ENV_PATH) -> dict[str, str]:
    """All KEY=value pairs of an env file. A missing file or value gives ''."""
    if not path.exists():
        return {}
    return {key: value or "" for key, value in dotenv_values(path).items()}


def set_env_value(path: Path, key: str, value: str) -> bool:
    """Write KEY=value into an env file, keeping every other line as it is.

    Replaces the line that sets KEY or appends one. Returns True if the file changed.
    """
    old_lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    new_line = f"{key}={value}"
    new_lines = [
        new_line if line.partition("=")[0].strip() == key else line
        for line in old_lines
    ]
    if new_line not in new_lines:
        new_lines.append(new_line)
    if new_lines == old_lines:
        return False
    replace_text(path, "\n".join(new_lines) + "\n")
    return True


def replace_text(path: Path, text: str) -> None:
    """Give a file new text in one step: a crash leaves the old file or the new one.

    The text goes into a temporary file in the same folder, which then takes the
    file's place with os.replace. The file keeps its permissions; a new file is
    for its owner only, as fits a file of secrets. The temporary name ends in
    .env, like ".env.k3j9x2ab.env": should a killed process leave it behind,
    .gitignore keeps it out of git like .env itself.
    """
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    handle, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f"{path.name}.", suffix=".env"
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
