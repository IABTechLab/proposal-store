"""Start the store in a container (Cloud Run or plain Docker): seed it, register its keys, serve.

A container's disk does not outlive the container, so each start may find an empty store. For a
staging demo this makes each start a fresh demo store with the same keys:

  1. With STORE_SEED set (a seed file, or "demo" for the demo shelf), an empty store is seeded.
     Unset, the store starts empty, as a publisher's own store should.
  2. STORE_OPERATOR_KEY and STORE_BUYER_KEY, when set, are registered as the console's operator key
     and STORE_BUYER's buyer key (default buyer_alpha). Keep them in a secret manager; the store
     keeps only their hashes. Without STORE_OPERATOR_KEY the store mints one and logs it once.
  3. The API and console serve on 0.0.0.0:$PORT (Cloud Run sets PORT; default 8400).

Every other setting is the usual PROPOSAL_STORE_* environment variable (see .env.example).
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys

from proposal_store.cli import DEMO, main
from proposal_store.config import Settings
from proposal_store.core.identity import KEY_PREFIX, hash_key
from proposal_store.seed import load_demo, load_seed
from proposal_store.store import ProposalStore


def register(store: ProposalStore, kind: str, subject: str, key: str) -> None:
    """Accept `key` as a `kind` key for `subject`, as if the store had minted it."""
    want = f"{KEY_PREFIX}{kind[0]}_"
    if not key.startswith(want) or len(key) < len(want) + 32:
        sys.exit(f"The {kind} key must start with {want} followed by at least 32 random characters.")
    digest = hash_key(key)
    if store.storage.find_key(digest):
        return
    if kind == "buyer":
        store.identity.buyer(subject)
    try:
        store.storage.put_key(
            {
                "key_hash": digest,
                "key_prefix": key[:12],
                "kind": kind,
                "subject": subject,
                "label": "deploy",
                "created_at": store.identity.clock().isoformat(),
            }
        )
    except sqlite3.IntegrityError:
        sys.exit(f"The {kind} key was revoked in this store; set a new one.")
    print(f"Registered the {kind} key {key[:12]}… for {subject}")


def prepare() -> None:
    store = ProposalStore.create(Settings.from_env())
    seed = os.environ.get("STORE_SEED", "")
    if seed and not store.book.templates(include_retired=True):
        ids = asyncio.run(
            load_demo(store, activity=False) if seed == DEMO else load_seed(store, seed, activity=False)
        )
        print(f"Seeded {len(ids)} templates from {seed}")
    if key := os.environ.get("STORE_OPERATOR_KEY"):
        register(store, "operator", "admin", key)
    if key := os.environ.get("STORE_BUYER_KEY"):
        register(store, "buyer", os.environ.get("STORE_BUYER", "buyer_alpha"), key)
    store.close()


if __name__ == "__main__":
    prepare()
    sys.exit(main(["serve", "--host", "0.0.0.0", "--port", os.environ.get("PORT", "8400")]))
