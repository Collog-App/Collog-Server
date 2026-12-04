import assert from 'node:assert/strict';
import test from 'node:test';

import {
  ALERTS,
  API_BASE,
  DAILY_CRON,
  REMINDER_SECONDS,
  checkAll,
  daily,
  dailyPayload,
  discordPayload,
  evaluate,
  judge,
  probe,
  probeAlerts,
  run,
} from '../src/index.js';
import worker from '../src/index.js';
import { readFileSync } from 'node:fs';

const HOOK = 'https://discord.com/api/webhooks/123/abc_DEF-9';
const json = (body, status = 200) => new Response(JSON.stringify(body), { status });

// 주소별 응답을 정해 두는 가짜 fetch. 받은 요청을 calls 에 남긴다.
function fakeFetch(routes) {
  const calls = [];
  const impl = async (url, init = {}) => {
    calls.push({ url, init });
    if (url.startsWith('https://discord.com/')) return json({ id: '1' });
    const route = routes[url];
    if (route instanceof Error) throw route;
    if (typeof route === 'function') return route(init);
    return route ? route() : new Response('nope', { status: 404 });
  };
  impl.calls = calls;
  return impl;
}

const healthy = {
  [`${API_BASE}/v1/health`]: () => json({ status: 'ok' }),
  'https://rtc.collog.live/': () => new Response('OK'),
  [ALERTS.url]: () => json({ ok: true, problems: [] }),
};

function fakeKv(initial) {
  const store = new Map(initial ? [['state', JSON.stringify(initial)]] : []);
  return {
    store,
    get: async (key) => store.get(key) ?? null,
    put: async (key, value) => { store.set(key, value); },
  };
}

test('probe sees status, body and network failures as reason codes', async () => {
  const check = { url: 'https://x/', json: true };
  assert.equal(await probe(check, fakeFetch({ 'https://x/': () => json({ status: 'ok' }) })), null);
  assert.equal(await probe(check, fakeFetch({ 'https://x/': () => json({ status: 'bad' }) })), 'BAD_BODY');
  assert.equal(await probe(check, fakeFetch({ 'https://x/': () => json({}, 503) })), 'HTTP_503');
  assert.equal(await probe(check, fakeFetch({ 'https://x/': new TypeError('boom') })), 'NETWORK');
  const timeout = Object.assign(new Error('t'), { name: 'TimeoutError' });
  assert.equal(await probe(check, fakeFetch({ 'https://x/': timeout })), 'TIMEOUT');
  // 넘겨짐은 따르지 않고 실패로 본다
  const redirect = fakeFetch({ 'https://x/': () => new Response(null, { status: 302 }) });
  assert.equal(await probe(check, redirect), 'HTTP_302');
  assert.equal(redirect.calls[0].init.redirect, 'manual');
});

test('probeAlerts sends the code header and cleans server problems', async () => {
  const fetchImpl = fakeFetch({
    [ALERTS.url]: (init) => {
      assert.equal(init.headers['X-Ops-Code'], 'secret');
      return json({
        ok: false,
        problems: [
          { code: 'DISK_LOW', message: '서버 디스크 남은 공간이 9% 입니다' },
          { code: 'bad code!', message: 'x'.repeat(400) },
        ],
      });
    },
  });
  const { problems } = await probeAlerts('secret', fetchImpl);
  assert.deepEqual(problems.map((p) => p.code), ['DISK_LOW', 'UNKNOWN']);
  assert.equal(problems[1].message.length, 300);
  assert.deepEqual(await probeAlerts('wrong', fakeFetch({ [ALERTS.url]: () => json({}, 401) })), { reason: 'HTTP_401' });
  assert.deepEqual(await probeAlerts('c', fakeFetch({ [ALERTS.url]: () => json({ ok: true }) })), { reason: 'BAD_BODY' });
  const empty = await probeAlerts('c', fakeFetch({ [ALERTS.url]: () => json({ ok: false, problems: [] }) }));
  assert.deepEqual(empty.problems.map((p) => p.code), ['ALERTS_NOT_OK']);
});

test('a new failure counts only after three readings in a row', async () => {
  let health = 0;
  const fetchImpl = fakeFetch({
    ...healthy,
    [`${API_BASE}/v1/health`]: () => (++health < 3 ? json({}, 502) : json({ status: 'ok' })),
  });
  const sleeps = [];
  const { results, alerts } = await checkAll({ MONITOR_CODE: 'c' }, new Set(), fetchImpl, async (ms) => { sleeps.push(ms); });
  assert.equal(health, 3);
  assert.deepEqual(sleeps, [15000, 15000]);
  assert.equal(results['api-health'], null); // 세 번째가 정상이라 이상으로 남지 않음
  assert.deepEqual(alerts, { problems: [] });
  assert.equal(fetchImpl.calls.filter((c) => c.url === ALERTS.url).length, 1); // 바뀐 것만 다시 봄

  const quiet = fakeFetch(healthy);
  const noRetry = [];
  await checkAll({}, new Set(), quiet, async (ms) => { noRetry.push(ms); });
  assert.deepEqual(noRetry, []);
  assert.ok(!quiet.calls.some((c) => c.url === ALERTS.url)); // 접속 코드가 없으면 서버 안 검사는 건너뜀
});

test('an open incident recovers only after three good readings in a row', async () => {
  const open = new Set(['rtc-public', 'server:DISK_LOW']);
  const sleep = async () => {};
  // 정상 한 번 뒤 다시 실패 → 열린 채로(복구 알림 없음)
  let rtc = 0;
  const flapping = fakeFetch({
    ...healthy,
    'https://rtc.collog.live/': () => (++rtc === 1 ? new Response('OK') : new Response('', { status: 502 })),
    [ALERTS.url]: () => json({ ok: false, problems: [{ code: 'DISK_LOW', message: '14%' }] }),
  });
  const kept = await checkAll({ MONITOR_CODE: 'c' }, open, flapping, sleep);
  assert.equal(kept.results['rtc-public'], 'HTTP_502');
  assert.equal(rtc, 2);
  assert.equal(flapping.calls.filter((c) => c.url === ALERTS.url).length, 1); // 서버 코드는 그대로라 다시 안 봄

  // 세 번 다 정상 → 복구
  const fixed = fakeFetch(healthy);
  const back = await checkAll({ MONITOR_CODE: 'c' }, open, fixed, sleep);
  assert.equal(back.results['rtc-public'], null);
  assert.deepEqual(back.alerts, { problems: [] });
  assert.equal(fixed.calls.filter((c) => c.url === 'https://rtc.collog.live/').length, 3);
  assert.equal(fixed.calls.filter((c) => c.url === ALERTS.url).length, 3);
});

test('rechecks run together so the worst case ends within a minute', async () => {
  let clock = 0;
  const timeout = Object.assign(new Error('t'), { name: 'TimeoutError' });
  // 모든 요청이 8초 걸려 시간 초과로 끝나는 서버
  const slow = async (url) => {
    if (!url.startsWith('https://discord.com/')) {
      const started = clock;
      await Promise.resolve();
      clock = Math.max(clock, started + 8);
      throw timeout;
    }
    return json({ id: '1' });
  };
  const sleep = async (ms) => { clock += ms / 1000; };
  await checkAll({ MONITOR_CODE: 'c' }, new Set(), slow, sleep);
  assert.ok(clock <= 54, `took ${clock}s`);
});

test('judge skips server checks while the API is down and recovers server codes', () => {
  const down = judge({ 'api-health': 'HTTP_502', 'rtc-public': null }, { reason: 'HTTP_502' }, ['server:DISK_LOW']);
  assert.deepEqual(Object.keys(down), ['api-health', 'rtc-public']);
  assert.equal(down['api-health'].detail, '응답 502');

  const fine = { 'api-health': null, 'rtc-public': null };
  const recovered = judge(fine, { problems: [{ code: 'MEMORY_HIGH', message: '여유 8%' }] }, ['server:DISK_LOW', 'rtc-public']);
  assert.equal(recovered['server:DISK_LOW'], null);
  assert.deepEqual(recovered['server:MEMORY_HIGH'], { label: '서버 메모리 부족', detail: '여유 8%' });
  assert.equal(recovered[ALERTS.id], null);

  const unreachable = judge(fine, { reason: 'HTTP_401' }, ['server:DISK_LOW']);
  assert.equal(unreachable[ALERTS.id].detail, '응답 401');
  assert.ok(!('server:DISK_LOW' in unreachable)); // 못 닿으면 서버 코드는 판단하지 않음

  // health 가 503(정기 작업 멈춤)이어도 서버 안 검사가 닿았으면 서버 코드는 판단한다
  const maintenance = judge({ 'api-health': 'HTTP_503', 'rtc-public': null }, { problems: [{ code: 'DISK_LOW', message: '14%' }] }, []);
  assert.equal(maintenance['server:DISK_LOW'].label, '서버 디스크 부족');
});

test('evaluate opens, reminds every 30 minutes and recovers with a log entry', () => {
  const bad = { x: { label: 'X', detail: '응답 502' } };
  const first = evaluate({}, bad, 1000);
  assert.deepEqual(first.events.map((e) => e.kind), ['incident']);
  assert.deepEqual(evaluate(first.state, bad, 1000 + REMINDER_SECONDS - 1).events, []);
  const reminded = evaluate(first.state, bad, 1000 + REMINDER_SECONDS);
  assert.deepEqual(reminded.events.map((e) => e.kind), ['reminder']);
  const recovered = evaluate(reminded.state, { x: null }, 5000);
  assert.deepEqual(recovered.events.map((e) => e.kind), ['recovery']);
  assert.deepEqual(recovered.state.incidents, {});
  assert.deepEqual(recovered.state.log, [{ id: 'x', label: 'X', opened: 1000, closed: 5000 }]);
  // 판단하지 않은 대상(failing 에 없음)은 열린 채로 둔다
  assert.deepEqual(evaluate(first.state, {}, 9000).events, []);
  // 7일 지난 기록은 버린다
  assert.deepEqual(evaluate(recovered.state, { x: null }, 5000 + 7 * 24 * 3600).state.log, []);
});

test('run alerts once, keeps quiet while nothing changes and writes KV only on events', async () => {
  const sleep = async () => {};
  const env = { STATE: fakeKv(), MONITOR_CODE: 'c', DISCORD_WEBHOOK_URL: HOOK };
  const broken = fakeFetch({ ...healthy, 'https://rtc.collog.live/': () => new Response('', { status: 502 }) });
  const opened = await run(env, { fetchImpl: broken, sleep, clock: () => 60_000 });
  assert.deepEqual(opened.events.map((e) => `${e.kind}:${e.id}`), ['incident:rtc-public']);
  const sent = broken.calls.filter((c) => c.url.startsWith('https://discord.com/'));
  assert.equal(sent.length, 1);
  assert.ok(sent[0].url.endsWith('?wait=true'));
  const body = JSON.parse(sent[0].init.body);
  assert.deepEqual(body.allowed_mentions, { parse: [] });
  assert.match(body.embeds[0].description, /통화 서버\(LiveKit\) 공개 주소\*\*\n응답 502/);

  let writes = 0;
  const put = env.STATE.put;
  env.STATE.put = async (...args) => { writes++; return put(...args); };
  const again = await run(env, { fetchImpl: broken, sleep, clock: () => 120_000 });
  assert.deepEqual(again.events, []);
  assert.equal(writes, 0);

  const back = await run(env, { fetchImpl: fakeFetch(healthy), sleep, clock: () => 600_000 });
  assert.deepEqual(back.events.map((e) => e.kind), ['recovery']);
  assert.equal(writes, 1);
});

test('a failed Discord delivery keeps the old state so the next minute retries', async () => {
  const env = { STATE: fakeKv(), DISCORD_WEBHOOK_URL: HOOK };
  let discordUp = false;
  const sent = [];
  const fetchImpl = async (url, init) => {
    if (url.startsWith('https://discord.com/')) {
      if (!discordUp) return new Response('', { status: 500 });
      sent.push(JSON.parse(init.body));
      return json({ id: '1' });
    }
    return url.includes('rtc') ? new Response('', { status: 502 }) : json({ status: 'ok' });
  };
  await assert.rejects(run(env, { fetchImpl, sleep: async () => {}, clock: () => 60_000 }));
  assert.equal(env.STATE.store.size, 0);
  discordUp = true;
  const next = await run(env, { fetchImpl, sleep: async () => {}, clock: () => 120_000 });
  assert.deepEqual(next.events.map((e) => `${e.kind}:${e.id}`), ['incident:rtc-public']);
  assert.equal(sent.length, 1);
  assert.ok(env.STATE.store.has('state'));
});

test('a KV read error skips the run instead of overwriting the state', async () => {
  const fetchImpl = fakeFetch(healthy);
  const env = {
    STATE: { get: async () => { throw new Error('kv down'); }, put: async () => { throw new Error('no write expected'); } },
    DISCORD_WEBHOOK_URL: HOOK,
  };
  await assert.rejects(run(env, { fetchImpl, sleep: async () => {} }), /kv down/);
  assert.equal(fetchImpl.calls.length, 0);
});

test('more than ten events go out in several messages', async () => {
  const problems = Array.from({ length: 11 }, (_, i) => ({ code: `CODE_${'X'.repeat(i + 1)}`, message: 'm' }));
  const fetchImpl = fakeFetch({ ...healthy, [ALERTS.url]: () => json({ ok: false, problems }) });
  const env = { STATE: fakeKv(), MONITOR_CODE: 'c', DISCORD_WEBHOOK_URL: HOOK };
  const { events } = await run(env, { fetchImpl, sleep: async () => {}, clock: () => 60_000 });
  assert.equal(events.length, 11);
  const sent = fetchImpl.calls.filter((c) => c.url.startsWith('https://discord.com/'));
  assert.deepEqual(sent.map((c) => JSON.parse(c.init.body).embeds.length), [10, 1]);
});

test('only Discord webhook addresses are accepted', async () => {
  const env = { STATE: fakeKv(), DISCORD_WEBHOOK_URL: 'https://evil.example/api/webhooks/1/x' };
  await assert.rejects(daily(env, { fetchImpl: fakeFetch({}), clock: () => 0 }), /invalid webhook/);
});

test('daily summary lists open incidents and the last 24 hours', () => {
  const now = 200_000;
  const state = {
    incidents: { 'server:DISK_LOW': { opened: now - 3600, last: now - 600, label: '서버 디스크 부족' } },
    log: [
      { id: 'rtc-public', label: '통화 서버', opened: now - 7200, closed: now - 6900 },
      { id: 'api-health', label: 'API', opened: now - 100_000, closed: now - 90_000 }, // 24시간 넘음
    ],
  };
  const text = dailyPayload(state, now).embeds[0].description;
  assert.match(text, /지금 이어지는 이상 1건\n- 서버 디스크 부족 \(약 60분째\)/);
  assert.match(text, /지난 24시간에 생겼다 풀린 이상 1건\n- 통화 서버 \(\d\d-\d\d \d\d:\d\d부터 약 5분\)/);
  const calm = dailyPayload({}, now).embeds[0].description;
  assert.equal(calm, '지금 이어지는 이상 없음\n지난 24시간에 생겼다 풀린 이상 없음');
  assert.match(dailyPayload({}, now, { alertsOff: true }).embeds[0].description, /서버 안 검사 꺼짐/);
});

test('discord payload caps embeds at ten', () => {
  const events = Array.from({ length: 12 }, (_, i) => ({ kind: 'incident', id: `x${i}`, label: 'X', detail: 'd', at: 0 }));
  assert.equal(discordPayload(events).embeds.length, 10);
});

test('wrangler config schedules the every-minute check and the daily summary', () => {
  const config = JSON.parse(
    readFileSync(new URL('../wrangler.jsonc', import.meta.url), 'utf8').replace(/^\s*\/\/.*$/gm, ''),
  );
  assert.deepEqual(config.triggers.crons, ['* * * * *', DAILY_CRON]);
  assert.equal(config.account_id, '99aff5a15f4b792ea468eda9460bcb83'); // 콜록 계정에만 배포
});

test('the daily cron sends the summary, every other cron runs the checks', async (t) => {
  const fetchImpl = fakeFetch(healthy);
  t.mock.method(globalThis, 'fetch', fetchImpl);
  const env = { STATE: fakeKv(), MONITOR_CODE: 'c', DISCORD_WEBHOOK_URL: HOOK };
  const scheduled = async (cron) => {
    const waited = [];
    await worker.scheduled({ cron }, env, { waitUntil: (p) => waited.push(p) });
    assert.deepEqual(waited, []); // 뒤처리로 넘기지 않고 끝까지 기다린다
  };

  await scheduled(DAILY_CRON);
  assert.deepEqual(fetchImpl.calls.map((c) => new URL(c.url).hostname), ['discord.com']);
  assert.equal(JSON.parse(fetchImpl.calls[0].init.body).embeds[0].title, '콜록 · 하루 감시 요약');

  fetchImpl.calls.length = 0;
  await scheduled('* * * * *');
  assert.deepEqual(
    fetchImpl.calls.map((c) => c.url).sort(),
    [`${API_BASE}/v1/health`, ALERTS.url, 'https://rtc.collog.live/'].sort(),
  ); // 모두 정상이면 디스코드로 보내지 않음
});
