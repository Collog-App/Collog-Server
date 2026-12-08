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
  page,
  pageAccess,
  probe,
  probeAlerts,
  run,
  statusPage,
} from '../src/monitor.js';
import worker from '../src/index.js';
import * as entry from '../src/index.js';
import { createHash } from 'node:crypto';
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

const readConfig = () => JSON.parse(
  readFileSync(new URL('../wrangler.jsonc', import.meta.url), 'utf8').replace(/^\s*\/\/.*$/gm, ''),
);

test('the entry module exports only the default handler so the Workers runtime starts', () => {
  // 입구 파일에 문자열 상수 같은 이름 있는 내보내기가 있으면 workerd 가 시작을 거부한다
  assert.deepEqual(Object.keys(entry), ['default']);
  assert.equal(typeof worker.scheduled, 'function');
  assert.equal(typeof worker.fetch, 'function');
});

test('wrangler config schedules the every-minute check and the daily summary', () => {
  const config = readConfig();
  assert.deepEqual(config.triggers.crons, ['* * * * *', DAILY_CRON]);
  assert.equal(config.account_id, '99aff5a15f4b792ea468eda9460bcb83'); // 콜록 계정에만 배포
});

test('wrangler config serves the page on monitor.collog.live with the people codes of the server', () => {
  const config = readConfig();
  assert.deepEqual(config.routes, [{ pattern: 'monitor.collog.live', custom_domain: true }]);
  assert.equal(config.observability.logs.invocation_logs, false); // 접속 코드가 든 헤더가 기록에 남지 않게
  const compose = readFileSync(new URL('../../../backend/docker-compose.yml', import.meta.url), 'utf8');
  const serverCodes = compose.match(/OPS_ACCESS_CODES-([^}]+)\}/)[1].split(',');
  // 사람 몫(yongjin·team)만 같게 두고, 감시용 monitor 코드로는 화면이 열리지 않게
  assert.deepEqual(
    config.vars.PAGE_CODE_HASHES.split(','),
    serverCodes.filter((item) => !item.startsWith('monitor:')),
  );
});

const sha = (text) => createHash('sha256').update(text).digest('hex');
const PAGE_ENV = { PAGE_CODE_HASHES: `tester:${sha('open-sesame')},other:${sha('second')}` };
const basic = (user, pass) => ({ Authorization: `Basic ${btoa(`${user}:${pass}`)}` });
const pageRequest = (headers = {}, path = '/', method = 'GET') => new Request(`https://monitor.collog.live${path}`, { method, headers });

test('page access takes the code from the password field only', async () => {
  assert.equal(await pageAccess(pageRequest(basic('collog', 'open-sesame')), PAGE_ENV), 'tester');
  assert.equal(await pageAccess(pageRequest(basic('x', 'second')), PAGE_ENV), 'other');
  assert.equal(await pageAccess(pageRequest(basic('open-sesame', 'wrong')), PAGE_ENV), null);
  assert.equal(await pageAccess(pageRequest(basic('x', '')), PAGE_ENV), null);
  assert.equal(await pageAccess(pageRequest(), PAGE_ENV), null);
  assert.equal(await pageAccess(pageRequest({ Authorization: 'Basic %%%' }), PAGE_ENV), null);
  assert.equal(await pageAccess(pageRequest({ Authorization: `Bearer ${btoa('x:open-sesame')}` }), PAGE_ENV), null);
  assert.equal(await pageAccess(pageRequest({ Authorization: `Basic ${btoa('open-sesame')}` }), PAGE_ENV), null);
  assert.equal(await pageAccess(pageRequest(basic('x', 'open-sesame')), {}), null); // 해시가 없으면 아무도 못 들어감
});

test('the page asks for the code, hides other paths and never writes KV', async () => {
  const kv = fakeKv({
    incidents: { 'rtc-public': { opened: 100_000, last: 100_000, label: '통화 서버(LiveKit) 공개 주소' } },
    log: [{ id: 'server:DISK_LOW', label: '서버 디스크 부족', opened: 90_000, closed: 93_600 }],
  });
  kv.put = async () => { throw new Error('page must not write'); };
  const env = { ...PAGE_ENV, STATE: kv, MONITOR_CODE: 'c' };
  const fetchImpl = fakeFetch({
    ...healthy,
    'https://rtc.collog.live/': () => new Response('', { status: 502 }),
    [ALERTS.url]: () => json({ ok: false, problems: [{ code: 'DISK_LOW', message: '<img src=x onerror=alert(1)> 9%' }] }),
  });
  const opts = { fetchImpl, clock: () => 103_600_000 };

  const denied = await page(pageRequest(), env, opts);
  assert.equal(denied.status, 401);
  assert.match(denied.headers.get('WWW-Authenticate'), /^Basic realm="Collog Monitor"/);
  assert.equal(fetchImpl.calls.length, 0); // 코드 없이는 서버를 건드리지 않음
  assert.equal((await page(pageRequest(basic('x', 'wrong')), env, opts)).status, 401);
  assert.equal((await page(pageRequest(basic('x', 'open-sesame'), '/favicon.ico'), env, opts)).status, 404);
  assert.equal((await page(pageRequest(basic('x', 'open-sesame'), '/', 'POST'), env, opts)).status, 405);

  const shown = await page(pageRequest(basic('x', 'open-sesame')), env, opts);
  assert.equal(shown.status, 200);
  assert.equal(shown.headers.get('Cache-Control'), 'no-store');
  assert.match(shown.headers.get('Content-Security-Policy'), /default-src 'none'/);
  const html = await shown.text();
  assert.match(html, /이상 1건/);
  assert.match(html, /통화 서버\(LiveKit\) 공개 주소<span class="detail">응답 502/);
  assert.match(html, /서버 디스크 부족<span class="detail">&lt;img src=x onerror=alert\(1\)&gt; 9%/);
  assert.ok(!html.includes('서버 안 장애 검사')); // 닿았고 문제가 있으면 「정상」 줄 대신 문제 줄만
  assert.ok(!html.includes('<img'));
  assert.match(html, /지난 7일 복구[\s\S]*서버 디스크 부족<span class="detail">\d\d-\d\d \d\d:\d\d부터 약 60분/);
  assert.ok(!fetchImpl.calls.some((c) => c.url.startsWith('https://discord.com/'))); // 화면은 알리지 않음
  assert.equal(fetchImpl.calls.filter((c) => c.url === ALERTS.url).length, 1); // 재확인 없이 한 번
});

test('the page sends http to https before asking for the code', async () => {
  const fetchImpl = fakeFetch(healthy);
  const response = await page(new Request('http://monitor.collog.live/?a=1'), PAGE_ENV, { fetchImpl });
  assert.equal(response.status, 308);
  assert.equal(response.headers.get('Location'), 'https://monitor.collog.live/?a=1');
  assert.equal(response.headers.get('WWW-Authenticate'), null);
  assert.equal(fetchImpl.calls.length, 0);
  const shown = await page(pageRequest(basic('x', 'open-sesame')), { ...PAGE_ENV, STATE: fakeKv() }, { fetchImpl });
  assert.match(shown.headers.get('Strict-Transport-Security'), /max-age=31536000/);
});

test('the page still shows when KV fails, the state is broken or the monitor code is missing', async () => {
  const request = () => pageRequest(basic('x', 'open-sesame'));
  const kvDown = { get: async () => { throw new Error('kv down'); }, put: async () => { throw new Error('no'); } };
  const failed = await (await page(request(), { ...PAGE_ENV, STATE: kvDown, MONITOR_CODE: 'c' }, { fetchImpl: fakeFetch(healthy) })).text();
  assert.match(failed, /class="banner warn"><p class="big">기록 못 읽음/);

  const broken = await (await page(request(), { ...PAGE_ENV, STATE: fakeKv({ log: 'x' }), MONITOR_CODE: 'c' }, { fetchImpl: fakeFetch(healthy) })).text();
  assert.match(broken, /기록 못 읽음/);

  const noCode = fakeFetch(healthy);
  const off = await (await page(request(), { ...PAGE_ENV, STATE: fakeKv() }, { fetchImpl: noCode })).text();
  assert.match(off, /꺼짐 \(MONITOR_CODE 비밀 없음\)/);
  assert.ok(!noCode.calls.some((c) => c.url === ALERTS.url));
});

test('the status banner separates confirmed incidents, a single bad reading and all clear', () => {
  const fine = { 'api-health': null, 'rtc-public': null, [ALERTS.id]: null };
  assert.match(statusPage({}, fine, 0), /class="banner ok"><p class="big">모두 정상/);
  const oneBad = { ...fine, 'rtc-public': { label: 'rtc', detail: '응답 502' } };
  assert.match(statusPage({}, oneBad, 0), /class="banner warn"><p class="big">확인 중 1건/);
  const incident = { incidents: { x: { opened: 0, last: 0, label: 'X' } } };
  assert.match(statusPage(incident, fine, 3 * 3600), /class="banner bad"><p class="big">이상 1건[\s\S]*X<span class="detail">[^<]*약 3시간째/);
  // API 가 죽어 서버 안 검사를 판단하지 않았을 때, 코드가 없을 때, KV 를 못 읽었을 때
  const apiDown = { 'api-health': { label: 'API', detail: '응답 502' }, 'rtc-public': null };
  assert.match(statusPage({}, apiDown, 0), /확인 못 함<\/td><td>[^<]*<span class="detail">API 서버 이상으로 이번에는 확인 못 함/);
  assert.match(statusPage({}, { 'api-health': null, 'rtc-public': null }, 0, { alertsOff: true }), /꺼짐 \(MONITOR_CODE 비밀 없음\)/);
  assert.match(statusPage(null, fine, 0), /class="banner warn"><p class="big">기록 못 읽음[\s\S]*감시 기록\(KV\)을 읽지 못했습니다/);
  assert.match(statusPage(null, oneBad, 0), /이상 1건. 감시 기록\(KV\)을 읽지 못해 감시도 알리지 못하는 중/);
});

test('a failed scheduled run leaves one short error line and still fails', async (t) => {
  t.mock.method(globalThis, 'fetch', fakeFetch(healthy));
  const errors = t.mock.method(console, 'error', () => {});
  const env = { STATE: fakeKv(), DISCORD_WEBHOOK_URL: 'https://evil.example/x' };
  await assert.rejects(worker.scheduled({ cron: DAILY_CRON }, env), /invalid webhook/);
  assert.deepEqual(errors.mock.calls.map((c) => c.arguments[0]), ['monitor 5 0 * * * failed: invalid webhook']);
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
