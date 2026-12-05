"""Logging configuration for Claude Swap."""

import logging
import json
import os
import socket
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path

from claude_swap.locking import FileLock


class AutoSwitchEventLog:
    """Private, bounded JSONL history for typed auto-switch events.

    Each append opens and closes its file under a dedicated process lock,
    including rotation, so concurrent engines cannot interleave lines or
    keep writing to a renamed inode. No open handles or logger registrations
    survive an append. Construction is read-only; the engine owns reporting
    failures without interfering with account rotation.

    Files are 0600 on POSIX. The log lock never opens account/state files or
    takes credential locks, so callers may append while holding engine state.
    """

    def __init__(self, path: str | Path, *, max_bytes: int, backups: int):
        self.path = Path(path).expanduser()
        if not self.path.is_absolute() or max_bytes <= 0 or backups < 1:
            raise ValueError("event log needs an absolute path, positive size and at least one backup")
        self.max_bytes = max_bytes
        self.backups = backups
        self.monitor_id = uuid.uuid4().hex
        self.host = socket.gethostname()

    def append(self, event: dict) -> None:
        record = {**event, "monitorId": self.monitor_id, "pid": os.getpid(), "host": self.host}
        data = (json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        # Resolve file/parent symlinks so aliases serialize against one lock
        # and rotation writes through a configured symlink rather than
        # replacing the link itself.
        path = self.path.resolve()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = path.with_name(f".{path.name}.lock")
        fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            if os.name == "posix":
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with FileLock(lock_path, timeout=1.0):
            size = 0
            if path.exists():
                if not path.is_file():
                    raise OSError("event log path is not a regular file")
                if os.name == "posix":
                    path.chmod(0o600)
                size = path.stat().st_size
            if size and size + len(data) > self.max_bytes:
                for index in range(self.backups, 0, -1):
                    source = path if index == 1 else path.with_name(f"{path.name}.{index - 1}")
                    if source.exists():
                        source.replace(path.with_name(f"{path.name}.{index}"))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            start = None
            try:
                start = os.fstat(fd).st_size
                if os.name == "posix":
                    os.fchmod(fd, 0o600)
                offset = 0
                while offset < len(data):
                    written = os.write(fd, data[offset:])
                    if written <= 0:
                        raise OSError("event log write made no progress")
                    offset += written
                os.fsync(fd)
            except Exception:
                # Keep the next successful append from joining a partial
                # line left by a failed write (e.g. a full filesystem).
                try:
                    if start is not None:
                        os.ftruncate(fd, start)
                except OSError:
                    pass
                raise
            finally:
                os.close(fd)


class _LazyDirRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that creates its parent dir on first emit.

    Keeps the backup root from being materialized just because the switcher
    was instantiated. Necessary so a no-op run (e.g. ``cswap --status`` with
    no managed accounts) doesn't lay down ``cache/`` or log files inside the
    XDG path, which would later trip the legacy → XDG migration collision
    check if a legacy directory appeared between runs.
    """

    def _open(self):  # type: ignore[override]
        Path(self.baseFilename).parent.mkdir(parents=True, exist_ok=True)
        return super()._open()


def setup_logging(log_dir: Path, debug: bool = False) -> logging.Logger:
    """Setup logging with file and optional console output.

    The log directory is *not* created eagerly; it materializes on the first
    log record actually written, via ``_LazyDirRotatingFileHandler``.

    Args:
        log_dir: Directory to store log files.
        debug: Enable debug logging to console.

    Returns:
        Configured logger instance.
    """
    logger = logging.getLogger("claude-swap")
    logger.setLevel(logging.DEBUG if debug else logging.INFO)

    # Clear any existing handlers
    logger.handlers.clear()

    # File handler - opens lazily so the dir is only created when something
    # is actually logged.
    log_file = log_dir / "claude-swap.log"
    file_handler = _LazyDirRotatingFileHandler(
        log_file,
        maxBytes=1024 * 1024,  # 1MB
        backupCount=3,
        delay=True,
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    )
    logger.addHandler(file_handler)

    # Console handler for debug mode
    if debug:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.DEBUG)
        console_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        logger.addHandler(console_handler)

    return logger
