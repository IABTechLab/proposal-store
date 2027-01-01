"""What the steps that write a file share: a JSON document per order, kept in the store.

Some systems take an order as a document a person sends or uploads: a DSP's deal, a linear TV order. An
adapter for one says which lines go in and what the document looks like, and `FileAdapter` does the rest.
It runs after the order is approved and booked. The order shows a link to download the file.

A change to the order writes the file again, and a cancelled one says so. The person who sent the first
file sends the new one, so both are reported as left to do by hand.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ..errors import NotFound
from .base import (
    BookedRef,
    BookLine,
    BookRequest,
    DeliveryStatus,
    ExecutionAdapter,
    InventoryUnit,
    NotSupported,
)

FILES = "execution_files"

Write = Callable[[BookRequest, list[BookLine], str, datetime, bool], Any]


class FileAdapter(ExecutionAdapter):
    """`takes`: whether a line goes in the file. `write(request, lines, file_id, written_at, cancelled)`."""

    def __init__(
        self,
        name: str,
        label: str,
        storage: Any,
        clock: Callable[[], datetime],
        takes: Callable[[BookLine], bool],
        write: Write,
    ) -> None:
        self.name = name
        self._label = label
        self.storage = storage
        self.clock = clock
        self.takes = takes
        self.write = write

    @property
    def label(self) -> str:
        return self._label

    async def source(self) -> list[InventoryUnit]:
        return []

    async def book(self, request: BookRequest) -> list[BookedRef]:
        raise NotSupported(f"{self._label} is a file written after the order is booked")

    async def status(self, booking: Any) -> list[DeliveryStatus]:
        return []

    async def close(self, idempotency_key: str, booked: bool) -> None:
        """Nothing to finish: the file is written only once the order is approved and booked."""

    async def record(self, request: BookRequest) -> list[dict[str, str]]:
        lines = [line for line in request.lines if self.takes(line)]
        if not lines:
            return []
        saved = self.storage.get(FILES, _file_id(request))
        if saved is None:
            saved = self._save(request, lines, self.clock(), cancelled=False)
        return [{"system": self.name, "id": saved["file_id"], "role": "file", "name": saved["name"]}]

    def _save(
        self, request: BookRequest, lines: list[BookLine], written_at: datetime, cancelled: bool
    ) -> dict[str, Any]:
        file_id = _file_id(request)
        tail = re.sub(r"[^A-Za-z0-9_-]+", "-", request.proposal_id)
        body = {
            "file_id": file_id,
            "name": f"{self.name}-{tail}.json",
            "written_at": written_at.isoformat(),
            "content": self.write(request, lines, file_id, written_at, cancelled),
        }
        self.storage.put(FILES, file_id, body)
        return body

    def _again(self, request: BookRequest, cancelled: bool) -> bool:
        saved = self.storage.get(FILES, _file_id(request))
        if saved is None:
            return False
        lines = [line for line in request.lines if self.takes(line)]
        self._save(request, lines, datetime.fromisoformat(saved["written_at"]), cancelled)
        return True

    async def change(self, request: BookRequest) -> None:
        if self._again(request, cancelled=False):
            raise NotSupported("the file is written again; send the new one")

    async def cancel(self, request: BookRequest) -> None:
        if self._again(request, cancelled=True):
            raise NotSupported("the file now says cancelled; send it again")


def _file_id(request: BookRequest) -> str:
    """The same for every try at one order, and safe in a web address."""
    return "file_" + hashlib.sha256(request.idempotency_key.encode()).hexdigest()[:24]


def read_file(storage: Any, file_id: str) -> dict[str, Any]:
    body = storage.get(FILES, file_id)
    if body is None:
        raise NotFound(f"no file {file_id}")
    return body
