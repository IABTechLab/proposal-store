# Add your system to Execute

When a buyer accepts a proposal, Proposal Store books it in the seller's own systems. Each system is
an **adapter**: a folder that knows how to talk to one ad server, OMS, CRM or SSP, or writes a file for one. If you run one of
those systems, you can add it. Nothing in the core changes.


## What you write

One folder in `src/proposal_store/adapters/`:

```
adapters/my_system/
  __init__.py   what the folder exports
  connect.py    ADAPTER: its name, its settings and how to build it
  adapter.py    what it does with an order
  live.py       your API
  sandbox.py    a stand-in, so anyone can try it without an account
```

The store finds the folder by its `connect.py`. The seller then sees your system under **Settings →
Connections → + New**, connects it once, and picks it as a step in **Execute → Workflow**.

[`index_exchange/`](src/proposal_store/adapters/index_exchange/)
is a small, complete example to copy.

## Pick a role

| Role | When it runs | Write these |
|---|---|---|
| `ad_server` | Books the lines for its channels | `source`, `book`, `status` |
| `oms` | Books lines, or records every order; the seller chooses | the two rows either side |
| `crm` | Records every order | `source`, `book`, `status`, `record`, `close` |
| `ssp` | Last, once the order is approved and booked: sends each programmatic line as a deal | `source`, `book`, `status`, `record`, `close` |
| `file` | Last too: writes a file a person sends on, such as deals for a DSP or a linear TV order | A `FileAdapter` from [`files.py`](src/proposal_store/adapters/files.py) |

A `file` needs no sign-in, so it is picked in Workflow directly. [`linear_tv/`](src/proposal_store/adapters/linear_tv/) shows one.

A `crm` or `ssp` books nothing, so its `book` raises `NotSupported`, its `status` returns `[]`, and its
`source` returns `[]` after checking that sign-in works (the seller's **Test** button calls it).
Four more things make a system easier to sell through:

- `supports`: the prices, currencies, deal types and targeting it takes. The store asks every system in an
  order before it sends anything, so one that would refuse stops the order with nothing placed. Override
  `check` for what only your system knows, such as whether an ad unit exists.
- `NotYet`: raise it from `change`, or set `waiting_for` on what `book` returns, when the order is in but
  your system is not ready for the last step. The store calls `finish` again every few minutes.
- `check_deals`: how each deal stands now and what is wrong with it. It shows on the order.
- `audiences`: the publisher's own audiences, to publish in a catalog.

`hold`, `traffic`, `update_targeting`, `report`, `change` and `cancel` are optional. Without `change` and
`cancel`, the seller is told to make the change in your system by hand. Each method is described in
[`base.py`](src/proposal_store/adapters/base.py).

## Describe it in `connect.py`

```python
from ..base import ExecutionAdapter
from ..types import BuildContext, Connection, ConnectionField, ExecutionType
from .adapter import MyAdapter
from .live import LiveTransport
from .sandbox import SandboxTransport


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    token = conn.config.get("api_token")
    return MyAdapter(LiveTransport(token) if token else SandboxTransport(ctx.storage, conn.connection_id))


ADAPTER = ExecutionType(
    key="my_system",
    label="My System",
    description="A deal for each programmatic line.",
    role="ssp",
    build=_build,
    fields=[
        ConnectionField("account_id", "Account id"),
        ConnectionField("api_token", "API token", secret=True, live=True),
    ],
    live_available=True,
)
```

`gets` says in a few words which orders an `ssp` or `file` is given, such as "Programmatic deals".

The console draws the settings from `fields`:

- `secret=True`: never shown again once saved.
- `live=True`: filling it in switches from the sandbox to the real system.
- `seller_account("exchange.example")`, for an exchange, with `asi="exchange.example"` on the `ExecutionType`:
  the seller's ID in `ads.txt`. The store checks it, and puts it in each deal's supply chain.
- `choices=(("", "Off"), ("yes", "On"))`: a dropdown. The first choice is the default.

## Rules

1. **A retry never makes a second order.** Look your order up by `idempotency_key`, or a deal by its
   `deal_id`, before creating one. The store retries after a timeout, when the first try may have worked.
2. **Refuse what you can't do.** If your system can't take a price type, currency or targeting, raise
   `AdapterError` and say what to change. Never drop it quietly. Check every line before creating any.
3. **Fail with `AdapterError`**, in words a seller understands. Never include a secret.
4. **With nothing filled in, run the sandbox.** Keep its state in the store's storage. It must refuse what
   the real system refuses.
5. **A change or cancellation can arrive twice.** The second must do nothing. If the order is not there at
   all, raise `NoOrder`.

## Check it

```bash
cd proposal-store
uv run proposal-store conformance execution
uv run pytest
```

Both find your folder and check it with no test to write: that its settings are safe, that a retry is
safe, and that failures are clean. See [CONFORMANCE.md](CONFORMANCE.md). They run on your sandbox, so
also add tests of `live.py` against recorded answers from your API;
[`test_index_exchange.py`](tests/test_index_exchange.py) shows how.

## Donate it

Open a pull request with your folder, its tests and a line in [CHANGELOG.md](CHANGELOG.md). Say whether
you have run it against your real system. The terms are in [CONTRIBUTING.md](CONTRIBUTING.md).

## Or keep it in your own package

An installed package can offer an adapter without being in this repository. Import from
`proposal_store.adapters` instead of `..`, and add this to its `pyproject.toml`:

```toml
[project.entry-points."proposal_store.execution"]
my_system = "my_package.connect:ADAPTER"
```

It runs with the store's own access, so install only packages you trust. Check it with
`proposal-store conformance execution --target my_package.connect:ADAPTER`.
