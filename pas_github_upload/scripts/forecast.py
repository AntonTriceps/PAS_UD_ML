"""Chronological one-day forecast for total heat consumption in the study group."""
from datetime import date, timedelta
import math
from statistics import mean, pstdev

from psycopg.types.json import Jsonb

DAY = timedelta(days=1)
SEASONAL = 'seasonal_naive'
RIDGE = 'ridge'
FEATURES = ('heat_lag_1', 'heat_lag_7', 'heat_mean_7', 'degree_days_lag_1',
            'annual_sin', 'annual_cos', 'weekend')


def features(day, series):
    history = [series.get(day - d * DAY, (None, None)) for d in range(1, 8)]
    if any(heat is None for heat, _ in history) or history[0][1] is None:
        return None
    phase = 2 * math.pi * (day.timetuple().tm_yday - 1) / 365.25
    return (history[0][0], history[6][0], mean(heat for heat, _ in history),
            max(18 - history[0][1], 0), math.sin(phase), math.cos(phase), float(day.weekday() >= 5))


def solve(matrix, rhs):
    """Solve the small, regularized system with partial pivoting."""
    augmented = [list(row) + [value] for row, value in zip(matrix, rhs)]
    n = len(augmented)
    for i in range(n):
        pivot = max(range(i, n), key=lambda j: abs(augmented[j][i]))
        augmented[i], augmented[pivot] = augmented[pivot], augmented[i]
        diagonal = augmented[i][i]
        augmented[i] = [value / diagonal for value in augmented[i]]
        for j in range(i + 1, n):
            ratio = augmented[j][i]
            for k in range(i, n + 1):
                augmented[j][k] -= ratio * augmented[i][k]
    answer = [0.0] * n
    for i in range(n - 1, -1, -1):
        answer[i] = augmented[i][-1] - sum(augmented[i][j] * answer[j] for j in range(i + 1, n))
    return answer


def fit(rows, penalty):
    predictors = [x for _, x, _ in rows]
    mu = [mean(values) for values in zip(*predictors)]
    sd = [pstdev(values) or 1.0 for values in zip(*predictors)]
    intercept = mean(y for _, _, y in rows)
    standardized = [tuple((value - avg) / scale for value, avg, scale in zip(x, mu, sd)) for x in predictors]
    columns = list(zip(*standardized))
    matrix = [[sum(x * y for x, y in zip(left, right)) + (penalty if i == j else 0)
               for j, right in enumerate(columns)] for i, left in enumerate(columns)]
    rhs = [sum(x * (y - intercept) for x, (_, _, y) in zip(col, rows)) for col in columns]
    coefficients = solve(matrix, rhs)
    return dict(feature_names=FEATURES, means=mu, scales=sd, coefficients=coefficients, intercept=intercept)


def predict(model, x):
    values = zip(x, model['means'], model['scales'], model['coefficients'])
    return max(0.0, model['intercept'] + sum((value - avg) / scale * weight
                                            for value, avg, scale, weight in values))


def evaluate(rows, model=None):
    predictions = [(day, x[1] if model is None else predict(model, x), actual) for day, x, actual in rows]
    errors = [predicted - actual for _, predicted, actual in predictions]
    absolute = sum(abs(e) for e in errors)
    total = sum(actual for _, _, actual in predictions)
    return predictions, (len(rows), absolute / len(rows), math.sqrt(mean(e ** 2 for e in errors)),
                         mean(errors), 100 * absolute / total if total else None)


def run_forecast(conn, run_id, config, expected_date):
    start = date.fromisoformat(config['validation_start'])
    test_start = date.fromisoformat(config['test_start'])
    test_end = date.fromisoformat(config['test_end'])
    penalties = config['ridge_penalties']
    if not start < test_start <= test_end or config['horizon_days'] != 1 or not penalties or min(penalties) <= 0:
        raise ValueError('Проверьте даты, горизонт и параметры в config/model.json')
    series = {d: (float(y) if y is not None else None, float(t) if t is not None else None)
              for d, y, t in conn.execute('SELECT consumption_date, heat_gcal, temperature_mean_c FROM mart.heat_daily ORDER BY 1')}
    records = [(d, x, y) for d, (y, _) in series.items() if y is not None and (x := features(d, series)) is not None]
    train = [row for row in records if row[0] < start]
    validation = [row for row in records if start <= row[0] < test_start]
    test = [row for row in records if test_start <= row[0] <= test_end]
    latest = max((d for d, (y, _) in series.items() if y is not None), default=None)
    if len(train) < config['minimum_training_days'] or not validation or not test:
        note = 'Недостаточно полных суток для обучения, валидации или отложенной проверки.'
        conn.execute('INSERT INTO meta.model_runs(run_id,metrics_policy,latest_fact,note) VALUES (%s,%s,%s,%s)',
                     (run_id, 'validation MAE', latest, note))
        return {'note': note}

    baseline_validation = evaluate(validation)
    variants = [(penalty, evaluate(validation, fit(train, penalty))) for penalty in penalties]
    penalty, ridge_validation = min(variants, key=lambda variant: variant[1][1][1])
    winner = RIDGE if ridge_validation[1][1] < baseline_validation[1][1] else SEASONAL
    ridge_test = evaluate(test, fit(train + validation, penalty))
    baseline_test = evaluate(test)
    final = fit(records, penalty)
    target_date = expected_date + DAY
    next_x = features(target_date, series) if latest == expected_date else None
    note = None if next_x else 'Прогноз не выпущен. Для последнего опубликованного дня нет семи полных суток расхода и температуры предыдущего дня.'
    conn.execute('''INSERT INTO meta.model_runs(run_id,selected_model,selected_penalty,metrics_policy,
        training_end,latest_fact,coefficients,note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)''',
        (run_id, winner, penalty, 'validation MAE', records[-1][0], latest, Jsonb(final), note))

    evidence = {}
    with conn.cursor() as cur:
        for split, first, last, name, (predictions, metrics) in [
            ('validation', start, test_start - DAY, SEASONAL, baseline_validation),
            ('validation', start, test_start - DAY, RIDGE, ridge_validation),
            ('test', test_start, test_end, SEASONAL, baseline_test),
            ('test', test_start, test_end, RIDGE, ridge_test),
        ]:
            cur.execute('INSERT INTO meta.model_metrics VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                        (run_id, name, split, first, last, *metrics, name == winner))
            cur.executemany('INSERT INTO mart.heat_forecasts VALUES (%s,%s,%s,%s,%s,%s,%s)',
                            [(run_id, d, d - DAY, name, split, yhat, y) for d, yhat, y in predictions])
            evidence[f'{split}/{name}'] = dict(zip(('days','mae','rmse','bias','wape'), metrics))
        if next_x:
            cur.executemany('INSERT INTO mart.heat_forecasts VALUES (%s,%s,%s,%s,%s,%s,NULL)',
                            [(run_id, target_date, expected_date, name, 'next', value)
                             for name, value in [(SEASONAL, next_x[1]), (RIDGE, predict(final, next_x))]])
    return {'selected_model': winner, 'penalty': penalty, 'metrics': evidence,
            'forecast_date': target_date if next_x else None, 'forecast_gcal': (
                predict(final, next_x) if winner == RIDGE else next_x[1]) if next_x else None}
