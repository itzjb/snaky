# 위키 작성 규칙

snaky 위키다. 모든 페이지는 한국어로 쓴다. 정해진 형식 밖의 내용은 쓰지 않는다.

## 폴더와 type
- `overview.md` — type `overview`. 프로젝트 한 장 요약.
- `topics/<이름>.md` — type `topic`. 기능·구성 요소·시스템.
- `decisions/<이름>.md` — type `decision`. 결정 1개 = 페이지 1개.
- `people/<이름>.md` — type `person`. 사람별 담당 영역, 관여한 결정.
- `meetings/YYYY-MM-DD-<제목>.md` — type `meeting`. 회의 1개 = 페이지 1개.
- `glossary.md` — 프로젝트 용어.

## frontmatter
페이지는 frontmatter 로 시작한다.
- `title`: 페이지 제목
- `type`: `topic | decision | person | meeting | overview`
- `status`: decision 만. `current | superseded`
- `updated`: 마지막 수정일 `YYYY-MM-DD`
- `decided`: decision 만. 결정일 `YYYY-MM-DD`
- `sources`: 이 페이지가 기대는 원본 항목 id 전체. `s<숫자>` 목록

```markdown
---
title: 세션 기반 인증
type: topic
updated: 2026-12-10
sources: [s1042, s2210]
---

# 세션 기반 인증

로그인은 JWT 대신 서버 세션을 쓴다.[^s1042]
```

## 근거 각주
- 사실·결정 문장마다 `[^s<id>]` 참조만 붙인다.
- 각주 정의 줄(`[^s1042]: ...`)은 쓰지 않는다. snaky 가 원본에서 채운다.
- 원본에 없는 id 는 쓰지 않는다.
- 근거 없는 추측은 금지한다. 꼭 필요하면 `> 추정: ...` 인용 블록을 쓴다.

## 내부 링크
- `[[경로]]` 는 실제로 있는 페이지만 가리킨다. 예: `[[decisions/main-db]]`.

## 결정 페이지
- `## 현재 결정`, `## 이유`, `## 이력` 순서로 쓴다.
- `## 이력` 은 표로 쓴다.

```markdown
| 날짜 | 결정 | 근거 |
|---|---|---|
| 2026-12-10 | SQLite → PostgreSQL (동시 쓰기 문제) | [^s3301] |
```

- 이력은 줄 추가만 한다. 기존 줄을 지우거나 고치지 않는다.
- 결정이 완전히 대체되면 `status: superseded` 로 바꾸고 맨 위에 대체한 페이지 `[[경로]]` 링크를 쓴다.
