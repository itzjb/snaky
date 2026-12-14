# 시나리오 01 — 백엔드 DB 논의

시험용 Discord 서버·GitHub 시험 레포·Notion 시험 페이지에서 아래 대본을 그대로 실행한다.

- 줄 형식: `[태그] @계정 #채널: 메시지` (Discord), `[태그] PR 제목 · 본문` (GitHub), `[태그] 회의록 내용` (Notion)
- 태그는 근거 판별용 식별자. 실제 메시지에는 태그를 넣지 않고 본문만 전송한다.
- 계정: 계정A·계정B = 백엔드 개발, 계정C = PM·리드

## 2026-12-03 (목)

[m01] @계정B #backend: 우리 백엔드 이제 시작하자. 일단 DB는 SQLite로 시작하자. 설치도 필요 없고 프로토타입이라 충분해.
[m02] @계정A #backend: ㅇㅋ. 근데 나중에 인스턴스 여러 개 뜨면 SQLite는 동시 쓰기에 약하지 않아?
[m03] @계정B #backend: 프로토타입 단계니까 괜찮아. 문제 생기면 그때 갈아타자.
[m04] @계정C #backend: 이번 스프린트 목표는 봇이 Discord랑 GitHub 내용을 모아서 답하는 거야. 배포 서버는 Fly.io로 할 거고.
[m05] @계정A #general: 점심 뭐 먹지 ㅋㅋ 오늘 회의 너무 길었다
[m06] @계정B #general: ㅋㅋㅋ 국밥 어때
[m07] @계정B #backend: 그러고 보니 봇 답변이 2000자 넘으면 어캄? 디스코드가 자르면 근거가 잘릴 텐데
[m08] @계정A #backend: 근거 목록은 자르지 말고 본문을 줄이자. 답변은 짧게, 인용은 다 남기는 쪽으로.
[m09] @계정B #backend: ㅇㅇ 그걸로 결정. 이거 규칙으로 적어두자.
[m10] @계정A #backend: GitHub 수집 주기는 300초로 하고, Notion은 600초로 하자. 알림 봇은 실시간 이벤트로 처리하고.
[m11] @계정C #general: 그리고 그거... 아 뭐였지 아무튼 내일 이어서 하자 ㅋㅋ

## 2026-12-04 (금)

[m12] @계정C #backend: API 에러 응답이 제각각이면 프론트가 힘들어. RFC 7807 problem+json 으로 통일하자.
[m13] @계정A #backend: 찬성. 필드도 type, title, detail로 맞추자.
[m14] @계정B #backend: 좋아. 예외 핸들러에서 한 번에 변환하자.
[m15] @계정B #backend: Redis 써 볼까? 캐시 넣으면 검색 빨라질 것 같은데.
[m16] @계정A #backend: 지금 트래픽에 캐시가 필요하긴 한가
[m17] @계정C #general: 오늘 배포 테스트는 내일로 미루자
[m18] @계정B #backend: 일단 다음에 다시 얘기하자. 지금은 DB부터.
[m19] @계정A #backend: 알림 보낼 때 실패하면 지금은 그냥 버리게 돼 있어. 재시도는 최대 3번까지 하자.
[m20] @계정B #backend: 간격은? 바로 재시도하면 상대 서버에 부담이니까
[m21] @계정A #backend: 지수 백오프로 가자
[m22] @계정B #backend: ㅇㅋ 그럼 PR 올릴게
[pr01] feat: Discord 알림 재시도 로직 추가 · 실패 시 지수 백오프 2초 → 8초로 최대 3회 재시도

## 2026-12-10 (목)

[m23] @계정A #backend: SQLite로 버티다가 문제 나왔어. 인스턴스 두 개 띄우니까 동시 쓰기 락이 자꾸 걸려.
[m24] @계정B #backend: 역시 걱정했던 대로네. PostgreSQL로 바꾸자.
[m25] @계정C #backend: 동의. 검색 때문에 pg_trgm도 필요한데 SQLite엔 없잖아.
[m26] @계정A #backend: 그럼 SQLite에서 PostgreSQL로 전환하는 PR 올릴게.
[m27] @계정B #general: DB를 감자로 저장하면 안 되나 ㅋㅋ
[pr02] refactor: DB를 PostgreSQL로 전환 · SQLite에서 PostgreSQL로 전환하고 테스트 DB도 Postgres 사용, pg_trgm 확장 활성화
[np01] 2026-12-10 백엔드 회의록 · 안건: DB 전환, 알림 재시도 정책 확정. 메인 DB는 SQLite에서 PostgreSQL로 전환. 알림 재시도 최대 3회, 지수 백오프 적용. 배포는 Fly.io 유지.
