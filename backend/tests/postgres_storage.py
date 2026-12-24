"""Disposable PostgreSQL storage. Only the socket may need a shorter path."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory


@contextmanager
def socket_directory(root):
    # Leave room for the filename and NUL in sockaddr_un. pg_ctl passes
    # options through a shell and clients also embed this path in URLs.
    def suitable(path):
        return (len(os.fsencode(Path(path) / ".s.PGSQL.5432")) < 104
                and re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(path)))

    override = os.environ.get("TEST_PG_SOCKET_DIR")
    if not override and suitable(root):
        yield str(root)
        return
    with TemporaryDirectory(dir=override or "/tmp") as short:
        if not suitable(short):
            raise ValueError("Set TEST_PG_SOCKET_DIR to a short, simple absolute directory")
        yield short
