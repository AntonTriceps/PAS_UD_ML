# Словарь данных

CSV: UTF-8, разделитель — запятая, десятичный разделитель — точка, заголовок в первой строке. Значения `True`/`False` обозначают логический тип. Даты ISO 8601, часовой пояс показаний +03:00. `schema_version=1.0` — текущий контракт входных показаний.

## buildings.csv

Одна строка — один условный дом. Ключ `building_id`.

| Поле | Тип | Значение |
|---|---|---|
| building_id | string | Внутренний устойчивый идентификатор B001…B030 |
| building_name | string | Название условного дома |
| city, district | string | Пилотный город и район |
| location_id | string | Идентификатор погодной территории KZN_CITY |
| latitude, longitude | decimal | Условные координаты дома, градусы |
| apartments_count | integer | Количество квартир |
| residents_estimate | integer | Синтетическая оценка числа жителей |
| heated_area_m2 | decimal | Площадь для расчёта отопления, м² |
| year_built | integer | Условный год постройки |
| cold_m3_per_person_day | decimal | Параметр генератора холодной воды |
| hot_m3_per_person_day | decimal | Параметр генератора горячей воды |
| heat_gcal_per_m2_degree_day | decimal | Параметр генератора отопления |
| is_synthetic | boolean | Всегда True |

## meters.csv, resources.csv, building_aliases.csv

- `meters.csv`: ключ `meter_id`; внешний ключ `building_id`; `resource_type` и `unit` соответствуют справочнику ресурсов. `installed_at` — условная дата установки. Один счётчик на дом и ресурс.
- `resources.csv`: ключ `resource_type`; русское название `resource_name`; разрешённая единица `unit`.
- `building_aliases.csv`: составной ключ (`source_id`, `building_external_id`), внешний ключ `building_id`. Содержит основной формат источника и формат legacy-примера.

## Исходные показания

Одинаковая схема в историческом CSV и новых порциях. Одна строка — накопленное показание одного счётчика на момент времени. Бизнес-ключ (`source_id`, `meter_id`, `observed_at`); `event_id` — технический идентификатор события в пределах источника.

| Поле | Тип | Значение |
|---|---|---|
| schema_version | string | Версия формата, текущая 1.0 |
| event_id | string | Счётчик и момент показания |
| source_id | string | synthetic_meters для основного набора |
| meter_id | string | Ссылка на счётчик |
| building_external_id | string | Идентификатор дома в источнике, требует сопоставления |
| observed_at | timestamp with timezone | Начало суток, +03:00 |
| resource_type | string | cold_water / hot_water / heat |
| reading | decimal(18,3) | Накопленное показание, не расход за день |
| unit | string | m3 / Gcal |
| reading_kind | string | baseline / regular |
| is_synthetic | boolean | Всегда True |

Основной набор полный: один baseline и одно регулярное показание в сутки на каждый счётчик. При ошибках не полагаться только на `event_id`: проверять согласованность полей, бизнес-ключ, внешний справочник и единицы.

## Погода

Исходный ответ провайдера сохранён как `open_meteo_response.json`: метаданные ответа, `daily_units` и столбцовые массивы `daily`.

Нормализованные порции источника имеют объект `{schema_version, source_id, rows}`. В каждой строке `rows`:

| Поле | Тип | Значение |
|---|---|---|
| date | date | Суточный интервал по часовому поясу Москвы |
| location_id | string | KZN_CITY |
| temperature_mean_c | decimal | Среднесуточная температура, °C |
| temperature_min_c | decimal | Минимальная температура, °C |
| temperature_max_c | decimal | Максимальная температура, °C |
| precipitation_mm | decimal | Суточные осадки, мм |
| source_id | string | open_meteo_era5 |
| is_synthetic | boolean | False |

Ключ — (`source_id`, `location_id`, `date`). Погода соединяется с домами через `location_id` и дату, а не через условные точечные координаты дома.

## Эталонные таблицы

`consumption_daily_expected.csv`: ключ (`date`, `building_id`, `resource_type`). Поля `meter_id`, `unit`, `consumption` соответствуют исходному счётчику и разности показаний за сутки. `temperature_mean_c` — погодная оценка за тот же день. `heating_active` — модельное расписание. `scenario` — normal / simulated_leak / simulated_hot_water_shutdown. `is_synthetic=True` относится к потреблению.

`consumption_monthly_expected.csv`: ключ (`month`, `building_id`, `resource_type`). `month` в формате YYYY-MM. `consumption` — сумма суточного расхода. `days_covered` — число представленных суток. `is_complete_month` обозначает полное календарное покрытие. Октябрь 2026 года содержит только семь суток и не является полным месяцем.

Эталонные таблицы включают и историю, и подготовленные новые дни. Они не используются как источник для обычной загрузки и не являются уже реализованными витринами PostgreSQL.
