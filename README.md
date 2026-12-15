# snaky

팀의 Discord·GitHub·Notion 기록을 모아 지식 위키와 검색·MCP·Discord 봇으로 제공하는 CLI 도구.

## 요구사항

- Python 3.12, `uv`
- OpenAI 호환 `/v1` 엔드포인트 (LLM용 1개, 임베딩용 1개 — 같은 주소를 써도 됨)
- Docker CLI·daemon (Postgres 자동 관리 시 선택 — 외부 Postgres도 지원)
- 선택 소스: GitHub / Discord / Notion 토큰

## 설치

- 저장소 루트에서 도구로 설치한다.

```bash
uv tool install .
```

- 설치 후 `snaky` 명령이 PATH에 잡힌다. `pipx install .` 도 가능.
- 갱신 시 같은 명령을 다시 실행한다.

## 첫 실행

- 설정이 없으면 인자 없는 `snaky`가 setup 마법사를 시작한다.

```bash
snaky
```

- 처음에는 두 방식 중 하나를 고른다.
  - **빠른 설정**: LLM·임베딩 모델과 수집할 소스만 고른다. DB는 Docker, MCP는 `0.0.0.0:8765`, 토큰은 자동 생성.
  - **전체 설정**: space 이름, DB 방식, MCP host·port·토큰, wiki 경로까지 직접 정한다.
- 방향키로 이동하고 스페이스로 여러 개를 고른다. 목록이 10개를 넘으면 글자로 검색한다.
- 목록의 `← 뒤로`, Esc, Ctrl+C로 이전 질문에 돌아간다. 첫 메뉴에서 Ctrl+C를 누르면 종료한다.
- 로컬의 Ollama(11434)·LM Studio(1234)·vLLM(8000)을 자동으로 찾는다.
- 임베딩 모델은 이 컴퓨터에 설치할 수 있다. [Ollama](https://ollama.com/download)가 있으면 `setup`이 `bge-m3`(1.2GB)나 `qwen3-embedding:0.6b`(639MB)를 내려받는다.
- 토큰을 넣으면 GitHub 레포, Discord 서버·채널, Notion 페이지·DB 목록을 불러온다. 목록에 없는 레포와 Notion 페이지는 주소나 ID로 직접 넣는다.
- 연결에 실패하면 이유를 보여 주고 그 자리에서 다시 묻는다.
- 저장 뒤 연결을 점검하고, 실패한 항목은 바로 고칠 수 있다.
- 설정이 있을 때 `snaky setup`을 실행하면 바꿀 항목을 고르는 메뉴가 나온다. 항목을 바로 지정할 수도 있다.

```bash
snaky setup discord   # llm, embeddings, database, github, discord, notion, mcp, team
```

- 기존 토큰·API 키는 빈 입력 시 유지된다. 단, LLM·임베딩 주소를 바꾸면 이전 키를 새 서버로 보내지 않고 다시 묻는다.
- 이전 `snaky.yaml`은 `snaky.yaml.bak`으로 하나 남긴다.
- 끝까지 진행해야 저장한다. 중간에 나가면 기존 설정 파일은 바뀌지 않는다.
- 비TTY 환경에서 설정 없이 `snaky`를 실행하면 setup을 시작하지 않고 `snaky setup` 안내 후 종료한다.
- 설정이 있으면 `snaky`는 서버 시작, 채팅, 팀원, 설정 변경 중 무엇을 할지 묻는다. 비TTY 환경(systemd, Docker 등)에서는 묻지 않고 바로 서버를 시작한다.

## 설정 위치

- 기본 디렉터리: `$SNAKY_HOME` → 없으면 `$XDG_CONFIG_HOME/snaky` → 없으면 `~/.config/snaky`
- 파일:
  - `snaky.yaml` — 비밀 제외 설정 (LLM·임베딩 주소/모델/dim, `database.mode`·`database.port`, spaces, MCP host/port/space, `wiki_root`)
  - `.env` — 비밀 값만 (`SNAKY_LLM__API_KEY`, `SNAKY_EMBEDDINGS__API_KEY`, `SNAKY_DATABASE_URL`, `SNAKY_GITHUB_TOKEN`, `SNAKY_DISCORD_TOKEN`, `SNAKY_NOTION_TOKEN`, `SNAKY_MCP_TOKEN`)
- `.env`는 설정 파일과 같은 디렉터리에서 자동으로 읽는다. 수동 `source` 불필요.
- `SNAKY_CONFIG`를 지정하면 해당 YAML을 쓰고 `.env`도 그 디렉터리에서 읽는다.
- 우선순위: 환경변수 > `.env` > `snaky.yaml`. 중첩 환경변수(`SNAKY_LLM__BASE_URL` 등)로 YAML 값을 부분 덮어쓸 수 있다.
- 기본 wiki 경로: `$XDG_DATA_HOME/snaky/wiki` (미설정 시 `~/.local/share/snaky/wiki`)
- 예시 파일: `.env.example`, `snaky.example.yaml`
- 디렉터리 0700, `snaky.yaml`·`.env` 0600으로 저장된다.

## 명령 목록

| 명령 | 역할 |
|---|---|
| `snaky` | 설정 없으면 setup, 있으면 서버 시작·채팅·설정 변경 중 선택 |
| `snaky setup [항목]` | 설정 마법사. 항목을 주면 그 부분만 재설정 |
| `snaky serve` | worker + MCP + Discord 봇을 한 프로세스에서 포그라운드 실행 |
| `snaky chat` | 모은 기록에 묻고 근거와 함께 답받기. 이어지는 질문 가능, `/bye`로 종료 |
| `snaky doctor` | 설정·DB·LLM·임베딩·wiki_root 연결 점검 |
| `snaky team` | 팀원에게 보낼 등록 명령과 팀 코드 보기, 연결 끊기, 팀 주소 바꾸기 |
| `snaky status` | 설정 경로, space, 소스, DB 연결, MCP 포트, 대기/실패 job, 최근 wiki 변경 요약 |
| `snaky eval` | 평가 세트 실행 (개발용, 저장소의 `eval/` 데이터 필요) |
| `snaky wiki rollback <space> <sha>` | 위키를 지정 커밋으로 되돌리기 |
| `snaky worker` / `snaky mcp` / `snaky discord` | 개별 서비스 실행 (고급·디버그용) |

- `snaky --version`으로 버전을 확인한다.
- `serve`는 `Ctrl+C`·SIGTERM에서 모든 서비스를 정상 종료한다.
- Discord 설정이 없으면 Discord 봇만 건너뛰고 worker·MCP는 실행한다.
- Discord 로그인에 실패해도 worker·MCP는 계속 실행하며, Discord 오류는 로그에 남는다.

## 팀원에게 MCP 열어 주기

`snaky` 메뉴의 **팀원**(또는 `snaky team`)에서 팀원이 들어올 주소를 고른다.

| 주소 | 들어오는 방법 | 알맞은 경우 |
|------|---------------|-------------|
| ngrok | 팀 코드 | 도메인 없이 어디서든. 서버를 켤 때 터널을 함께 연다 |
| 내 도메인 | 팀 코드 | Cloudflare 터널이나 리버스 프록시가 이미 있을 때 |
| 같은 와이파이 | 공용 토큰 | 같은 네트워크 안에서만 쓸 때 |
| 나만 쓰기 | 공용 토큰 | 이 컴퓨터에서만 쓸 때 (기본값) |

ngrok은 먼저 [설치](https://ngrok.com/download)하고 `ngrok config add-authtoken <토큰>`을 한 번 실행해 둔다.

팀 코드를 쓰는 주소라면 서버 화면에 팀원에게 보낼 내용이 나온다.

```bash
claude mcp add --transport http snaky https://우리팀.ngrok-free.app/mcp
```

1. 팀원이 위 명령을 실행한다.
2. Claude Code의 `/mcp`에서 Authenticate를 누른다.
3. 열린 페이지에 이름과 팀 코드를 넣는다.

- 팀 코드는 처음 들어올 때만 쓴다. 코드를 새로 만들어도 이미 연결된 사람은 끊기지 않는다.
- 코드를 아는 사람은 모은 기록을 모두 볼 수 있다. 팀을 나간 사람은 **팀원** 화면에서 연결을 끊고 코드도 새로 만든다.
- 10분 안에 코드를 20번 틀리면 10분 동안 새 연결을 막는다.
- 공용 토큰(`~/.config/snaky/.env`의 `SNAKY_MCP_TOKEN`)으로 등록한 연결은 주소를 바꾼 뒤에도 그대로 쓸 수 있다.
- 서버는 이 컴퓨터와 팀 주소로 온 요청만 받는다. 다른 주소로 오면 `421 Invalid Host header`로 거절한다.

## Discord 봇 준비

1. Discord Developer Portal에서 새 Application·Bot을 만든다.
2. Bot 설정에서 **Message Content Intent**를 켠다.
3. Bot 토큰을 복사해 `snaky setup`의 Discord 토큰 입력에 넣거나 `.env`의 `SNAKY_DISCORD_TOKEN`에 쓴다.
4. 봇을 서버에 초대한다. 들어가 있는 서버가 없으면 `snaky setup`이 초대 링크를 보여 준다. 필요한 권한: 채널 메시지 읽기, 메시지 보내기, 메시지 기록 읽기.
5. `snaky setup`에서 서버(guild)와 수집할 채널 이름을 선택하거나 입력한다. 봇이 서버에 있고 채널 접근 권한이 있어야 조회된다.

## 데이터베이스

### Docker 자동 관리 (기본)

- `snaky setup`에서 Docker 모드를 선택하면 `snaky`가 Postgres 컨테이너를 자동으로 생성·시작하고 마이그레이션을 적용한다.
- 기본값:
  - 이미지 `pgvector/pgvector:pg16`
  - 컨테이너 `snaky-postgres`
  - 볼륨 `snaky-pgdata`
  - 호스트 포트 `5433` (`snaky.yaml`의 `database.port`)
  - 관리 표시 label `snaky.managed=true`
- DB 비밀번호는 무작위로 생성되어 `.env`의 `SNAKY_DATABASE_URL`에만 저장된다.

### 외부 Postgres

- 직접 운영하는 Postgres(pgvector 확장 필요)를 쓰려면 `snaky setup`에서 외부 모드를 선택하고 연결 URL을 입력한다.
- `snaky.yaml`에 `database.mode: external`을 두거나 생략해도 외부 모드로 동작한다.
- URL 예시: `postgresql+psycopg://snaky:snaky@localhost:5433/snaky`
- 이 저장소의 `compose.yaml`로 개발용 Postgres·임베딩 서버를 함께 띄울 수 있다.

```bash
docker compose up -d postgres
```

- 프로젝트 컨테이너 전체를 띄우려면 `snaky.yaml`·`.env`를 준비한 뒤 `docker compose up -d`를 실행한다.
- 별도 임베딩 서버 예: Ollama, vLLM, Hugging Face Text Embeddings Inference 등 OpenAI 호환 `/v1/embeddings`를 제공하는 서버. `setup`에서 임베딩 주소·키를 LLM과 다르게 입력할 수 있다.

## 개발·테스트

```bash
uv sync --python 3.12
uv run snaky --help
uv run pytest -q
uv run ruff check .
uv run pyright
```

- DB가 필요한 테스트는 `SNAKY_TEST_DATABASE_URL`(기본 `localhost:5433`)을 사용한다.
- 나머지 테스트는 실제 네트워크·Docker·LLM에 의존하지 않는다.
- 로그 레벨은 `SNAKY_LOG_LEVEL`(기본 `INFO`)로 조정한다.
- 기록이 5건 이상 밀리면 묶어서 위키로 정리한다. LLM이 먼저 페이지별 작업을 나누고, 최대 8개 페이지를 동시에 쓴다. 쓰지 않은 원본과 이유는 `SNAKY_LOG_LEVEL=DEBUG`에서 볼 수 있다.
- 터미널에서는 짧은 로그와 진행률 한 줄을 보여 준다. 통신 로그와 오류 추적까지 보려면 `SNAKY_LOG_LEVEL=DEBUG snaky serve`로 실행한다.

## 문제 해결

- 연결 문제: `snaky doctor`로 DB·LLM·임베딩·wiki_root 상태를 점검한다.
- 실행 상태·job 대기열·최근 위키 변경: `snaky status`.
- "`snaky setup`을 실행하세요" 오류: 설정이 없거나 깨진 상태다. `snaky setup`을 실행한다.
- 설정 파일을 못 읽음: `snaky.yaml` 문법과 `SNAKY_CONFIG`·`SNAKY_HOME` 경로를 확인한다. 예시는 `snaky.example.yaml`.
- Docker 오류: `docker info`로 daemon을 확인하고 5433 포트 충돌 여부를 본다. 다른 포트는 `snaky setup`의 Docker 포트에서 바꾼다.
- Discord 봇이 응답하지 않음: 토큰, Message Content Intent, 서버 초대·채널 권한을 확인하고 `snaky serve` 로그에서 Discord 오류를 본다.
- MCP 연결 실패: 8765 포트 사용 여부와 `Authorization: Bearer` 토큰 일치 여부를 확인한다. `421`이 나오면 팀 주소가 실제 접속 주소와 같은지 **팀원** 화면에서 확인한다.
- 비밀 값은 `snaky.yaml`·로그·`doctor`·`status`에 표시되지 않는다. 키·토큰 문제는 `.env`를 직접 확인한다.
