from __future__ import annotations

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from snaky.core.tables import chunks, use_embedding_dim


def test_use_embedding_dim_changes_vector_column() -> None:
    use_embedding_dim(3)

    dialect = postgresql.dialect()
    assert "VECTOR(3)" in str(CreateTable(chunks).compile(dialect=dialect)).upper()
