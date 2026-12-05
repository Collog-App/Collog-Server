// Worker 입구. 감시·상태 페이지 코드는 monitor.js.
// 여기서는 기본 내보내기 하나만 둔다 — Workers 실행 환경은 입구 파일의 이름 있는 내보내기를 모두 처리기로 보고,
// 함수·객체가 아닌 값(문자열 상수 등)이 있으면 Worker 가 시작하지 않는다.
import { DAILY_CRON, daily, page, run } from './monitor.js';

export default {
  // waitUntil 대신 직접 기다린다(재확인 30초가 뒤처리 시간 제한에 걸리지 않게, 실패는 Cron 기록에 남게).
  // 요청 기록(invocation logs)은 꺼 두어서, 실패 이유는 여기서 한 줄로만 남긴다(오류 글에 비밀이 없는 것만 던짐).
  async scheduled(controller, env) {
    try {
      await (controller.cron === DAILY_CRON ? daily(env) : run(env));
    } catch (error) {
      console.error(`monitor ${controller.cron} failed: ${String(error?.message ?? error).slice(0, 200)}`);
      throw error;
    }
  },
  fetch(request, env) {
    return page(request, env);
  },
};
