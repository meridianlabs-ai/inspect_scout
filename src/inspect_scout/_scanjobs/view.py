"""Abstract base class for scan jobs view."""

import abc
from typing import AsyncIterator, ClassVar

from .._query import Query, ScalarValue
from .._query.condition import Condition
from .._query.order_by import EngineNullOrder
from .._view._api_v2_types import ScanRow


class ScanJobsView(abc.ABC):
    """Read-only view of scan jobs for querying."""

    null_order: ClassVar[EngineNullOrder]
    """Where the backing engine sorts NULL by default."""

    @abc.abstractmethod
    async def connect(self) -> None:
        """Connect to the view (initialize resources)."""
        ...

    @abc.abstractmethod
    async def disconnect(self) -> None:
        """Disconnect from the view (cleanup resources)."""
        ...

    @abc.abstractmethod
    def select(self, query: Query | None = None) -> AsyncIterator[ScanRow]:
        """Select scan jobs matching query.

        Args:
            query: Query with where/limit/order_by criteria.

        Yields:
            ScanRow objects matching the criteria.
        """
        ...

    @abc.abstractmethod
    async def count(self, query: Query | None = None) -> int:
        """Count scan jobs matching query.

        Args:
            query: Query with where criteria (limit/order_by ignored).

        Returns:
            Number of matching scan jobs.
        """
        ...

    @abc.abstractmethod
    async def distinct(
        self, column: str, condition: Condition | None
    ) -> list[ScalarValue]:
        """Get distinct values of a column, sorted ascending.

        Args:
            column: Column to get distinct values for.
            condition: Filter condition, or None for no filter.

        Returns:
            Distinct values, sorted by column ascending.
        """
        ...

    async def __aenter__(self) -> "ScanJobsView":
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Async context manager exit."""
        await self.disconnect()
