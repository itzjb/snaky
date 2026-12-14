import typer

app = typer.Typer(help="snaky — 팀 지식 위키와 Discord 봇")


def _not_implemented(name: str) -> None:
    typer.echo(f"{name}: 아직 구현되지 않음")


@app.command()
def doctor() -> None:
    """설정·DB·LLM 연결 상태를 점검한다."""
    _not_implemented("doctor")


@app.command()
def worker() -> None:
    """GitHub·Notion 수집 워커를 실행한다."""
    _not_implemented("worker")


@app.command()
def mcp() -> None:
    """MCP 서버를 실행한다."""
    _not_implemented("mcp")


@app.command()
def discord() -> None:
    """Discord 봇을 실행한다."""
    _not_implemented("discord")


@app.command()
def eval() -> None:
    """평가 세트를 실행한다."""
    _not_implemented("eval")


@app.command()
def wiki() -> None:
    """위키 관련 작업을 수행한다."""
    _not_implemented("wiki")
