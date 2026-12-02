#!/usr/bin/env python3
"""Atomic incremental intake of project CSV/JSON sources into PostgreSQL raw/ref."""
import argparse
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import time
import uuid
from datetime import date, datetime, timezone

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[1]
LOCK_ID = 726103091
METER_FIELDS = {'schema_version', 'event_id', 'source_id', 'meter_id', 'building_external_id',
                'observed_at', 'resource_type', 'reading', 'unit', 'reading_kind', 'is_synthetic'}
WEATHER_FIELDS = {'date', 'location_id', 'temperature_mean_c', 'temperature_min_c',
                  'temperature_max_c', 'precipitation_mm', 'source_id', 'is_synthetic'}


class SourceError(ValueError):
    pass


def load_env(path):
    if path.exists():
        for line in path.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            key, sep, value = line.partition('=')
            if not sep or not key.strip().replace('_', '').isalnum():
                raise ValueError('Неверная строка .env')
            os.environ.setdefault(key.strip(), value.strip())


def connect():
    # libpq reads PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD directly from the environment.
    return psycopg.connect('', autocommit=True, connect_timeout=int(os.getenv('PGCONNECT_TIMEOUT', '5')),
                           application_name='pas_source_loader', options='-c statement_timeout=60000 -c lock_timeout=5000')


def safe_error(exc):
    value = str(exc)
    password = os.getenv('PGPASSWORD')
    if password:
        value = value.replace(password, '[hidden]')
    return value[:1500]


def migrate(conn, root):
    # Migration checksum guards accidental editing of an already applied migration.
    conn.execute('CREATE SCHEMA IF NOT EXISTS meta')
    conn.execute('CREATE TABLE IF NOT EXISTS meta.schema_migrations (version text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())')
    for p in sorted((root / 'sql').glob('[0-9][0-9][0-9]_*.sql')):
        text = p.read_text(encoding='utf-8')
        checksum = hashlib.sha256(text.encode()).hexdigest()
        with conn.transaction():
            conn.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK_ID + 1,))
            row = conn.execute('SELECT checksum FROM meta.schema_migrations WHERE version=%s', (p.name,)).fetchone()
            if row:
                if row[0] != checksum:
                    raise SourceError(f'Изменена уже применённая миграция {p.name}. Добавьте новую миграцию.')
                continue
            conn.execute(text)
            conn.execute('INSERT INTO meta.schema_migrations(version,checksum) VALUES (%s,%s)', (p.name, checksum))


def sources(root):
    files = [(root / f'data/static/{name}.csv', name) for name in ['resources', 'buildings', 'meters', 'building_aliases']]
    for p, _ in files:
        if not p.is_file():
            raise SourceError(f'Нет обязательного справочника {p.relative_to(root)}')
    history = [(root / 'data/source/meters/history.csv', 'meter_readings'),
               (root / 'data/source/weather/history.json', 'weather_daily')]
    for p, _ in history:
        if not p.is_file():
            raise SourceError(f'Нет исходной истории {p.relative_to(root)}')
    files += history
    meters = {p.stem: p for p in (root / 'data/source/meters').glob('*.csv') if p.stem != 'history'}
    weather = {p.stem: p for p in (root / 'data/source/weather').glob('*.json') if p.stem != 'history'}
    if meters.keys() != weather.keys():
        missing = sorted(meters.keys() ^ weather.keys())
        raise SourceError(f'Неполная публикация: нет пары показания/погода за {missing}. Повторите advance.')
    for d in sorted(meters):
        date.fromisoformat(d)
        files.extend([(meters[d], 'meter_readings'), (weather[d], 'weather_daily')])
    return files


def read_rows(content, kind):
    if kind == 'weather_daily':
        envelope = json.loads(content.decode('utf-8'))
        if set(envelope) != {'schema_version', 'source_id', 'rows'} or envelope['schema_version'] != '1.0':
            raise SourceError('Неизвестная версия или структура погодного JSON; поддерживается 1.0')
        rows = envelope['rows']
        if not isinstance(rows, list) or not rows:
            raise SourceError('Погодная порция должна содержать непустой список rows')
        for row in rows:
            if set(row) != WEATHER_FIELDS or row['source_id'] != envelope['source_id']:
                raise SourceError('Неверный контракт погодной записи')
        return rows
    reader = csv.DictReader(io.StringIO(content.decode('utf-8-sig')))
    if not reader.fieldnames or len(reader.fieldnames) != len(set(reader.fieldnames)):
        raise SourceError('Отсутствующий заголовок или повторяющиеся названия колонок CSV')
    if kind == 'meter_readings' and set(reader.fieldnames or []) != METER_FIELDS:
        raise SourceError('Структура CSV показаний не соответствует версии 1.0')
    rows = list(reader)
    if not rows:
        raise SourceError('Пустая порция CSV')
    if any(None in row or any(value is None for value in row.values()) for row in rows):
        raise SourceError('Количество полей CSV не соответствует заголовку')
    if kind == 'meter_readings' and any(r['schema_version'] != '1.0' for r in rows):
        raise SourceError('Неизвестная версия показаний; поддерживается только 1.0')
    return rows


def references(conn, kind, rows, batch):
    keys = {'resources': ['resource_type'], 'buildings': ['building_id'],
            'meters': ['meter_id'], 'building_aliases': ['source_id', 'building_external_id']}[kind]
    columns = {'resources': ['resource_type', 'unit'], 'buildings': ['building_id'],
               'meters': ['meter_id', 'building_id', 'resource_type'],
               'building_aliases': ['source_id', 'building_external_id', 'building_id']}[kind]
    seen = set()
    for row in rows:
        if any(not row.get(col) for col in columns):
            raise SourceError(f'Отсутствует обязательное поле справочника {kind}')
        key = tuple(row[col] for col in keys)
        if key in seen:
            raise SourceError(f'Повтор ключа справочника {kind}: {key}')
        seen.add(key)
    with conn.cursor().copy('COPY raw.reference_snapshots(batch_id,row_number,entity_type,payload) FROM STDIN') as cp:
        for i, row in enumerate(rows, 1):
            cp.write_row((batch, i, kind, Jsonb(row)))
    names = [*columns, 'payload']
    updates = [col for col in names if col not in keys]
    query = sql.SQL('INSERT INTO ref.{} ({}) VALUES ({}) ON CONFLICT ({}) DO UPDATE SET {}, updated_at=clock_timestamp() WHERE ref.{}.payload IS DISTINCT FROM EXCLUDED.payload').format(
        sql.Identifier(kind), sql.SQL(',').join(map(sql.Identifier, names)),
        sql.SQL(',').join(sql.Placeholder() for _ in names),
        sql.SQL(',').join(map(sql.Identifier, keys)),
        sql.SQL(',').join(sql.SQL('{}=EXCLUDED.{}').format(sql.Identifier(col), sql.Identifier(col)) for col in updates),
        sql.Identifier(kind))
    with conn.cursor() as cur:
        cur.executemany(query, [tuple(row[col] for col in columns) + (Jsonb(row),) for row in rows])
        return cur.rowcount


def observations(conn, kind, rows, batch):
    if kind == 'meter_readings':
        columns = ['source_id', 'meter_id', 'observed_at', 'event_id', 'payload']
        keys = ['source_id', 'meter_id', 'observed_at']
        definitions = 'source_id text,meter_id text,observed_at timestamptz,event_id text,payload jsonb'
        tuples = []
        for row in rows:
            if any(not row.get(k) for k in ('source_id', 'meter_id', 'event_id', 'observed_at')):
                raise SourceError('Пустой идентификатор события или счётчика')
            timestamp = datetime.fromisoformat(row['observed_at'])
            if timestamp.utcoffset() is None:
                raise SourceError('Показание без часового пояса')
            tuples.append((row['source_id'], row['meter_id'], timestamp, row['event_id'], Jsonb(row)))
    else:
        columns = ['source_id', 'location_id', 'observation_date', 'payload']
        keys = ['source_id', 'location_id', 'observation_date']
        definitions = 'source_id text,location_id text,observation_date date,payload jsonb'
        tuples = []
        for row in rows:
            if not row['source_id'] or not row['location_id']:
                raise SourceError('Пустой идентификатор погодного источника/территории')
            tuples.append((row['source_id'], row['location_id'], date.fromisoformat(row['date']), Jsonb(row)))
    # Per-file temp table is dropped on success and automatically disappears on rollback.
    conn.execute(sql.SQL('CREATE TEMP TABLE incoming ({}) ON COMMIT DROP').format(sql.SQL(definitions)))
    with conn.cursor().copy(sql.SQL('COPY incoming({}) FROM STDIN').format(sql.SQL(',').join(map(sql.Identifier, columns)))) as cp:
        for row in tuples:
            cp.write_row(row)
    key_sets = [keys] + ([['source_id', 'event_id']] if kind == 'meter_readings' else [])
    for key in key_sets:
        group = sql.SQL(',').join(map(sql.Identifier, key))
        conflict = conn.execute(sql.SQL('SELECT 1 FROM incoming GROUP BY {} HAVING count(DISTINCT payload)>1 LIMIT 1').format(group)).fetchone()
        if conflict:
            raise SourceError(f'Конфликтующие версии одного ключа внутри {kind}; исходные данные не перезаписаны')
        join = sql.SQL(' AND ').join(sql.SQL('r.{}=t.{}').format(sql.Identifier(k), sql.Identifier(k)) for k in key)
        conflict = conn.execute(sql.SQL('SELECT 1 FROM incoming t JOIN raw.{} r ON {} WHERE r.payload IS DISTINCT FROM t.payload LIMIT 1').format(sql.Identifier(kind), join)).fetchone()
        if conflict:
            raise SourceError(f'Конфликт новой версии с уже загруженной записью {kind}; требуется явное правило исправления')
    query = sql.SQL('INSERT INTO raw.{} ({},first_batch_id) SELECT DISTINCT {},%s FROM incoming ON CONFLICT DO NOTHING').format(
        sql.Identifier(kind), sql.SQL(',').join(map(sql.Identifier, columns)), sql.SQL(',').join(map(sql.Identifier, columns)))
    inserted = conn.execute(query, (batch,)).rowcount
    conn.execute('DROP TABLE incoming')
    return inserted


def load_files(conn, root, stats, fail_after=None):
    for path, kind in sources(root):
        stats['failed_path'] = path.relative_to(root).as_posix()
        stats['files_seen'] += 1
        content = path.read_bytes()
        checksum = hashlib.sha256(content).hexdigest()
        previous = conn.execute('SELECT sha256 FROM meta.loaded_files WHERE relative_path=%s ORDER BY loaded_at DESC LIMIT 1', (stats['failed_path'],)).fetchone()
        if previous and previous[0] == checksum:
            stats['files_skipped'] += 1
            continue
        rows = read_rows(content, kind)
        if kind == 'meter_readings':
            source = 'synthetic_meters'
            if any(r['source_id'] != source for r in rows):
                raise SourceError('Источник CSV показаний должен быть synthetic_meters')
        elif kind == 'weather_daily':
            source = 'open_meteo_era5'
            if any(r['source_id'] != source for r in rows):
                raise SourceError('Источник погодной порции должен быть open_meteo_era5')
        else:
            source = f'reference_{kind}'
        batch = uuid.uuid4()
        conn.execute('INSERT INTO meta.loaded_files(batch_id,run_id,source_id,relative_path,sha256,rows_read) VALUES (%s,%s,%s,%s,%s,%s)',
                     (batch, stats['run_id'], source, stats['failed_path'], checksum, len(rows)))
        conn.execute('INSERT INTO raw.source_files(batch_id,content,media_type,schema_version) VALUES (%s,%s,%s,%s)',
                     (batch, content, 'application/json' if path.suffix == '.json' else 'text/csv', '1.0'))
        inserted = observations(conn, kind, rows, batch) if kind in ('meter_readings', 'weather_daily') else references(conn, kind, rows, batch)
        conn.execute('UPDATE meta.loaded_files SET rows_inserted=%s WHERE batch_id=%s', (inserted, batch))
        stats['rows_read'] += len(rows)
        stats['rows_inserted'] += inserted
        stats['rows_duplicate'] += len(rows) - inserted
        stats['files_loaded'] += 1
        if fail_after is not None and stats['files_loaded'] >= fail_after:
            raise SourceError('Искусственный сбой проверки транзакционного отката')
    stats['failed_path'] = None


def update_run(conn, stats, status, error=None):
    conn.execute('''UPDATE meta.load_runs SET finished_at=clock_timestamp(),status=%s,attempts=%s,
        files_seen=%s,files_loaded=%s,files_skipped=%s,rows_read=%s,rows_inserted=%s,rows_duplicate=%s,
        failed_path=%s,error_code=%s,error_message=%s WHERE run_id=%s''',
        (status, stats['attempts'], stats['files_seen'], stats['files_loaded'], stats['files_skipped'],
         stats['rows_read'], stats['rows_inserted'], stats['rows_duplicate'], stats['failed_path'],
         type(error).__name__ if error else None, safe_error(error) if error else None, stats['run_id']))


def log_local(root, stats, status, error):
    path = root / 'logs/load_runs.jsonl'
    path.parent.mkdir(exist_ok=True)
    record = dict(stats, status=status, recorded_at=datetime.now(timezone.utc).isoformat(),
                  error_code=type(error).__name__ if error else None, error_message=safe_error(error) if error else None)
    record['run_id'] = str(record['run_id'])
    with path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(record, ensure_ascii=False) + '\n')


def load(root=ROOT, fail_after=None):
    run_id = uuid.uuid4()
    retries = max(0, min(int(os.getenv('PAS_DB_RETRIES', '2')), 5))
    final_error = None
    for attempt in range(1, retries + 2):
        stats = dict(run_id=run_id, attempts=attempt, files_seen=0, files_loaded=0, files_skipped=0,
                     rows_read=0, rows_inserted=0, rows_duplicate=0, failed_path=None)
        conn = None
        committed = False
        try:
            conn = connect()
            migrate(conn, root)
            conn.execute('INSERT INTO meta.load_runs(run_id,status,attempts) VALUES (%s,%s,%s) ON CONFLICT(run_id) DO UPDATE SET status=%s,attempts=%s,finished_at=NULL',
                         (run_id, 'running', attempt, 'running', attempt))
            if not conn.execute('SELECT pg_try_advisory_lock(%s)', (LOCK_ID,)).fetchone()[0]:
                raise SourceError('Другой загрузчик уже работает. Повторите запуск после его завершения.')
            # This lock proves no other loader is processing old running rows.
            conn.execute("UPDATE meta.load_runs SET status='interrupted',finished_at=clock_timestamp(),error_code='InterruptedProcess',error_message='Предыдущий процесс завершился без результата' WHERE status='running' AND run_id<>%s", (run_id,))
            with conn.transaction():
                load_files(conn, root, stats, fail_after)
                update_run(conn, stats, 'success')
            committed = True
            log_local(root, stats, 'success', None)
            print(json.dumps(dict(stats, run_id=str(run_id), status='success'), ensure_ascii=False, indent=2))
            return stats
        except (Exception, KeyboardInterrupt) as exc:
            final_error = exc
            if committed:
                # Database commit is authoritative; a local journal failure cannot undo it.
                print('Данные зафиксированы в PostgreSQL, но локальный журнал недоступен.', file=sys.stderr)
                raise
            # Whole run is rolled back. These counts represent committed results, not attempted work.
            stats['files_loaded'] = stats['rows_inserted'] = stats['rows_duplicate'] = 0
            if conn is not None:
                try:
                    update_run(conn, stats, 'failed', exc)
                except psycopg.Error:
                    pass  # Local journal remains available when PostgreSQL itself is unavailable.
            log_local(root, stats, 'failed', exc)
            retryable = isinstance(exc, (psycopg.OperationalError, psycopg.errors.SerializationFailure, psycopg.errors.DeadlockDetected))
            if not retryable or attempt > retries:
                raise
            time.sleep(min(2 ** (attempt - 1), 8))
        finally:
            if conn is not None:
                conn.close()  # releases advisory lock even on failure
    raise final_error


def status():
    with connect() as conn:
        if conn.execute("SELECT to_regclass('meta.load_runs')").fetchone()[0] is None:
            print('Таблицы ещё не созданы. Выполните load.')
            return
        counts = {}
        for table in ['ref.buildings', 'ref.meters', 'ref.resources', 'ref.building_aliases',
                      'raw.meter_readings', 'raw.weather_daily', 'meta.loaded_files']:
            schema, name = table.split('.')
            counts[table] = conn.execute(sql.SQL('SELECT count(*) FROM {}.{}').format(sql.Identifier(schema), sql.Identifier(name))).fetchone()[0]
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute('SELECT run_id,started_at,finished_at,status,files_loaded,files_skipped,rows_inserted,error_code FROM meta.load_runs ORDER BY started_at DESC LIMIT 8')
            runs = cur.fetchall()
        print(json.dumps({'counts': counts, 'recent_runs': runs}, ensure_ascii=False, default=str, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['load', 'status'])
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--fail-after-files', type=int, help='Только для демонстрации отката: искусственный сбой после N новых файлов')
    args = parser.parse_args()
    root = args.root.resolve()
    load_env(root / '.env')
    if not os.environ.get('PGDATABASE') or not os.environ.get('PGUSER'):
        raise ValueError('Нет параметров подключения: выполните local_postgres.py setup или настройте .env')
    if args.command == 'load':
        load(root, args.fail_after_files)
    else:
        status()


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        print(f'Загрузка не завершена: {safe_error(exc)}', file=sys.stderr)
        sys.exit(1)
