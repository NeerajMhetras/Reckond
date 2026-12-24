"""Reproducibility metadata and best-effort Linux process measurements."""
import os
import platform
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from threading import Event, Thread


def _field(path, name):
    try:
        with open(path) as source:
            for line in source:
                key, _, value = line.partition(":")
                if key.strip() == name:
                    return value.strip()
    except OSError:
        pass
    return None


def _bytes(path, key):
    value = _field(path, key)
    return int(value.split()[0]) * 1024 if value else None


def environment():
    def git(*args):
        try:
            return subprocess.check_output(["git", *args], cwd=Path(__file__).resolve().parents[2],
                                           stderr=subprocess.DEVNULL, timeout=5, text=True).strip()
        except (OSError, subprocess.SubprocessError):
            return None

    dirty = git("status", "--porcelain")
    dependencies = {}
    for package in ("numpy", "scipy", "scikit-learn", "SQLAlchemy", "psycopg2-binary",
                    "fastapi", "pydantic", "redis", "httpx"):
        try:
            dependencies[package] = version(package)
        except PackageNotFoundError:
            dependencies[package] = None
    return dict(timestamp=datetime.now(timezone.utc).isoformat(), commit=git("rev-parse", "HEAD"),
                dirty=None if dirty is None else bool(dirty), python=platform.python_version(),
                os=platform.platform(), cpu=_field("/proc/cpuinfo", "model name") or platform.processor(),
                logical_cpus=os.cpu_count(), available_ram_bytes=_bytes("/proc/meminfo", "MemAvailable"),
                dependencies=dependencies)


@contextmanager
def rss_sample():
    def rss():
        return _bytes("/proc/self/status", "VmRSS")

    before = rss()
    if before is None:
        yield {"status": "unsupported"}
        return
    data = {"status": "measured", "before_bytes": before, "sampled_peak_bytes": before}
    stop = Event()

    def monitor():
        while not stop.wait(.01):
            data["sampled_peak_bytes"] = max(data["sampled_peak_bytes"], rss() or 0)

    thread = Thread(target=monitor, daemon=True)
    thread.start()
    try:
        yield data
    finally:
        stop.set()
        thread.join()
        after = rss()
        data.update(after_bytes=after, delta_bytes=after - before if after is not None else None,
                    sampled_peak_bytes=max(data["sampled_peak_bytes"], after or 0))


def python_containers(*roots):
    """Approximate retained Python containers/scalars, counting shared references once."""
    from gc import get_referents
    from types import MappingProxyType

    seen = set()

    def size(obj):
        if id(obj) in seen:
            return 0
        seen.add(id(obj))
        total = sys.getsizeof(obj)
        if isinstance(obj, MappingProxyType):
            total += sum(size(ref) for ref in get_referents(obj))
        elif isinstance(obj, dict):
            total += sum(size(k) + size(v) for k, v in obj.items())
        elif isinstance(obj, (list, tuple, set, frozenset)):
            total += sum(size(v) for v in obj)
        return total

    return sum(map(size, roots))
