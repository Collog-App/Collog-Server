// 콜록 운영 서버 바깥 감시 (Cloudflare Workers, 콜록 Cloudflare 계정).
//
// 1분마다: API(/v1/health)·통화 서버 공개 주소(rtc)·서버 안 장애 검사(/ops/api/alerts)를 확인한다.
//   이상이 보이면 같은 실행 안에서 15초 간격으로 2번 더 보고(약 30초), 그래도 그러면 디스코드로 알린다.
//   이어지면 30분마다 한 번, 풀리면 복구를 알린다.
// 매일 09:05(KST): 지금 이어지는 이상과 지난 24시간 복구된 이상을 보낸다. 아무 일 없어도 보낸다 —
//   이 요약이 오지 않으면 감시가 멈춘 것이다.
// 상태(KV)는 알릴 일이 생겼을 때만 쓴다(무료 KV 쓰기 한도 하루 1,000번).

export const API_BASE = 'https://api.collog.live';
export const CHECKS = [
  { id: 'api-health', label: 'API 서버·DB', url: `${API_BASE}/v1/health`, json: true },
  { id: 'rtc-public', label: '통화 서버(LiveKit) 공개 주소', url: 'https://rtc.collog.live/', json: false },
];
export const ALERTS = {
  id: 'server-alerts',
  label: '서버 안 장애 검사(/ops/api/alerts)',
  url: `${API_BASE}/ops/api/alerts`,
};
// 서버가 보내는 코드(backend/app/ops.py find_problems) → 알림 제목. 모르는 코드는 코드 그대로.
export const SERVER_LABELS = {
  LIVEKIT_UNREACHABLE: '통화 서버(LiveKit) 응답 없음',
  ANALYSIS_BACKLOG: '통화 분석 밀림',
  ANALYSIS_FAILING: '통화 분석 연속 실패',
  PUSH_FAILING: '전화 알림 연속 실패',
  DISK_LOW: '서버 디스크 부족',
  MEMORY_HIGH: '서버 메모리 부족',
};
export const DAILY_CRON = '5 0 * * *';
export const REMINDER_SECONDS = 30 * 60;
const LOG_KEEP_SECONDS = 7 * 24 * 3600;
const RETRIES = 2;
const RETRY_DELAY_MS = 15_000;
const TIMEOUT_MS = 8000;
const HEADERS = { 'User-Agent': 'Collog-Monitor-Worker/1.0', 'Cache-Control': 'no-cache' };
const CODE = /^[A-Z_]{1,40}$/;
const REASONS = { TIMEOUT: '8초 안에 응답 없음', NETWORK: '접속 실패', BAD_BODY: '응답 내용이 정상이 아님' };

export function reasonText(reason) {
  if (reason.startsWith('HTTP_')) return `응답 ${reason.slice(5)}`;
  return REASONS[reason] ?? reason;
}

async function request(url, headers, fetchImpl) {
  try {
    // 넘겨짐을 따르지 않는다(접속 코드 헤더가 다른 호스트로 따라가지 않게)
    const response = await fetchImpl(url, {
      redirect: 'manual',
      signal: AbortSignal.timeout(TIMEOUT_MS),
      headers: { ...HEADERS, ...headers },
    });
    return { response };
  } catch (error) {
    // 오류 글은 남기지 않는다(주소·본문이 들어 있을 수 있음)
    return { reason: error?.name === 'TimeoutError' ? 'TIMEOUT' : 'NETWORK' };
  }
}

// 정상이면 null, 아니면 이유 코드(HTTP_503, TIMEOUT, NETWORK, BAD_BODY)
export async function probe(check, fetchImpl = fetch) {
  const { response, reason } = await request(check.url, {}, fetchImpl);
  if (!response) return reason;
  if (response.status !== 200) return `HTTP_${response.status}`;
  if (!check.json) return null;
  try {
    const data = await response.json();
    return data?.status === 'ok' ? null : 'BAD_BODY';
  } catch {
    return 'BAD_BODY';
  }
}

// 서버 안 검사. 닿으면 { problems }, 못 닿으면 { reason }.
export async function probeAlerts(code, fetchImpl = fetch) {
  const { response, reason } = await request(ALERTS.url, { 'X-Ops-Code': code }, fetchImpl);
  if (!response) return { reason };
  if (response.status !== 200) return { reason: `HTTP_${response.status}` };
  let data;
  try {
    data = await response.json();
  } catch {
    return { reason: 'BAD_BODY' };
  }
  if (!data || typeof data.ok !== 'boolean' || !Array.isArray(data.problems)) return { reason: 'BAD_BODY' };
  const problems = data.problems.slice(0, 20).map((p) => ({
    code: CODE.test(String(p?.code)) ? p.code : 'UNKNOWN',
    message: String(p?.message ?? '').slice(0, 300),
  }));
  if (!data.ok && !problems.length) problems.push({ code: 'ALERTS_NOT_OK', message: '서버가 이상이라고 답했지만 내용이 없음' });
  return { problems };
}

const alertsBad = (alerts) => Boolean(alerts && (alerts.reason || alerts.problems.length));

export async function checkAll(env, fetchImpl, sleep) {
  const results = Object.fromEntries(
    await Promise.all(CHECKS.map(async (c) => [c.id, await probe(c, fetchImpl)])),
  );
  const code = env.MONITOR_CODE;
  let alerts = code ? await probeAlerts(code, fetchImpl) : null;
  for (
    let attempt = 0;
    attempt < RETRIES && (Object.values(results).some(Boolean) || alertsBad(alerts));
    attempt++
  ) {
    await sleep(RETRY_DELAY_MS);
    for (const c of CHECKS) if (results[c.id]) results[c.id] = await probe(c, fetchImpl);
    if (alertsBad(alerts)) alerts = await probeAlerts(code, fetchImpl);
  }
  return { results, alerts };
}

// 이번 실행의 판단: { 대상 id: { label, detail } (이상) | null (정상) }. 판단하지 않은 대상은 빠진다.
export function judge(results, alerts, openIds) {
  const failing = {};
  for (const c of CHECKS) {
    failing[c.id] = results[c.id] ? { label: c.label, detail: reasonText(results[c.id]) } : null;
  }
  // API 가 죽어 있으면 서버 안 검사도 못 닿는다. 같은 장애를 두 번 알리지 않게 판단을 미룬다.
  if (!alerts || results['api-health']) return failing;
  if (alerts.reason) {
    failing[ALERTS.id] = { label: ALERTS.label, detail: reasonText(alerts.reason) };
    return failing;
  }
  failing[ALERTS.id] = null;
  for (const id of openIds) if (id.startsWith('server:')) failing[id] = null;
  for (const p of alerts.problems) {
    failing[`server:${p.code}`] = { label: SERVER_LABELS[p.code] ?? `서버 검사 ${p.code}`, detail: p.message || p.code };
  }
  return failing;
}

// 순수 함수: 앞 상태 + 이번 판단 → 다음 상태 + 알릴 일
export function evaluate(previous, failing, now) {
  const incidents = structuredClone(previous?.incidents ?? {});
  const log = (previous?.log ?? []).filter((e) => now - e.closed < LOG_KEEP_SECONDS);
  const events = [];
  for (const [id, bad] of Object.entries(failing)) {
    const open = incidents[id];
    if (bad && !open) {
      incidents[id] = { opened: now, last: now, label: bad.label };
      events.push({ kind: 'incident', id, label: bad.label, detail: bad.detail, at: now });
    } else if (bad && now - open.last >= REMINDER_SECONDS) {
      open.last = now;
      events.push({ kind: 'reminder', id, label: bad.label, detail: bad.detail, at: now, opened: open.opened });
    } else if (!bad && open) {
      delete incidents[id];
      log.push({ id, label: open.label, opened: open.opened, closed: now });
      events.push({ kind: 'recovery', id, label: open.label, at: now, opened: open.opened });
    }
  }
  return { state: { incidents, log }, events };
}

const USERNAME = 'Collog Monitor';
const TITLES = { incident: '이상 감지', reminder: '이상 지속', recovery: '정상 복구' };
const COLORS = { incident: 0xb74760, reminder: 0xb28233, recovery: 0x32706f };
const minutes = (seconds) => Math.max(1, Math.round(seconds / 60));
const kst = (at) => new Date((at + 9 * 3600) * 1000).toISOString().slice(5, 16).replace('T', ' ');

function describe(event) {
  if (event.kind === 'recovery') return `다시 정상 (약 ${minutes(event.at - event.opened)}분 이어졌음)`;
  if (event.kind === 'reminder') return `${event.detail}\n약 ${minutes(event.at - event.opened)}분째 이어짐`;
  return `${event.detail}\n30초 동안 3번 확인했는데 그대로임`;
}

export function discordPayload(events) {
  return {
    username: USERNAME,
    allowed_mentions: { parse: [] },
    embeds: events.slice(0, 10).map((event) => ({
      title: `콜록 · ${TITLES[event.kind]}`,
      description: `**${event.label}**\n${describe(event)}`,
      color: COLORS[event.kind],
      fields: [{ name: '대상', value: event.id, inline: true }],
      timestamp: new Date(event.at * 1000).toISOString(),
    })),
  };
}

export function dailyPayload(state, now) {
  const open = Object.values(state?.incidents ?? {});
  const closed = (state?.log ?? []).filter((e) => now - e.closed < 24 * 3600);
  const lines = [open.length ? `지금 이어지는 이상 ${open.length}건` : '지금 이어지는 이상 없음'];
  for (const o of open.slice(0, 10)) lines.push(`- ${o.label} (약 ${minutes(now - o.opened)}분째)`);
  lines.push(closed.length ? `지난 24시간에 생겼다 풀린 이상 ${closed.length}건` : '지난 24시간에 생겼다 풀린 이상 없음');
  for (const e of closed.slice(-10)) {
    lines.push(`- ${e.label} (${kst(e.opened)}부터 약 ${minutes(e.closed - e.opened)}분)`);
  }
  return {
    username: USERNAME,
    allowed_mentions: { parse: [] },
    embeds: [{
      title: '콜록 · 하루 감시 요약',
      description: lines.join('\n'),
      color: open.length ? COLORS.reminder : COLORS.recovery,
      footer: { text: '1분마다 확인 중 · 이 요약이 오지 않으면 감시가 멈춘 것' },
      timestamp: new Date(now * 1000).toISOString(),
    }],
  };
}

export function webhookUrl(raw) {
  const url = new URL(raw);
  if (
    url.protocol !== 'https:'
    || !['discord.com', 'discordapp.com'].includes(url.hostname)
    || !/^\/api(\/v\d+)?\/webhooks\/\d+\/[A-Za-z0-9_.-]+$/.test(url.pathname)
  ) {
    throw new Error('invalid webhook');
  }
  url.searchParams.set('wait', 'true');
  return url.toString();
}

export async function deliver(rawUrl, payload, fetchImpl = fetch) {
  const response = await fetchImpl(webhookUrl(rawUrl), {
    method: 'POST',
    redirect: 'manual',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (response.status !== 200) throw new Error(`discord delivery failed (${response.status})`);
  const body = await response.json();
  if (!body || !/^\d+$/.test(String(body.id))) throw new Error('discord confirmation missing');
}

async function readState(env) {
  try {
    return JSON.parse((await env.STATE.get('state')) ?? '{}') ?? {};
  } catch {
    return {};
  }
}

const realSleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export async function run(env, { fetchImpl = fetch, sleep = realSleep, clock = () => Date.now() } = {}) {
  const { results, alerts } = await checkAll(env, fetchImpl, sleep);
  const previous = await readState(env);
  const now = Math.floor(clock() / 1000);
  const failing = judge(results, alerts, Object.keys(previous.incidents ?? {}));
  const { state, events } = evaluate(previous, failing, now);
  if (!events.length) return { failing, events };
  // 먼저 알리고, 디스코드가 실패하면 앞 상태를 그대로 둬서 다음 1분에 다시 알린다
  await deliver(env.DISCORD_WEBHOOK_URL, discordPayload(events), fetchImpl);
  await env.STATE.put('state', JSON.stringify(state));
  return { failing, events };
}

export async function daily(env, { fetchImpl = fetch, clock = () => Date.now() } = {}) {
  const state = await readState(env);
  await deliver(env.DISCORD_WEBHOOK_URL, dailyPayload(state, Math.floor(clock() / 1000)), fetchImpl);
}

export default {
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(controller.cron === DAILY_CRON ? daily(env) : run(env));
  },
};
