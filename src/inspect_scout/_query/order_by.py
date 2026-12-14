from dataclasses import dataclass
from typing import Literal


@dataclass
class OrderBy:
    column: str
    direction: Literal["ASC", "DESC"]


@dataclass
class OrderByNulls(OrderBy):
    """OrderBy that pins where NULL sorts (`NULLS FIRST` / `NULLS LAST`)."""

    nulls: Literal["FIRST", "LAST"]
