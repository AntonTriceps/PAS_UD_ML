'use strict';

const $ = (id) => document.getElementById(id);
const form = $('filters');
const trace = $('trace');
const n = new Intl.NumberFormat('ru', { maximumFractionDigits: 2 });
const get = (form, key) => form.elements.namedItem(key);
const unitNames = {Gcal: 'Гкал', m3: 'м³'};
const modelNames = {ridge: 'Ридж-регрессия', seasonal_naive: 'Ряд неделю назад'};
const statusNames = {success: 'Успех', skipped: 'Пропуск', failed: 'Ошибка', interrupted: 'Прерван', running: 'В работе'};
const dims = {completeness: 'Полнота', uniqueness: 'Уникальность', validity: 'Допустимость',
  type: 'Тип', range: 'Диапазон', referential_integrity: 'Связи', freshness: 'Свежесть'};
const countries = new Intl.DateTimeFormat('ru', {dateStyle:'short', timeStyle:'short', timeZone:'Europe/Moscow'});
let choices;
let chartData = null;
let currentMode;
let requestNumber = 0;
const fmt = (value) => value == null ? '—' : n.format(value);
const dt = (value) => value ? value.split('-').reverse().join('.') : '—';
const time = (value) => value ? countries.format(new Date(value)) : '—';

function node(tag, value, css) {
  const el = document.createElement(tag);
  if (value !== undefined) el.textContent = value;
  if (css) el.className = css;
  return el;
}

async function api(path, params) {
  const query = params ? '?' + new URLSearchParams(params) : '';
  const response = await fetch('/api/' + path + query, {cache:'no-store'});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

function showError(error) {
  $('error').hidden = !error;
  $('error').textContent = error ? error.message : '';
}

function selectOptions(select, options, fallback) {
  const previous = select.value;
  select.replaceChildren(...options.map(([value, name]) => new Option(name, value)));
  if (options.some(([value]) => value === previous)) select.value = previous;
  else if (fallback !== undefined) select.value = fallback;
}

function districtBuildings() {
  const value = get(form, 'district').value;
  const buildings = choices.buildings.filter(b => !value || b.district === value);
  selectOptions(get(form, 'building'), [['', 'Все дома'], ...buildings.map(b => [b.building_id, b.name])]);
}

async function initFilters() {
  choices = await api('filters');
  const resources = choices.resources.map(r => [r.resource_type, r.name]);
  selectOptions(get(form, 'resource'), resources, 'heat');
  selectOptions(get(trace, 'resource'), resources, 'heat');
  const districts = [...new Set(choices.buildings.map(b => b.district))].sort((a,b) => a.localeCompare(b, 'ru'));
  selectOptions(get(form, 'district'), [['', 'Все районы'], ...districts.map(d => [d,d])]);
  districtBuildings();
  selectOptions(get(trace, 'building'), choices.buildings.map(b => [b.building_id,b.name]));
  get(trace, 'date').value = choices.expected_date;
  get(form, 'from').placeholder = choices.first_date;
  get(form, 'to').placeholder = choices.expected_date;
}

function table(id, headings, data, empty = 'Записей пока нет.', numeric = []) {
  const wrap = $(id);
  if (!data.length) {
    wrap.replaceChildren(node('p', empty));
    return;
  }
  const shell = node('div', undefined, 'table-wrap');
  const table = node('table');
  const head = node('thead');
  const tr = node('tr');
  headings.forEach((value,i) => {
    const th = node('th', value, numeric.includes(i) ? 'numeric' : undefined);
    th.scope = 'col';
    tr.append(th);
  });
  head.append(tr);
  const body = node('tbody');
  data.forEach(row => {
    const record = node('tr');
    row.forEach((value,i) => {
      const td = node('td', undefined, numeric.includes(i) ? 'numeric' : undefined);
      if (value instanceof HTMLElement) td.append(value);
      else td.textContent = String(value ?? '—');
      record.append(td);
    });
    body.append(record);
  });
  table.append(head,body); shell.append(table); wrap.replaceChildren(shell);
}

function kpis(id, values) {
  $(id).replaceChildren(...values.map(([label, value]) => {
    const card = node('div', undefined, 'kpi');
    card.append(node('span', label),node('strong', value));
    return card;
  }));
}

function nextDay(iso) {
  return new Date(Date.parse(iso + 'T00:00:00Z') + 86400000).toISOString().slice(0,10);
}

function paintChart() {
  if (!chartData || currentMode !== 'overview') return;
  const {series, prediction, unit} = chartData;
  const canvas = $('chart');
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;
  const scale = window.devicePixelRatio || 1;
  canvas.width = width * scale;
  canvas.height = height * scale;
  const ctx = canvas.getContext('2d');
  ctx.scale(scale,scale);
  ctx.font = '12px system-ui';
  const elements = prediction ? [...series, prediction] : series;
  if (!elements.some(p => p.value !== null)) {
    ctx.fillStyle = '#536661';
    ctx.fillText('Нет полных периодов для выбранных фильтров', 12, 35);
    return;
  }
  const inset = width < 440 ? 47 : 67;
  const right = width - 18;
  const baseline = height - 33;
  const top = 14;
  const max = Math.max(1, ...elements.map(d => d.value ?? 0)) * 1.08;
  const x = (i) => elements.length === 1 ? (right + inset)/2 : inset + (right-inset)*i/(elements.length-1);
  const y = (value) => baseline - (baseline-top)*value/max;
  ctx.strokeStyle = '#dce5df';
  ctx.fillStyle = '#536661';
  ctx.textAlign = 'right';
  for (let i=0; i<=4; i++) {
    const value = i * max / 4;
    ctx.beginPath(); ctx.moveTo(inset,y(value)); ctx.lineTo(right,y(value)); ctx.stroke();
    ctx.fillText(fmt(value),inset-7,y(value)+4,inset-9);
  }
  const labels = Math.min(width < 440 ? 3 : 6,elements.length);
  ctx.textAlign = 'center';
  for (let i=0; i<labels; i++) {
    const index = Math.round(i*(elements.length-1)/Math.max(1,labels-1));
    const day = elements[index].period;
    ctx.fillText(day.slice(8,10) + '.' + day.slice(5,7),x(index),height-12);
  }
  ctx.strokeStyle = '#006755'; ctx.lineWidth = 2.2;
  ctx.beginPath();
  let penDown = false;
  series.forEach((p, i) => {
    if (p.value === null) { penDown = false; return; }
    if (penDown) ctx.lineTo(x(i),y(p.value));
    else ctx.moveTo(x(i),y(p.value));
    penDown = true;
  });
  ctx.stroke();
  ctx.fillStyle = '#006755';
  series.forEach((p,i) => {
    if (p.value !== null && (series.length < 24 || series[i-1]?.value == null || series[i+1]?.value == null)) {
      ctx.beginPath(); ctx.arc(x(i),y(p.value),3,0,Math.PI*2); ctx.fill();
    }
  });
  if (prediction) {
    const i = elements.length-1;
    const prior = series.at(-1)?.value;
    ctx.fillStyle = '#ad4b2d'; ctx.strokeStyle = '#ad4b2d';
    if (prior != null) {
      ctx.setLineDash([6,5]);
      ctx.beginPath(); ctx.moveTo(x(i-1),y(prior)); ctx.lineTo(x(i),y(prediction.value)); ctx.stroke();
      ctx.setLineDash([]);
    }
    ctx.beginPath(); ctx.arc(x(i),y(prediction.value),5,0,Math.PI*2); ctx.fill();
  }
  canvas.setAttribute('aria-label', 'График расхода, ' + unit);
}

$('chart').addEventListener('pointermove', (event) => {
  if (!chartData || !chartData.series.length) return;
  const parts = chartData.prediction ? [...chartData.series, chartData.prediction] : chartData.series;
  const rect = event.target.getBoundingClientRect();
  const edge = rect.width < 440 ? 47 : 67;
  const index = Math.max(0, Math.min(parts.length-1, Math.round((event.clientX - rect.left - edge) /
    (rect.width-edge-18) * (parts.length-1))));
  const p = parts[index];
  $('chart-note').textContent = dt(p.period) + ' · ' + (p.value == null ? 'неполное покрытие' :
    fmt(p.value) + ' ' + chartData.unit) + (p === chartData.prediction ? ' · прогноз' : '');
});
$('chart').addEventListener('pointerleave', () => {
  if (chartData) $('chart-note').textContent = chartData.note;
});
window.addEventListener('resize', paintChart);

function displayOverview(data, params) {
  const resource = choices.resources.find(r => r.resource_type === params.resource);
  const unit = unitNames[resource.unit] || resource.unit;
  const expected = data.series.reduce((s,p) => s+p.expected,0);
  const valid = data.series.reduce((s,p) => s+p.valid,0);
  const sum = data.series.reduce((s,p) => s+(p.observed_value ?? 0),0);
  kpis('overview-kpis', [
    [expected && valid < expected ? 'Расход по полным строкам' : 'Расход за период', valid ? fmt(sum)+' '+unit : '—'],
    ['Дома в выборке',fmt(data.buildings.length)],
    ['Покрытие',expected ? fmt(100*valid/expected)+' %' : '—'],
    ['Последний день выборки',dt(data.series.at(-1)?.last_observed_date)]
  ]);
  $('chart-subtitle').textContent = dt(data.from)+' – '+dt(data.to)+(params.grain === 'month' ? ' · суммы в пределах выбранных дат' : '');
  $('chart-unit').textContent = unit;
  const f = data.forecast;
  const hasForecast = f?.forecast_date && data.forecast_scope_matches && params.grain === 'day' &&
    data.series.length && nextDay(data.series.at(-1).period) === f.forecast_date;
  const prediction = hasForecast ? {period:f.forecast_date,value:f.predicted_gcal} : null;
  const note = prediction ? 'Зелёная линия — факт, оранжевая точка — прогноз.' : 'Разрыв линии означает неполное покрытие.';
  chartData = {series:data.series,prediction,unit,note};
  $('chart-note').textContent = note;
  paintChart();
  table('series-values', ['Период','Расход, '+unit,'Покрытие','Температура, °C'],
    [...data.series].reverse().map(p => [dt(p.period), fmt(p.value), fmt(p.valid)+' / '+fmt(p.expected),fmt(p.temperature)]),
    'Нет данных за выбранный период.', [1,2,3]);
  table('buildings',['Дом','Район','Расход, '+unit,'Покрытие'],
    data.buildings.map(b => [b.building_name,b.district,fmt(b.value),fmt(b.valid)+' / '+fmt(b.expected)]),'Нет домов по выбранным фильтрам.',[2,3]);
  const fb = $('forecast');
  fb.replaceChildren();
  if (f?.forecast_date) {
    const block = node('div',undefined,'forecast-box');
    block.append(node('div',fmt(f.predicted_gcal)+' Гкал','forecast-value'),
      node('p',dt(f.forecast_date)+' · '+(modelNames[f.selected_model] || f.selected_model)));
    if (!data.forecast_scope_matches) block.append(node('p','Прогноз относится ко всей группе домов и отоплению.'));
    fb.append(block);
  } else fb.append(node('p',f?.note || 'Прогноз ещё не рассчитан.'));
  table('metrics',['Модель','MAE, Гкал','RMSE, Гкал','WAPE, %'],data.metrics.map(m =>
    [(modelNames[m.model] || m.model)+(m.selected ? ' (выбрана)' : ''),fmt(m.mae),fmt(m.rmse),fmt(m.wape)]),
    'Метрики ещё не рассчитаны.',[1,2,3]);
  if (data.metrics.length) fb.append(node('p','Тест: '+dt(data.metrics[0].period_start)+' – '+dt(data.metrics[0].period_end)+
    ' · '+fmt(data.metrics[0].days)+' суток'));
}

function displayOperations(data) {
  const b = data.bounds;
  kpis('operations-kpis',[['Последний опубликованный день',dt(b.expected_date)],
    ['Полный расход тепла по',dt(b.latest_heat)],['Погода по',dt(b.latest_weather)],['Строк без расхода',fmt(b.missing_daily)]]);
  const status = (r) => node('span',statusNames[r.status] || r.status,r.status === 'failed' ? 'bad' : undefined);
  table('quality',['Измерение','Проверка','Проверено','Не прошли'],data.quality.map(q =>
    [dims[q.dimension],q.description,fmt(q.checked_count),node('span',fmt(q.failed_count),q.failed_count ? 'bad' : undefined)]),
    'Нет успешного прогона.',[2,3]);
  table('loads',['МСК','Статус','Файлы','Новых строк','Ошибка'],data.loads.map(r =>
    [time(r.started_at),status(r),fmt(r.files_loaded)+' / '+fmt(r.files_skipped),fmt(r.rows_inserted),r.error_message]),'', [2,3]);
  table('runs',['МСК','Статус','Данные по','Строки витрины','Ошибка'],data.processing.map(r =>
    [time(r.started_at),status(r),dt(r.expected_date),fmt(r.daily_rows),r.error_message]),'', [3]);
  table('quarantine',['День','Тип','ID','Причина','Файл'],data.quarantine.map(q =>
    [dt(q.observation_date),q.entity,q.raw_id,q.code,q.relative_path]),'В текущем расчёте нет записей в карантине.');
  table('catalog',['Объект','Одна запись','Ключ','Источник'],data.catalog.map(c => [c.dataset,c.grain,c.logical_key,c.upstream]));
  table('history',['Тип','Ключ','Версий','С МСК','Файл'],data.history.map(h =>
    [h.entity_type,h.entity_key.join(' / '),fmt(h.version_count),time(h.valid_from),h.relative_path]),
    'После начального импорта справочники не менялись.',[2]);
  $('operations-updated').textContent = 'Витрины: '+time(b.latest_refresh) +
    (b.latest_batch > b.latest_refresh ? ' · есть необработанные партии' : ' (МСК)');
}

async function refreshPage() {
  const mode = location.hash === '#operations' ? 'operations' : 'overview';
  if (currentMode !== mode) {
    currentMode = mode;
    ['overview','operations'].forEach(id => {
      $(id).hidden = id !== mode;
      if (id === mode) $('tab-'+id).setAttribute('aria-current','page');
      else $('tab-'+id).removeAttribute('aria-current');
    });
  }
  const stamp = ++requestNumber;
  try {
    if (!choices) await initFilters();
    const params = Object.fromEntries(new FormData(form));
    const data = await api(mode, mode === 'overview' ? params : undefined);
    if (stamp !== requestNumber) return;
    showError(null);
    if (mode === 'overview') {
      displayOverview(data, params);
      $('overview-updated').textContent = 'Обновлено: '+time(new Date().toISOString())+' (МСК)';
    } else displayOperations(data);
  } catch (error) {
    if (stamp === requestNumber) showError(error);
  }
}

form.addEventListener('submit', (e) => {e.preventDefault(); refreshPage();});
get(form,'district').addEventListener('change', districtBuildings);
trace.addEventListener('submit', async (e) => {
  e.preventDefault();
  try {
    const data = await api('lineage', Object.fromEntries(new FormData(trace)));
    const entries = data.rows.flatMap(r => [
      [r.meter_id+' · на начало',r.opening_time,r.opening_reading,r.opening_file,r.opening_sha256],
      [r.meter_id+' · на конец',r.closing_time,r.closing_reading,r.closing_file,r.closing_sha256],
      ['Погода',dt(r.consumption_date),fmt(r.temperature_mean_c)+' °C',r.weather_file,r.weather_sha256],
      ['Суточный расход',dt(r.consumption_date),fmt(r.consumption),r.meter_status,'—']
    ]);
    table('lineage',['Запись','Время или день','Значение','Исходный файл','SHA-256'],entries,
      'По этому дому, ресурсу и дате записи нет.');
  } catch (error) {
    $('lineage').replaceChildren(node('p',error.message,'bad'));
  }
});
window.addEventListener('hashchange',refreshPage);
refreshPage();
setInterval(() => { if (!document.hidden) refreshPage(); },30000);
