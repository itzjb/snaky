import pytest
from pydantic import ValidationError

from snaky.config import load_settings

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
