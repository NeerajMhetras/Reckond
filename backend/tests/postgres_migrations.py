import os
import subprocess
import sys
from pathlib import Path


def migration(direction, revisions):
    return subprocess.check_output(
        [sys.executable, "-m", "alembic", direction, revisions, "--sql"],
        cwd=Path(__file__).resolve().parents[1], text=True,
        env=dict(os.environ, DATABASE_URL="postgresql+psycopg2://tester@/postgres"),
    )
