"""Optional snapshots in a private local runtime directory, one file per PID."""
import asyncio
import json
import logging
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from app.recommendation.lifecycle import KINDS
from app.recommendation.operations import utc

logger = logging.getLogger(__name__)


def private_path(directory: Path, pid: int):
    mode = directory.lstat()
    if (not directory.is_absolute() or not stat.S_ISDIR(mode.st_mode)
            or mode.st_uid != os.geteuid() or stat.S_IMODE(mode.st_mode) != 0o700 or pid <= 0):
        raise ValueError("Expected an absolute private directory owned by the service user (0700)")
    return directory / f"recommendation-{pid}.json"


def write_snapshot(path, data):
    with NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as output:
        temp = Path(output.name)
        try:
            json.dump(data, output, allow_nan=False)
            output.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def snapshot(refresh):
    return dict(pid=os.getpid(), sampled_at=utc(), monotonic=refresh.clock(),
                poll=refresh.poll_status(), models={k: refresh.status(k) for k in KINDS},
                metrics=refresh.manager.metrics.snapshot())


async def export(refresh, directory, stop):
    path = private_path(directory, os.getpid())
    failed = False
    try:
        while not stop.is_set():
            try:
                await asyncio.to_thread(write_snapshot, path, snapshot(refresh))
                failed = False
            except OSError:
                if not failed:
                    logger.warning("worker_snapshot_unavailable")
                failed = True
            try:
                await asyncio.wait_for(stop.wait(), 5)
            except TimeoutError:
                pass
    finally:
        await asyncio.to_thread(path.unlink, missing_ok=True)
