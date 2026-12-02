#!/usr/bin/env python3
"""Run integration tests in a newly created disposable database, then remove only that database."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import uuid
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]


def main():
    spec = importlib.util.spec_from_file_location('loader', ROOT / 'scripts/load_postgres.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.load_env(ROOT / '.env')
    name = 'pas_test_' + uuid.uuid4().hex[:12]
    with module.connect() as conn:
        conn.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
    try:
        env = dict(os.environ, PAS_TEST_PGDATABASE=name)
        result = subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-v'], cwd=ROOT, env=env)
        return result.returncode
    finally:
        with module.connect() as conn:
            conn.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(name)))


if __name__ == '__main__':
    sys.exit(main())
