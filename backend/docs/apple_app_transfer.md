# iOS 앱을 다른 Apple 개발자 팀으로 옮길 때

Apple 로그인 사용자 식별자(`sub`)는 개발자 팀마다 다르다. App Store Connect 「앱 이전」으로
앱을 보내는 팀(A)에서 받는 팀(B)으로 옮기면, 서버가 아무것도 안 할 경우 기존 사용자가
새 사람으로 보인다. iOS 앱은 자격 상태 `.transferred` 에서 로그아웃하지 않으므로 서버만 맞추면 된다.

서버가 하는 일:

- `prepare`: 이전 전, A 팀 키로 사용자마다 B 팀 기준 `transfer_sub` 를 받아 `users.apple_transfer_sub` 에 저장한다.
- 로그인: 이전 뒤 60일 동안 identity token 에 `transfer_sub` 가 함께 온다. 새 `sub` 로 계정을 못 찾으면
  이 값으로 기존 계정을 찾아 `apple_subject` 를 새 `sub` 로 바꾸고 그 사람으로 로그인시킨다.
- `exchange`: 이전 뒤, B 팀 키로 `transfer_sub` 를 새 `sub` 로 바꿔 아직 로그인하지 않은 사람까지 옮긴다.
  Apple 로그인 email 은 저장하지 않으므로 응답의 사설 릴레이 email 은 쓰지 않는다.

명령은 `sub`·`transfer_sub` 값을 출력하지 않는다. 실패는 내부 사용자 ID 와 사유(HTTP 상태·Apple 오류 코드·DB 오류 종류)만 끝에 모아 보여 주고,
실패가 있으면 종료 코드 1, 설정 오류는 2 다. 두 명령 모두 다시 돌려도 안전하고, `--dry-run` 은 Apple 에 똑같이 묻되 DB 에 쓰지 않는다.

## 운영 서버에서 명령 실행

운영 EC2 셸에서 지금 배포본의 Compose 로 backend 컨테이너 안에서 돌린다(`scripts/deploy.sh` 와 같은 옵션).

```bash
dc() {
    sudo docker compose --project-name collog-production --env-file /etc/collog/backend.env \
        --env-file /opt/collog/current/image.env -f /opt/collog/current/docker-compose.yml "$@"
}
dc exec -T backend python -m scripts.apple_transfer status
```

## 미리 확인

- A 팀 Apple Developer 에서 이 앱이 Sign in with Apple 앱 그룹에 묶여 있으면 이전 전에 해제한다(TN3159).
- A 팀 Sign in with Apple 키 파일은 이전 뒤 60일 동안 서버에서 지우지 않는다(놓친 사람 복구에 쓴다).

## 이전 당일 순서

1. **이 브랜치 배포.** `main` 에 병합되면 CI 가 배포하고 `migrate` 가 `0026_apple_transfer_sub` 를 적용한다([aws-cicd.md](aws-cicd.md)).
2. **준비.** A 팀 키 그대로인 상태에서:
   ```bash
   dc exec -T backend python -m scripts.apple_transfer status
   dc exec -T backend python -m scripts.apple_transfer prepare --target-team <B 팀 Team ID> --dry-run
   dc exec -T backend python -m scripts.apple_transfer prepare --target-team <B 팀 Team ID>
   dc exec -T backend python -m scripts.apple_transfer status   # 「없음 0명」 확인
   ```
   실패가 있으면 다시 돌린다.
3. **이전.**
   - ③a 도협이 App Store Connect 에서 앱 이전을 시작한다.
   - ③b 용진이 B 팀에서 수락하기 **바로 앞에** 위 `prepare`(A 팀 키)를 한 번 더 돌려 그 사이 가입한 사람을 채운다. 그다음 수락한다.
   - 수락 뒤 ④ 키 교체 전에 같은 `prepare` 를 A 팀 키로 한 번 더 돌려 놓친 사람을 채운다(보내는 팀은 수락 뒤 60일까지 transfer_sub 를 만들 수 있다).
4. **키 교체.** `/etc/collog/backend.env` 에서 아래를 B 팀 값으로 바꾼다. 컨테이너 안 경로
   `APPLE_PRIVATE_KEY_PATH`(`/run/secrets/apple-signin.p8`)·`APNS_PRIVATE_KEY_PATH`(`/run/secrets/apns.p8`)는
   Compose 가 고정으로 연결하므로, 호스트 쪽 파일 경로 `APPLE_KEY_FILE`·`APNS_KEY_FILE` 을 바꾼다
   (새 `.p8` 은 UID 10001 이 읽을 수 있어야 한다). `APPLE_CLIENT_ID`·`APNS_BUNDLE_ID` 는 번들 ID 라 그대로다.
   - Sign in with Apple 키: `APPLE_TEAM_ID`, `APPLE_KEY_ID`, `APPLE_KEY_FILE`
   - APNs 키: `APNS_TEAM_ID`, `APNS_KEY_ID`, `APNS_KEY_FILE`

   통화·분석 중이 아닌지 확인하고(아래가 0) backend 를 다시 만든다.
   ```bash
   dc exec -T postgres psql -U collog -d collog -tAc "SELECT count(*) FROM calls WHERE state IN ('CREATED','RINGING','ACTIVE','PROCESSING') OR (state = 'ENDED' AND (recording_enabled OR ended_at IS NULL));"
   dc up -d --no-build --no-deps --wait --wait-timeout 180 backend
   dc exec -T backend python -m scripts.check_apns   # 더미 토큰으로 B 팀 APNs 키만 확인
   dc exec -T backend python -m scripts.apple_transfer status   # 「지금 설정 APPLE_TEAM_ID」 가 B 팀인지
   ```
5. **교환.** `--team` 이 지금 설정의 `APPLE_TEAM_ID` 와 다르면 명령이 멈춘다.
   ```bash
   dc exec -T backend python -m scripts.apple_transfer exchange --team <B 팀 Team ID> --dry-run
   dc exec -T backend python -m scripts.apple_transfer exchange --team <B 팀 Team ID>
   ```
   「새 팀 식별자를 다른 계정 … 가 이미 씀」 은 이전 뒤 새 계정이 먼저 생긴 경우다. 자동으로 합치지 않으니 두 계정을 보고 직접 정한다.
6. **60일 안에 확인.** 실패한 사람이 있으면 `exchange` 를 다시 돌린다. 로그인으로 옮겨진 계정은 backend 로그에
   「Apple 앱 이전: 기존 계정 … 를 새 팀 식별자로 옮겼습니다」 로, transfer_sub 가 맞는 계정이 없어 새로 생긴 계정은
   「맞는 기존 계정이 없어 새 계정 … 를 만들었습니다」 경고로 남는다.

   **놓친 사람 복구**(transfer_sub 를 받아 두지 못한 사람, 수락 뒤 60일까지 가능): A 팀 키로 `prepare` 를 다시 돌린 뒤
   `exchange` 를 돌린다. ④ 뒤에는 backend 설정이 B 팀이므로 A 팀 키를 이번 실행에만 넣는다.
   ```bash
   dc run --rm --no-deps -e APPLE_TEAM_ID=<A 팀 Team ID> -e APPLE_KEY_ID=<A 팀 키 ID> \
       -e APPLE_PRIVATE_KEY_PATH=/run/secrets/apple-a.p8 -v <A 팀 .p8 절대 경로>:/run/secrets/apple-a.p8:ro \
       backend python -m scripts.apple_transfer prepare --target-team <B 팀 Team ID> --dry-run
   # 실패가 없으면 --dry-run 을 빼고 다시, 그다음
   dc exec -T backend python -m scripts.apple_transfer exchange --team <B 팀 Team ID>
   ```

   60일이 지나면 토큰의 `transfer_sub` 와 Apple 주소가 모두 막혀 그때까지 못 옮긴 계정은 새 사람으로 보인다.
   다시 열려면 앱을 A 팀으로 되돌려 보낸 뒤 다시 이전한다(TN3159).

**계정 삭제가 실패하는 때.** ③b 수락부터 ④ 키 교체까지는 Apple 사용자 전원의 계정 삭제가 실패한다
(Apple 토큰 취소를 아직 A 팀 키로 하기 때문). ④ 뒤에는 아직 옮겨지지 않은 사람도 받아 둔 transfer_sub 로
재인증을 맞추므로, transfer_sub 를 받아 두지 못한 사람만 실패한다. 그래서 ③b·④·⑤ 를 바로 이어서 한다.
