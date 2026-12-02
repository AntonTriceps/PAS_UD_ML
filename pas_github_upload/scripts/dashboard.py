#!/usr/bin/env python3
"""Local read-only dashboards backed by PostgreSQL."""
import argparse
from datetime import date, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from psycopg import Error
from psycopg.rows import dict_row

from load_postgres import ROOT, connect, load_env, safe_error

STATIC = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/styles.css': ('styles.css', 'text/css; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
}


def rows(conn, query, params=()):
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(query, params)
        return cur.fetchall()


def filters(conn):
    buildings = rows(conn, """SELECT building_id,payload->>'building_name' AS name,payload->>'district' AS district
        FROM ref.buildings ORDER BY building_id""")
    resources = rows(conn, """SELECT resource_type,unit,payload->>'resource_name' AS name
        FROM ref.resources ORDER BY resource_type""")
    bounds = rows(conn, 'SELECT first_date,expected_date FROM meta.processing_config')[0]
    return {'buildings': buildings, 'resources': resources, **bounds}


def get_date(params, key, fallback):
    return date.fromisoformat(params[key]) if params.get(key) else fallback


def overview(conn, params):
    choices = filters(conn)
    last = choices['expected_date']
    first = get_date(params, 'from', max(choices['first_date'], last - timedelta(days=89)))
    last = get_date(params, 'to', last)
    resource = params.get('resource', 'heat')
    grain = params.get('grain', 'day')
    building = params.get('building', '')
    district = params.get('district', '')
    if first > last or (last - first).days > 3660:
        raise ValueError('Укажите корректный период до 10 лет.')
    if resource not in {r['resource_type'] for r in choices['resources']} or grain not in ('day', 'month'):
        raise ValueError('Неизвестный ресурс или шаг графика.')
    if building and building not in {b['building_id'] for b in choices['buildings']}:
        raise ValueError('Неизвестный дом.')
    if district and district not in {b['district'] for b in choices['buildings']}:
        raise ValueError('Неизвестный район.')
    x = "date_trunc('month', consumption_date::timestamp)::date" if grain == 'month' else 'consumption_date'
    selected = (resource, first, last, building, building, district, district)
    where = """WHERE resource_type=%s AND consumption_date BETWEEN %s AND %s
               AND (%s='' OR building_id=%s) AND (%s='' OR district=%s)"""
    data = rows(conn, f"""SELECT {x} AS period, max(consumption_date) AS last_observed_date,
               CASE WHEN count(*)=count(consumption) THEN sum(consumption) END AS value,
               sum(consumption) AS observed_value, count(*) AS expected, count(consumption) AS valid,
               round(avg(temperature_mean_c), 2) AS temperature
        FROM mart.consumption_daily {where} GROUP BY 1 ORDER BY 1""", selected)
    breakdown = rows(conn, f"""SELECT building_id, max(building_name) AS building_name, max(district) AS district,
               CASE WHEN count(*)=count(consumption) THEN sum(consumption) END AS value,
               count(*) AS expected, count(consumption) AS valid
        FROM mart.consumption_daily {where} GROUP BY building_id ORDER BY value DESC NULLS LAST, building_id""", selected)
    metrics = rows(conn, """SELECT m.* FROM meta.model_metrics m
        WHERE m.run_id=(SELECT run_id FROM meta.processing_runs WHERE status='success' ORDER BY finished_at DESC LIMIT 1)
        AND split='test' ORDER BY selected DESC, model""")
    current = rows(conn, """SELECT r.latest_fact,r.selected_model,r.note,f.forecast_date,f.predicted_gcal
        FROM meta.model_runs r LEFT JOIN mart.heat_forecasts f ON f.run_id=r.run_id AND f.kind='next'
             AND f.model=r.selected_model
        WHERE r.run_id=(SELECT run_id FROM meta.processing_runs WHERE status='success' ORDER BY finished_at DESC LIMIT 1)""")
    return {'series': data, 'buildings': breakdown, 'metrics': metrics,
            'forecast': current[0] if current else None, 'forecast_scope_matches': resource == 'heat' and not building and not district,
            'from': first, 'to': last}


def operations(conn):
    processing = rows(conn, """SELECT started_at,finished_at,status,expected_date,daily_rows,quarantined_rows,error_message
        FROM meta.processing_runs ORDER BY started_at DESC LIMIT 10""")
    return {
        'quality': rows(conn, """SELECT q.* FROM meta.quality_results q
            WHERE run_id=(SELECT run_id FROM meta.processing_runs WHERE status='success' ORDER BY finished_at DESC LIMIT 1)
            ORDER BY (failed_count > 0) DESC, dimension, check_code"""),
        'loads': rows(conn, """SELECT started_at,status,files_loaded,files_skipped,rows_inserted,rows_duplicate,
            error_message FROM meta.load_runs ORDER BY started_at DESC LIMIT 10"""),
        'processing': processing,
        'quarantine': rows(conn, """SELECT q.entity,q.raw_id,q.observation_date,q.code,f.relative_path
            FROM staging.quarantine q JOIN meta.loaded_files f ON f.batch_id=q.first_batch_id
            ORDER BY observation_date DESC, raw_id DESC LIMIT 20"""),
        'catalog': rows(conn, 'SELECT * FROM meta.dataset_catalog ORDER BY dataset'),
        'history': rows(conn, """SELECT entity_type,entity_key,version_count,valid_from,payload,relative_path
            FROM (SELECT *,count(*) OVER (PARTITION BY entity_type,entity_key) AS version_count
                  FROM meta.reference_history) v
            WHERE valid_to IS NULL AND version_count > 1 ORDER BY valid_from DESC LIMIT 12"""),
        'bounds': rows(conn, """SELECT first_date,expected_date,
            (SELECT max(consumption_date) FROM mart.heat_daily WHERE heat_gcal IS NOT NULL) AS latest_heat,
            (SELECT max(observation_date) FROM staging.weather_daily) AS latest_weather,
            (SELECT count(*) FROM mart.consumption_daily WHERE consumption IS NULL) AS missing_daily,
            (SELECT max(loaded_at) FROM meta.loaded_files) AS latest_batch,
            (SELECT max(finished_at) FROM meta.processing_runs WHERE status='success') AS latest_refresh
            FROM meta.processing_config""")[0],
    }


def lineage(conn, params):
    day = date.fromisoformat(params['date'])
    data = rows(conn, """SELECT * FROM mart.daily_lineage
        WHERE consumption_date=%s AND building_id=%s AND resource_type=%s ORDER BY meter_id""",
        (day, params['building'], params['resource']))
    return {'rows': data}


def encode(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(type(value).__name__)


class Dashboard(BaseHTTPRequestHandler):
    def respond(self, status, content, media='application/json; charset=utf-8'):
        self.send_response(status)
        self.send_header('Content-Type', media)
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self'; script-src 'self'; object-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(content)

    def json(self, status, payload):
        self.respond(status, json.dumps(payload, default=encode, ensure_ascii=False, allow_nan=False).encode())

    def do_GET(self):
        request = urlsplit(self.path)
        if request.path in STATIC:
            file, media = STATIC[request.path]
            self.respond(200, (ROOT / 'dashboard' / file).read_bytes(), media)
            return
        if request.path not in ('/api/filters','/api/overview','/api/operations','/api/lineage'):
            self.json(404, {'error': 'Страница не найдена.'})
            return
        try:
            params = {name: values[0] for name, values in parse_qs(request.query, max_num_fields=16).items()}
            with connect() as conn, conn.transaction():
                conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                if request.path == '/api/filters':
                    payload = filters(conn)
                elif request.path == '/api/overview':
                    payload = overview(conn, params)
                elif request.path == '/api/operations':
                    payload = operations(conn)
                else:
                    payload = lineage(conn, params)
            self.json(200, payload)
        except (ValueError, KeyError) as exc:
            self.json(400, {'error': f'Некорректный запрос. {safe_error(exc)}'})
        except (Error, IndexError):
            self.json(503, {'error': 'Витрины недоступны. Проверьте PostgreSQL и выполните scripts/run_project.py.'})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8088)
    args = parser.parse_args()
    load_env(ROOT / '.env')
    if not os.getenv('PGDATABASE'):
        parser.error('Настройте подключение к PostgreSQL в .env')
    with ThreadingHTTPServer(('127.0.0.1', args.port), Dashboard) as server:
        print(f'Дашборды: http://127.0.0.1:{args.port}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
