"""Convert DuckDB JSON AST to Condition objects.

This module handles the conversion of DuckDB's json_serialize_sql() output
into Condition objects for the query DSL.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from .condition import Condition, LogicalOperator, Operator, ScalarValue

# NOT (x op y) is equivalent to x negated(op) y under SQL's three-valued logic.
_NEGATED_OPERATORS: dict[Operator, Operator] = {
    Operator.EQ: Operator.NE,
    Operator.NE: Operator.EQ,
    Operator.LT: Operator.GE,
    Operator.GE: Operator.LT,
    Operator.GT: Operator.LE,
    Operator.LE: Operator.GT,
    Operator.IN: Operator.NOT_IN,
    Operator.NOT_IN: Operator.IN,
    Operator.BETWEEN: Operator.NOT_BETWEEN,
    Operator.NOT_BETWEEN: Operator.BETWEEN,
}

# DuckDB 2.x keeps CAST type names as written, so these include its aliases.
_BOOLEAN_TYPES = ("BOOLEAN", "BOOL", "LOGICAL")
_TIMESTAMP_TYPES = (
    "TIMESTAMP",
    "DATETIME",
    "TIMESTAMP_US",
    "TIMESTAMP_NS",
    "TIMESTAMP_MS",
    "TIMESTAMP_S",
    "TIMESTAMP WITH TIME ZONE",
    "TIMESTAMPTZ",
)


def convert_from_select(ast: dict[str, Any]) -> Condition:
    """Convert a SELECT statement AST, extracting the WHERE clause.

    Args:
        ast: The full AST from json_serialize_sql()

    Returns:
        Condition representing the WHERE clause
    """
    # Navigate to WHERE clause
    # AST structure: {"statements": [{"node": {"type": "SELECT_NODE", ...}}]}
    statements = ast.get("statements", [])
    if not statements:
        raise ValueError("No statements in AST")

    stmt = statements[0]
    node = stmt.get("node", {})

    # Find WHERE clause
    where_clause = node.get("where_clause")
    if where_clause is None:
        raise ValueError("No WHERE clause found in AST")

    return _convert_expression(where_clause)


def _convert_expression(node: dict[str, Any]) -> Condition:
    """Convert an expression node to a Condition."""
    node_class = node.get("class", "")
    node_type = node.get("type", "")

    # Handle comparison expressions
    if node_class == "COMPARISON":
        return _convert_comparison(node)

    # Handle conjunctions (AND/OR)
    if node_class == "CONJUNCTION":
        return _convert_conjunction(node)

    # Handle operators (NOT, IS NULL, etc.)
    if node_class == "OPERATOR":
        return _convert_operator(node)

    # Handle function calls (LIKE, ILIKE via ~~ operators)
    if node_class == "FUNCTION":
        return _convert_function(node)

    # Handle BETWEEN expressions
    if node_class == "BETWEEN":
        return _convert_between(node)

    raise ValueError(f"Unsupported expression class: {node_class}, type: {node_type}")


def _convert_comparison(node: dict[str, Any]) -> Condition:
    """Convert a binary comparison expression."""
    comp_type = node.get("type", "")
    operator_map = {
        "COMPARE_EQUAL": Operator.EQ,
        "COMPARE_NOTEQUAL": Operator.NE,
        "COMPARE_LESSTHAN": Operator.LT,
        "COMPARE_LESSTHANOREQUALTO": Operator.LE,
        "COMPARE_GREATERTHAN": Operator.GT,
        "COMPARE_GREATERTHANOREQUALTO": Operator.GE,
    }
    operator = operator_map.get(comp_type)
    if operator is None:
        raise ValueError(f"Unsupported comparison type: {comp_type}")

    column = _extract_column(node["left"])
    value = _extract_value(node["right"])
    return Condition(left=column, operator=operator, right=value)


def _convert_conjunction(node: dict[str, Any]) -> Condition:
    """Convert AND/OR conjunction."""
    conj_type = node.get("type", "")
    children = node.get("children", [])

    if len(children) < 2:
        raise ValueError(
            f"Conjunction requires at least 2 children, got {len(children)}"
        )

    operator_map = {
        "CONJUNCTION_AND": LogicalOperator.AND,
        "CONJUNCTION_OR": LogicalOperator.OR,
    }

    operator = operator_map.get(conj_type)
    if operator is None:
        raise ValueError(f"Unsupported conjunction type: {conj_type}")

    # Convert children
    left = _convert_expression(children[0])
    right = _convert_expression(children[1])

    # If more than 2 children, chain them
    result = Condition(left=left, operator=operator, right=right, is_compound=True)

    for i in range(2, len(children)):
        child = _convert_expression(children[i])
        result = Condition(
            left=result, operator=operator, right=child, is_compound=True
        )

    return result


def _convert_operator(node: dict[str, Any]) -> Condition:
    """Convert operator expressions (NOT, IS NULL, IN, etc.)."""
    op_type = node.get("type", "")
    children = node.get("children", [])

    if op_type == "OPERATOR_NOT":
        if len(children) < 1:
            raise ValueError("NOT requires at least 1 child")
        child = _convert_expression(children[0])
        # Fold NOT into a negatable operator (NOT (x < 1) becomes x >= 1). DuckDB
        # parses `x NOT IN (...)` and `x NOT BETWEEN ...` as NOT around the
        # positive form, so this is also how those become NOT_IN / NOT_BETWEEN.
        negated = (
            _NEGATED_OPERATORS.get(child.operator)
            if isinstance(child.operator, Operator)
            else None
        )
        if negated is not None:
            return Condition(left=child.left, operator=negated, right=child.right)
        return Condition(
            left=child, operator=LogicalOperator.NOT, right=None, is_compound=True
        )

    if op_type == "OPERATOR_IS_NULL":
        if len(children) < 1:
            raise ValueError("IS NULL requires at least 1 child")
        column = _extract_column(children[0])
        return Condition(left=column, operator=Operator.IS_NULL, right=None)

    if op_type == "OPERATOR_IS_NOT_NULL":
        if len(children) < 1:
            raise ValueError("IS NOT NULL requires at least 1 child")
        column = _extract_column(children[0])
        return Condition(left=column, operator=Operator.IS_NOT_NULL, right=None)

    # DuckDB puts IN under OPERATOR class; 1.x also emits COMPARE_NOT_IN, where
    # 2.x wraps COMPARE_IN in OPERATOR_NOT.
    if op_type in ("COMPARE_IN", "COMPARE_NOT_IN"):
        if len(children) < 1:
            raise ValueError("IN requires at least 1 child")
        column = _extract_column(children[0])
        values = [_extract_value(c) for c in children[1:]]
        operator = Operator.IN if op_type == "COMPARE_IN" else Operator.NOT_IN
        return Condition(left=column, operator=operator, right=values)

    raise ValueError(f"Unsupported operator type: {op_type}")


def _convert_function(node: dict[str, Any]) -> Condition:
    """Convert function calls (LIKE, ILIKE patterns)."""
    func_name = node.get("function_name", "")
    children = _function_args(node)

    # DuckDB represents LIKE as ~~ function
    like_map = {
        "~~": Operator.LIKE,
        "!~~": Operator.NOT_LIKE,
        "~~*": Operator.ILIKE,
        "!~~*": Operator.NOT_ILIKE,
    }

    operator = like_map.get(func_name)
    if operator is not None:
        if len(children) < 2:
            raise ValueError(f"LIKE function requires 2 children, got {len(children)}")
        column = _extract_column(children[0])
        pattern = _extract_value(children[1])
        return Condition(left=column, operator=operator, right=pattern)

    # Check for json_extract_string being used as a column
    # This shouldn't happen in WHERE context, but handle it
    from .condition_sql import ConditionSQLUnsupportedError

    raise ConditionSQLUnsupportedError(
        "Unsupported function in filter expression",
        "",
        func_name,
    )


def _convert_between(node: dict[str, Any]) -> Condition:
    """Convert BETWEEN expression."""
    column = _extract_column(node["input"])
    low = _extract_value(node["lower"])
    high = _extract_value(node["upper"])
    return Condition(left=column, operator=Operator.BETWEEN, right=(low, high))


def _extract_column(node: dict[str, Any]) -> str:
    """Extract column name from a node.

    Handles:
    - Simple column references
    - json_extract_string function calls (converts back to dot notation)
    - STRUCT_EXTRACT operators (DuckDB's representation of field access)
    - ARRAY_EXTRACT operators (DuckDB's representation of array indexing)
    """
    node_class = node.get("class", "")
    node_type = node.get("type", "")

    if node_class == "COLUMN_REF":
        # Simple column reference - may have multiple parts (e.g., config.items)
        column_names = node.get("column_names", [])
        if column_names:
            # Join all parts with dots for multi-part column references
            return ".".join(str(name) for name in column_names)
        raise ValueError("COLUMN_REF missing column_names")

    if node_class == "FUNCTION":
        func_name = node.get("function_name", "")
        if func_name == "json_extract_string":
            # Convert back to dot notation
            children = _function_args(node)
            if len(children) >= 2:
                base = _extract_column(children[0])
                path = _extract_value(children[1])
                if isinstance(path, str) and path.startswith("$."):
                    # Remove $. prefix and join with base
                    json_path = path[2:]  # Remove $.
                    return f"{base}.{json_path}"
            raise ValueError("Invalid json_extract_string arguments")
        else:
            # Unsupported function in column position
            from .condition_sql import ConditionSQLUnsupportedError

            raise ConditionSQLUnsupportedError(
                "Functions in column position are not supported",
                "",
                func_name,
            )

    # Handle STRUCT_EXTRACT (DuckDB's representation of .field access)
    if node_class == "OPERATOR" and node_type == "STRUCT_EXTRACT":
        children = node.get("children", [])
        if len(children) >= 2:
            base = _extract_column(children[0])
            field = _extract_value(children[1])
            if isinstance(field, str):
                return f"{base}.{field}"
        raise ValueError("Invalid STRUCT_EXTRACT structure")

    # Handle ARRAY_EXTRACT (DuckDB's representation of [index] access)
    if node_class == "OPERATOR" and node_type == "ARRAY_EXTRACT":
        children = node.get("children", [])
        if len(children) >= 2:
            base = _extract_column(children[0])
            index = _extract_value(children[1])
            if isinstance(index, int):
                return f"{base}[{index}]"
            elif isinstance(index, str):
                # String index is object key access (e.g., config['items'])
                return f"{base}.{index}"
        raise ValueError("Invalid ARRAY_EXTRACT structure")

    # Handle cast expressions - extract the inner value
    if node_class == "CAST":
        return _extract_column(node["child"])

    raise ValueError(f"Cannot extract column from {node_class}/{node_type}")


def _extract_value(node: dict[str, Any]) -> ScalarValue:
    """Extract a scalar value from a constant node."""
    node_class = node.get("class", "")
    node_type = node.get("type", "")

    if node_class == "CONSTANT":
        if "literal" in node:
            return _literal_value(node["literal"])
        return _typed_value(node["value"])

    if node_class == "CAST":
        cast_type = _cast_type_name(node)
        child_value = _extract_value(node["child"])
        if cast_type in _BOOLEAN_TYPES:
            if isinstance(child_value, str):
                return child_value.lower() in ("true", "t", "1", "yes")
            return bool(child_value)
        if cast_type == "DATE":
            if isinstance(child_value, str):
                return date.fromisoformat(child_value)
            return child_value
        if cast_type in _TIMESTAMP_TYPES:
            if isinstance(child_value, str):
                return datetime.fromisoformat(child_value)
            return child_value
        return child_value

    # Provide helpful error for common mistakes
    if node_class == "COLUMN_REF":
        column_names = node.get("column_names", [])
        column_name = column_names[-1] if column_names else "unknown"
        from .condition_sql import ConditionSQLSyntaxError

        raise ConditionSQLSyntaxError(
            "Expected a value but found a column reference. "
            "Did you use double quotes for a string? "
            "Use single quotes for strings: 'value' not \"value\"",
            "",
            f'found column "{column_name}" where a value was expected',
        )

    raise ValueError(f"Cannot extract value from {node_class}/{node_type}")


def _function_args(node: dict[str, Any]) -> list[dict[str, Any]]:
    """Return a FUNCTION node's argument expressions.

    DuckDB 2.x lists them under `arguments` as `{"name", "expression"}` pairs;
    1.x lists the expressions under `children`.
    """
    if "arguments" in node:
        return [arg["expression"] for arg in node["arguments"]]
    children: list[dict[str, Any]] = node.get("children", [])
    return children


def _cast_type_name(node: dict[str, Any]) -> str:
    """Return a CAST node's upper-cased target type name.

    DuckDB 2.x keeps the name as written (`type_expr`); 1.x resolves it to a
    type id (`cast_type`).
    """
    if "type_expr" in node:
        name: str = node["type_expr"]["type_name"]
    else:
        name = node["cast_type"]["id"]
    return name.upper()


def _typed_value(value_info: dict[str, Any]) -> ScalarValue:
    """Convert a DuckDB 1.x constant `value` (a typed value)."""
    type_info = value_info.get("type", {})
    value_type = type_info.get("id", "")
    value = value_info.get("value")

    # Handle different value types
    if value_type == "NULL" or value is None or value_info.get("is_null"):
        return None
    if value_type == "BOOLEAN":
        return bool(value)
    if isinstance(value, dict) and value_type in ("HUGEINT", "UHUGEINT", "DECIMAL"):
        # 128-bit values (including wide DECIMAL coefficients) are stored as two
        # 64-bit words. For signed types, the upper word carries the sign.
        value = (int(value["upper"]) << 64) + int(value["lower"])
    if value_type in (
        "INTEGER",
        "BIGINT",
        "SMALLINT",
        "TINYINT",
        "HUGEINT",
        "UHUGEINT",
    ):
        return int(value)
    if value_type in ("FLOAT", "DOUBLE"):
        return float(value)
    if value_type == "DECIMAL":
        # DECIMAL stores value as integer with scale
        # e.g., 0.5 is stored as value=5, scale=1
        type_details = type_info.get("type_info", {})
        scale: int = type_details.get("scale", 0)
        # int / int rounds once, so this equals float() of the literal's text
        result: float = int(value) / (10**scale)
        return result
    if value_type == "VARCHAR":
        return str(value)
    if value_type == "DATE":
        if isinstance(value, str):
            return date.fromisoformat(value)
        elif isinstance(value, date):
            return value
        return None
    if value_type in (
        "TIMESTAMP",
        "TIMESTAMP_NS",
        "TIMESTAMP_MS",
        "TIMESTAMP_S",
    ):
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        elif isinstance(value, datetime):
            return value
        return None

    # Default: convert to string or None
    if value is not None:
        return str(value)
    return None


def _literal_value(literal: dict[str, Any]) -> ScalarValue:
    """Convert a DuckDB 2.x constant `literal` (a `kind` plus its source `text`)."""
    kind = literal.get("kind", "")
    text = str(literal.get("text", ""))

    if kind == "NULL_LITERAL":
        return None
    if kind == "BOOLEAN":
        return text.lower() == "true"
    if kind == "INTEGER":
        return int(text)
    if kind == "NUMERIC":
        return float(text)
    if kind == "STRING":
        return text

    from .condition_sql import ConditionSQLUnsupportedError

    raise ConditionSQLUnsupportedError(
        "Unsupported literal in filter expression", "", f"{kind} literal"
    )
