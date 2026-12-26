from typing import Literal

import pytest
from inspect_scout._query import Query, UnknownColumnError
from inspect_scout._query.order_by import OrderBy, OrderByNulls
from inspect_scout._query.sql import quote_identifier


def test_quote_identifier_escapes_embedded_quotes() -> None:
    assert quote_identifier('column"; SELECT 1; --') == ('"column""; SELECT 1; --"')


def test_order_by_requires_connected_schema() -> None:
    query = Query(order_by=[OrderBy("model", "ASC")])

    with pytest.raises(ValueError, match="available_columns"):
        query.to_sql_suffix("duckdb")


def test_order_by_rejects_unknown_column() -> None:
    query = Query(order_by=[OrderBy('model"; SELECT 1; --', "ASC")])

    with pytest.raises(UnknownColumnError):
        query.to_sql_suffix("duckdb", available_columns={"model"})


def test_order_by_quotes_valid_column() -> None:
    query = Query(order_by=[OrderBy('model"name', "DESC")])

    suffix, params, register_shuffle = query.to_sql_suffix(
        "duckdb", available_columns={'model"name'}
    )

    assert suffix == ' ORDER BY "model""name" DESC'
    assert params == []
    assert register_shuffle is None


@pytest.mark.parametrize(
    "dialect,direction,nulls,expected",
    [
        # SQLite before 3.30 has no NULLS clause; omit it where it's the default
        ("sqlite", "ASC", "FIRST", ' ORDER BY "model" ASC'),
        ("sqlite", "DESC", "LAST", ' ORDER BY "model" DESC'),
        ("duckdb", "ASC", "FIRST", ' ORDER BY "model" ASC NULLS FIRST'),
        ("duckdb", "DESC", "LAST", ' ORDER BY "model" DESC NULLS LAST'),
    ],
)
def test_order_by_nulls_placement(
    dialect: Literal["sqlite", "duckdb"],
    direction: Literal["ASC", "DESC"],
    nulls: Literal["FIRST", "LAST"],
    expected: str,
) -> None:
    query = Query(order_by=[OrderByNulls("model", direction, nulls)])

    suffix, _, _ = query.to_sql_suffix(dialect, available_columns={"model"})

    assert suffix == expected


def test_order_by_rejects_unknown_direction() -> None:
    query = Query(order_by=[OrderBy("model", "ASC")])
    query.order_by[0].direction = "ASC; SELECT 1"  # type: ignore[assignment]

    with pytest.raises(ValueError, match="Unsupported order direction"):
        query.to_sql_suffix("duckdb", available_columns={"model"})


@pytest.mark.parametrize(
    "shuffle,expected", [(False, None), (True, 0), (0, 0), (1, 1), (42, 42)]
)
def test_shuffle_seed(shuffle: bool | int, expected: int | None) -> None:
    query = Query(shuffle=shuffle)

    suffix, _, register_shuffle = query.to_sql_suffix("duckdb", shuffle_column="id")

    assert query.shuffle_seed == expected
    assert suffix == ("" if expected is None else ' ORDER BY shuffle_hash("id")')
    assert (register_shuffle is None) == (expected is None)


@pytest.mark.parametrize("dialect", ["sqlite", "duckdb"])
@pytest.mark.parametrize("shuffle", [0, 42, True])
def test_shuffle_takes_precedence_over_order_by(
    dialect: Literal["sqlite", "duckdb"], shuffle: bool | int
) -> None:
    query = Query(shuffle=shuffle, order_by=[OrderBy("model", "ASC")], limit=10)

    suffix, params, register_shuffle = query.to_sql_suffix(
        dialect, shuffle_column="id", available_columns={"id", "model"}
    )

    assert suffix == ' ORDER BY shuffle_hash("id") LIMIT ?'
    assert params == [10]
    assert register_shuffle is not None


def test_order_by_kept_when_shuffle_is_false() -> None:
    query = Query(shuffle=False, order_by=[OrderBy("model", "ASC")])

    suffix, _, register_shuffle = query.to_sql_suffix(
        "duckdb", shuffle_column="id", available_columns={"id", "model"}
    )

    assert suffix == ' ORDER BY "model" ASC'
    assert register_shuffle is None
