import pytest
from pydantic import ValidationError

from snaky.config import config_dir, load_settings, resolve_config_path

VALID_YAML = """
llm:
  base_url: http://localhost:8000/v1
  model: demo
embeddings:
  base_url: http://localhost:8000/v1
  model: demo-embed
  dim: 8
database_url: postgresql://snaky:snaky@localhost:5432/snaky
wiki_root: wiki
spaces:
  demo:
    github:
      repos: [a/b]
mcp:
  space: demo
"""


def test_load_settings_from_yaml_and_env(tmp_path, monkeypatch):
    config_path = tmp_path / "snaky.yaml"
    config_path.write_text(VALID_YAML, encoding="utf-8")
    monkeypatch.setenv("SNAKY_GITHUB_TOKEN", "t")

    s = load_settings(config_path)

    github = s.spaces["demo"].github
    assert github is not None
    assert github.repos == ["a/b"]
    assert s.github_token == "t"
    assert github.poll_seconds == 300


def test_missing_llm_fails(tmp_path):
    config_path = tmp_path / "snaky.yaml"
    config_path.write_text(
        VALID_YAML.replace(
            "llm:\n  base_url: http://localhost:8000/v1\n  model: demo\n", ""
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValidationError):
        load_settings(config_path)


def test_default_path_uses_snaky_home_and_loads_sibling_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("SNAKY_CONFIG", raising=False)
    monkeypatch.delenv("SNAKY_GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path))
    (tmp_path / "snaky.yaml").write_text(VALID_YAML, encoding="utf-8")
    (tmp_path / ".env").write_text("SNAKY_GITHUB_TOKEN=from-dotenv\n", encoding="utf-8")

    s = load_settings()

    assert s.github_token == "from-dotenv"


def test_snaky_config_overrides_home_and_loads_sibling_dotenv(tmp_path, monkeypatch):
    home = tmp_path / "home"
    other = tmp_path / "other"
    home.mkdir()
    other.mkdir()
    (home / "snaky.yaml").write_text(VALID_YAML, encoding="utf-8")
    (other / "snaky.yaml").write_text(
        VALID_YAML.replace("model: demo-embed", "model: other-embed"), encoding="utf-8"
    )
    (other / ".env").write_text("SNAKY_GITHUB_TOKEN=from-other\n", encoding="utf-8")
    monkeypatch.delenv("SNAKY_GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("SNAKY_HOME", str(home))
    monkeypatch.setenv("SNAKY_CONFIG", str(other / "snaky.yaml"))

    s = load_settings()

    assert s.github_token == "from-other"
    assert s.embeddings.model == "other-embed"


def test_nested_env_overrides_yaml_partially(tmp_path, monkeypatch):
    config_path = tmp_path / "snaky.yaml"
    config_path.write_text(VALID_YAML, encoding="utf-8")
    monkeypatch.setenv("SNAKY_LLM__API_KEY", "sk-llm")
    monkeypatch.setenv("SNAKY_EMBEDDINGS__API_KEY", "sk-embed")

    s = load_settings(config_path)

    assert s.llm.api_key == "sk-llm"
    assert s.llm.base_url == "http://localhost:8000/v1"
    assert s.llm.model == "demo"
    assert s.embeddings.api_key == "sk-embed"
    assert s.embeddings.base_url == "http://localhost:8000/v1"
    assert s.embeddings.model == "demo-embed"


def test_database_url_from_dotenv_when_yaml_omits_it(tmp_path, monkeypatch):
    monkeypatch.delenv("SNAKY_DATABASE_URL", raising=False)
    config_path = tmp_path / "snaky.yaml"
    without_database_url = "\n".join(
        line for line in VALID_YAML.splitlines() if not line.startswith("database_url:")
    )
    config_path.write_text(without_database_url, encoding="utf-8")
    (tmp_path / ".env").write_text(
        "SNAKY_DATABASE_URL=postgresql+psycopg://u:p@h:5432/db\n", encoding="utf-8"
    )

    s = load_settings(config_path)

    assert s.database_url == "postgresql+psycopg://u:p@h:5432/db"


def test_database_config_defaults_external_and_parses_yaml(tmp_path):
    config_path = tmp_path / "snaky.yaml"
    config_path.write_text(VALID_YAML, encoding="utf-8")

    default = load_settings(config_path).database

    assert default.mode == "external"
    assert default.port == 5433

    docker_dir = tmp_path / "docker"
    docker_dir.mkdir()
    docker_path = docker_dir / "snaky.yaml"
    docker_path.write_text(
        VALID_YAML + "\ndatabase:\n  mode: docker\n  port: 5434\n", encoding="utf-8"
    )

    docker = load_settings(docker_path).database

    assert docker.mode == "docker"
    assert docker.port == 5434


def test_config_dir_uses_snaky_home_then_xdg(tmp_path, monkeypatch):
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path / "home"))
    assert config_dir() == tmp_path / "home"

    monkeypatch.delenv("SNAKY_HOME")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert config_dir() == tmp_path / "xdg" / "snaky"


def test_resolve_config_path_prefers_snaky_config(tmp_path, monkeypatch):
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SNAKY_CONFIG", raising=False)
    assert resolve_config_path() == tmp_path / "home" / "snaky.yaml"

    monkeypatch.setenv("SNAKY_CONFIG", str(tmp_path / "custom" / "c.yaml"))
    assert resolve_config_path() == tmp_path / "custom" / "c.yaml"
