// Универсальный сценарий нагрузки для сравнения реализаций шлюза.
// Переменные: TARGET (базовый URL), SCENARIO (heartbeat|get|post), VUS, DURATION, RAMP, JOB_ID, OUT (куда писать JSON).
// Сначала 10 с прогрев (в статистику не входит), затем DURATION секунд измерений.
import http from 'k6/http';
import { check } from 'k6';

const TARGET = __ENV.TARGET;
const SCENARIO = __ENV.SCENARIO || 'get';
const VUS = Number(__ENV.VUS || 32);
const DURATION = __ENV.DURATION || '30s';
const RAMP = __ENV.RAMP || '10s';
const JOB_ID = __ENV.JOB_ID;
const KC = __ENV.KC_URL || 'http://keycloak:8080';
const FILE_KB = Number(__ENV.FILE_KB || 1024);
const LABEL = 'http_req_duration{scenario:load}';

export const options = {
  scenarios: {
    warmup: { executor: 'constant-vus', vus: VUS, duration: RAMP, exec: 'hit', gracefulStop: '0s' },
    load: { executor: 'constant-vus', vus: VUS, duration: DURATION, startTime: RAMP, exec: 'hit', gracefulStop: '0s' },
  },
  // Пороги объявлены, чтобы подметрики сценария load попали в summary (порог только на долю ошибок)
  thresholds: {
    'http_req_failed{scenario:load}': ['rate<0.01'],
    'http_req_duration{scenario:load}': [],
    'http_reqs{scenario:load}': [],
  },
  summaryTrendStats: ['avg', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
};

export function setup() {
  if (SCENARIO === 'heartbeat') return {};
  const res = http.post(`${KC}/realms/bench/protocol/openid-connect/token`, {
    grant_type: 'password', client_id: 'bench', username: 'bench', password: 'bench',
  });
  check(res, { 'token 200': (r) => r.status === 200 });
  return { token: res.json('access_token') };
}

// WAV-заголовок, чтобы определитель типа файла в шлюзе распознал audio/x-wav
function makeWav(kb) {
  const n = kb * 1024;
  const u8 = new Uint8Array(n);
  const dv = new DataView(u8.buffer);
  const w = (o, s) => { for (let i = 0; i < s.length; i++) u8[o + i] = s.charCodeAt(i); };
  w(0, 'RIFF'); dv.setUint32(4, n - 8, true); w(8, 'WAVE'); w(12, 'fmt ');
  dv.setUint32(16, 16, true); dv.setUint16(20, 1, true); dv.setUint16(22, 1, true);
  dv.setUint32(24, 16000, true); dv.setUint32(28, 32000, true); dv.setUint16(32, 2, true); dv.setUint16(34, 16, true);
  w(36, 'data'); dv.setUint32(40, n - 44, true);
  return u8.buffer;
}
const WAV = makeWav(FILE_KB);

export function hit(data) {
  let r;
  if (SCENARIO === 'heartbeat') {
    r = http.get(`${TARGET}/api/heartbeat`);
  } else if (SCENARIO === 'post') {
    r = http.post(`${TARGET}/api/async/job`, { file: http.file(WAV, 'audio.wav', 'audio/wav') },
      { headers: { Authorization: `Bearer ${data.token}` } });
  } else {
    r = http.get(`${TARGET}/api/async/job/${JOB_ID}`, { headers: { Authorization: `Bearer ${data.token}` } });
  }
  check(r, { 'status is 200': (res) => res.status === 200 });
}

const ms = (v) => (v === undefined ? null : Number(v.toFixed(2)));

export function handleSummary(data) {
  const m = data.metrics;
  const d = m[LABEL] ? m[LABEL].values : {};
  const r = m['http_reqs{scenario:load}'] ? m['http_reqs{scenario:load}'].values : {};
  const f = m['http_req_failed{scenario:load}'] ? m['http_req_failed{scenario:load}'].values : {};
  const out = {
    target: TARGET, scenario: SCENARIO, vus: VUS, duration: DURATION,
    rps: Number((r.rate || 0).toFixed(1)), total: r.count || 0,
    p50: ms(d.med), p90: ms(d['p(90)']), p95: ms(d['p(95)']), p99: ms(d['p(99)']), avg: ms(d.avg), max: ms(d.max),
    err_rate: Number(((f.rate || 0) * 100).toFixed(3)),
  };
  const line = `${SCENARIO.padEnd(9)} vus=${String(VUS).padStart(3)}  ${out.rps.toFixed(0).padStart(7)} rps` +
    `  p50=${out.p50}ms p95=${out.p95}ms p99=${out.p99}ms  err=${out.err_rate}%  (${out.total} req)\n`;
  return { stdout: line, [__ENV.OUT || '/results/out.json']: JSON.stringify(out, null, 2) };
}
