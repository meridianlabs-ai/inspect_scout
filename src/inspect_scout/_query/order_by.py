from dataclasses import dataclass
from typing import Literal

EngineNullOrder = Literal["low", "last"]
"""Where a SQL engine sorts NULL by default.

"low" sorts NULL below every value: first ASC, last DESC (SQLite). "last" sorts
NULL last in both directions (DuckDB).
"""


@dataclass
class OrderBy:
    column: str
    direction: Literal["ASC", "DESC"]


@dataclass
class OrderByNulls(OrderBy):
    """OrderBy that pins where NULL sorts (`NULLS FIRST` / `NULLS LAST`)."""

    nulls: Literal["FIRST", "LAST"]
