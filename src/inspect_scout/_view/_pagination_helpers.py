"""Shared pagination helpers for V2 API routers."""

from dataclasses import dataclass
from functools import reduce
from typing import Any, Literal

from .._query import Operator
from .._query.column import Column
from .._query.condition import Condition
from .._query.order_by import OrderBy, OrderByNulls
from ._api_v2_types import PaginatedRequest


def ensure_tiebreaker(
    order_by: OrderBy | list[OrderBy] | None,
    tiebreaker_col: str,
) -> list[OrderBy]:
    """Ensure sort order has tiebreaker column as final element."""
    if order_by is None:
        return [OrderBy(tiebreaker_col, "ASC")]

    order_bys = order_by if isinstance(order_by, list) else [order_by]
    columns = [OrderBy(ob.column, ob.direction) for ob in order_bys]

    if any(ob.column == tiebreaker_col for ob in columns):
        return columns

    return columns + [OrderBy(tiebreaker_col, "ASC")]


def pin_nulls(order_columns: list[OrderBy]) -> list[OrderByNulls]:
    """Sort NULL below every value (first ASC, last DESC) on every engine.

    Engines disagree by default (DuckDB puts NULL last both ways); keyset
    predicates and reversed (backward) queries need one known placement.
    """
    return [
        OrderByNulls(
            ob.column, ob.direction, "FIRST" if ob.direction == "ASC" else "LAST"
        )
        for ob in order_columns
    ]


def cursor_to_condition(
    cursor: dict[str, Any],
    order_columns: list[OrderByNulls],
    direction: Literal["forward", "backward"],
    tiebreaker_col: str,
) -> Condition:
    """Convert cursor to SQL condition for keyset pagination.

    Selects the rows that sort strictly after the cursor row (before it when
    paging backward), with NULL placed where `order_columns` pins it. The
    tiebreaker is never NULL, so it gets no `IS NULL` branch, which would stop
    SQLite seeking its index.
    """
    scan_columns = (
        order_columns
        if direction == "forward"
        else reverse_order_columns(order_columns)
    )

    def equal(ob: OrderByNulls) -> Condition:
        value = cursor.get(ob.column)
        column = Column(ob.column)
        return column.is_null() if value is None else column == value

    def after(ob: OrderByNulls) -> Condition | None:
        value = cursor.get(ob.column)
        column = Column(ob.column)
        if value is None:
            return column.is_not_null() if ob.nulls == "FIRST" else None
        beyond = Condition(
            left=ob.column,
            operator=Operator.GT if ob.direction == "ASC" else Operator.LT,
            right=value,
        )
        if ob.nulls == "LAST" and ob.column != tiebreaker_col:
            return beyond | column.is_null()
        return beyond

    or_conditions: list[Condition] = []
    for i, ob in enumerate(scan_columns):
        after_condition = after(ob)
        if after_condition is not None:
            or_conditions.append(
                reduce(
                    lambda a, b: a & b,
                    [equal(prefix) for prefix in scan_columns[:i]] + [after_condition],
                )
            )
    return reduce(lambda a, b: a | b, or_conditions)


def reverse_order_columns(order_columns: list[OrderByNulls]) -> list[OrderByNulls]:
    """Reverse direction and NULL placement of all order columns."""
    return [
        OrderByNulls(
            ob.column,
            "DESC" if ob.direction == "ASC" else "ASC",
            "FIRST" if ob.nulls == "LAST" else "LAST",
        )
        for ob in order_columns
    ]


@dataclass
class PaginationContext:
    """Context for paginated queries."""

    filter_conditions: list[Condition]
    conditions: list[Condition]
    order_columns: list[OrderByNulls]
    db_order_columns: list[OrderBy]
    limit: int | None
    needs_reverse: bool


def build_pagination_context(
    body: PaginatedRequest | None,
    tiebreaker_col: str,
    global_filters: list[Condition] | None = None,
) -> PaginationContext:
    """Build pagination context from request body."""
    filter_conditions: list[Condition] = global_filters.copy() if global_filters else []
    if body and body.filter:
        filter_conditions.append(body.filter)

    conditions = filter_conditions.copy()
    use_pagination = body is not None and body.pagination is not None
    db_order_columns: list[OrderBy] = []
    order_columns: list[OrderByNulls] = []
    limit: int | None = None
    needs_reverse = False

    if use_pagination:
        assert body is not None and body.pagination is not None
        pagination = body.pagination

        order_by = body.order_by or OrderBy(column=tiebreaker_col, direction="ASC")
        order_columns = pin_nulls(ensure_tiebreaker(order_by, tiebreaker_col))

        db_order_columns = [*order_columns]
        if pagination.direction == "backward":
            db_order_columns = [*reverse_order_columns(order_columns)]
            needs_reverse = True

        if pagination.cursor:
            conditions.append(
                cursor_to_condition(
                    pagination.cursor,
                    order_columns,
                    pagination.direction,
                    tiebreaker_col,
                )
            )

        limit = pagination.limit
    elif body and body.order_by:
        order_bys = (
            body.order_by if isinstance(body.order_by, list) else [body.order_by]
        )
        db_order_columns = [*pin_nulls(order_bys)]

    return PaginationContext(
        filter_conditions=filter_conditions,
        conditions=conditions,
        order_columns=order_columns,
        db_order_columns=db_order_columns,
        limit=limit,
        needs_reverse=needs_reverse,
    )
