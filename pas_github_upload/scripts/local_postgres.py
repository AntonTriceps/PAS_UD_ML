#!/usr/bin/env python3
"""Manage a dedicated project PostgreSQL cluster, not a Homebrew background service."""
import argparse
import os
from pathlib import Path
import secrets
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / '.runtime'
PGDATA = RUNTIME / 'postgres'
PORT = 55432


def binaries():
    configured = os.environ.get('PAS_PG_BIN')
    candidates = [Path(configured)] if configured else []
    candidates += [ROOT / '.runtime/pgsql/bin', Path('/opt/homebrew/opt/postgresql@18/bin'), Path('/usr/local/opt/postgresql@18/bin')]
    for p in candidates:
        if (p / 'pg_ctl').exists():
            return p
    raise RuntimeError('Не найден PostgreSQL. Установите brew install postgresql@18 или задайте PAS_PG_BIN.')


def run(pg, command, *args, check=True, capture=False):
    return subprocess.run([str(pg / command), *map(str, args)], check=check,
                          capture_output=capture, text=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['setup', 'start', 'stop', 'status'])
    args = parser.parse_args()
    pg = binaries()
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    socket = RUNTIME / 'socket'
    socket.mkdir(mode=0o700, exist_ok=True)
    if args.command == 'status':
        return run(pg, 'pg_ctl', '-D', PGDATA, 'status', check=False).returncode
    if args.command == 'stop':
        return run(pg, 'pg_ctl', '-D', PGDATA, 'stop', '-m', 'fast', check=False).returncode
    if args.command == 'setup':
        if (PGDATA / 'PG_VERSION').exists():
            print('Кластер уже существует. Для запуска используйте start; .env сохранён.')
            return 0
        if (ROOT / '.env').exists():
            raise RuntimeError('Файл .env уже существует. Настройка не будет его перезаписывать.')
        password = secrets.token_urlsafe(32)
        password_file = RUNTIME / 'init_password'
        password_file.touch(mode=0o600)
        password_file.write_text(password + '\n', encoding='utf-8')
        try:
            run(pg, 'initdb', '-D', PGDATA, '-U', 'pas_loader', '--encoding=UTF8',
                '--locale=C', '--auth-local=scram-sha-256', '--auth-host=scram-sha-256',
                '--pwfile', password_file)
        finally:
            password_file.unlink(missing_ok=True)
        # Single quotes must be escaped for PostgreSQL config strings.
        socket_config = str(socket).replace("'", "''")
        with (PGDATA / 'postgresql.conf').open('a', encoding='utf-8') as f:
            f.write(f"\n# PAS project only\nport = {PORT}\nlisten_addresses = '127.0.0.1'\nunix_socket_directories = '{socket_config}'\ntimezone = 'Europe/Moscow'\n")
        env = ROOT / '.env'
        env.touch(mode=0o600)
        env.write_text(f'PGHOST=127.0.0.1\nPGPORT={PORT}\nPGDATABASE=pas_water_heat\nPGUSER=pas_loader\nPGPASSWORD={password}\nPGCONNECT_TIMEOUT=5\nPAS_DB_RETRIES=2\n', encoding='utf-8')
        run(pg, 'pg_ctl', '-D', PGDATA, '-l', RUNTIME / 'postgres.log', 'start', '-w')
        command_env = dict(os.environ, PGPASSWORD=password)
        subprocess.run([str(pg / 'createdb'), '-h', '127.0.0.1', '-p', str(PORT),
                        '-U', 'pas_loader', 'pas_water_heat'], env=command_env, check=True)
        print('Создана отдельная БД pas_water_heat на 127.0.0.1:55432. Пароль сохранён в .env.')
        return 0
    if not (PGDATA / 'PG_VERSION').exists():
        raise RuntimeError('Сначала выполните setup.')
    status = run(pg, 'pg_ctl', '-D', PGDATA, 'status', check=False, capture=True)
    if status.returncode == 0:
        print('PostgreSQL уже запущен.')
        return 0
    run(pg, 'pg_ctl', '-D', PGDATA, '-l', RUNTIME / 'postgres.log', 'start', '-w')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print(f'Ошибка настройки PostgreSQL: {exc}', file=sys.stderr)
        sys.exit(1)
