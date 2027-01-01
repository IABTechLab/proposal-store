# Developing

How to work on this repository: set-up, the checks every pull request runs, and how changes are reviewed and released. Before you contribute, read the contribution terms
in [CONTRIBUTING.md](CONTRIBUTING.md); taking part is governed by the
[Code of Conduct](CODE_OF_CONDUCT.md), and the project by [GOVERNANCE.md](GOVERNANCE.md).

What counts as a breaking change is in
[VERSIONING.md](VERSIONING.md).

## Before you start

- **Bugs and small fixes:** open a pull request straight away, or an issue if you'd like to discuss it first.
- **Features, new adapters, modules or agents:** open an issue first (there's a template for each), so
  the change fits the store before you build it.
- **The OpenProposal object itself** (its fields and rules) is defined in the OpenProposal spec repo,
  not here. The store follows the spec; propose spec changes there.
- **Security problems:** don't open an issue. See [SECURITY.md](SECURITY.md).

## Set up

You need Python 3.11+ with [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

The [README](README.md) covers running it.

## Rules for a change

1. **Schemas are generated.** When a model changes, run `uv run proposal-store schema --out schema`.
2. **API and tool texts live in one place each:** `src/proposal_store/api/docs/operations.json` and
   `src/proposal_store/api/mcp_tools/tools.json`.
3. **Interfaces have conformance checks.** A new adapter, module or agent passes
   `proposal-store conformance` ([CONFORMANCE.md](CONFORMANCE.md)). A change to an interface updates
   its check.

## Checks to run before you push

CI (`.github/workflows/ci.yml`) runs these on every pull request and on every push to `main`. Run them
yourself before you push, so you find problems first:

```bash
uv run ruff check
uv run ruff format --check --exclude '*.md'
uv run pytest -q
```

## Pull requests

- **One change per pull request**, with a title that says what it does ("Refuse a hold on a sold-out
  line", not "Fix holds").
- **Say how you checked it.** The template asks for the tests you added and anything you ran by hand.
  For a change you can see (the console), add a screenshot.
- **Never commit secrets:** `.env` files, keys, ad server credentials (such as `gam.json`) or
  database files. The `.gitignore` covers the usual ones; check `git status` before you commit.
- **Open it as a draft** while it's still changing. Mark it ready when the checks pass.
- **Note user-facing changes** under "Unreleased" in [CHANGELOG.md](CHANGELOG.md).

A maintainer other than the author reviews every pull request before it merges.

## Fixes from vendors

If you run the store or build an adapter and fix something in this code, please send the fix here
rather than keeping it in a fork, so every store gets it. [How quickly you'll hear back](#how-quickly-youll-hear-back)
says when to expect a review.

## Who decides here

IAB Tech Lab maintains this repository. Maintainers review and merge pull requests, triage issues and
cut releases.

The OpenProposal object (its fields, statuses and rules) is defined by the OpenProposal spec and its
task force, not here. When the spec changes, the store follows it. A pull request that tracks a spec
draft says so, and is updated as the draft changes.

## Reviews

- Every pull request is reviewed and approved by a maintainer **other than its author** before it
  merges.
- Every check must pass.
- A change to a public interface (see [VERSIONING.md](VERSIONING.md)) needs a maintainer to agree it
  is needed, and a changelog entry saying what changes for the people who use it.

### Branch protection on `main`

These settings put the rules above in place. They're set by a repository admin:

- Require a pull request before merging, with 1 approval.
- Dismiss approvals when new commits are pushed.
- Require the branch to be up to date with `main`, and the CI checks to pass.
- Don't allow force pushes or deletion of `main`.

## How quickly you'll hear back

We aim for a first response to a pull request or issue within **5 business days**, and to say clearly
whether a change will be accepted, needs work, or doesn't fit.

## Releases

Maintainers cut releases from `main`, following [VERSIONING.md](VERSIONING.md), and move the
"Unreleased" notes in [CHANGELOG.md](CHANGELOG.md) under the new version.
