"""Account adapter backed by the store's own database.

For publishers without a CRM link yet: the finance team records MSA status and
credit per buyer in the console. A CRM, OMS or finance-system adapter replaces
this by implementing `AccountAdapter`.
"""

from __future__ import annotations

from ..models import Buyer
from ..storage import SqliteStorage
from .base import Account, AccountAdapter

ACCOUNTS = "accounts"


class StoredAccounts(AccountAdapter):
    def __init__(self, storage: SqliteStorage) -> None:
        self.storage = storage

    def _key(self, buyer: Buyer) -> str:
        return buyer.account_ref or buyer.buyer_id

    async def account(self, buyer: Buyer) -> Account | None:
        body = self.storage.get(ACCOUNTS, self._key(buyer))
        return Account.model_validate(body) if body else None

    def set(self, key: str, account: Account) -> None:
        self.storage.put(ACCOUNTS, key, account.model_dump())

    async def charge(self, buyer: Buyer, amount: float) -> None:
        with self.storage.transaction():
            current = await self.account(buyer)
            if current is None:
                return
            current.credit_used = round(current.credit_used + amount, 2)
            self.storage.put(ACCOUNTS, self._key(buyer), current.model_dump())
