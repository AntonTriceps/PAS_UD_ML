#!/usr/bin/env python3
"""Load newly published batches and atomically refresh PostgreSQL analytics."""
import argparse
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import sys
import uuid

import forecast
from load_postgres import ROOT, LOCK_ID, connect, load, load_env, migrate, safe_error

MATERIALIZED = ('staging.meter_checks', 'staging.weather_checks', 'staging.meter_events',
                'staging.meter_intervals', 'mart.consumption_daily', 'mart.consumption_monthly')


def refresh(conn, first, expected, config, *, force=False, root=ROOT):
    checks = (root / 'sql/quality_checks.sql').read_text(encoding='utf-8')
    model_code = Path(forecast.__file__).read_text(encoding='utf-8')
    with conn.transaction():
        conn.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK_ID,))
        version = conn.execute("SELECT md5(coalesce(string_agg(batch_id::text,',' ORDER BY batch_id),'')) FROM meta.loaded_files").fetchone()[0]
        migrations = conn.execute('SELECT version, checksum FROM meta.schema_migrations ORDER BY version').fetchall()
        inputs = [version, migrations, first, expected, config, checks, model_code]
        signature = hashlib.sha256(json.dumps(inputs, default=str, sort_keys=True).encode()).hexdigest()
        previous = conn.execute("""SELECT source_signature FROM meta.processing_runs
            WHERE status = 'success' ORDER BY finished_at DESC LIMIT 1""").fetchone()
        run_id = uuid.uuid4()
        conn.execute("""INSERT INTO meta.processing_runs(run_id,status,source_signature,expected_date)
            VALUES (%s,'running',%s,%s)""", (run_id, signature, expected))
        if not force and previous == (signature,):
            conn.execute("UPDATE meta.processing_runs SET status='skipped',finished_at=clock_timestamp() WHERE run_id=%s", (run_id,))
            return {'processing': 'skipped', 'reason': 'Исходные партии и настройки не изменились'}
        try:
            with conn.transaction():
                conn.execute("""INSERT INTO meta.processing_config(first_date,expected_date) VALUES (%s,%s)
                    ON CONFLICT(singleton) DO UPDATE SET first_date=excluded.first_date,expected_date=excluded.expected_date""",
                    (first, expected))
                for relation in MATERIALIZED:
                    conn.execute(f'REFRESH MATERIALIZED VIEW {relation}')
                conn.execute(checks, (run_id,))
                model = forecast.run_forecast(conn, run_id, config, expected)
                daily = conn.execute('SELECT count(*) FROM mart.consumption_daily').fetchone()[0]
                quarantined = conn.execute('SELECT count(DISTINCT (entity,raw_id)) FROM staging.quarantine').fetchone()[0]
                conn.execute("""UPDATE meta.processing_runs SET status='success',finished_at=clock_timestamp(),
                    daily_rows=%s,quarantined_rows=%s WHERE run_id=%s""", (daily, quarantined, run_id))
        except Exception as exc:
            conn.execute("""UPDATE meta.processing_runs SET status='failed',finished_at=clock_timestamp(),
                error_message=%s WHERE run_id=%s""", (safe_error(exc), run_id))
            # Commit the failed-run record outside the rolled-back savepoint before reporting it.
            return {'processing': 'failed', 'run_id': str(run_id), 'error': safe_error(exc)}
        return {'processing': 'success', 'run_id': str(run_id), 'daily_rows': daily,
                'quarantined_rows': quarantined, 'model': model}


def run(root=ROOT, *, only_process=False, force=False):
    load_env(root / '.env')
    if not os.environ.get('PGDATABASE'):
        raise ValueError('Настройте подключение к PostgreSQL в .env')
    if not only_process:
        load(root)
    cfg = json.loads((root / 'config/dataset.json').read_text(encoding='utf-8'))
    model = json.loads((root / 'config/model.json').read_text(encoding='utf-8'))
    state = json.loads((root / 'data/state/publisher.json').read_text(encoding='utf-8'))
    first = date.fromisoformat(cfg['history_start'])
    expected = date.fromisoformat(state['last_published_date'])
    if not date.fromisoformat(cfg['history_end']) <= expected <= date.fromisoformat(cfg['replay_end']):
        raise ValueError('Дата публикации вне настроенного периода')
    with connect() as conn:
        migrate(conn, root)
        return refresh(conn, first, expected, model, force=force, root=root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--process-only', action='store_true', help='Обработать уже загруженные данные')
    parser.add_argument('--force', action='store_true', help='Пересчитать витрины и прогноз')
    args = parser.parse_args()
    result = run(only_process=args.process_only, force=args.force)
    print(json.dumps(result, ensure_ascii=False, default=str, indent=2))
    return int(result['processing'] == 'failed')


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        print(safe_error(exc), file=sys.stderr)
        sys.exit(1)
