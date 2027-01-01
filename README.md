# Proposal Store

**AAMP 3.0 · Reference implementation · Working draft towards RC1**

**One place for a publisher to send proposals, agree deals with buyers' agents, and book them.**

Proposal Store is part of [AAMP 3.0](https://github.com/IABTechLab/AAMP), IAB Tech Lab's Agentic
Advertising Management Protocols. A publisher runs it. Buyers install nothing: their agent, such as
Claude, connects straight to the publisher's store.

> **Status: working draft towards RC1.** Nothing here has been released, and parts of it, including
> sign-in, are still being reviewed. Anything may change. Use it to try things out, not to run real deals.

![The store's console: a table of proposals, who each was sent to, and how many are open, waiting for approval or booked](docs/images/book.png)

*The console, with made-up demo data.*

## How it works

```mermaid
flowchart LR
  A[Buyer's agent] -- Buyer Passport --> D[Distribute]
  subgraph S [Proposal Store]
    D[Distribute<br/>who sees what] --> B[Book<br/>proposals and prices] --> E[Execute<br/>approve and book]
  end
  E --> G[Ad server]
  E --> O[Order system]
  E --> C[CRM]
```

1. The publisher builds proposals in **Book** and sets prices in one rate card.
2. In **Distribute**, it chooses which buyers and marketplaces see each one.
3. A buyer's agent reads a proposal, asks for a price, makes a counteroffer or accepts.
4. In **Execute**, the order gets the approvals the publisher requires, then books in its systems.

Agents can ask and negotiate. The publisher's price floors always hold, and it chooses which orders
a person must approve.

## Where it fits

| | Answers |
| :--- | :--- |
| **[Buyer Passport](https://github.com/IABTechLab/buyer-passport)** | Who are you, and who do you buy for? |
| **Proposal Store** | What will you be shown? |
| **[OpenProposal](https://github.com/IABTechLab/OpenProposal)** | What are we agreeing? |

## Use only what you need

You don't have to run Proposal Store to be part of AAMP. Keep the system you have, and take the parts that help.

| You want to | What you use | Where it stands |
| :--- | :--- | :--- |
| **Make your own product a store** that buyers' agents can deal with | The rules, not our code: the [AAMP protocol](https://github.com/IABTechLab/AAMP/blob/main/spec/aamp-3.0.md) for the calls between an agent and a store, [OpenProposal](https://github.com/IABTechLab/OpenProposal) for the deal and [Buyer Passport](https://github.com/IABTechLab/buyer-passport) for who is asking | OpenProposal 1.0 is released. The protocol and Buyer Passport are working drafts |
| **Get orders** from publishers who run Proposal Store | One [adapter](ADAPTERS.md) for your order system, ad server, CRM or SSP | Ready to build. The [conformance kit](CONFORMANCE.md) checks it |
| **Add a feature**, such as audiences, creative checks or your own agent | One [module](docs/guide.md#extending-it) | Ready to build. The same kit checks it |
| **Reuse a piece of our code** in your product | Copy it. For example, [`passport.py`](src/proposal_store/passport.py) and [`errors.py`](src/proposal_store/errors.py) are enough to check a Buyer Passport | Apache 2.0. The pieces aren't separate packages |
| **Start from nothing** | The whole store | Working draft |

**For example,** a company with an order system has two ways in. It can write an adapter, so orders from any Proposal Store land in its system. Or it can follow the rules itself, so its own product is the store. It can do both.

## Try it

You need Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/IABTechLab/proposal-store
cd proposal-store
./run.sh
```

Open http://127.0.0.1:8400 and paste the key it prints. To work as a buyer too, run
`./run-passport.sh` instead and follow [DEMO.md](DEMO.md). It takes one deal from proposal to booked.

## What works today

| | |
| :--- | :--- |
| **Google Ad Manager** | Connects to a real network, and has been run against a live test one |
| **Other systems** | Run as sandboxes until you connect your own. The [guide](docs/guide.md#going-live) says what each one needs |
| **Buyer Passport** | Works with the local test sign-in. The IAB Tech Lab Agent Registry does not issue real passports yet |

## Guides

| | |
| :--- | :--- |
| [Guide](docs/guide.md) | Every feature, setting and endpoint |
| [Demo](DEMO.md) | One deal, step by step |
| [Adapters](ADAPTERS.md) | Add your ad server, order system, CRM or SSP |
| [Conformance](CONFORMANCE.md) | Check what you built |
| [Developing](DEVELOPING.md) | Set up, tests and reviews |
| [Changes](CHANGELOG.md) | What is new |

## Contribute

Read [CONTRIBUTING.md](CONTRIBUTING.md) first. Report security problems privately, as
[SECURITY.md](SECURITY.md) says. The code is under the [Apache 2.0 license](LICENSE).

**Disclaimer**

THE STANDARDS, THE SPECIFICATIONS, THE MEASUREMENT GUIDELINES, AND ANY OTHER MATERIALS OR SERVICES PROVIDED TO OR USED BY YOU HEREUNDER (THE "PRODUCTS AND SERVICES") ARE PROVIDED "AS IS" AND "AS AVAILABLE," AND IAB TECHNOLOGY LABORATORY, INC. ("TECH LAB") MAKES NO WARRANTY WITH RESPECT TO THE SAME AND HEREBY DISCLAIMS ANY AND ALL EXPRESS, IMPLIED, OR STATUTORY WARRANTIES, INCLUDING, WITHOUT LIMITATION, ANY WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE, AVAILABILITY, ERROR-FREE OR UNINTERRUPTED OPERATION, AND ANY WARRANTIES ARISING FROM A COURSE OF DEALING, COURSE OF PERFORMANCE, OR USAGE OF TRADE. TO THE EXTENT THAT TECH LAB MAY NOT AS A MATTER OF APPLICABLE LAW DISCLAIM ANY IMPLIED WARRANTY, THE SCOPE AND DURATION OF SUCH WARRANTY WILL BE THE MINIMUM PERMITTED UNDER SUCH LAW. THE PRODUCTS AND SERVICES DO NOT CONSTITUTE BUSINESS OR LEGAL ADVICE. TECH LAB DOES NOT WARRANT THAT THE PRODUCTS AND SERVICES PROVIDED TO OR USED BY YOU HEREUNDER SHALL CAUSE YOU AND/OR YOUR PRODUCTS OR SERVICES TO BE IN COMPLIANCE WITH ANY APPLICABLE LAWS, REGULATIONS, OR SELF-REGULATORY FRAMEWORKS, AND YOU ARE SOLELY RESPONSIBLE FOR COMPLIANCE WITH THE SAME, INCLUDING, BUT NOT LIMITED TO, DATA PROTECTION LAWS, SUCH AS THE PERSONAL INFORMATION PROTECTION AND ELECTRONIC DOCUMENTS ACT (CANADA), THE DATA PROTECTION DIRECTIVE (EU), THE E-PRIVACY DIRECTIVE (EU), THE GENERAL DATA PROTECTION REGULATION (EU), AND THE E-PRIVACY REGULATION (EU) AS AND WHEN THEY BECOME EFFECTIVE
