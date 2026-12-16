<p align="center">
  <img src="assets/banner.png" alt="snaky" width="100%">
</p>

# snaky 🐍

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/MCP-server-96E16E?style=for-the-badge" alt="MCP 서버">
  <img src="https://img.shields.io/badge/Postgres-pgvector-4169E1?style=for-the-badge&logo=postgresql&logoColor=white" alt="Postgres와 pgvector">
  <img src="https://img.shields.io/badge/Discord-bot-5865F2?style=for-the-badge&logo=discord&logoColor=white" alt="Discord 봇">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-green?style=for-the-badge" alt="License: MIT"></a>
  <a href="README.md"><img src="https://img.shields.io/badge/Lang-English-2E8C4E?style=for-the-badge" alt="English"></a>
</p>

**알아서 써지는 팀 위키.** snaky는 팀의 Discord, GitHub, Notion을 읽고 위키를 씁니다. 위키에 적은 내용에는 원본 링크를 답니다. 궁금한 건 Claude Code, Discord, 터미널에서 물어보세요.

모델은 원하는 것을 쓰면 됩니다. OpenAI 호환 주소라면 모두 연결할 수 있고, 임베딩 모델은 설정 중에 Ollama로 내 컴퓨터에 설치할 수 있습니다.

<table>
<tr><td><b>근거가 남는 위키</b></td><td>LLM이 기록을 주제, 결정, 사람, 회의로 나눠 정리합니다. 각주를 누르면 원본 메시지나 PR, 페이지가 열립니다. 위키는 git 저장소라서 바뀐 내역을 보고 되돌릴 수 있습니다.</td></tr>
<tr><td><b>잡담을 걸러 낸 Discord</b></td><td>오전 3시와 오후 3시에 채널별 대화를 읽고 주제마다 정리본을 씁니다. 무엇을 왜 정했고 누가 무엇을 할지 담습니다. 검색에는 정리본이 나오고, 근거가 된 메시지도 열어 볼 수 있습니다.</td></tr>
<tr><td><b>낱말로도 뜻으로도 검색</b></td><td>키워드 검색과 벡터 검색을 Postgres에서 함께 돌립니다. Notion DB 속성도 찾으므로 담당자나 상태로 검색할 수 있습니다.</td></tr>
<tr><td><b>쓰던 AI 도구에서 바로</b></td><td>Claude Code를 비롯한 MCP 클라이언트에서 기록을 검색하고, 위키를 읽고, 원본을 엽니다.</td></tr>
<tr><td><b>코드 하나로 팀원 초대</b></td><td>등록 명령 한 줄과 팀 코드를 보내세요. 팀원은 브라우저에서 로그인하고, 연결은 언제든 끊을 수 있습니다.</td></tr>
<tr><td><b>모르면 모른다고 답하기</b></td><td>Discord 봇과 터미널 채팅은 출처와 함께 답합니다. 근거를 찾지 못하면 그렇다고 말하고 가장 가까운 자료를 보여 줍니다.</td></tr>
</table>

---

## 빠른 설치

[uv](https://docs.astral.sh/uv/), git, Docker가 필요합니다. pgvector를 설치한 Postgres를 직접 운영한다면 Docker는 없어도 됩니다.

```bash
git clone https://github.com/itzjb/snaky.git
cd snaky
uv tool install .
snaky
```

처음 실행하면 설정 마법사가 열립니다. 언어와 모델을 고르고 소스를 연결한 뒤 서버를 켜세요.

한국어와 영어를 지원합니다. 화면 언어와 위키 언어를 따로 고를 수 있고, 나중에 `snaky setup language`로 바꿀 수 있습니다.

---

## 시작하기

```bash
snaky                # 메뉴 열기: 서버 시작, 채팅, 팀원, 설정 바꾸기
snaky setup          # 설정 마법사 실행
snaky serve          # 수집, MCP 서버, Discord 봇 켜기
snaky chat           # 터미널에서 질문하기
snaky team           # 팀원 초대하거나 연결 끊기
snaky digest         # 새 Discord 대화를 지금 정리하기
snaky status         # 대기 중인 작업과 최근 위키 변경 보기
snaky doctor         # DB와 모델 연결 점검
```

## 팀원 연결하기

메뉴에서 **팀원**을 열고 접속 주소를 고르세요. ngrok을 쓰면 팀원이 어디서든 들어올 수 있습니다. 내 도메인을 쓰거나 같은 와이파이 안에서만 열 수도 있습니다.

ngrok이나 내 도메인을 골랐다면 팀원은 아래 순서를 한 번만 따라 하면 됩니다.

1. 서버 화면에 나온 명령을 실행합니다.

   ```bash
   claude mcp add --transport http snaky https://your-team.ngrok-free.app/mcp
   ```

2. Claude Code에서 `/mcp`를 열고 **Authenticate**를 고릅니다.
3. 이름과 팀 코드를 넣습니다.

> **주의:** 팀 코드를 아는 사람은 snaky가 모은 기록을 모두 볼 수 있습니다. 팀을 나간 사람이 있으면 연결을 끊고 코드를 새로 만드세요.

## 업데이트 주기

| 소스 | 기본 주기 |
|------|-----------|
| GitHub | 5분마다 |
| Notion | 10분마다 |
| Discord | 한국 시각 03:00, 15:00에 정리 |

새 기록을 모으면 이어서 위키를 고칩니다. 주기는 `~/.config/snaky/snaky.yaml`에서 바꿀 수 있습니다.

## 관리

```bash
snaky reindex                      # 전부 다시 임베딩 (LLM 비용 없음)
snaky wiki rebuild                 # 모은 기록 전부로 위키 다시 쓰기 (LLM 사용)
snaky wiki rollback <space> <sha>  # 위키를 이전 커밋으로 되돌리기
snaky delete                       # snaky의 DB, 위키, 설정 지우기
```

`reindex`, `wiki rebuild`, `delete`는 서버를 끈 뒤에 실행하세요.

## 개발

```bash
uv sync
uv run pytest
uv run ruff check .
uv run pyright
```

DB 테스트에는 pgvector를 설치한 Postgres가 필요합니다. 주소는 `SNAKY_TEST_DATABASE_URL`에 넣으세요.

## 라이선스

[MIT](LICENSE)
