# Proposal Store guide

The publisher-side store for OpenProposal. Create an
OpenProposal once, issue it to every buyer and route, and book accepted deals once,
deterministically, in the systems you already run.

> Working draft towards RC1. Every system runs as a sandbox until you connect a real one (see [Going live](#going-live)).

Commands run from the root of this repository. Buyers install nothing:
their agent works with the store at `/mcp` or `/op/v1`, with a [Buyer Passport](#buyer-passport-prove-who-is-asking-and-for-which-client).

## Run it

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run proposal-store serve --seed     # http://127.0.0.1:8400, prints an operator key on first run
```

Open the console, paste the operator key, and you have the demo shelf: 30 packages across
every channel, from a radio spot to a station domination, sold to agencies, buying agents,
advertisers, a DSP and four SSP routes, with deals open, held, booked, declined and waiting for
approval. It is two files: `examples/seed.json` (three packages) and `examples/showcase.json` (the rest). To add the showcase to a store you already have:

```bash
uv run proposal-store seed examples/showcase.json --force --db demo.db
```

```bash
uv run --group dev pytest                  # the tests: rules, spec examples, composition, holds, catalog, modules, HTTP, conformance
uv run proposal-store conformance          # check the adapters, modules and agent against their interfaces
uv run proposal-store create-key route route_pubmatic   # a key for a marketplace; buyers use a passport
uv run proposal-store backup copy.db       # copy the database, while the store runs
uv run proposal-store schema               # JSON Schemas for line items, templates, commitments, quotes
```

## How it fits together

```text
             buyers' agents, SSPs, DSPs
                         │  /op/v1: get_proposals · accept · counter · decline
┌────────────────────────▼──────────────────────────────────────────────┐
│ Distribution Engine   who is calling · who sees what · custom requests │
│ Proposal Book         templates → issued copies → append-only events  │  core
│ Execution Gateway     check · price · approve · book once · report     │
└──────────┬──────────────────────────────┬──────────────────────────────┘
           │ hooks: template · issue ·    │ adapters
           │ price · book · deliver       │
   Modules (Audiences,             Execution: GAM (v1), OMS (v2)…   Demand: Deals API (v1)…
   Creatives, Agent)               Accounts: MSA and credit
```

| Part | Where | Notes |
| :--- | :--- | :--- |
| Distribution Engine | `core/distribution.py`, `core/identity.py` | Buyer Passports for buyers, API keys for routes and your own team; issuing per buyer or route |
| OpenProposal object | `models.py`, `core/composition.py`, `core/wire.py` | Every spec §5 line-item field, `pricing[]`, composition per spec §3, full and summary representations |
| Proposal Book | `core/book.py`, `core/library.py`, `core/lifecycle.py` | Line items are records of their own; a template is a proposal not sent yet, and points to the ones it holds. Status is derived from events (`TRANSITIONS`); the event table rejects updates and deletes; custom proposals that sold can be promoted to templates |
| Execution Gateway | `core/gateway.py`, `core/pricing.py` | Floors, inventory, market policy, MSA and credit, approval gate, one booking per idempotency key |
| Execution adapters | `adapters/base.py`, one folder per system (`adapters/gam/`, `salesforce/`, `index_exchange/`...), found by `adapters/registry.py`; `adapters/connections.py`, `adapters/router.py` | `source · hold · book · record · traffic · status · report`; [ADAPTERS.md](../ADAPTERS.md) is how to add one |
| Demand adapters | `adapters/base.py`, `adapters/deals_api.py` | `publish · withdraw · deal_booked` out; `receive` brings decisions, creative and win/loss back |
| Rates | `core/rates.py`, `core/library.py` | One list price and floor per line item for each year, less the partner's or client's discount; price fixed when a proposal is issued |
| Audiences module | `modules/audiences.py` | Maps each audience to the ad server or the bidstream; matches buyer segments through a clean room |
| Creatives module | `modules/creatives.py` | Specs per format, creative policy, approval by rule, reuse of approved creative |
| Agent module | `modules/agents.py` | Rule-based, any vendor over HTTP, or Claude; drafts are checked and, by default, wait for a person |
| Module interface | `core/hooks.py` | Five hooks plus `supply`; the `AgentModule` protocol |
| Conformance kit | `testing/` | One check per interface (execution and demand adapters, modules, agents) that vendors run before shipping; see [CONFORMANCE.md](../CONFORMANCE.md) |

### OpenProposal 1.0 alignment

The store follows OpenProposal 1.0, released 16 December 2026. Records saved in the shapes
before 1.0 stay in the database as written and are read as 1.0 (`upgrade.py`), and so is API input that
still uses them, so an existing store opens as it is.

- **The object.** A line item carries every field in spec §5, with `pricing[]` as an array
  (one entry per cost method, each with a `pricing_id`) and the channel's own fields under the
  channel's name (`display.environments`, `ctv.frequency_cap`). The spec's example files load as a
  template (`tests/fixtures/spec`, checked in `tests/test_spec.py`). Derived fields in input
  (`status`, `hold`, `availability`, `agreed_rate`…) are dropped and recomputed. `channel: service`
  is work sold with the media, such as a brand lift study: its price comes out of the spend, and it
  has no deal id and is not sent to the ad server.
- **Who the record is with (§4.1.5).** Each commitment and acceptance is in `assent[]` with a
  `record_digest`: SHA-256 over the RFC 8785 form of the agreed record. The store works it out when
  the buyer commits, and a buyer can work it out from the proposal it reads. A commitment that names
  a different digest is refused.
- **Composition (§3).** A commitment can carry `selections` (options per selectable field),
  `settings` (values per settable field) and `cost_methods`, all per line. The gateway
  checks them against what the line declares and prices them: options outside `included[]`
  add `delta_cpm` to the rate, `delta_pct` (in percent) of the base rate, or `delta_flat` as
  a fee taken out of spend before units. Unset selectables take `included[]`; unset settables
  take their `default`, else the whole envelope. Geo codes nest (`US` allows `US-NY`).
  `addressable_scale` is recomputed from the chosen audiences. The spec's worked example
  (24.00 + clean_room 1.50 = 25.50) is a test.
- **Versions (§4.1.2).** To accept, a buyer names the `version` it
  read; without one it gets a 422 with `reason: version_required`. If the seller has revised the proposal since, it is refused with 409 and
  `details.reason: "stale_version"` (and the current `version`), and nothing books.
  - Every earlier version stays readable: `GET /op/v1/proposals/{id}?version=N` returns it as it stood
    when the next version replaced it, with the holds asked for on it. A version that does not exist, or
    was replaced before the store kept versions, is a 404 naming the current `version`.
- **Who it was issued to (§4.1.4).** `issued_to` is
  `{"buyer": {domain, legal_name, seats[]?}, "advertiser": {domain, legal_name, categories[]?}?}`, or
  `{"route": {"nodes": [...], "allowed_seats": [...]?}}` from the route's `nodes` (each
  `{domain, role, name?, hp?, asi?, sid?}`, seller side first; `role` is the ads.txt relationship,
  `reseller`, `manager` or `inventory_partner`) and its optional `allowed_seats`. The store's own buyer
  and route ids are never sent.
  - It is fixed when the proposal is issued. Editing the buyer or route later changes new proposals only.
  - A buyer needs a `domain` on record before anything is issued to it. An access request gives one; for
    a buyer saved without, the console's Partners page has **Add domain**.
  - The seller names the advertiser per audience when it issues (`"advertiser": "volt-motors"`), from the
    companies in the buyer's `advertiser_parties`; the console picks the first. A proposal that answers a
    request takes the one the request was for, or the buyer's only advertiser on record if the request
    does not say. A buyer of kind `advertiser` is its own.
  - A copy is agreed only once it names its advertiser (§5.5.2): a commitment on a buyer's copy that
    names none gets a 409 with `reason: advertiser_required`, and the seller issues a copy that names
    one, since `issued_to` never changes. A route's copies name no advertiser and are not refused.
  - A commitment for another advertiser gets a 409 with `reason: advertiser_mismatch`.
  - A commitment that names a `pricing_id` the line does not have gets a 422 with
    `reason: unknown_pricing_id` (§5.5.2).
- **What 1.0 drops.** `type` and `brief_ref` are gone: a buyer finds the proposal that answers its request
  in `GET /op/v1/requests` (`proposal_id`). `issued_from` is sent only with `SHARE_TEMPLATE_REF`.
- **Buying lines together (§4.1.7).** `sold_as` is
  `{mode, minimum?, unlocks[]}`. `mode: whole` (the default for new templates) means a commit or
  hold includes every core line; `separately` lets a buyer take core lines one by one. Templates
  and proposals saved before `sold_as` read as `separately`. A line named in an unlock's `add_ons`
  is an add-on: it is bought only when named, and only if that unlock's `threshold` (`spend`,
  `units`, `lines` or `all`, counted on `applies_to` or else the core lines) is met in the same
  commitment. `minimum` (`spend`, `units` or `lines`) is the floor for any commitment. Refusals are
  422 with `details.reason` `not_committable` or `below_minimum`. Under `whole` a core line can't be
  withdrawn alone, and once one core line sells out they all show `sold_out`; a line the buyer holds
  does not count as sold out to that buyer. `sold_as.price` and `unlocks[].price_entries` are refused until 1.0 settles pricing.
- **Line items (§5).** A line in a channel that defines media names
  its `medium`: audio `streaming|podcast|broadcast`, ooh `static|digital|both`, linear_tv
  `traditional|addressable`, print `newspaper|magazine`. Properties are a selectable list of the one
  §5.2.1 Property shape, `{id, name, seller_relationship, child_audience, ids[], content_languages?,
  content_categories?, location?, units?}`, each with a typed id its channel asks for (`domain` or
  `app` on web, app and CTV; `network` or `call_sign` on linear TV; `venue` on OOH; `publication` on
  print). Both are checked when a template is written; templates saved earlier still load.
- **Quote first.** `POST /op/v1/proposals/{id}/quote` prices a composition and reserves
  nothing; accepting the same choices books exactly that.
- **On the wire after booking.** Each committed line shows its `commitment`, what the buyer picked
  (`selected`, `value`), `flight.value`, `pricing[].agreed_rate` and `external_references`. A line
  whose shared inventory is used up shows `sold_out` while the rest stays live.
- **Holds (§5.1.3).** Where a line declares `hold_terms.available`, a buyer can hold the
  units a composition needs. The gateway grants it by rule if the shared pool has room, for
  `hold_terms.duration` (ISO-8601: P7D, P2W, PT48H), never past the offer window. A live hold
  reserves its units against every other copy; it reads `expired` once the time passes,
  `released` when either side lets it go (declining or withdrawing releases it too) and
  `converted` when the holder accepts, whose booking then takes the units over.
  `hold_scope: proposal` means the whole proposal is held or nothing is. The same request again never
  starts a second hold: it extends the first where `hold_terms.extendable` says so, up to `max_total`
  from the first grant, and otherwise returns it as it stands. A different composition on the same lines
  replaces the hold if there is room, and leaves it alone if there is not.
- **No holds on routes (§5.1.3).** A proposal issued to a route carries no holds; a hold request gets
  409 `reason: not_offered`.
- **Exclusivity (§5.5.8).** Once a booking picks an exclusivity term, the advertisers it excludes are
  refused on the same inventory and dates with 409 `reason: "exclusivity_conflict"`, or
  `category_unknown` when a category is exclusive and theirs is not known. A term is also refused when
  someone it excludes is already booked. `separation` does not narrow this, because the ad servers are
  not told it (`core/exclusivity.py`).
- **Requestable fields (§3).** Besides rates, a counter can ask for a higher
  `guarantee.metrics[].level` or a later `creative_delivery.due` (the counter's `metrics` and
  `materials_due`). A seller-only `requestable_limits` block
  on the line says how far the seller will go: asks inside it are agreed by rule, asks beyond it
  are countered at the limit, and with no limit the declared value stands. Earlier materials
  dates and lower metrics are always fine. The limits never leave the store.
- **Per-line status (§5.1).** A line's status is its own: the seller can withdraw one line and
  the rest stay live; after a partial booking the lines left out read `withdrawn`; lines waiting
  for approval read `under_review`; a line whose quoted prices have all lapsed reads `expired`.
- **Catalogs (§2.2).** A field with many options names the collection they come from:
  `available_from: {catalog: "harborstreet-media/audiences", version: 2, count: 10}`. The store
  publishes each collection in numbered versions that never change; saving an entry publishes the
  next one, and a line stays on the version it names until you edit it. A template only shelves when
  the collection and version exist. A buyer searches the collection its offer names at
  `GET /op/v1/proposals/{id}/catalog?line_item_id=&field=&q=` and picks entries by id.
  `POST /op/v1/proposals/{id}/select` writes the picks out in full, with their prices, in a new
  version of the proposal, and records them in `selected`. An accept whose picks are not written
  out is refused with 409 `record_mismatch`, so a buyer always agrees to a record it has read. Each
  pick carries `source: {catalog, version}`, so the agreed record says where
  each came from and needs no lookup. The console shows each line's collection, version and entry
  count, and opens the entries; its Catalogs page adds a catalog from a CSV or JSON file, and a
  line item's page chooses it. An entry can be for some buyers only (`buyers`) or have its own price for one
  (`buyer_pricing`); buyers never see either key. `catalog_ref` from before 1.0 is replaced by its value when read.
- **What the buyer supplies (§5.3, §5.4).** After accepting, `POST /op/v1/proposals/{id}/supply`
  takes `assets[]` per booked line (checked against the formats bought, https when the line says
  `secure_required`, flagged `late` after `creative_delivery.due`; an approved asset cannot be replaced)
  and `buyer_supplied` segments and suppression lists where the line allows them. The seller
  approves or rejects each asset; approved creative on a booked deal goes to the ad server
  through the execution adapter's `traffic` verb (the GAM adapter creates creatives and
  associates them with the line items). A trafficking failure keeps the approval and logs it.

### Launch modules

`PROPOSAL_STORE_MODULES` (default `audiences,creatives`) picks which run; the core needs none.

- **Audiences.** The publisher maps each audience it sells to where it activates: `ad_server`
  (a segment the ad server targets on the line item) or `bidstream` (a segment id carried on
  the deal for SSPs). The map lives in `/admin/v1/audiences` or on the option itself as
  `activation: {route, ref}`, for example in a catalog entry. At the `book` hook each booked
  line gets activations for the audiences the buyer chose; unmapped ones are flagged, and
  `POST /admin/v1/bookings/{id}/retarget` pushes targeting again once they are mapped. Buyer
  segments and suppression lists are only taken on lines bought with `clean_room` or
  `id_partner` activation; the clean room connector (a sandbox for LiveRamp, Habu, InfoSum and
  UID2 is included) matches them, and the matched audiences are targeted or excluded in the
  ad server straight away.
- **Creatives.** Each asset's attributes (mime type, size, duration, weight, VAST version) are
  checked against the spec for its format: the line's `specs`, then the publisher's overrides
  (`/admin/v1/creatives/specs`), then built-in defaults. The property's `ad_policy` (§5.2.1)
  blocks categories; `ext.creative_policy` can also block landing domains. Passing creative from buyers the publisher trusts
  (`/admin/v1/creatives/rules`) is approved by rule; so is an asset sent again by id whose
  earlier copy was approved with the same content, so a buyer submits creative once.
- **The `supply` hook.** Five hooks run up to booking; creative and audience data arrive after
  booking, so modules get a sixth to check, enrich or approve them. Ad server targeting can be
  updated through a new optional adapter verb, `update_targeting`.

### Custom requests

A buyer that finds nothing on the shelf sends a brief in plain words, and gets a proposal made for it alone.

| Who | Can | Buyer API | Admin API |
| :--- | :--- | :--- | :--- |
| Buyer | send a brief; answer, or ask for a change; walk away | `POST /requests`, `…/reply`, `…/withdraw` | |
| Seller | ask a question; send a proposal or its next version; turn it down | | `…/ask`, `…/send`, `…/close` |

- `GET /op/v1/requests` has the conversation (`messages`, with `agent` on what the seller's agent wrote) and
  whose turn it is (`waiting_on`). Buyers are not notified, so an agent checks it. Accepting is done on the
  proposal, like any other.
- **Line items come from anywhere in the book**, by id, and share its stock. `GET /admin/v1/requests/{id}/lines`
  lists them at the buyer's own rate. `rate` sets another one for this buyer, never below the floor, and
  `audiences` says which ones it may pick from.
- **Sold whole** by default (`sold_as`). The proposal is on no shelf, and no other buyer sees it.
- **Nothing haggles.** A counter on a custom proposal joins the conversation, and the seller answers with the
  next version. The proposal's `negotiation_history` keeps what was asked between versions.
- **No price without a client.** If the brief names no client and the buyer has more than one, sending is
  refused (`client_required`). An agent asks which client first. A Buyer Passport on the reply names it; with
  a key, `client` does.

### Agent module

`PROPOSAL_STORE_AGENT` installs one; empty (the default) runs the store with no agent, and the
team answers every custom request. Tech Lab specifies no agent logic, so three are included:

| `AGENT` | What drafts | Needs |
| :--- | :--- | :--- |
| `rules` | Asks for a budget and channels if the brief has neither, then offers up to three templates that fit them, the flight and the category; leaves a change to a person; concedes on counters in steps (half the gap, then the floor on the last round) | nothing |
| `http` | Any vendor's endpoint: it receives `{kind: "draft", request, templates}` or `{kind: "counter", proposal, counter}` and returns the same JSON a Python agent does. `request.messages` is the conversation, and it is called again on each reply | `AGENT_URL`, `AGENT_TOKEN` |
| `claude` | Claude (`AGENT_MODEL`, default `claude-opus-5-5`), one structured-output call per request or counter, with server-side refusal fallbacks | `pip install 'iab-proposal-store[claude]'` and Anthropic credentials |

Or pass your own: `ProposalStore.create(settings, agent=MyAgent())`, any object with
`draft(request, templates)` and `counter(proposal, counter)`. `draft` returns one of:

```json
{"ask": "Which cities?"}
{"template_id": "tpl_1", "line_item_ids": ["ctv"], "rates": {"ctv": 31}, "rationale": "Fits the budget."}
{"options": [{"name": "March", "line_item_ids": ["ctv", "radio"]}, {"name": "April", "line_item_ids": ["ctv"]}]}
```

A question goes to the buyer at once, up to `AGENT_QUESTIONS` of them (3) per request. Put the option you
recommend first. Without a `template_id`, `line_item_ids` can come from anywhere on the shelf.

What the core guarantees whichever agent runs:

- **Never in the request path.** A buyer's request is saved and answered at once; the agent
  drafts afterwards. A counter waits for the agent at most `AGENT_TIMEOUT` seconds.
- **Every draft is checked first.** The gateway runs the same checks as issuing (inventory,
  floors, market policy, category) without issuing anything, and stores the result on the
  request as `suggestion`: template, lines, rates, the agent's rationale and any problems. Its other
  options are in `alternatives`. If the one it recommends can't be sent and another can, that one is
  suggested.
- **A person decides by default.** With `AGENT_MODE=suggest` the team sees the draft in the
  console (Requests), already filled in, and issues or edits it
  (`POST /admin/v1/requests/{id}/issue-suggestion` issues it as it stands). With
  `AGENT_MODE=issue` a draft that passes every check goes straight to the buyer, and with `off` a person
  answers everything. **Settings → Modules** changes it, and wins over `.env`.
- **Counters stay within floors.** An agent's counter rate is held between the floor and the
  current rate; its rationale is recorded on the `proposal.revised` event.
  No answer takes more off the sent price than the limit on the rate card (10% to start), whoever gives
  it, and the buyer is not told. `MAX_COUNTER_ROUNDS` can also limit how many counters a buyer may send.
- **Failure falls back.** An agent that errors, times out or answers in the wrong shape is
  logged (`request.agent_failed`, `agent.failed`); the request stays with the team and the
  counter is answered by the core rule. A draft that comes back after something else was said is
  dropped.

### Rules the core enforces

- **Price is the rate card less one discount.** The rate card has a list price and a floor per line item
  for each year; a year without its own uses the last one set. A line is priced for the year it starts to
  run. A buyer or marketplace has one `discount`, a percent off everything, and a buyer can have another
  for a client (`client_discounts`). No discount goes under the floor. A price for one deal is set in a
  custom proposal.
- **One template, many copies.** Each issued proposal has its own opaque `proposal_id`.
  Template ids, inventory refs, capacity and floors never leave the store
  (`core/wire.py`), so buyers cannot compare copies.
- **Line items are shared; sent proposals are copies.** A template holds line items by id, and several
  templates can hold the same one. Changing a line item, or its price in the rate card, never changes a
  proposal that was sent. The proposal shows `changed` until someone sends the update
  (`POST /admin/v1/proposals/{id}/update`, direct buyers' open copies only), which makes its next version.
- **Shared inventory.** Every copy of a line item draws from one pool, whichever template sent it; a booking re-checks
  what is left inside the write lock. A line with `capacity_pool` (another line item's id, seller-only)
  draws from that line's pool instead, so two line items selling the same ad-server inventory
  cannot oversell it.

### What routes send back

A demand route reports to `POST /op/v1/routes/reports` with its route key. Its adapter's
`receive` verb reads the route's own callback format; the default takes
`{"reports": [...]}`, each one of:

| `type` | Fields | What the store does |
| :--- | :--- | :--- |
| `decision` | `proposal_ref` (the route's reference or the proposal id), `decision`: `accepted` or `declined`, `reason?`, `commitment` (when accepted) | Declines, or accepts and books, through the gateway's normal checks |
| `creative` | `proposal_ref`, `supply: {lines: {...}}` | The same as the buyer's `/supply` |
| `win_loss` | `deal_id`, `period_start`, `period_end`, `bids`, `wins`, `bid_requests?`, `impressions?`, `spend?`, `currency?`, `loss_reasons: {reason: count}` | Kept per deal and period; resending a period replaces it |

Each report is applied on its own, and the answer lists the result of every one, so one bad
report never blocks the rest. A route can only act on proposals published to it and report on
deals it carries. Win/loss is seller-only: it shows per line in the admin proposal view
(`win_loss`: totals, win rate, loss reasons by count) and on the console's Report step, never on
the wire.

### Selling custom work again

A custom proposal that sold well can become a template:
`POST /admin/v1/proposals/{id}/promote`, or **Sell it again** on the proposal in the console.
`GET /admin/v1/promotion-candidates` (the Proposals page's "Custom work that sold") lists custom
proposals that booked, biggest first.

- The template takes the lines as sold, or the ones you choose, with the **negotiated rate as
  its list rate** (`pricing: "shelf"` keeps the issued list rate). Name, description and dates
  can be changed; dates that have passed must be.
- Floors carry over. The buyer, the negotiation, that flight's materials dates and every derived
  field stay behind, and withdrawn lines are left out.
- Each promoted line sells from its **source line's inventory pool**, so the original and the
  promoted template share what is left.
- The records point at each other (`source_proposal_id` on the template, `promoted_to` on the
  proposal, both seller-only), and the event log has `template.promoted` with what the deal
  booked for and `proposal.promoted`.
- **Exactly once.** The same `idempotency_key` returns the original booking. A failed
  adapter call fails the booking, not the store; the buyer retries with a new key.
- **Agents never commit.** A counter is answered by rule (never below the floor, never above
  the current rate). An Agent module may propose rates and drafts; the gateway still checks them,
  and only the core books.
- **People approve money.** Templates can require approval; so can any booking at or above
  `approval_threshold`.

### Booking through an OMS (OpenDirect)

`PROPOSAL_STORE_EXECUTION=opendirect` books through an order management system that speaks IAB
Tech Lab **OpenDirect 2.1**, instead of straight into GAM, so proposals follow the publisher's
existing order workflow. Each booking becomes:

- an **Account** for the buyer and advertiser, found or created;
- an **Order** for the commitment, with its dates, budget and currency;
- one **Line** per proposal line, on the OMS **Product** named by the line's inventory ref. The
  line carries the store's deal id as its PMP deal and is then booked;
- for creative, a **Creative** per asset with an **Assignment** to its line.

A hold reserves the lines (OpenDirect's `Reserved` state). OpenDirect has no external order id, so
the commitment's idempotency key and the deal ids ride in each object's `ext.openproposal`, and a
retried booking finds the first order. CPCV has no OpenDirect rate type, so a CPCV line is refused
before anything is created.

Each booking records the system it went to by name (`booked_in`), and the console's **Booked in** panel
shows it with the order and line ids there. The buyer sees it in the deal's status. An adapter names
itself with `label` ("Google Ad Manager", "OpenDirect OMS", "(sandbox)" when it runs on one), so a new
adapter shows up by its own name with no other change; `PROPOSAL_STORE_EXECUTION_LABEL` overrides it.

The sandbox OMS (`SandboxOpenDirectTransport`) keeps its orders in the store's database. Its
products carry the same inventory ids as the sandbox GAM, so the demo works on either:
set `PROPOSAL_STORE_EXECUTION=opendirect` in `.env`, then `./run.sh --reset`.

### Workflow: what happens after a buyer accepts

The console's **Execute → Workflow** page lists the steps an order goes through, in the seller's order:

- **An approval** waits for a person, on every order or on orders from an amount up. The name on it is a
  label: anyone with an operator key can approve. With a time limit, an order nobody answers in time is
  rejected and the buyer is told why.
- **An ad server or OMS** books the lines for its channels.
- **A CRM** (or an OMS, if the seller prefers) records every order. It can come before an approval, so
  sales sees the order while it waits.
- **An SSP** is sent each programmatic line as a deal. It always comes last, once the order is approved
  and booked.
- **A file** is written for a person to send on: deals for a DSP, or a linear TV order. It comes last too.

Approvals always come before anything that books. An order keeps the steps it started with, so a change
applies to the next one. **Execute → Approvals** lists orders waiting for a person, and orders a system
refused, with **Retry** and **Cancel order**, and problems buyers report. The API is `GET` and `PUT /admin/v1/workflow`.

**All or nothing.** Before anything is sent, every system in the order is asked whether it can take its
part. If one fails later all the same, the order's inventory stays reserved, **Retry** books only what is
missing, and **Cancel order** undoes it in every system. When Google has no forecast yet for new
inventory, the order is booked and the store approves it once Google can.

**An order can change after it is booked.** A buyer asks (`POST /op/v1/proposals/{id}/changes`, or the
`change_order` tool) and the seller approves on **Execute → Approvals**; moving dates by up to three days
needs no approval if the order needed none. The seller can also ask, from the order's page: dates, units,
rate, or cancelling it, but never so that the buyer pays more. Nothing changes until the buyer agrees
(`POST /op/v1/proposals/{id}/changes/{change_id}`, or the `answer_change` tool). Only free units for a makegood apply at once. An agreed
change goes to every system that has the order. One that can't take it is listed for a person to do by
hand. An agreed change is the proposal's next version (spec §4.1.2), and earlier versions stay as they were
agreed (`GET /op/v1/proposals/{id}?version=1`). Free units carry only the seller's
assent. A cancelled order makes no version, and still owes what delivered. The booking a buyer reads lists the changes it may ask
for as `allowed`, and a buyer reports a problem with `POST /op/v1/proposals/{id}/problems`, or the
`report_problem` tool.

Each system is a connection, set up once on **Settings → Connections** (top right of the console).
Workflow offers the ones that are set up:

- **A connection** names one system: its type (Google Ad Manager, FreeWheel, Operative or an
  OpenDirect OMS), the
  channels it books, and that type's settings. One connection can be the **default**, for every
  channel no other claims. Connections live in the store's database, so adding or changing one
  needs no restart and no code.
- **Each booked line goes to its connection**: the one its template line is pinned to (a template
  built from a system's inventory pins its lines to it), else the one that books its channel, else
  the default. With no connection set up, every line goes to the system `.env` names
  (`PROPOSAL_STORE_EXECUTION`), as before.
- **Everything after follows the line**: creative, targeting and delivery go back to the system
  that booked it. The **Booked in** panel shows each system with its order and line ids, and the
  buyer's status shows which system each deal line went to.
- **Each system books under its own idempotency key** (`<key>:<connection_id>`). If one system
  fails after another booked, the booking fails with both named, and **Retry booking**
  (`POST /admin/v1/bookings/{id}/retry`) books only what is missing.
- **Secrets stay in the store**: the API and console never send a saved secret back, and a
  connection with no credentials runs in its type's sandbox. **Test** reads the system's inventory
  without booking anything. A connection that has booked can be turned off but not removed, so its
  bookings keep reaching it.

The types differ:

| Type | A booking becomes | Creative |
|---|---|---|
| Google Ad Manager | An order, a line item per line, and a programmatic deal | Trafficked to the line item |
| FreeWheel | A Streaming Hub programmatic deal per line, keyed by the store's deal id; direct IO lines are refused | Comes through the buyer's DSP |
| Operative | A sales order with a line item per line, then Booked (or Reserved, for a hold) | Trafficked in the ad servers Operative feeds |
| OpenDirect OMS | An OpenDirect order with a line per line | Creative and assignment per line |
| Salesforce | An opportunity, moved to closed won or closed lost. Its account is matched by the client's domain, then name; its Lead Source is `Direct` or the marketplace's name | Not handled |
| Index Exchange | A deal per programmatic line, for the DSP seat on the buyer's account; CPM in USD only | Comes through the buyer's DSP |
| Google private auctions, Magnite (ClearLine), PubMatic, IAB Deals API | A deal per programmatic line | Comes through the buyer's DSP |
| Deal file for a DSP | A file of the order's deals, in the shape chosen: any DSP, The Trade Desk, DV360, Amazon DSP or Xandr. No DSP has confirmed these shapes | Not handled |
| Linear TV order | A file with a spot order for the linear TV lines | Not handled |

The API is `GET /admin/v1/connections` (connections, the types on offer, and the `.env` fallback),
`PUT` and `DELETE /admin/v1/connections/{id}`, and `POST /admin/v1/connections/{id}/test`.

**Adding a system** is one folder under `adapters/`, found automatically; an installed package can offer
one too. [ADAPTERS.md](../ADAPTERS.md) is the guide. `tests/test_mappings.py` checks each `mapping.py`
on fixed inputs, so a vendor API change shows up there first.

### Agent Registry: add buyers from the registry, or by hand

**Distribute → Discover** lists the buyers in the IAB Tech Lab
[Agent Registry](https://registry.iabtechlab.ai) beside the marketplaces the store can reach. The
registry holds the agents companies run, with each company's verified domain, legal name and GPP id.
The store only reads it.

- **Add** makes a registry entry a buyer, at standard rates, and links the two. It can connect at once.
- **Connect** adds a marketplace. A demand adapter names the ones it reaches in `marketplaces`; one
  with no address runs as a test version.
- **Partners** is everyone added: access and rates are set in the row, and a row opens the rest
  (what it sees, requests, contract, credit, DSP seats, keys). **+ New** adds a buyer or marketplace
  that isn't listed.
- **Prices seen**, on a partner, and **Seen by**, on a proposal, say who was shown which price, for which
  client and when. The store notes every price a buyer's passport opens. Looks at the same rates within five
  minutes count once.
- **Price**, on a proposal, says when a buyer sees it. **Open** shows it at once. **Unlock with dates and
  budget** shows it when a buyer whose client has confirmed it says when it wants to run and what it plans to
  spend. **Ask me** puts the question in Requests, and you choose **Show price** or **Turn down**. Until then the
  buyer can read the proposal, but can't quote, hold or buy it. The setting covers copies already sent and
  marketplace listings, which are listed again without a price. A price a client has seen stays open to it, and a
  proposal made for one buyer always shows that buyer its price. On the wire this is `ext.price_access`, an
  addition to OpenProposal 1.0, which has no field for it.
- With **Unlock**, only the lines that can run on the buyer's dates show their price, and only if the budget
  covers their smallest buy. A proposal sold as one package shows every price or none. **Show price**, in
  Requests, shows every line.
- **Price unlocks**, on a buyer's page, is how many proposals' prices it can unlock in any 30 days: 10 unless
  you change it. A proposal counts once for all the buyer's clients, and **Open** ones and prices you show
  aren't counted. Past the limit, **Unlock** works as **Ask me** does. A buyer can still make up its dates and
  budget; the limit is what stops it collecting every price.
- **Allowing a buyer** opens its page first, so you choose what it sees. Allowing it sends nothing by
  itself.
  - **Proposals I pick** sends the ones you tick and takes back the ones you untick. One the buyer is
    negotiating, holding or booking stays. A buyer with several clients is picked for client by client.
  - **Everything on sale** also sends each new proposal as soon as you save it, once. One the buyer
    declined, or that you took back, isn't sent again.
  - **Requests** says whether it may ask for a proposal of its own (`requests_off` when it may not).
- **A buyer on a marketplace** can come to the store for its own rate. Its agent reads the listing's
  `proposal_id` at the store (`GET /op/v1/proposals/{id}`, or `get_proposal` over MCP) with its Buyer
  Passport, and gets a copy of its own to accept. The marketplace takes no part in that and isn't told; a
  deal on it is sent to the marketplace, with the agreed price. A company the store doesn't know shows up
  in Partners as **Wants access**, and a blocked one gets nothing. **Price: On request** lists without
  prices, and **Buyers: Passport only** stops the marketplace from agreeing a deal itself. Both need
  Buyer Passport on. To try it, run `python -m proposal_store.testing.marketplace` and give a marketplace
  the address `http://localhost:8700`.
- **A marketplace's page** sets its rates and what it **Lists**. A marketplace can't take an update, so
  a listing that has changed since has an **Update** button, which takes it off and lists it again as it
  is now. Changing the rates doesn't change what is already listed until you do. If the marketplace
  doesn't take a listing, it isn't shown as listed and the page says why.
- **Not checked** marks a company that asked for access without a passport and isn't linked to the
  registry: its name and domain are only what somebody typed.
- **Find it**, on a buyer added by hand or asking for access, links it to its registry entry.
- **Evidence:** a linked buyer keeps what the registry said and when (`Buyer.registry`):
  - the entry's id, name, legal name and domain;
  - whether the domain is verified, and the GPP id;
  - certifications;
  - which access read it.

  Clients can't write this field; saving the buyer keeps it.
- **Check again** reads the entry again and says what changed. If the entry is gone, the buyer keeps
  the last details, marked not found. A check never changes a buyer's access by itself.
- **Signing keys:** the registry has none, so a buyer's signing key still comes from the buyer.
- A link is for your information. It does not prove who sent a request; a Buyer Passport does (below).

**How the store reaches the registry** (Settings → **Registry**, or `.env`; what is saved in
the console wins):

| Access | Setup | Reads | Notes |
|---|---|---|---|
| `off` (default) | none | nothing | Add buyers by hand only. |
| `sandbox` | none | a made-up list in `registry.py` | For demos and tests; no network. The demo `.env` uses it. |
| `temporary` | none | `GET /api/v1/agents` | The registry's anonymous flow (`/auth.md`): `POST /agent/identity`, then `POST /oauth2/token` for a 60-minute read-only token. The store reuses the token until it nearly expires, because new anonymous tokens are rate-limited. |
| `permanent` | a Tools Portal token | `GET /api/agents` | The registry's full read API. If the registry refuses the token, the store can fall back to temporary access. The token is kept in the store (or `PROPOSAL_STORE_REGISTRY_TOKEN`) and never sent back to the console. |

Behaviour in every mode:

- The store reads the whole list (up to 500 entries; the registry has no paging), keeps it for
  ten minutes, and filters it itself. A partial domain never counts as a match.
- It sends a `User-Agent`; the registry's network refuses clients that send none.
- An outage or rate limit is a clear error in the console, never a crash.
- Registry text (names, descriptions) is the listing company's own words: the store keeps it as
  data, trims descriptions, and never acts on it.

API: `GET|PUT /admin/v1/registry`, `POST /admin/v1/registry/test`,
`GET /admin/v1/registry/agents?q=&side=buyer|all`, `GET /admin/v1/registry/agents/{agent_id}`
(the entry and a suggested buyer), and `POST|DELETE /admin/v1/buyers/{buyer_id}/registry` and
`POST /admin/v1/buyers/{buyer_id}/registry/recheck`.

### Buyer Passport: prove who is asking, and for which client

A [Buyer Passport](https://github.com/IABTechLab/buyer-passport) (1.0 working draft) is the only way a
buyer signs in, so no buyer can connect until you turn it on. Buyers have no API key: a key would prove
the company and not the client. The passport is a proof signed by the registry, sent with a request the agent signs itself. It
says which company the agent works for, which client it is buying for, and whether that client has
confirmed it. SSP routes and your own team still use API keys. A key made for a buyer in an earlier version
no longer works.

To turn it on, set both:

```bash
PROPOSAL_STORE_PASSPORT_ISSUER=https://registry.example   # the registry whose proofs you trust
PROPOSAL_STORE_PASSPORT_URL=https://store.example         # the address buyers call this store at
```

The store runs every check in § 7.2 of the specification, in order, and refuses with the reason it
names (`proof_expired`, `replayed`, `client_mismatch` and so on). A request with a bad passport is
refused even if it also carries a good route key.

| The proof says | The buyer sees | It can quote, hold, counter and accept |
| :--- | :--- | :--- |
| `company_verified`: a real company, no client named | products without prices | no |
| `agency_declared`: the buyer says it acts for the client | the template's list rates, never what was agreed for the client | no |
| `client_confirmed`: the client confirmed the buyer, by email or from its own proven domain | the proposal as issued | yes |
| `own_brand`: the client itself | the proposal as issued | yes |

- **You choose what each one unlocks.** The table shows the defaults. **Settings, Buyer Passport** changes
  them, with email and domain confirmation set apart: a cautious publisher can show list prices until the
  client has proved its domain. A brand buying for itself always sees its own prices.
- **Clients are kept apart.** A passport for one client shows only that client's proposals and
  requests, and any proposal issued to the buyer with no advertiser named.
- **Scope is checked line by line.** A line outside the channels, countries, brands or dates the client
  confirmed is shown without prices and can't be bought. If a line doesn't say which country it runs
  in, a confirmation limited by country doesn't cover it. Proposals name a company and not a brand, so
  a confirmation limited to brands covers only a brand with that company's own domain.
- **You still decide who buys.** The company has to be allowed in **Partners**, matched by its
  domain. A company you don't know asks for access by connecting: it appears in **Partners** as
  **Wants access** with its passport, and is refused (`access_pending`) until you allow it. It needs
  no key. Discounts, credit and contracts work as they do today.
- **Accepting needs the client on record.** Add the client's domain to the buyer's advertisers, as
  for any proposal.
- **MCP** takes a passport too. Each message to `/mcp` is signed, and tools get the same limits.
- The store keeps the registry's keys and its list of cancelled proofs, at most an hour old, and asks
  again at most once a minute. If the registry is down it goes on with the copy it has. Before an agent's
  order is booked the list must be under five minutes old; if the registry can't be reached, the order
  waits (`registry_unavailable`) unless you choose otherwise in **Settings, Buyer Passport**.
- `POST …/accept` with a passport logs `passport.accepted`: the level, the client and the proof's id.
- **The signed yes stays with the order.** The store keeps the message the buyer signed to accept, and
  the order shows who signed, for which client, and whether the message still matches its signature.
  The message holds the buyer's passport, so the store never sends it out: no API returns it. Later
  changes to an order are logged (`passport.changed`), but their messages aren't kept.

**People signing in from Claude or ChatGPT.** A person has no key, so the store checks their work email
itself. It is off until you set `PASSPORT_SIGN_IN=true`, your `SELLER_DOMAIN` and a mail server, and
register this store at `/passport-seller` in the Agent Registry. It asks for the public key shown in
**Settings, Buyer Passport**, and gives you a code to sign there.

1. The person adds `https://store.example/mcp` to their assistant, which opens this store's sign-in page.
2. They type their work email, then the code sent to it, then their client's website.
3. The store asks the registry for a proof for that person and client. The assistant gets only this store's
   own token, good for an hour and renewed for up to 30 days. It never sees the code or the proof.
4. The assistant can look, ask and negotiate. Accepting, changing or cancelling an order gives it a link
   instead (`needs_approval`).
5. Someone the agency has named as an approver opens the link, signs in with a code from the last 24 hours,
   and approves that exact version. They get a copy by email, and the order shows who approved it.

`/sign-in` shows a person which assistants are connected, and lets them switch client, disconnect or sign
out. Codes are limited to 5 an hour for one address and 30 for one source. Behind a proxy, start uvicorn so
that it trusts the proxy's forwarded address (`FORWARDED_ALLOW_IPS`), or every buyer counts as one source.
The code is in `core/signin.py` and `api/signin.py`.

**Try it on your own computer.** `./run-passport.sh` starts a separate demo store on port 8401 and a
test sign-in on port 8600. Open `http://localhost:8600`, pick one of four made-up companies, one for
each proof level, and add the `.mcp.json` entry the script prints to connect Claude Code. Pick another
company to see what the store shows it instead. (Claude Code's own sign-in button doesn't work here in
the desktop app: it opens only `https` pages.)
Accepting a deal gives you a link, and nothing is booked until a person approves it there. The sign-in
is a stand-in, not the real registry, and not part of the specification: it asks for no password and
holds the buyer's key itself. It answers only on this computer; never put it on a server.

`proposal_store.testing.passport` has a stand-in registry and agent for tests.

### ads.txt and sellers.json: show you may sell it

Publishers already keep these files, so the store reads them and asks for nothing new (spec §4.1.4, §5.2.1).
**Settings → ads.txt** shows what they say. Add your seller ID to a marketplace (**Partners**) or to a system
(**Connections**: Google, Magnite, PubMatic, Index Exchange, FreeWheel) first.

| Checked | Against |
| :--- | :--- |
| Your account at a marketplace or exchange | Its `sellers.json` lists the ID, with your domain |
| A website you sell through that account | The site's `ads.txt` lists the account, as `DIRECT` unless you resell it |
| A website on another domain than yours | Its `ads.txt` names you: `OWNERDOMAIN`, or `MANAGERDOMAIN` when you don't own it |

- **yes** is a match. **no** means a file was read and leaves your account out. Anything else is **unknown**.
- Only a **no** stops a proposal from being listed on a marketplace. A direct buyer's proposal is never stopped.
- Files are read when a proposal is listed and when the page is opened, and kept for a day. A file that
  couldn't be read is tried again after 15 minutes. Nothing is checked on a schedule.
- The store asks only for these two paths, over https, never at a private address. It follows a redirect to
  another site once. `news.example.com` uses `example.com/ads.txt` when it has none of its own.
- Not checked: websites past the first 200, apps (`app-ads.txt` needs the developer's domain from the app store), and every company after
  the first on a longer route.

**The supply chain.** With your seller ID set, each programmatic deal carries the OpenRTB `SupplyChain` object
its bid requests have to agree with: `schain` on the buyer's booking, and `ext.schain` on the deal sent to a
marketplace, since the Deals API has no field for it. `complete` is 0 when you resell the site, its owner isn't
known, or a company on the route has no account on record. The exchange writes the chain in each real bid
request, so a buyer still has to check it there.

### Reports: delivery across every booking

Delivery reports are in the API only; the console page is planned for a later version. A report has every
booked line: the proposal, template and buyer, the ad server with its order and line ids, the flight,
booked vs delivered, pacing, clicks and revenue.

- **Refresh** (`POST /admin/v1/reports/refresh`) asks every ad server for its latest
  numbers: delivery status for every booking, and each system's daily report, one report per
  system. The store keeps the last report, so a report reads without calling the ad servers. One
  system failing is shown, and the others still refresh.
- **GAM** reports through its ReportService: impressions, clicks and revenue per line item per day,
  filtered to the store's own orders (never the whole network), within GAM's three-year window.
- **Systems without a daily report** (FreeWheel, Operative and OpenDirect sandboxes so far) show the
  delivered units their status gives; clicks show as unknown, and revenue is estimated from the
  agreed rate and marked ≈.
- **Pacing** compares delivery with an even spread across the flight: not started, on pace (90–110%),
  behind, ahead, then completed or under-delivered after the flight.
- **GAM order names** carry the template, the buyer and the proposal id
  (`OpenProposal · Markets & Money · Agency Alpha · prop_…`), so ad ops can tell them apart in GAM.

The API is `GET /admin/v1/reports` (filters `template_id`, `buyer_id`, `connection_id`, `date_from`,
`date_to`), `GET /admin/v1/reports.csv`, `POST /admin/v1/reports/refresh` and
`GET /admin/v1/reports/{booking_id}/daily`. An execution adapter offers daily numbers through the
optional `report(bookings, start, end)` verb.

## Extending it

```python
from proposal_store import ProposalStore, Settings, Module
from proposal_store.adapters import DealsApiAdapter, ExecutionAdapter

class MyOms(ExecutionAdapter):
    name = "my_oms"
    async def source(self): ...
    async def book(self, request): ...      # must be idempotent on request.idempotency_key
    async def status(self, booking): ...

class BrandSafety(Module):
    name = "brand_safety"
    def on_issue(self, proposal, ctx):
        return proposal.model_copy(update={"not_suitable_for": [*proposal.not_suitable_for, "gambling"]})

store = ProposalStore.create(
    Settings(db_path="store.db", seller_id="reg:my-site", seller_name="My Site"),
    execution=MyOms(),
    demand={"deals_api": DealsApiAdapter()},
    modules=[BrandSafety()],
)
```

Then check your pieces against their interfaces, from `proposal_store.testing`:

```python
assert await check_execution_adapter(MyOms()) == []
assert await check_module(BrandSafety()) == []
```

or from the command line, run where your code is importable:

```bash
proposal-store conformance execution --target my_oms:MyOms
proposal-store conformance module --target my_pkg.modules:BrandSafety
```

[CONFORMANCE.md](../CONFORMANCE.md) lists every check, including those for demand adapters and agents.

## API

Interactive docs at `/docs` (Swagger UI) and the OpenAPI 3.1 document at `/openapi.json`, both without a
key. Buyer routes take a Buyer Passport or a route key; admin routes take an operator key; the docs' Authorize
button takes either key. What each endpoint is for comes from `src/proposal_store/api/docs/operations.json`.

| Buy side `/op/v1` | |
| :--- | :--- |
| `GET /proposals` · `POST /proposals/query` | proposals issued to you, summary or full; optional `context` |
| `GET /proposals/{id}` | full representation |
| `GET /proposals/{id}/catalog` | search the collection a line names: `line_item_id`, `field`, `q`, `taxonomy_id`, `provenance`, `min_scale`, `offset`, `limit` |
| `POST /proposals/{id}/quote` | price a composition (`selections`, `settings`, `cost_methods`, `amount`); nothing reserved |
| `POST /proposals/{id}/select` | write catalog picks out in full, in a new version: `{selections: {line_id: {field: [ids]}}}` |
| `POST /proposals/{id}/accept` | commitment with `idempotency_key`, the `version` the buyer read and the same composition fields; returns the booking |
| `POST /proposals/{id}/counter` | `{asks: [{line_item_id, gross_rate}], metrics: [{line_item_id, metric, value}], materials_due: [{line_item_id, materials_due}]}` |
| `POST /proposals/{id}/hold` | hold a composition's units (same fields as a quote, `amount` required) |
| `POST /proposals/{id}/hold/release` | let a hold go |
| `POST /proposals/{id}/supply` | `{lines: {line_id: {assets: [{format_ref, url_or_tag, asset_id?}], segments?, suppression_list?}}}` |
| `POST /proposals/{id}/decline` | |
| `GET /proposals/{id}/status` | booking, deal ids, delivery, holds |
| `POST /requests` · `GET /requests` | custom request; your requests and where each stands |
| `POST /access-requests` | new buyer onboarding, no key needed; `name` and `domain` are required |
| `POST /routes/reports` | route key only: decisions, creative and win/loss from a demand route |

The admin surface (`/admin/v1`) covers line items and their prices (`/line-items`), templates, issuing, proposals (including
`POST /proposals/{id}/lines/{line}/withdraw`), holds (`GET /holds`, `POST /holds/{id}/release`), creative review
(`POST /bookings/{id}/assets/{asset_id}/review`), custom requests (`/requests/{id}/answer`,
`/issue-suggestion`, `/redraft`, `/close`), audience targeting
(`POST /bookings/{id}/retarget`, `/audiences`), creative specs and rules (`/creatives/specs`,
`/creatives/rules`), the catalog (`GET`/`POST /catalog`,
`POST /catalog/collections`, `GET /catalog/{namespace}/{collection}`),
bookings and approvals, requests, buyers, accounts, routes, keys, policies and events.

### MCP

The buyer API is also served as MCP tools at `/mcp` (Streamable HTTP, stateless), so a buyer's agent
can work with this store directly. It takes a Buyer Passport on each message, or a route key as a bearer token;
operator keys are refused. The tools
are `find_proposals`, `get_proposal`, `search_catalog`, `select`, `quote`, `hold`, `release_hold`, `accept`, `counter`, `decline`,
`proposal_status`, `change_order`, `answer_change`, `report_problem`, `supply_creative`, `request_custom_proposal` and `list_requests`.

Each tool calls this store's buyer API as the same caller, so it sees and enforces exactly what the
API does: only the proposals that caller may see, the same checks, rules and errors, floors hidden.
`accept` takes an optional `idempotency_key`; without one it derives a key from the commitment, so an
agent that retries books once. A booking may wait for approval; `proposal_status` shows it.

To try it with Claude Code, run `./run-passport.sh`, which prints what to add to `.mcp.json`.

The tools' names, descriptions and parameters live in `src/proposal_store/api/mcp_tools/tools.json`.

## Settings

Put them in **`.env`** in the store's folder: copy `.env.example`, which lists every setting with
its default (`run.sh` makes `.env` from it on first run). The command line reads `.env` on start,
or another file with `--env-file`. A `PROPOSAL_STORE_*` variable already set in the environment
wins over the file, for a one-off change or for values Docker or CI set. `.env` can hold secrets
such as agent and route tokens, so it is gitignored. In code, pass `Settings(...)`.

| Setting (`PROPOSAL_STORE_` + …) | Default | |
| :--- | :--- | :--- |
| `DB_PATH` | `proposal-store.db` | SQLite file |
| `SELLER_ID`, `SELLER_NAME` | example values | the seed file or `store.set_seller()` saves these in the store |
| `SELLER_DOMAIN` | empty | the seller's domain, sent as `seller.domain` on every proposal |
| `APPROVAL_THRESHOLD` | `250000` | `off` to rely on per-template approval only |
| `MAX_COUNTER_ROUNDS` | no limit | how many counters a buyer may send on one proposal |
| `MAX_COUNTER_DISCOUNT` | `10` | the most a counteroffer may take off the sent price, in percent; the rate card's setting wins, `off` goes down to the floor |
| `MODULES` | `audiences,creatives` | launch modules to run; empty for the core alone |
| `EXECUTION` | `gam` | where bookings go: `gam` (Google Ad Manager) or `opendirect` (an OpenDirect OMS) |
| `EXECUTION_LABEL` | the adapter's own | what the console and buyers see that system called, e.g. `Harbor's GAM network` |
| `AGENT` | empty | `rules`, `http` or `claude`; empty runs with no agent |
| `AGENT_MODE` | `suggest` | `suggest`: drafts wait for a person; `issue`: drafts that pass every check go out |
| `AGENT_URL`, `AGENT_TOKEN` | empty | the `http` agent's endpoint and bearer token |
| `AGENT_MODEL` | `claude-opus-5-5` | the `claude` agent's model |
| `AGENT_TIMEOUT` | `60` | seconds before an agent's draft or counter is treated as a failure |
| `EXPOSE_FLOOR` | `false` | send `pricing[].min_rate`, the floor, to named buyers; never to routes |
| `SHARE_TEMPLATE_REF` | `false` | send `issued_from`, the template each proposal came from; off so buyers can't tell they were offered the same template |
| `RATE_LIMIT` | `300` | requests a minute from one buyer or marketplace, then a 429 that says when to try again; `0` for no limit. Counted in memory, and not for requests the store refuses to let in, so keep a limit at your proxy too |
| `DEAL_PREFIX` | `OP` | prefix for minted deal ids |
| `REGISTRY` | `off` | Agent Registry access for adding buyers: `off`, `sandbox`, `temporary` or `permanent` (see "Agent Registry") |
| `REGISTRY_URL` | `https://registry.iabtechlab.ai` | |
| `REGISTRY_TOKEN` | empty | `permanent` access: a Tools Portal token; never commit it |
| `PASSPORT_ISSUER` | empty | the registry whose Buyer Passports this store trusts; empty is off (see "Buyer Passport") |
| `PASSPORT_URL` | empty | the address buyers call this store at; needed when `PASSPORT_ISSUER` is set |
| `PASSPORT_SIGN_IN` | `false` | let people sign in from an assistant with a code sent to their work email |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` | empty, `587` | the mail server that sends the codes |
| `MAIL_FROM` | empty | who those emails are from |

## Going live

- **Systems.** Set each one up on **Settings → Connections**, then add it on **Execute → Workflow**. The
  live clients are tested against stand-in answers, not yet a real account. A type without a live client
  (Operative) says so there and runs in its sandbox.
- **GAM.** On **Settings → Connections**, give a GAM connection its network code and the service
  account key: paste the JSON key file, or give the file's path on the store's server. The service
  account must be an API user in the network. The store then books through `LiveGamTransport`
  (`adapters/gam/live.py`, GAM's SOAP API `v202608`):
  - each booking is an order **in Draft**, which ad ops approve in GAM before anything serves (or
    the store approves, if **Order approval in Google** is set to automatic), with
    a line item per line targeting its ad units, and the deal id in the line item's notes;
  - a retry finds the order by a hash of the idempotency key in its name, and adds only missing
    line items;
  - countries, device categories, frequency caps and the publisher's own audiences are mapped; dayparts
    and regions are refused rather than dropped; Marketplace programmatic deals are not created yet;
  - **Test** reads the network's ad units and books nothing. The key is stored like any secret:
    never sent back by the API or console.
- **OMS.** `OpenDirectAdapter` takes any `OpenDirectTransport`. Wire one to your OMS's OpenDirect
  API and pass `OpenDirectAdapter(MyTransport(), publisher_id)`.
- **FreeWheel.** `FreeWheelAdapter` takes any `FreeWheelTransport`, shaped like Streaming Hub's MCP
  tools (`list_inventory`, `get_deal`, `book_deal`, `update_deal`). Wire one to your Streaming Hub
  MCP endpoint and its OAuth login (the seller agent's `freewheel_mcp_client.py` and
  `freewheel_oauth.py` cover both).
- **Operative.** `OperativeAdapter` takes any `OperativeTransport`: accounts, sales orders, line
  items and order status. Operative's API is open to its customers and partners, so wire one to
  your Operative.One API once you have its documentation.
- **Deals API.** Give a route `config.base_url` and `config.token`; without them it runs in
  sandbox mode and records what it would have sent.
- **Accounts.** `StoredAccounts` keeps MSA and credit in the store; replace it with an
  adapter over your CRM or finance system.
- **Run it.** `docker build -t proposal-store . && docker run -p 8400:8400 -v ps-data:/data --env-file .env proposal-store`
  (the image never contains `.env`; `--env-file` passes your settings in).

### Back it up

Everything is in one SQLite file: deals, prices, buyers, and the keys for your connected systems. Lose it
and you lose the store's record of every deal.

- **Where it lives.** Keep `DB_PATH` on a disk that outlives the container. Cloud Run's own disk doesn't: the
  store starts empty after each restart.
- **Back up** every day, and before each upgrade, to a new file each time:

  ```bash
  uv run proposal-store backup backups/store-2027-01-04.db
  ```

  It is safe while the store runs, and checks the copy. Don't copy the database file yourself: recent
  changes may still be in the `-wal` file beside it. In Docker, run it with `docker exec` and write to the
  mounted volume, then move the copy off the machine.
- **Keep it private.** A backup holds prices and your systems' keys. Store it encrypted, away from the
  store, and delete old ones.
- **Put one back.** Stop the store. Move the old database and its `-wal` and `-shm` files aside. Copy the backup to
  `DB_PATH`, start the store, and open a recent order. Deals made after the backup are not in it, so check
  the ad server for orders since then. Try this once before you go live.

## Not in v1

Live FreeWheel and Operative clients, and OOH and linear adapters. The `claude` agent is tested against a stand-in client; run it against
the API with your own credentials before relying on it.

A line item whose dates to choose from cross into the next year is priced for the year they start. The clean room connector is a
sandbox; a real one calls the provider's matching API. The sandbox
GAM keeps its orders and creatives in the store's database, so seeded and restarted stores
still find them. Holds and requestable asks are
answered by rule; a manual seller queue for them (the spec's `requested` hold state) is not
built. A hold converts when the holder accepts, before any approval step, because the
booking's own reservation holds the units from then on.
