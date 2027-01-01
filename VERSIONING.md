# Versioning

The Proposal Store follows [Semantic Versioning](https://semver.org): MAJOR.MINOR.PATCH.

## What counts as the public interface

A change to any of these is a breaking change if something that used it before stops working:

| Interface | Used by |
|---|---|
| The buyer API, `/op/v1` | Buyers' agents |
| The MCP tools at `/mcp` | Buyers' agents |
| The admin API, `/admin/v1` | Consoles built on the store |
| The execution adapter, demand adapter, module and agent interfaces | Vendors who build them |
| The command line (`proposal-store`, its commands and options) and `.env` settings | People who run a store |
| The JSON Schemas in `schema/` | Anyone validating store input |

Internal code (anything not listed) can change in any release.

Examples of breaking changes: removing or renaming a field, endpoint, tool, option or setting;
making an optional input required; refusing input that used to be accepted; changing what an
error code means. Adding an optional field, a new endpoint, or a new tool is not breaking.

## Before 1.0

While the store is at `0.x`, a **minor** release may include breaking changes, and the changelog
says what they are and what to do. A **patch** release never breaks anything.

The store's version is its own, not the spec's. It implements OpenProposal 1.0, released 16 December 2026.
It stays at `0.x` until the maintainers decide its own interfaces, listed above, are stable, and then moves
to 1.0.0.

## Release candidates

A release candidate is the version we expect to release, put out to be tried for real. They are RC1, RC2
and so on. RC1 comes out with Buyer Passport.

Before tagging one:

1. Every pull request for it is merged to `main`, and the checks pass there.
2. The Agent Registry issues real passports, and one whole deal has gone through with them: sign in from an
   assistant, accept, approve, and a draft order in a test Google Ad Manager network.
3. A backup has been made and put back.
4. `GOVERNANCE.md` names the release manager and the product owner.

Then:

1. Set the version, `1.0.0rc1` for RC1, in the store's `pyproject.toml`, `__init__.py`, `api/app.py` and
   `api/docs/operations.json`. Run `uv lock`.
2. In `CHANGELOG.md`, move what is under **Unreleased** to a heading with the version and date.
3. Merge that, and tag the merge commit `proposal-store-v1.0.0-rc1`.
4. Publish it on GitHub as **Proposal Store RC1**, marked as a pre-release.

A fix after that goes in the next candidate. When one needs no more fixes, release it as `1.0.0`.

## Deprecation

From 1.0 on, an interface isn't removed without notice:

1. The release that deprecates it says so in the changelog, and where it can, the store says so at
   runtime (in API docs, and a warning in the log).
2. It keeps working for at least one more **minor** release.
3. It is removed only in the next **major** release.

## Spec versions

The store says which OpenProposal spec version it implements in its README and in its generated
schemas. A change that follows a new spec version is released like any other, under these rules.
