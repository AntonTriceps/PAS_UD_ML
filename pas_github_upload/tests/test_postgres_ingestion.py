"""Real PostgreSQL integration checks in a disposable, explicitly named test database."""
import contextlib
import csv
from datetime import date
from decimal import Decimal
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
try:
    import psycopg
except ImportError:
    psycopg = None


@unittest.skipUnless(psycopg and os.environ.get('PAS_TEST_PGDATABASE'), 'Нужны psycopg и отдельная PAS_TEST_PGDATABASE')
class PostgresIngestionTests(unittest.TestCase):
    def assert_processed_history(self, conn, root, processing, config):
        first = date(2024, 10, 1)
        end = date(2026, 9, 30)
        result = processing.refresh(conn, first, end, config, root=root)
        self.assertEqual(result['processing'], 'success', result)
        self.assertEqual(result['quarantined_rows'], 0)
        self.assertEqual(result['daily_rows'], 65700)
        daily = conn.execute("""SELECT consumption_date,building_id,resource_type,consumption,unit
            FROM mart.consumption_daily ORDER BY 1,2,3""").fetchall()
        with (root / 'data/reference/consumption_daily_expected.csv').open(encoding='utf-8', newline='') as source:
            expected = sorted((date.fromisoformat(r['date']),r['building_id'],r['resource_type'],Decimal(r['consumption']),r['unit'])
                              for r in csv.DictReader(source) if r['date'] <= end.isoformat())
        self.assertTrue(daily == expected, 'Суточная витрина не совпала с независимым эталоном.')
        monthly = conn.execute("""SELECT to_char(consumption_month,'YYYY-MM'), building_id, resource_type, consumption
            FROM mart.consumption_monthly ORDER BY 1,2,3""").fetchall()
        with (root / 'data/reference/consumption_monthly_expected.csv').open(encoding='utf-8', newline='') as source:
            expected = sorted((r['month'],r['building_id'],r['resource_type'],Decimal(r['consumption']))
                              for r in csv.DictReader(source) if r['is_complete_month'] == 'True')
        self.assertTrue(monthly == expected, 'Месячная витрина не совпала с независимым эталоном.')
        self.assertEqual(conn.execute('SELECT count(*),sum(failed_count) FROM meta.quality_results').fetchone(), (14, 0))
        sizes = conn.execute('SELECT DISTINCT split,days FROM meta.model_metrics ORDER BY 1').fetchall()
        self.assertEqual(sizes, [('test', 273), ('validation', 92)])
        self.assertEqual(result['model']['forecast_date'], date(2026,10,1))
        self.assertEqual(processing.refresh(conn, first, end, config, root=root)['processing'], 'skipped')
        consumption, opening, closing, file_path = conn.execute("""SELECT consumption,opening_reading,closing_reading,closing_file
            FROM mart.daily_lineage WHERE building_id='B001' AND resource_type='heat'
              AND consumption_date='2024-12-01'""").fetchone()
        self.assertEqual(consumption, Decimal(closing) - Decimal(opening))
        self.assertEqual(file_path, 'data/source/meters/history.csv')

    def assert_bad_batch_and_history(self, loader, root, processing, config):
        meter_path = root / 'data/source/meters/2026-10-02.csv'
        weather_path = root / 'data/source/weather/2026-10-02.json'
        shutil.copyfile(root / 'data/replay/weather/2026-10-02.json', weather_path)
        with (root / 'data/replay/meters/2026-10-02.csv').open(encoding='utf-8', newline='') as original:
            reader = csv.DictReader(original)
            fields = reader.fieldnames
            data = list(reader)
        data[0]['reading'] = 'bad_number'
        data[1]['building_external_id'] = 'unlisted_house'
        data[2]['reading'] = '0.000'
        with meter_path.open('w', encoding='utf-8', newline='') as corrupted:
            writer = csv.DictWriter(corrupted, fieldnames=fields)
            writer.writeheader()
            writer.writerows(data)
        buildings = root / 'data/static/buildings.csv'
        previous = buildings.read_text(encoding='utf-8')
        buildings.write_text(previous.replace('Учебный дом 001','Учебный дом 001 (проверка)',1), encoding='utf-8')
        loader.load(root)
        with loader.connect() as conn:
            result = processing.refresh(conn, date(2024,10,1), date(2026,10,2), config, root=root)
            self.assertEqual(result['processing'], 'success', result)
            self.assertGreaterEqual(result['quarantined_rows'], 2)
            self.assertIsNone(result['model']['forecast_date'])
            issues = dict(conn.execute("""SELECT check_code,failed_count FROM meta.quality_results
                WHERE run_id=(SELECT run_id FROM meta.processing_runs WHERE status='success' ORDER BY finished_at DESC LIMIT 1)"""))
            for code in ('reading_types','meter_links','counter_decrease','meter_freshness','coverage'):
                self.assertGreater(issues[code], 0, code)
            rows = conn.execute("""SELECT payload->>'building_name',valid_to IS NULL FROM meta.reference_history
                WHERE entity_type='buildings' AND entity_key='["B001"]'::jsonb ORDER BY valid_from""").fetchall()
            self.assertEqual(rows, [('Учебный дом 001', False), ('Учебный дом 001 (проверка)', True)])
        buildings.write_text(previous, encoding='utf-8')
        loader.load(root)
        with loader.connect() as conn:
            self.assertEqual(conn.execute("""SELECT count(*) FROM meta.reference_history WHERE entity_type='buildings'
                AND entity_key='["B001"]'::jsonb""").fetchone()[0], 3)

    def test_atomic_incremental_ingestion(self):
        spec = importlib.util.spec_from_file_location('loader', ROOT / 'scripts/load_postgres.py')
        loader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loader)
        loader.load_env(ROOT / '.env')
        test_db = os.environ['PAS_TEST_PGDATABASE']
        self.assertTrue(test_db.startswith('pas_test_'), 'Тест допускается только в отдельной БД с префиксом pas_test_')
        old_db = os.environ.get('PGDATABASE')
        os.environ['PGDATABASE'] = test_db
        sys.path.insert(0, str(ROOT / 'scripts'))
        try:
            import run_project as processing

            with tempfile.TemporaryDirectory(prefix='pas-pg-test-') as tmp:
                root = Path(tmp)
                for folder in ('config', 'data', 'sql'):
                    shutil.copytree(ROOT / folder, root / folder)
                for group, ext in (('meters','csv'), ('weather','json')):
                    for batch in (root / f'data/replay/{group}').glob(f'*.{ext}'):
                        (root / f'data/source/{group}' / batch.name).unlink(missing_ok=True)
                config = json.loads((root / 'config/model.json').read_text())
                with loader.connect() as conn:
                    self.assertIsNone(conn.execute("SELECT to_regclass('meta.load_runs')").fetchone()[0], 'Тестовая БД должна быть пустой')
                with contextlib.redirect_stdout(io.StringIO()):
                    # Roll back after one real new batch; run log must survive.
                    with self.assertRaises(loader.SourceError):
                        loader.load(root, fail_after=1)
                    with loader.connect() as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM meta.loaded_files').fetchone()[0], 0)
                        self.assertEqual(conn.execute('SELECT count(*) FROM ref.resources').fetchone()[0], 0)
                        self.assertEqual(conn.execute('SELECT status,rows_inserted FROM meta.load_runs ORDER BY started_at DESC LIMIT 1').fetchone(), ('failed', 0))
                    first = loader.load(root)
                    self.assertEqual(first['files_loaded'], 6)
                    with loader.connect() as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM raw.meter_readings').fetchone()[0], 65790)
                        self.assertEqual(conn.execute('SELECT count(*) FROM raw.weather_daily').fetchone()[0], 730)
                    second = loader.load(root)
                    self.assertEqual(second['rows_inserted'], 0)
                    self.assertEqual(second['files_skipped'], 6)
                    with loader.connect() as conn:
                        self.assert_processed_history(conn, root, processing, config)
                    # Publish only one half; input discovery must reject it without committing any file.
                    p = root / 'data/source/meters/2026-10-01.csv'
                    shutil.copyfile(root / 'data/replay/meters/2026-10-01.csv', p)
                    with self.assertRaises(loader.SourceError):
                        loader.load(root)
                    shutil.copyfile(root / 'data/replay/weather/2026-10-01.json', root / 'data/source/weather/2026-10-01.json')
                    with self.assertRaises(loader.SourceError):
                        loader.load(root, fail_after=1)
                    with loader.connect() as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM raw.meter_readings').fetchone()[0], 65790)
                        self.assertEqual(conn.execute('SELECT count(*) FROM meta.loaded_files').fetchone()[0], 6)
                    new_day = loader.load(root)
                    self.assertEqual(new_day['files_loaded'], 2)
                    self.assertEqual(new_day['rows_inserted'], 91)
                    self.assertEqual(loader.load(root)['rows_inserted'], 0)
                    with loader.connect() as conn:
                        refreshed = processing.refresh(conn, date(2024,10,1), date(2026,10,1), config, root=root)
                        self.assertEqual(refreshed['processing'], 'success', refreshed)
                        self.assertEqual(refreshed['daily_rows'], 65790)
                        self.assertEqual(refreshed['model']['forecast_date'], date(2026,10,2))
                        self.assertEqual(conn.execute("""SELECT count(*) FROM mart.consumption_monthly
                            WHERE consumption_month='2026-10-01' AND consumption IS NULL AND observed_days=1""").fetchone()[0], 90)
                    # New filename with same observations must not create duplicates.
                    shutil.copyfile(p, root / 'data/source/meters/2026-10-02.csv')
                    shutil.copyfile(root / 'data/source/weather/2026-10-01.json', root / 'data/source/weather/2026-10-02.json')
                    repeated = loader.load(root)
                    self.assertEqual(repeated['rows_inserted'], 0)
                    self.assertEqual(repeated['rows_duplicate'], 91)
                    # Same key, changed value: preserve old record and roll back new file version.
                    original = p.read_bytes()
                    text = original.decode('utf-8').splitlines()
                    fields = text[1].split(',')
                    fields[7] = '999999.000'
                    text[1] = ','.join(fields)
                    p.write_text('\n'.join(text) + '\n', encoding='utf-8')
                    with self.assertRaises(loader.SourceError):
                        loader.load(root)
                    p.write_bytes(original)
                    # Unknown source schema is rejected.
                    obj = json.loads((root / 'data/source/weather/2026-10-02.json').read_text())
                    obj['schema_version'] = '2.0'
                    (root / 'data/source/weather/2026-10-02.json').write_text(json.dumps(obj), encoding='utf-8')
                    with self.assertRaises(loader.SourceError):
                        loader.load(root)
                    with loader.connect() as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM raw.meter_readings').fetchone()[0], 65880)
                        self.assertEqual(conn.execute('SELECT count(*) FROM raw.weather_daily').fetchone()[0], 731)
                        self.assertEqual(conn.execute("SELECT count(*) FROM meta.load_runs WHERE status='running'").fetchone()[0], 0)
                    self.assert_bad_batch_and_history(loader, root, processing, config)
        finally:
            sys.path.pop(0)
            if old_db is not None:
                os.environ['PGDATABASE'] = old_db
            else:
                os.environ.pop('PGDATABASE', None)


if __name__ == '__main__':
    unittest.main()
