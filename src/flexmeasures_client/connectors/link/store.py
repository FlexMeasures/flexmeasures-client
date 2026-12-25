"""Where a connector keeps its link tokens: a JSON file, readable by its owner only, and replaced atomically."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


class TokenStore:
    """The state of one connector link in one file, which no two running connectors may share.

    A renewed token is written here (as ``pending_token``) before it is confirmed with FlexMeasures,
    so that a connector which dies right after confirming still holds the token which is now valid.

    :param path: The file, whose directory is created if needed.
    """

    def __init__(self, path: Path | str):
        self.path = Path(path).expanduser()

    def load(self) -> dict:
        """Read the state, which is empty if there is no file yet, or none which can be understood."""
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        except ValueError:
            data = None
        if not isinstance(data, dict):
            _LOGGER.error(
                "%s does not hold the state of a connector link, so the connector has to be paired again.",
                self.path,
            )
            return {}
        return data

    def save(self, data: dict) -> None:
        """Replace the state, such that a crash leaves either the old state or the new one."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A new file of its own, which mkstemp creates with owner-only permissions, whatever an earlier crash left behind.
        fd, tmp_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as tmp_file:
                json.dump(data, tmp_file)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        self._sync_directory()

    def _sync_directory(self) -> None:
        """Have the rename itself survive a power cut, on platforms where a directory can be synced."""
        try:
            fd = os.open(self.path.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)
