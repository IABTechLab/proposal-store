# Conformance kit

Every interface that outside companies build against has a conformance test. This kit has one check per
interface:

| Interface | Who builds it | Check |
|---|---|---|
| Execution adapter | Ad servers, OMSs, OOH and linear booking | `check_execution_adapter(adapter)` |
| Demand adapter | SSPs, DSPs, curators, buyer agents | `check_demand_adapter(adapter, config, samples=, unreachable=)` |
| Module | Anyone (pricing, brand safety, audiences, creative...) | `check_module(module_or_factory)` |
| Agent module | Agent vendors, LLM integrations | `check_agent(agent, timeout=30)` |

Each check plugs your code into an in-memory store and runs it the way the store does, then
returns a list of problems. An empty list means it conforms. Every launch adapter, module and agent
in this repository passes. The kit's own tests break each rule once to show the check catches it.

## Run it

From the command line, in this folder:

```bash
uv run proposal-store conformance                    # the store's own adapters, modules and agent
uv run proposal-store conformance module --target my_pkg.modules:BrandSafety
```

```
module     my_pkg.modules:BrandSafety   FAILED
           - on_book() changed total; a module may add to the object but not change it

conformance: 0 of 1 passed
```

It exits with 1 when anything fails, so it can gate CI.

A **target** names your code, in the form `where:name`:
- **`where`** is a module path importable from the current directory.
- **`name`:** an instance, a class or a factory. A module class or factory receives the store's storage when it takes an argument.

For a demand adapter, also pass:

| Option | What it is |
|---|---|
| `--config JSON` | The route config for your sandbox, e.g. `{"base_url": "https://sandbox.ssp.example", "token": "..."}`. |
| `--samples where:name` | Required when your adapter reads the route's own format in `receive`. A function `(proposal_ref, deal_id) -> [payload, ...]` that builds payloads the way your platform sends them back. |
| `--unreachable JSON` | A route config that can't connect, e.g. `{"base_url": "http://127.0.0.1:9"}`, to check failures are reported cleanly. |

In a test suite, call the function directly:

```python
from proposal_store.testing import check_demand_adapter

async def test_my_ssp_conforms():
    assert await check_demand_adapter(MySsp(), {"base_url": SANDBOX}, samples=my_payloads) == []
```

## What each check verifies

### Execution adapter

`check_adapter(ADAPTER)` checks a whole adapter folder: its settings (a secret must
be marked as one, and empty settings must give the sandbox), then the checks for its role. Ad servers and
OMSs get the ones below. CRMs, SSPs and OMSs get `check_record_adapter`: `record` returns references, a
retry makes no second record even after a restart, and `close` finishes an order either way. See
[ADAPTERS.md](ADAPTERS.md).

Required verbs: `source`, `book`, `status`. Optional verbs: `hold`, `traffic`, `update_targeting`. An optional verb is checked only when the adapter offers it.

- **source:** returns inventory, with unique ids.
- **book:**
  - returns one ref per line;
  - keeps the deal id the store minted;
  - returns `external_references` for reconciliation;
  - called again with the same idempotency key, returns the original refs instead of placing a second order.
- **hold:** one ref per line; a retry with the same key doesn't hold twice.
- **traffic:** returns the ad server's id for each asset; a retry with the same asset id doesn't create a second creative.
- **update_targeting:** accepts new targeting for booked lines.
- **status:** reports every booked line.
- **Errors:**
  - a failing verb raises `AdapterError`, which the store turns into a clear error instead of a crash;
  - an optional verb the adapter doesn't support raises `NotSupported`;
  - a required verb never raises `NotSupported`.

### Demand adapter

The adapter is installed as a route.

- **publish:** issuing to the route returns the route's reference for the proposal, as a non-empty string.
- **deal_booked:**
  - a booking on the route syncs its deal ids;
  - calling it again for the same booking is safe, because the store may retry after a timeout.
- **receive:**
  - what the route sends back reads as store reports (decision, creative or win/loss);
  - those reports apply to the right proposal or deal;
  - a payload the adapter can't read raises, or returns a list, but never anything else.
  - An adapter that overrides `receive` must supply samples.
- **withdraw:** withdrawing the proposal reaches the route, and a retry is safe.
- **Errors:** publishing to an unreachable route raises `AdapterError`. The store then logs `route.failed` and the issue still succeeds. Any other exception would fail the publisher's issue.

### Module

The module is installed, and one proposal goes through every hook it implements:
1. shelve a template (`template`);
2. issue it (`issue`, `price`);
3. book it (`book`);
4. send creative (`supply`);
5. push targeting again (`book` once more);
6. report delivery (`deliver`).

Rules:
- **Every hook** returns the object it was given, in the same shape, never `None`/`null`, and doesn't raise.
- **A module adds; it never changes identity.** It may not change:
  - ids, versions, the audience or the type;
  - the set or order of line items, on `template` and `issue`.
- **`price`** leaves every rate above zero.
- **`book` never changes what was committed.** That covers state, total, commitment, idempotency key, and for each line its id, deal id, amount, units, rate and cost method. Only the core commits a booking.
- **`book` is idempotent.** Run again on its own result, it changes nothing, because the store runs it again when targeting is pushed.
- **`deliver`** keeps the booking id and the same lines, and leaves `delivered_units` a whole number, zero or more.
- **`supply`** keeps the proposal, the booking and the supplied lines. Any problems it adds are strings the buyer can read.
- **Every hook the module implements** is reached by the journey.

Five hooks run up to booking. Creative and audience data arrive after booking, when none of them run, so the store adds a sixth, `supply`.

### Agent module

The agent is installed in `suggest` mode.

- **draft:**
  - for a buyer's custom request, it returns either nothing (hand the request to the team), or a template on the shelf with lines on that template;
  - the draft passes the store's own checks: floors, inventory, policy;
  - it doesn't raise, and it answers within the timeout.
- **counter:**
  - for a buyer's counter, it returns either nothing (use the core rule), or positive rates for lines on that proposal;
  - it doesn't raise, and it answers within the timeout, both when called directly and through the store.

The store keeps every agent's rates between the floor and the current rate. The check doesn't require an agent to do that itself.

## Not covered yet

- **Account adapters** (the publisher's CRM or finance record) have no check yet.
- **A store's buyer API** has no conformance check yet.
