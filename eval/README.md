# 평가 시나리오 실행 안내

## 준비물

- Discord 시험 서버 1개 — `#backend`·`#general` 채널 생성
- GitHub 시험 레포 1개
- Notion 시험 페이지 1개
- 시험용 계정 3개 (계정A·계정B·계정C)
- snaky 수집 대상 설정: 위 Discord 서버·GitHub 레포·Notion 페이지

## 계정 역할

- 계정A: 백엔드 개발
- 계정B: 백엔드 개발
- 계정C: PM·리드

## 실행 순서

### 1. Discord

- 시험 서버에 계정A·계정B·계정C 초대
- `eval/scenarios/01-backend-db.md` 의 날짜 섹션 순서(12-03 → 12-04 → 12-10)대로, 줄 순서대로 전송
- 보낸 사람: 줄 앞 `@계정X` 지정 계정
- 채널: 줄 앞 `#채널` 지정 채널
- 태그(`[m01]` 등)는 대본 식별용 → 실제 메시지에는 태그 제외, 본문만 전송
- 마지막 메시지 후 10분 대기 → Discord 에피소드 마감

### 2. GitHub

- 시험 레포에 계정A로 PR 2개 생성
- `[pr01]` 줄: 제목 `feat: Discord 알림 재시도 로직 추가`, 본문 `실패 시 지수 백오프 2초 → 8초로 최대 3회 재시도`
- `[pr02]` 줄: 제목 `refactor: DB를 PostgreSQL로 전환`, 본문 `SQLite에서 PostgreSQL로 전환하고 테스트 DB도 Postgres 사용, pg_trgm 확장 활성화`
- `pr02` 는 12-10 날짜로 생성

### 3. Notion

- 계정C로 회의록 페이지 1개 생성
- 제목: `2026-12-10 백엔드 회의록`
- 본문: `[np01]` 줄 내용에서 제목 이후 부분 전체

### 4. 수집·확인

- GitHub 300초·Notion 600초 수집 주기 대기
- snaky 가 세 소스의 원본을 수집했는지 확인
- `eval/questions.yaml` 질문으로 채점

## 주의

- 대본에 없는 내용(결제, 모바일 앱 등) 추가 금지 — `unanswerable` 검증용
- 대본 본문을 고치면 `expected_snippets` 검증 재실행

## 검증

- YAML 파싱·질문 수 확인: `python3 -c "import yaml; d=yaml.safe_load(open('eval/questions.yaml')); print(len(d))"`
- `expected_snippets` 원문 존재 확인: 각 문구를 `grep -F -- "<문구>" eval/scenarios/01-backend-db.md` 로 검사
