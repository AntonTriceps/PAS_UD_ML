#!/usr/bin/env python3
"""Build the project's pinned PostgreSQL from the official source archive, without Homebrew."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
VERSION = '18.6'
SHA256 = '555610c24d53e4316da5b7d3fc25c279d96856d5e0e23ee308c328c5fa881d9f'
URL = f'https://ftp.postgresql.org/pub/source/v{VERSION}/postgresql-{VERSION}.tar.bz2'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, help='Use an already downloaded official archive')
    args = parser.parse_args()
    prefix = ROOT / '.runtime/pgsql'
    if (prefix / 'bin/postgres').exists():
        subprocess.run([str(prefix / 'bin/postgres'), '--version'], check=True)
        print('Сборка уже установлена; сервер и данные не изменены.')
        return
    for executable in ['make', 'cc']:
        if not shutil.which(executable):
            raise RuntimeError(f'Не найдена программа {executable}; нужны инструменты сборки C.')
    build = ROOT / '.runtime/build'
    build.mkdir(parents=True, exist_ok=True)
    archive = args.archive or build / f'postgresql-{VERSION}.tar.bz2'
    if not archive.exists():
        print('Получение исходного архива PostgreSQL с ftp.postgresql.org…', flush=True)
        with urllib.request.urlopen(URL, timeout=60) as response:
            content = response.read()
        temp = archive.with_suffix('.tmp')
        temp.write_bytes(content)
        temp.replace(archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
        raise RuntimeError('Контрольная сумма архива не совпадает с закреплённой версией.')
    source = build / f'postgresql-{VERSION}'
    if not source.exists():
        with tarfile.open(archive) as tf:
            if hasattr(tarfile, 'data_filter'):
                tf.extractall(build, filter='data')
            else:
                # Python 3.10/3.11: reject unsafe archive paths and links before extraction.
                for member in tf.getmembers():
                    target = (build / member.name).resolve()
                    if not target.is_relative_to(build.resolve()) or member.issym() or member.islnk():
                        raise RuntimeError('Небезопасный путь в архиве исходного кода.')
                tf.extractall(build)
    commands = [
        ['./configure', f'--prefix={prefix}', '--without-icu', '--without-readline', '--without-zlib'],
        ['make', f'-j{min(os.cpu_count() or 2, 6)}'],
        ['make', 'install']
    ]
    for stage, command in zip(['configure', 'build', 'install'], commands):
        print(f'Этап: {stage}. Журнал: .runtime/build/postgresql-{VERSION}/{stage}.log', flush=True)
        with (source / f'{stage}.log').open('w') as log:
            subprocess.run(command, cwd=source, stdout=log, stderr=subprocess.STDOUT, check=True)
    subprocess.run([str(prefix / 'bin/postgres'), '--version'], check=True)


if __name__ == '__main__':
    main()
