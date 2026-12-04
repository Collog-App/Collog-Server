# 콜록 바깥 감시 (Cloudflare Worker `collog-monitor`)

콜록 Cloudflare 계정에서 1분마다 운영 서버를 확인하고 디스코드로 알립니다. GitHub Actions
`Production monitor`(15분마다 health 와 `/ops/api/alerts`, 비밀을 넣었을 때 웹훅)는 Cloudflare 가 아닌 곳의
예비 확인으로 그대로 둡니다.

## 무엇을 보나

| 대상 id | 무엇 | 이상으로 보는 때 |
|---|---|---|
| `api-health` | `https://api.collog.live/v1/health` | 200 이 아니거나 `{"status":"ok"}` 가 아님, 8초 안에 응답 없음 |
| `rtc-public` | `https://rtc.collog.live/`(LiveKit 공개 주소) | 200 이 아님, 8초 안에 응답 없음 |
| `server-alerts` | `GET /ops/api/alerts`(`X-Ops-Code` = `monitor` 이름표 코드) | 200 이 아님(401 = 코드가 틀림) |
| `server:<code>` | 위 응답의 `problems` 하나하나 | 서버가 그 코드를 보낼 때(기준은 `backend/docs/monitoring.md`) |

- 지금 상태와 다른 결과(새 이상·복구)가 보이면 같은 실행 안에서 15초 간격으로 2번 더 보고(약 30초),
  **세 번 연속** 같아야 바꿉니다. 경계에서 깜빡이는 신호(메모리 10% 근처 등)가 이상·복구를 쏟지 않게
  복구도 같은 기준입니다. 다시 보는 것은 모두 동시에 돌려 최악에도 약 54초에 끝납니다(다음 실행과 안 겹침).
- 이어지면 30분마다 한 번(「이상 지속」), 풀리면 「정상 복구」를 보냅니다. 한 번에 10건이 넘으면 나눠 보냅니다.
- 서버 안 검사에 닿지 못했는데 API(health)도 실패면 판단을 미룹니다(같은 장애를 두 번 알리지 않게). 닿았으면
  health 가 503(정기 작업 멈춤 등)이어도 서버 코드는 판단합니다.
- 매일 09:05(KST) 「하루 감시 요약」 — 지금 이어지는 이상과 지난 24시간에 생겼다 풀린 이상. 아무 일 없어도
  보냅니다. **이 요약이 오지 않으면 감시가 멈춘 것**입니다.
- 상태는 KV `state` 한 칸에, 알릴 일이 생겼을 때만 씁니다(무료 KV 쓰기 한도 하루 1,000번). 디스코드 보내기가
  실패하면 상태를 그대로 둬서 다음 1분에 다시 알립니다. KV 읽기가 실패하면 그 실행은 건너뜁니다(빈 상태로
  덮어쓰지 않게). KV 는 다른 위치에 반영되기까지 1분쯤 걸릴 수 있어, 드물게 같은 알림이 두 번 올 수
  있습니다(빠지지는 않음).
- 요청 추적(traces)은 꺼 둡니다. 디스코드 웹훅 주소가 추적 기록에 남지 않게 하려는 것입니다.
- 오류 글·응답 본문은 남기지 않고 이유 코드(응답 502·8초 안에 응답 없음·접속 실패·응답 내용이 정상이 아님)만
  알림에 넣습니다. 알림 글은 누구도 부르지 않습니다(`allowed_mentions: {parse: []}`).

## 배포

`wrangler.jsonc` 의 `account_id` 가 콜록 계정으로 고정돼 있습니다. 토큰도 **콜록 계정만** 다룰 수 있는 API
토큰(템플릿 「Edit Cloudflare Workers」, Account Resources = 콜록 계정, Zone = `collog.live`)을 씁니다.
`wrangler login`(OAuth)은 다른 계정의 배포 설정에 영향을 줄 수 있어 쓰지 않습니다.

```bash
cd ops/monitor-worker
export CLOUDFLARE_API_TOKEN=<콜록 계정 전용 토큰>     # 화면·기록에 찍지 않는다
export CLOUDFLARE_ACCOUNT_ID=99aff5a15f4b792ea468eda9460bcb83
W="npx --yes wrangler@4.156.1"

# 처음 한 번: 상태 저장소를 만들고 나온 id 를 wrangler.jsonc 의 kv_namespaces[0].id 에 넣어 커밋
$W kv namespace create collog-monitor-state

$W deploy
# 비밀 두 개(값은 표준 입력으로 — 명령 줄에 쓰지 않는다)
<monitor 이름표 접속 코드 원문을 내보내는 명령> | $W secret put MONITOR_CODE
<디스코드 웹훅 주소를 내보내는 명령> | $W secret put DISCORD_WEBHOOK_URL
```

`MONITOR_CODE` 가 없으면 서버 안 검사는 건너뛰고 공개 주소 둘만 봅니다. `DISCORD_WEBHOOK_URL` 은
`https://discord.com/api/webhooks/<id>/<token>` 꼴만 받습니다.

## 시험

```bash
node --test ops/monitor-worker/test/*.test.mjs
```

가짜 fetch·KV 로 판단(재확인·30분 지속·복구·서버 코드), 디스코드 본문, 보내기 실패 시 다시 알림, 하루 요약,
예약 실행 갈림을 확인합니다.
