/**
 * 같은 키(민원 id, 통화 id 등)에 대한 작업을 한 번에 하나씩 실행한다.
 * 거주자가 '일정 선택'을 두 번 누르거나 같은 요청이 동시에 두 번 오면, 두 번째 요청은 첫 번째가 끝난 뒤
 * 바뀐 상태(이미 확정됨 등)를 보고 처리되므로 확정 문자·민원 등록이 두 번 일어나지 않는다.
 *
 * 한 서버 프로세스 안에서만 유효하다. 서버를 여러 대 띄우면 DB 조건부 업데이트로 바꿔야 한다.
 */

// 개발 모드 HMR·라우트별 번들에서도 같은 잠금을 쓰도록 globalThis에 보관
const g = globalThis as unknown as { __keyedLocks?: Map<string, Promise<void>> };
const locks = (g.__keyedLocks ??= new Map());

export async function withLock<T>(key: string, fn: () => Promise<T>): Promise<T> {
  const prev = locks.get(key) ?? Promise.resolve();
  let release!: () => void;
  const mine = new Promise<void>((r) => (release = r));
  const tail = prev.then(() => mine);
  locks.set(key, tail);
  await prev;
  try {
    return await fn();
  } finally {
    release();
    if (locks.get(key) === tail) locks.delete(key);
  }
}
