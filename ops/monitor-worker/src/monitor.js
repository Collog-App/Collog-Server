// 콜록 운영 서버 바깥 감시 (Cloudflare Workers, 콜록 Cloudflare 계정).
//
// 1분마다: API(/v1/health)·통화 서버 공개 주소(rtc)·서버 안 장애 검사(/ops/api/alerts)를 확인한다.
//   지금 상태와 다른 결과(새 이상·복구)가 보이면 같은 실행 안에서 15초 간격으로 2번 더 보고(약 30초),
//   세 번 다 같아야 바꾼다(경계에서 깜빡이는 신호가 알림을 쏟지 않게). 이상은 디스코드로 알리고,
//   이어지면 30분마다 한 번, 풀리면 복구를 알린다.
// 매일 09:05(KST): 지금 이어지는 이상과 지난 24시간 복구된 이상을 보낸다. 아무 일 없어도 보낸다 —
//   이 요약이 오지 않으면 감시가 멈춘 것이다.
// 상태(KV)는 알릴 일이 생겼을 때만 쓴다(무료 KV 쓰기 한도 하루 1,000번).
// https://monitor.collog.live: 상태 페이지(운영 지표와 같은 접속 코드). 열 때 한 번 확인하고 KV 는 읽기만 한다.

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

// 서버 안 검사 결과가 지금 열린 이상과 다른가(새 코드·사라진 코드·닿음/못 닿음이 바뀜)
function alertsChange(alerts, open) {
  if (alerts.reason) return !open.has(ALERTS.id);
  if (open.has(ALERTS.id)) return true;
  const seen = new Set(alerts.problems.map((p) => `server:${p.code}`));
  const was = [...open].filter((id) => id.startsWith('server:'));
  return seen.size !== was.length || was.some((id) => !seen.has(id));
}

// 지금 상태와 다른 결과만 15초 뒤 다시 본다. 다시 본 결과가 지금 상태와 같으면 거기서 멈추므로,
// 바뀌는 판단은 세 번 연속 같을 때만 남는다. 한 번에 모두 동시에 봐서 최악에도 약 54초
// (8초 + 2 × (15초 + 8초))에 끝난다 — 다음 1분 실행과 겹치지 않게.
function checkOnce(checks, code, fetchImpl) {
  return Promise.all([
    Promise.all(checks.map(async (c) => [c.id, await probe(c, fetchImpl)])),
    code ? probeAlerts(code, fetchImpl) : null,
  ]);
}

export async function checkAll(env, open, fetchImpl, sleep) {
  const code = env.MONITOR_CODE;
  const [pairs, first] = await checkOnce(CHECKS, code, fetchImpl);
  const results = Object.fromEntries(pairs);
  let alerts = first;
  for (let attempt = 0; attempt < RETRIES; attempt++) {
    const recheck = CHECKS.filter((c) => Boolean(results[c.id]) !== open.has(c.id));
    const recheckAlerts = alerts !== null && alertsChange(alerts, open);
    if (!recheck.length && !recheckAlerts) break;
    await sleep(RETRY_DELAY_MS);
    const [again, alertsAgain] = await checkOnce(recheck, recheckAlerts ? code : null, fetchImpl);
    for (const [id, reason] of again) results[id] = reason;
    if (recheckAlerts) alerts = alertsAgain;
  }
  return { results, alerts };
}

// 이번 실행의 판단: { 대상 id: { label, detail } (이상) | null (정상) }. 판단하지 않은 대상은 빠진다.
export function judge(results, alerts, openIds) {
  const failing = {};
  for (const c of CHECKS) {
    failing[c.id] = results[c.id] ? { label: c.label, detail: reasonText(results[c.id]) } : null;
  }
  if (!alerts) return failing;
  if (alerts.reason) {
    // API 가 죽어 있으면 서버 안 검사도 못 닿는다. 같은 장애를 두 번 알리지 않게 판단을 미룬다.
    if (!results['api-health']) failing[ALERTS.id] = { label: ALERTS.label, detail: reasonText(alerts.reason) };
    return failing;
  }
  // 닿았으면 health 가 503(정기 작업 멈춤 등)이어도 서버 코드는 판단한다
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

export function dailyPayload(state, now, { alertsOff = false } = {}) {
  const open = Object.values(state?.incidents ?? {});
  const closed = (state?.log ?? []).filter((e) => now - e.closed < 24 * 3600);
  const lines = [open.length ? `지금 이어지는 이상 ${open.length}건` : '지금 이어지는 이상 없음'];
  for (const o of open.slice(0, 10)) lines.push(`- ${o.label} (약 ${minutes(now - o.opened)}분째)`);
  lines.push(closed.length ? `지난 24시간에 생겼다 풀린 이상 ${closed.length}건` : '지난 24시간에 생겼다 풀린 이상 없음');
  for (const e of closed.slice(-10)) {
    lines.push(`- ${e.label} (${kst(e.opened)}부터 약 ${minutes(e.closed - e.opened)}분)`);
  }
  if (alertsOff) lines.push('서버 안 검사 꺼짐(MONITOR_CODE 비밀 없음) — 공개 주소 둘만 보는 중');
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

// KV 읽기 오류는 그대로 던져 이번 실행을 건너뛴다(빈 상태로 열린 이상·기록을 덮어쓰지 않게)
async function readState(env) {
  const raw = await env.STATE.get('state');
  if (raw === null) return {};
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

const realSleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export async function run(env, { fetchImpl = fetch, sleep = realSleep, clock = () => Date.now() } = {}) {
  const previous = await readState(env);
  const openIds = Object.keys(previous.incidents ?? {});
  const { results, alerts } = await checkAll(env, new Set(openIds), fetchImpl, sleep);
  const now = Math.floor(clock() / 1000);
  const failing = judge(results, alerts, openIds);
  const { state, events } = evaluate(previous, failing, now);
  if (!events.length) return { failing, events };
  // 먼저 알리고, 디스코드가 실패하면 앞 상태를 그대로 둬서 다음 1분에 다시 알린다.
  // 디스코드는 한 메시지에 embed 10개까지라 나눠 보낸다.
  for (let i = 0; i < events.length; i += 10) {
    await deliver(env.DISCORD_WEBHOOK_URL, discordPayload(events.slice(i, i + 10)), fetchImpl);
  }
  await env.STATE.put('state', JSON.stringify(state));
  return { failing, events };
}

export async function daily(env, { fetchImpl = fetch, clock = () => Date.now() } = {}) {
  const state = await readState(env);
  const payload = dailyPayload(state, Math.floor(clock() / 1000), { alertsOff: !env.MONITOR_CODE });
  await deliver(env.DISCORD_WEBHOOK_URL, payload, fetchImpl);
}

// ── 상태 페이지 (monitor.collog.live) ──────────────────────────────────────────
// 접속 = 브라우저 기본 로그인 창(Basic)의 비밀번호 칸에 운영 지표(/ops)와 같은 접속 코드.
// 서버와 같은 SHA-256 해시로 비교한다. PAGE_CODE_HASHES = "이름:해시,..."
// (backend/docker-compose.yml 의 OPS_ACCESS_CODES 중 사람 몫인 yongjin·team).

async function sha256Hex(text) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('');
}

function sameText(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

// 맞으면 이름표(yongjin·team), 아니면 null
export async function pageAccess(request, env) {
  const header = request.headers.get('Authorization') ?? '';
  if (!header.startsWith('Basic ')) return null;
  let decoded;
  try {
    decoded = atob(header.slice(6).trim());
  } catch {
    return null;
  }
  const colon = decoded.indexOf(':');
  if (colon < 0 || colon === decoded.length - 1) return null;
  const digest = await sha256Hex(decoded.slice(colon + 1));
  for (const item of String(env.PAGE_CODE_HASHES ?? '').split(',')) {
    const [label, expected] = item.trim().split(':');
    if (label && expected && sameText(digest, expected.toLowerCase())) return label;
  }
  return null;
}

const esc = (value) => String(value).replace(/[&<>"']/g, (c) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
));
const duration = (seconds) => (seconds < 2 * 3600 ? `약 ${minutes(seconds)}분` : `약 ${Math.round(seconds / 3600)}시간`);
const STYLE = `
body{margin:0;background:#fff;color:#191f28;font:16px/1.55 -apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Noto Sans KR",sans-serif}
main{max-width:720px;margin:0 auto;padding:32px 20px 56px}
h1{font-size:22px;margin:0}
.time{margin:4px 0 24px}
.banner{border-radius:16px;padding:24px;margin-bottom:8px}
.banner .big{font-size:34px;font-weight:700;margin:0}
.banner p{margin:4px 0 0}
.ok{background:#e8f3ff;color:#1b64da}
.warn{background:#fff3e0;color:#a35200}
.bad{background:#ffebee;color:#c62828}
h2{font-size:18px;margin:36px 0 4px}
table{width:100%;border-collapse:collapse}
td{padding:12px 8px 12px 0;border-bottom:1px solid #e5e8eb;vertical-align:top}
td.state{width:84px;font-weight:700;white-space:nowrap}
td.state.good{color:#1b64da}
td.state.fail{color:#c62828}
.detail{display:block}
.empty{padding:12px 0;margin:0}
footer{margin-top:40px;font-size:14px}`;

// 순수 함수: 감시 기록(KV, 못 읽으면 null) + 화면을 열 때 한 번 본 판단(judge) → HTML
export function statusPage(state, failing, now, { alertsOff = false } = {}) {
  const rows = CHECKS.map((c) => ({ label: c.label, bad: failing[c.id] ?? null }));
  if (alertsOff) rows.push({ label: ALERTS.label, skip: '꺼짐 (MONITOR_CODE 비밀 없음)' });
  else if (!(ALERTS.id in failing)) rows.push({ label: ALERTS.label, skip: 'API 서버 이상으로 이번에는 확인 못 함' });
  else {
    const serverBad = Object.entries(failing).filter(([id, bad]) => id.startsWith('server:') && bad);
    if (failing[ALERTS.id] || !serverBad.length) rows.push({ label: ALERTS.label, bad: failing[ALERTS.id] });
    for (const [, bad] of serverBad) rows.push({ label: bad.label, bad });
  }
  const liveBad = rows.filter((r) => r.bad).length;
  const open = Object.values(state?.incidents ?? {}).sort((a, b) => a.opened - b.opened);
  const closed = (state?.log ?? []).filter((e) => now - e.closed < LOG_KEEP_SECONDS).reverse().slice(0, 50);

  let banner;
  if (state === null) {
    banner = ['warn', '기록 못 읽음', liveBad
      ? `방금 확인에서 이상 ${liveBad}건. 감시 기록(KV)을 읽지 못해 감시도 알리지 못하는 중일 수 있습니다`
      : '방금 확인에서는 이상 없음. 감시 기록(KV)을 읽지 못해 이어지는 이상은 모릅니다'];
  } else if (open.length) {
    banner = ['bad', `이상 ${open.length}건`, '감시가 알린 이상이 아직 풀리지 않았습니다'];
  } else if (liveBad) {
    banner = ['warn', `확인 중 ${liveBad}건`, '방금 확인에서 이상이 보였습니다. 30초 안에 세 번 연속 그대로면 감시가 알립니다'];
  } else {
    banner = ['ok', '모두 정상', '방금 확인에서 이상 없음, 이어지는 이상도 없음'];
  }

  const liveRows = rows.map((r) => {
    if (r.skip) return `<tr><td class="state">확인 못 함</td><td>${esc(r.label)}<span class="detail">${esc(r.skip)}</span></td></tr>`;
    if (!r.bad) return `<tr><td class="state good">정상</td><td>${esc(r.label)}</td></tr>`;
    return `<tr><td class="state fail">이상</td><td>${esc(r.label)}<span class="detail">${esc(r.bad.detail)}</span></td></tr>`;
  }).join('');
  const unread = '<p class="empty">감시 기록(KV)을 읽지 못했습니다</p>';
  const openRows = state === null ? unread : open.length
    ? `<table>${open.map((o) => `<tr><td>${esc(o.label)}<span class="detail">${kst(o.opened)}부터, ${duration(now - o.opened)}째</span></td></tr>`).join('')}</table>`
    : '<p class="empty">이어지는 이상 없음</p>';
  const closedRows = state === null ? unread : closed.length
    ? `<table>${closed.map((e) => `<tr><td>${esc(e.label)}<span class="detail">${kst(e.opened)}부터 ${duration(e.closed - e.opened)}, ${kst(e.closed)} 복구</span></td></tr>`).join('')}</table>`
    : '<p class="empty">지난 7일 동안 생겼다 풀린 이상 없음</p>';

  return `<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>콜록 감시</title><style>${STYLE}</style></head>
<body><main>
<h1>콜록 감시</h1>
<p class="time">${kst(now)} (한국 시간) 확인</p>
<div class="banner ${banner[0]}"><p class="big">${esc(banner[1])}</p><p>${esc(banner[2])}</p></div>
<h2>방금 확인</h2>
<table>${liveRows}</table>
<h2>이어지는 이상</h2>
${openRows}
<h2>지난 7일 복구</h2>
${closedRows}
<footer>감시는 1분마다 확인하고, 상태가 바뀌려면 30초 안에 세 번 연속 같아야 합니다. 「방금 확인」은 이 화면을 열 때 한 번 본 결과입니다. 매일 09:05 디스코드 요약이 오지 않으면 감시가 멈춘 것입니다.</footer>
</main></body></html>`;
}

const PAGE_HEADERS = {
  'Strict-Transport-Security': 'max-age=31536000',
  'Cache-Control': 'no-store',
  'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
  'Referrer-Policy': 'no-referrer',
  'X-Content-Type-Options': 'nosniff',
  'X-Robots-Tag': 'noindex',
};
const plain = (body, status, extra = {}) => new Response(body, {
  status,
  headers: { ...PAGE_HEADERS, 'Content-Type': 'text/plain; charset=utf-8', ...extra },
});

export async function page(request, env, { fetchImpl = fetch, clock = () => Date.now() } = {}) {
  const url = new URL(request.url);
  if (url.protocol === 'http:') {
    url.protocol = 'https:';
    return new Response(null, { status: 308, headers: { ...PAGE_HEADERS, Location: url.toString() } });
  }
  if (request.method !== 'GET') return plain('GET 만 됩니다', 405, { Allow: 'GET' });
  if (url.pathname !== '/') return plain('없는 주소입니다', 404);
  if (!(await pageAccess(request, env))) {
    return plain('접속 코드가 필요합니다', 401, { 'WWW-Authenticate': 'Basic realm="Collog Monitor", charset="UTF-8"' });
  }
  // 화면은 KV 를 읽기만 한다(쓰기 한도를 쓰지 않게). 확인은 재확인 없이 한 번.
  const [state, [pairs, alerts]] = await Promise.all([
    readState(env).catch(() => null),
    checkOnce(CHECKS, env.MONITOR_CODE, fetchImpl),
  ]);
  const failing = judge(Object.fromEntries(pairs), alerts, []);
  const now = Math.floor(clock() / 1000);
  const options = { alertsOff: !env.MONITOR_CODE };
  let html;
  try {
    html = statusPage(state, failing, now, options);
  } catch {
    html = statusPage(null, failing, now, options);
  }
  return new Response(html, { headers: { ...PAGE_HEADERS, 'Content-Type': 'text/html; charset=utf-8' } });
}
