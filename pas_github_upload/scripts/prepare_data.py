#!/usr/bin/env python3
"""Reproducible source dataset and model-time publisher; Python 3.10+, stdlib only."""
import argparse
import calendar
import csv
import hashlib
import json
import math
from pathlib import Path
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

ROOT = Path(__file__).resolve().parents[1]
RESOURCES = [
    {"resource_type": "cold_water", "resource_name": "Холодная вода", "unit": "m3"},
    {"resource_type": "hot_water", "resource_name": "Горячая вода", "unit": "m3"},
    {"resource_type": "heat", "resource_name": "Тепло на отопление", "unit": "Gcal"},
]
READING_FIELDS = ["schema_version", "event_id", "source_id", "meter_id", "building_external_id",
                  "observed_at", "resource_type", "reading", "unit", "reading_kind", "is_synthetic"]
DAILY_FIELDS = ["date", "building_id", "meter_id", "resource_type", "consumption", "unit",
                "temperature_mean_c", "heating_active", "scenario", "is_synthetic"]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())


def atomic_write(path, content):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_bytes(content)
    temp.replace(path)


def write_csv(path, rows, fields=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = fields or list(rows[0])
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    temp.replace(path)


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def dates(start, end):
    d = date.fromisoformat(start) if isinstance(start, str) else start
    end = date.fromisoformat(end) if isinstance(end, str) else end
    while d <= end:
        yield d
        d += timedelta(days=1)


def rng(seed, *parts):
    key = ":".join(map(str, (seed, *parts)))
    return random.Random(int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big"))


def config(root):
    c = read_json(root / "config/dataset.json")
    assert c["building_count"] > 0
    assert c["history_start"] <= c["history_end"] < c["replay_end"]
    return c


def weather_url(c):
    query = dict(latitude=c["latitude"], longitude=c["longitude"],
                 start_date=c["history_start"], end_date=c["replay_end"],
                 daily=",".join(c["weather_daily_variables"]), timezone=c["timezone"],
                 models=c["weather_model"])
    return "https://archive-api.open-meteo.com/v1/archive?" + urllib.parse.urlencode(query)


def fetch_weather(root):
    c = config(root)
    url = weather_url(c)
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "PAS-study-dataset/1.0"})
            with urllib.request.urlopen(req, timeout=45) as response:
                content = response.read()
            payload = json.loads(content)
            required = list(dates(c["history_start"], c["replay_end"]))
            assert payload["daily"]["time"] == [d.isoformat() for d in required], "Weather date coverage mismatch"
            for variable in c["weather_daily_variables"]:
                values = payload["daily"][variable]
                assert len(values) == len(required) and all(v is not None for v in values), \
                    f"Weather incomplete: {variable}. ERA5 is published with a delay; use a completed period."
            p = root / "data/external/open_meteo_response.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(p, content)
            write_json(root / "data/external/weather_provenance.json", {
                "source_id": "open_meteo_era5", "request_url": url,
                "documentation_url": "https://open-meteo.com/en/docs/historical-weather-api",
                "provider": "Open-Meteo", "underlying_dataset": "ERA5 / Copernicus Climate Change Service",
                "license": "CC BY 4.0 (Open-Meteo attribution required)",
                "retrieved_at": datetime.now(timezone.utc).isoformat(),
                "response_sha256": hashlib.sha256(content).hexdigest(),
                "requested_latitude": c["latitude"], "requested_longitude": c["longitude"],
                "returned_latitude": payload["latitude"], "returned_longitude": payload["longitude"],
                "note": "Реанализ для одной ячейки города, не измерения у каждого дома."
            })
            print(f"Получена погода: {len(required)} дней, без пропусков. Сохранён исходный JSON.")
            return
        except (urllib.error.URLError, TimeoutError) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code not in (429, 500, 502, 503, 504):
                raise
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)


def build(root):
    c = config(root)
    start, end, replay_end = map(date.fromisoformat, [c["history_start"], c["history_end"], c["replay_end"]])
    external = root / "data/external/open_meteo_response.json"
    if not external.exists():
        raise ValueError("Нет погодного снимка. Сначала выполните fetch-weather.")
    payload = read_json(external)
    provenance = read_json(root / "data/external/weather_provenance.json")
    if provenance["request_url"] != weather_url(c):
        raise ValueError("Конфигурация не соответствует погодному снимку. Выполните fetch-weather.")
    if hashlib.sha256(external.read_bytes()).hexdigest() != provenance["response_sha256"]:
        raise ValueError("Нарушена контрольная сумма исходного погодного JSON.")
    w = payload["daily"]
    weather = {}
    for i, d in enumerate(w["time"]):
        if any(w[v][i] is None for v in c["weather_daily_variables"]):
            raise ValueError(f"Неполная погода за {d}")
        weather[d] = {"date": d, "location_id": "KZN_CITY", "temperature_mean_c": w["temperature_2m_mean"][i],
                      "temperature_min_c": w["temperature_2m_min"][i], "temperature_max_c": w["temperature_2m_max"][i],
                      "precipitation_mm": w["precipitation_sum"][i], "source_id": "open_meteo_era5", "is_synthetic": False}
    required = {d.isoformat() for d in dates(start, replay_end)}
    if not required <= set(weather):
        raise ValueError("Недостаточное покрытие погодного снимка.")

    static = root / "data/static"
    buildings, meters, aliases = [], [], []
    districts = ["Вахитовский", "Советский", "Ново-Савиновский", "Приволжский", "Московский", "Кировский"]
    for n in range(1, c["building_count"] + 1):
        r = rng(c["seed"], "building", n)
        bid = f"B{n:03d}"
        apartments = r.choice([40, 60, 80, 100, 120, 160, 200])
        area = round(apartments * r.uniform(45, 70), 1)
        b = {"building_id": bid, "building_name": f"Учебный дом {n:03d}", "city": c["city"],
             "district": districts[(n - 1) % len(districts)], "location_id": "KZN_CITY",
             "latitude": round(c["latitude"] + r.uniform(-.04, .04), 6),
             "longitude": round(c["longitude"] + r.uniform(-.07, .07), 6),
             "apartments_count": apartments, "residents_estimate": round(apartments * r.uniform(1.8, 2.8)),
             "heated_area_m2": area, "year_built": r.randint(1965, 2020),
             "cold_m3_per_person_day": round(r.uniform(.10, .15), 4),
             "hot_m3_per_person_day": round(r.uniform(.035, .055), 4),
             "heat_gcal_per_m2_degree_day": round(r.uniform(.000014, .000024), 8),
             "is_synthetic": True}
        buildings.append(b)
        extid = f"UCH_DOM_{n:03d}"
        aliases.extend([{"source_id": "synthetic_meters", "building_external_id": extid, "building_id": bid},
                        {"source_id": "legacy_fixture", "building_external_id": f"HOUSE-{n}", "building_id": bid}])
        for res in RESOURCES:
            meters.append({"meter_id": f"M{n:03d}_{res['resource_type'].upper()}", "building_id": bid,
                           "resource_type": res["resource_type"], "unit": res["unit"],
                           "installed_at": "2024-09-01", "is_synthetic": True})
    write_csv(static / "buildings.csv", buildings)
    write_csv(static / "meters.csv", meters)
    write_csv(static / "resources.csv", RESOURCES)
    write_csv(static / "building_aliases.csv", aliases)
    by_building = {b["building_id"]: b for b in buildings}
    history, per_day, daily = [], defaultdict(list), []
    cumulative = {m["meter_id"]: int(rng(c["seed"], "initial", m["meter_id"]).uniform(1000, 9000) * 1000) for m in meters}

    def reading(meter, d, kind):
        timestamp = d.isoformat() + "T00:00:00+03:00"
        return {"schema_version": c["schema_version"], "event_id": f"{meter['meter_id']}:{timestamp}",
                "source_id": "synthetic_meters", "meter_id": meter["meter_id"],
                "building_external_id": f"UCH_DOM_{meter['building_id'][1:]}",
                "observed_at": timestamp, "resource_type": meter["resource_type"],
                "reading": f"{cumulative[meter['meter_id']] / 1000:.3f}", "unit": meter["unit"],
                "reading_kind": kind, "is_synthetic": True}

    history.extend(reading(m, start, "baseline") for m in meters)
    for d in dates(start, replay_end):
        temp = weather[d.isoformat()]["temperature_mean_c"]
        # This is an explicit synthetic calendar, not a record of municipal heating orders.
        heating = (d.month, d.day) >= (9, 20) or (d.month, d.day) <= (5, 10)
        for m in meters:
            b = by_building[m["building_id"]]
            r = rng(c["seed"], "consumption", m["meter_id"], d)
            resource = m["resource_type"]
            scenario = "normal"
            if resource == "heat":
                consumption = b["heated_area_m2"] * b["heat_gcal_per_m2_degree_day"] * max(18 - temp, 0) * r.uniform(.93, 1.07) if heating else 0
            else:
                coeff = b["cold_m3_per_person_day"] if resource == "cold_water" else b["hot_m3_per_person_day"]
                weekend = 1.07 if d.weekday() >= 5 else 1
                season = 1 + .05 * math.sin(2 * math.pi * (d.timetuple().tm_yday - 120) / 365.25)
                trend = 1 + .015 * (d - start).days / 365.25
                consumption = b["residents_estimate"] * coeff * weekend * season * trend * r.uniform(.90, 1.10)
                if m["building_id"] == "B007" and resource == "cold_water" and date(2025, 7, 14) <= d <= date(2025, 7, 20):
                    consumption *= 2
                    scenario = "simulated_leak"
                if m["building_id"] == "B015" and resource == "hot_water" and date(2025, 6, 10) <= d <= date(2025, 6, 23):
                    consumption = 0
                    scenario = "simulated_hot_water_shutdown"
            increment = max(0, round(consumption * 1000))
            cumulative[m["meter_id"]] += increment
            row = reading(m, d + timedelta(days=1), "regular")
            (history if d <= end else per_day[d.isoformat()]).append(row)
            daily.append({"date": d.isoformat(), "building_id": m["building_id"], "meter_id": m["meter_id"],
                          "resource_type": resource, "consumption": f"{increment / 1000:.3f}", "unit": m["unit"],
                          "temperature_mean_c": temp, "heating_active": heating,
                          "scenario": scenario, "is_synthetic": True})
    write_csv(root / "data/source/meters/history.csv", history, READING_FIELDS)
    for d, rows in per_day.items():
        write_csv(root / f"data/replay/meters/{d}.csv", rows, READING_FIELDS)
    # These snapshots are reference/prepared inputs; replay JSON is not yet published to source/.
    write_csv(root / "data/reference/weather_daily.csv", list(weather.values()))
    historic_weather = {"schema_version": c["schema_version"], "source_id": "open_meteo_era5", "rows": [v for k, v in weather.items() if k <= end.isoformat()]}
    write_json(root / "data/source/weather/history.json", historic_weather)
    for d in per_day:
        write_json(root / f"data/replay/weather/{d}.json", {"schema_version": c["schema_version"], "source_id": "open_meteo_era5", "rows": [weather[d]]})
    write_csv(root / "data/reference/consumption_daily_expected.csv", daily, DAILY_FIELDS)
    totals = defaultdict(lambda: Decimal("0"))
    coverage = defaultdict(int)
    for row in daily:
        key = (row["date"][:7], row["building_id"], row["resource_type"], row["unit"])
        totals[key] += Decimal(row["consumption"])
        coverage[key] += 1
    monthly = [{"month": key[0], "building_id": key[1], "resource_type": key[2], "unit": key[3],
                "consumption": str(value), "days_covered": coverage[key],
                "is_complete_month": coverage[key] == calendar.monthrange(int(key[0][:4]), int(key[0][5:]))[1],
                "is_synthetic": True} for key, value in sorted(totals.items())]
    write_csv(root / "data/reference/consumption_monthly_expected.csv", monthly)
    create_fixtures(root, history)
    state = root / "data/state/publisher.json"
    if not state.exists():
        write_json(state, {"last_published_date": end.isoformat(), "schema_version": c["schema_version"]})
    published = read_json(state)["last_published_date"]
    if published < end.isoformat() or published > replay_end.isoformat():
        raise ValueError("Состояние публикации вне диапазона конфигурации.")
    # Rebuild preserves already advanced model time and restores matching published batches.
    publish(root, published, quiet=True)
    make_manifest(root)
    print(f"Подготовлено: {len(buildings)} домов, {len(meters)} счётчиков, {len(history)} исторических показаний, {len(per_day)} новых порций.")


def create_fixtures(root, history):
    base = [dict(row) for row in history if row["observed_at"].startswith("2025-02-16")]
    bad = [dict(row) for row in base]
    issues = []

    def issue(case, row, action):
        issues.append({"case": case, "event_id": row["event_id"], "expected_action": action})

    bad.append(dict(base[0])); issue("exact_duplicate", base[0], "Оставить одну запись")
    missing = bad.pop(1); issue("missing_reading", missing, "Отметить пропуск. Не приписывать весь многодневный расход одним суткам")
    for index, field, value, case, action in [
        (2, "reading", "-10.000", "negative_reading", "Карантин: отрицательное накопленное показание"),
        (3, "reading", "not_a_number", "wrong_type", "Карантин: значение не является числом"),
        (4, "meter_id", "UNKNOWN_METER", "unknown_meter", "Карантин: нет счётчика в справочнике"),
        (5, "unit", "litre", "wrong_unit", "Карантин: единица не соответствует договорённому формату"),
        (6, "reading", "0.000", "unexplained_reset", "Отметить уменьшение относительно предыдущего показания. Не считать отрицательный расход"),
    ]:
        bad[index][field] = value
        issue(case, bad[index], action)
    conflict = dict(base[10]); conflict["reading"] = f"{Decimal(conflict['reading']) + Decimal('5'):.3f}"
    bad.append(conflict); issue("conflicting_duplicate", conflict, "Карантин конфликта: нет признака приоритета версии")
    p = root / "data/fixtures"
    write_csv(p / "readings_with_errors.csv", bad, READING_FIELDS)
    write_csv(p / "expected_issues.csv", issues)
    v2 = dict(base[0]); v2["schema_version"] = "2.0"; v2["device_status"] = "ok"
    write_json(p / "schema_v2_example.json", {"note": "Не поддерживать автоматически до миграции контракта", "rows": [v2]})
    alias = dict(base[0]); alias["source_id"] = "legacy_fixture"; alias["building_external_id"] = "HOUSE-1"
    write_json(p / "entity_resolution_example.json", {"rows": [alias], "expected_building_id": "B001"})


def publish(root, through=None, quiet=False):
    c = config(root)
    state_path = root / "data/state/publisher.json"
    if not state_path.exists():
        raise ValueError("Сначала выполните build.")
    state = read_json(state_path)
    current = date.fromisoformat(state["last_published_date"])
    end = date.fromisoformat(c["replay_end"])
    target = date.fromisoformat(through) if through else min(current + timedelta(days=1), end)
    if not date.fromisoformat(c["history_end"]) <= target <= end:
        raise ValueError(f"Дата должна быть между {c['history_end']} и {c['replay_end']}.")
    # Scan all dates up to target: repairs interruption after copying but before updating state.
    new_files = 0
    for d in dates(date.fromisoformat(c["history_end"]) + timedelta(days=1), target):
        for source, suffix in [("meters", "csv"), ("weather", "json")]:
            source_path = root / f"data/replay/{source}/{d}.{suffix}"
            target_path = root / f"data/source/{source}/{d}.{suffix}"
            content = source_path.read_bytes()
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if target_path.exists():
                if target_path.read_bytes() != content:
                    raise ValueError(f"Конфликт уже опубликованного файла: {target_path}")
            else:
                atomic_write(target_path, content)
                new_files += 1
    state["last_published_date"] = max(current, target).isoformat()
    write_json(state_path, state)
    if not quiet:
        print(f"Опубликовано файлов: {new_files}. Модельная дата: {state['last_published_date']}. Повтор той же даты не создаёт новых файлов.")


def make_manifest(root):
    paths = []
    for p in sorted((root / "data").rglob("*")):
        if not p.is_file() or "/state/" in p.as_posix() or p.name == "manifest.json" or any(part.startswith('.') for part in p.relative_to(root / 'data').parts):
            continue
        if "/source/" in p.as_posix() and p.name != "history.csv" and p.name != "history.json":
            continue
        item = {"path": p.relative_to(root).as_posix(), "bytes": p.stat().st_size,
                "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
        if p.suffix == ".csv":
            item["rows"] = len(read_csv(p))
        paths.append(item)
    write_json(root / "data/manifest.json", {"configuration": config(root), "files": paths})


def validate(root):
    c = config(root)
    checks = []
    buildings = read_csv(root / "data/static/buildings.csv")
    meters = read_csv(root / "data/static/meters.csv")
    by_id = {m["meter_id"]: m for m in meters}
    assert len(buildings) == c["building_count"] and len(meters) == len(buildings) * 3
    assert len(by_id) == len(meters)
    assert all(m["building_id"] in {b["building_id"] for b in buildings} for m in meters)
    checks.append("Уникальность и ссылочная целостность справочников")
    aliases = read_csv(root / "data/static/building_aliases.csv")
    alias_map = {(r["source_id"], r["building_external_id"]): r["building_id"] for r in aliases}
    assert len(alias_map) == len(aliases)
    rows = read_csv(root / "data/source/meters/history.csv")
    for p in sorted((root / "data/replay/meters").glob("*.csv")):
        batch = read_csv(p)
        assert len(batch) == len(meters)
        assert all(date.fromisoformat(r["observed_at"][:10]) - timedelta(days=1) == date.fromisoformat(p.stem) for r in batch)
        rows += batch
    expected = read_csv(root / "data/reference/consumption_daily_expected.csv")
    expected_map = {(r["meter_id"], r["date"]): Decimal(r["consumption"]) for r in expected}
    assert len(expected_map) == len(expected)
    all_days = (date.fromisoformat(c["replay_end"]) - date.fromisoformat(c["history_start"])).days + 1
    assert len(expected) == all_days * len(meters)
    assert len(rows) == (all_days + 1) * len(meters)
    event_ids, meter_dates, previous = set(), set(), {}
    for row in rows:
        event = row["event_id"]
        assert event not in event_ids
        event_ids.add(event)
        assert row["schema_version"] == c["schema_version"]
        m = by_id[row["meter_id"]]
        assert row["unit"] == m["unit"] and row["resource_type"] == m["resource_type"]
        assert alias_map[(row["source_id"], row["building_external_id"])] == m["building_id"]
        value = Decimal(row["reading"])
        assert value >= 0
        observed = datetime.fromisoformat(row["observed_at"])
        assert observed.utcoffset() == timedelta(hours=3) and observed.hour == 0
        mid = row["meter_id"]
        if row["reading_kind"] == "baseline":
            assert mid not in previous and observed.date().isoformat() == c["history_start"]
        else:
            old, old_date = previous[mid]
            assert observed.date() - old_date == timedelta(days=1)
            d = (observed.date() - timedelta(days=1)).isoformat()
            assert value - old == expected_map[(mid, d)]
            meter_dates.add((mid, d))
        previous[mid] = (value, observed.date())
    assert meter_dates == set(expected_map)
    checks.extend(["Полное суточное покрытие и начальные показания", "Отсутствие дублей событий", "Совпадение всех разностей показаний с эталонным расходом"])
    wrows = read_csv(root / "data/reference/weather_daily.csv")
    weather = {r["date"]: r for r in wrows}
    assert len(weather) == all_days
    for d in dates(c["history_start"], c["replay_end"]):
        w = weather[d.isoformat()]
        assert float(w["temperature_min_c"]) <= float(w["temperature_mean_c"]) <= float(w["temperature_max_c"])
        assert float(w["precipitation_mm"]) >= 0
    checks.append("Погодное покрытие, порядок min/mean/max, неотрицательные осадки")
    monthly_totals = defaultdict(lambda: Decimal("0"))
    for row in expected:
        monthly_totals[(row["date"][:7], row["building_id"], row["resource_type"])] += Decimal(row["consumption"])
        assert Decimal(row["consumption"]) >= 0
        if row["resource_type"] == "heat" and row["heating_active"] == "False":
            assert Decimal(row["consumption"]) == 0
    monthly = read_csv(root / "data/reference/consumption_monthly_expected.csv")
    assert len(monthly) == len(monthly_totals)
    for row in monthly:
        assert Decimal(row["consumption"]) == monthly_totals[(row["month"], row["building_id"], row["resource_type"])]
    checks.append("Совпадение месячных и суточных сумм, нулевое отопление вне модельного сезона")
    for item in read_json(root / "data/manifest.json")["files"]:
        assert hashlib.sha256((root / item["path"]).read_bytes()).hexdigest() == item["sha256"]
    checks.append("Контрольные суммы всех файлов набора")
    issues = read_csv(root / "data/fixtures/expected_issues.csv")
    assert len(issues) == 8
    bad = read_csv(root / "data/fixtures/readings_with_errors.csv")
    fixture_baseline = [r for r in rows if r["observed_at"].startswith("2025-02-16")]
    original = {r["event_id"]: r for r in fixture_baseline}
    grouped = defaultdict(list)
    for row in bad:
        grouped[row["event_id"]].append(row)
    assert len(bad) == len(meters) + 1
    assert len(set(original) - set(grouped)) == 1
    assert sum(len(v) > 1 for v in grouped.values()) == 2
    assert sum(len(v) == 2 and v[0] == v[1] for v in grouped.values()) == 1
    assert sum(r["meter_id"] not in by_id for r in bad) == 1
    assert sum(r["reading"] == "not_a_number" for r in bad) == 1
    assert sum(r["unit"] not in {"m3", "Gcal"} for r in bad) == 1
    assert sum(r["reading"] == "-10.000" for r in bad) == 1
    assert sum(r["reading"] == "0.000" for r in bad) == 1
    checks.append("Восемь сценариев ошибок проверены в отдельном наборе")
    report = {"status": "passed", "checks": checks, "buildings": len(buildings), "meters": len(meters),
              "history_readings": len(read_csv(root / "data/source/meters/history.csv")),
              "daily_consumption_rows": len(expected), "weather_days": len(weather),
              "monthly_consumption_rows": len(monthly), "replay_batches": len(list((root / "data/replay/meters").glob("*.csv")))}
    write_json(root / "data/state/validation_report.json", report)
    print(json.dumps(report, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["fetch-weather", "build", "advance", "validate"])
    parser.add_argument("--root", type=Path, default=ROOT, help="Каталог проекта или копии для проверки")
    parser.add_argument("--through", help="Опубликовать порции до этой модельной даты включительно")
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        if args.command == "fetch-weather":
            fetch_weather(root)
        elif args.command == "build":
            build(root)
        elif args.command == "advance":
            publish(root, args.through)
        else:
            validate(root)
    except (AssertionError, ValueError, OSError, KeyError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
