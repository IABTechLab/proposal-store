# Changelog

User-facing changes to the Proposal Store. The format follows [Keep a Changelog](https://keepachangelog.com); versions follow [VERSIONING.md](VERSIONING.md).

Add an entry under **Unreleased** in the pull request that makes the change.

## Unreleased

The store follows OpenProposal 1.0, released 16 December 2026. Records saved in the earlier
shapes are still read.

### Added
- Each buyer and each marketplace can send 300 requests a minute, or the number set in
  `PROPOSAL_STORE_RATE_LIMIT`. After that it gets a 429 that says when to try again.
- `proposal-store backup` copies the database to a new file while the store runs. The guide says how to back
  up and how to put a backup back.
- **Settings → ads.txt** checks each website on sale against its own `ads.txt`, and your account at each
  marketplace and exchange against its `sellers.json`. Add your seller ID to a marketplace in Partners, or to
  a system in Connections. A proposal isn't listed on a marketplace when a file was read and leaves your
  account out; a file that is missing or can't be read never stops it. Apps aren't checked yet.
- Each programmatic deal carries its supply chain (OpenRTB `schain`), to the marketplace and to the buyer, once
  your seller ID is set.
- People can sign in from Claude or ChatGPT with a code sent to their work email. The assistant can look, ask
  and negotiate; accepting, changing or cancelling an order gives the person a link, and only someone their
  company has named can approve it. Off until `PASSPORT_SIGN_IN`, a seller domain and a mail server are set,
  and the store is registered in the Agent Registry.
- **Settings → Buyer Passport** shows whether buyers can find the store in the Agent Registry, and at the right
  address.
- **Settings → Buyer Passport** sets what each kind of proof unlocks: only the agency says it buys for the
  client, the client confirmed by email, or the client proved its domain. It also sets whether an agent's
  order waits when the registry can't be reached. An agent's order is now checked against a list of cancelled
  passports no more than five minutes old.
- Each buyer can unlock the prices of 10 proposals in any 30 days, or the number the seller sets on its page.
  After that the seller decides each one, in Requests. Unlocking shows only the lines that can run on the
  buyer's dates and whose smallest buy is within its budget.
- A proposal can hold back its price. **Unlock with dates and budget** shows it once a confirmed buyer says what
  it is planning; **Ask me** leaves it to the seller, in Requests. Buyers' agents have one more tool,
  `ask_for_price`, and `ext.price_access` tells them the price is held and how to get it. Every proposal starts
  as **Open**, as before.
- The store records who saw which price: the buyer, its client, the rates it was shown, when it first and
  last looked, how many times, and the marketplace it came from. It shows on the proposal and on each partner
 .
- A custom proposal can have its own first and last day. Its prices are those of the year it starts in, and a
  line item with dates of its own can't run outside them.
- When a buyer asks to cancel, the store checks the agreed terms: the notice, the share that can be cancelled
  and the fee. The seller sees it before answering, and the buyer before asking (`allowed`). Outside the
  terms the seller can still agree, with no fee.
- Approvals shows whether each order was signed with a Buyer Passport, and what it proved.
- A request or a reply sent twice is kept once. `idempotency_key` makes any retry safe.
- **Requests** is a conversation: a buyer sends a brief in plain words, the seller asks for what is missing,
  sends a proposal or turns it down with a reason, and the buyer answers, asks for a change, accepts or
  walks away. The list says whose turn each one is. Buyers' agents have two more tools, `reply_to_request`
  and `withdraw_request`.
- A custom proposal takes line items from anywhere in the book, each at the buyer's own rate or one you set,
  with the audiences you choose. It is sold whole unless you say otherwise, only that buyer sees it, and a
  change goes out as its next version.
- The agent can ask the buyer a question without a person, offer up to five options with one recommended, and
  is called again when the buyer replies. **Settings → Modules** sets who answers: a person, the agent once
  you approve, or the agent.
- Settings has a **Modules** page: what is added to the store, what powers it and where it shows up.
  Audiences and Creative open from it.
- Distribute has a **Discover** page, with the registry's buyers and the marketplaces the store can
  reach, and one **Partners** table for everyone added. The rest of the Accounts page is in Settings
 .
- Partners shows the Buyer Passport each buyer last used. A company the store doesn't know asks for
  access by connecting with its passport, and needs no key once allowed.
- A partner's page is where you choose what it sees: the proposals you pick, or everything on sale. It
  also sets its discount and whether it can send requests, and Partners has a **Sees** column. Allowing a
  company opens this page first, and one nobody has checked says **Not checked**.
- A marketplace's page is where you choose what it lists and its discount, and update a listing that has
  changed since.
- A buyer that finds a proposal on a marketplace can open it at the store with its Buyer Passport and get
  its own rate. The marketplace sees that rate only once there is a deal. A marketplace's page also has
  **Price** (shown, or on request) and **Buyers** (anyone, or passport only).
- Partners says **Key only** for a buyer that has a key and has never shown a passport. An order
  accepted with a passport keeps the message the buyer signed, and shows who signed it.
- Catalogs: a line can offer options from the seller's catalog, which the buyer searches and picks
  from; the picks are written out in full before the buyer commits (spec §2.2).
- A demo shelf of 30 packages across eight channels.
- A line item's `medium`, and the 1.0 Property shape (spec §5.1.1, §5.2.1).
- Every earlier version of a proposal stays readable, with `?version=` (spec §4.1.2).
- A loader while a page waits for its data.
- The Apache 2.0 license, contribution terms, governance and code of conduct; a developer
  guide, versioning and security policies, this changelog, and issue and pull request templates.
- A proposal says when its line items, wording or price have changed since it was sent, and a direct
  buyer's open copy can be sent the update (`POST /admin/v1/proposals/{id}/update`).
- A catalog records where it came from (`origin`), and can be read as one buyer or route sees it
 .
- Buyer Passport (1.0 working draft), off by default: a buyer's agent can prove
  who it is and which client it buys for, instead of using an API key. What it sees and may buy
  depends on what the passport proves. `./run-passport.sh` tries it locally with a test sign-in.
- Workflow: the seller sets the steps an order goes through after a buyer accepts, from approvals to
  their CRM, OMS, ad servers and SSPs (`GET`/`PUT /admin/v1/workflow`).
- Execution adapters are found automatically, from a folder or an installed package, and one check
  covers any of them (`check_adapter`). [ADAPTERS.md](ADAPTERS.md) is the guide.
- Orders can be changed or cancelled after booking, by the buyer (`POST /op/v1/proposals/{id}/changes`)
  or the seller, in every system that has them; makegoods; and time limits on approvals.
- Settings, at the top right of the console: each system is connected there once, and Workflow offers the
  connected ones.
- Google private auctions, Magnite, PubMatic and IAB Deals API adapters, live FreeWheel and OpenDirect
  clients, and two steps that write a file: deals for a DSP and a linear TV order.
- Salesforce and Index Exchange adapters, and automatic order approval in Google Ad Manager as a
  setting, off by default.
- Every system in an order is asked whether it can take its part before anything is sent, and an order
  that failed part way can be cancelled everywhere from Approvals.
- The rate card has a year: set next year's prices now, and a line item is priced for the year it starts to
  run. A year without its own prices uses the last one set.
- A partner has one **Discount** off the rate card, set in its row under Partners, and a client can have its
  own. The partner's page shows what it pays for each line item.
- A catalog can be filled from the publisher's audiences in Google Ad Manager, and the ones a buyer picks
  are targeted on the Google line item.
- Buyers can report a problem on an order (`POST /op/v1/proposals/{id}/problems`, or the
  `report_problem` tool); the seller marks it seen, then resolved with a note.
- An order's page shows how its deals stand in the systems that can say, and the booking tells the buyer
  which changes it may ask for (`allowed`).

### Changed
- **Breaking:** to accept a proposal, a buyer names the `version` it read, over the API and in the
  `accept` tool, as OpenProposal 1.0 requires. Without it the answer is 422 with `reason: version_required`.
- A cancelled order's proposal keeps the status `agreed`; before, it read `withdrawn`.
- **Breaking:** the Open, Standard and Preferred levels are gone, with their price rules
  (`/admin/v1/floors`). A buyer's `tier` is now `discount` and `client_discounts`, and a marketplace has
  `discount`. A store saved by an earlier version is converted the first time it opens: what a partner had
  off everything becomes its discount. A partner's own price on one line item, and a price above the list,
  are not carried over; the old records are kept in `before_discounts`.
- One limit on counteroffers for every buyer, on the rate card: the most any of them can take off the price
  a proposal was sent with. It starts at 10%, whoever answers, and the floor always holds
  (`MAX_COUNTER_DISCOUNT`, `PUT /admin/v1/counter-limit`). `MAX_COUNTER_ROUNDS` has no default.
- A connected Google Ad Manager sandbox refuses what Google refuses, such as US states.
- The console's Ad servers page is now Workflow, and Reports is no longer in the console (its API stays)
 .
- **Breaking:** templates and proposals use the OpenProposal 1.0 shapes.
- **Breaking:** a commitment naming a version that is no longer current is refused as
  `stale_version` (spec §4.1.2).
- **Breaking:** a copy issued to a buyer must name its advertiser before it can be agreed, or the
  commitment is refused as `advertiser_required` (spec §5.5.2).
- **Breaking:** an unknown `pricing_id` is refused as `unknown_pricing_id`, and a proposal issued to a
  route carries no holds (spec §5.5.2, §5.1.3).
- Exclusivity, frequency caps and holds follow the 1.0 rules, including exclusivity the seller sets
  (spec §5.5.8).
- A proposal keeps who it was issued to, and a package sold whole sells out as one.
- **Breaking:** a line item is a record of its own, which any number of templates hold
  (`/admin/v1/line-items`), and its price is kept in the rate card
  (`PUT /admin/v1/line-items/{id}/price`). A store saved by an earlier version is converted the first
  time it opens. Proposals already sent do not change.
- The console menu is Distribute, Book and Execute, after the three parts of the store, and each one's
  pages are tabs. Book holds proposals, line items, catalogs and the rate card, the only place a price
  is changed. A line item's page sets every OpenProposal 1.0 field in its own row.
- The package and proposal lists load faster.

### Fixed
- A proposal sent before a buyer's client was on record could never be accepted. Sending it again, or the
  buyer opening it, now replaces it with one that names the client.
- A buyer that accepts at the moment the seller withdraws or changes the proposal is told so, and nothing is
  booked.
- A counter on a unit price under a dollar no longer rounds it to whole cents.
- An order that only part of the systems took keeps its inventory reserved, so it is not sold twice
 .
- An order Google cannot approve yet, for lack of a forecast, is booked and approved later instead of
  failing.
- Reading Google ad units no longer stops at the first 500.
- A price under a dollar goes out as it is on the rate card, not rounded to a cent.
- Revenue estimates for vCPM and per-thousand-copies prices.
- The JSON Schemas are regenerated from the models, and a test keeps them current.

### Removed
- A buyer signs in only with a Buyer Passport. Buyer API keys and requests signed with a domain key are gone:
  they proved the company and not the client, so a key showed an agency every client's proposals. Buyer keys
  already made stop working. Marketplaces and the publisher's team keep theirs.
- The Proposal Connector and its buyer app. A buyer needs only a Buyer Passport, and works with each
  store directly at `/mcp` or `/op/v1`.

## 0.1.0

The first version.

### Added
- The Proposal Store: templates, proposals issued to buyers and routes, quotes, holds, counters,
  idempotent commitments, approvals and booking, with a console for the publisher.
- The Proposal Connector and its buyer app, for buyers' agents.
- A conformance kit for every interface outside companies build against.
- An OpenDirect OMS execution adapter.
- Ad server connections, set up once in the store, with FreeWheel and Operative types, a
  connection to a real Google Ad Manager network and a delivery Reports page.
- Interactive API docs at `/docs` and the buyer API as MCP tools at `/mcp`.

### Changed
- The console and buyer app are split into ES modules.
- Summary pricing is nested under `pricing[]`, as in spec §2.1.
