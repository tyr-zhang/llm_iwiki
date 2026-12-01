# Contributing to iwiki

[English](CONTRIBUTING.md) · [简体中文](CONTRIBUTING.zh-CN.md)

Thank you for considering a contribution. This guide covers how to set up,
what we expect from a change, and how to get it merged.

By participating you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Ground rules

iwiki's value rests on a few properties. A change that weakens one of them will
be declined even if it is otherwise good:

1. **Provenance is mechanical.** Every claim a page makes must be traceable to a
   real file and real lines in `raw/`, checked by code. Do not add a path where a
   page can be written without that check.
2. **`raw/` and `schema/` are never agent-writable.** No new tool may write to
   them.
3. **Orchestration is deterministic.** Fixed steps belong in Python, not in a
   model's choice of next action.
4. **Derived state is disposable.** Anything stored only in `.iwiki/` must be
   reconstructible from Markdown. Lost database rows must not lose knowledge.
5. **No secrets in the repository.** Credentials come from the environment only.

## Setting up

Requirements: Python 3.13+, [uv](https://docs.astral.sh/uv/), and Node.js 20+ if
you touch the frontend.

```bash
uv sync --all-extras
uv run pytest            # offline; no model calls
uv run ruff check src tests
```

For the frontend:

```bash
cd frontend && npm ci && npm run build
```

Live tests hit a real model gateway, cost money, and are excluded by default.
Run them only when your change affects provider behaviour:

```bash
uv run pytest -m live
```

## Making a change

1. **Open an issue first** for anything larger than a small fix, so the approach
   can be agreed before you invest time.
2. **Branch** from `main` with a descriptive name, for example `fix/withdraw-gate`.
3. **Write tests.** A behaviour change needs a test that fails before the change
   and passes after. Prefer the offline fake model (`FakeModelProvider`) over
   mocks, because it runs the real pipelines.
4. **Keep commits focused.** One concern per commit. If a file contains two
   unrelated changes, split them, so each can be reverted on its own.
5. **Update documentation in both languages.** See the next section.
6. **Run the checks**: `uv run pytest` and `uv run ruff check src tests` must pass.

## Documentation policy

Documentation is written in **English first**, and every user-facing document has
a **Simplified Chinese** counterpart. The naming convention is:

- `NAME.md` — the English version, which is authoritative
- `NAME.zh-CN.md` — the Chinese version

When you change one, change the other in the same pull request. If you cannot
translate it, say so in the PR and open an issue to track it; do not let the two
versions silently diverge.

Design rationale lives in `docs/`. When you deliberately depart from
`docs/design.md`, record the departure and the measurement behind it in
`docs/deviations.md`.

## Commit messages

- Use the imperative mood in the subject line, under about 72 characters:
  `Fix dry-run writing when the plan is routine`
- Use the body to explain *why*, and what you measured if the change is
  empirical.
- Reference an issue when one exists: `Closes #12`.

## Pull requests

Use the pull request template. A good PR:

- Says what changed and why, in a few sentences.
- Lists how you verified it, including commands run.
- Includes tests for behaviour changes.
- Updates `CHANGELOG.md` under *Unreleased* for user-visible changes.
- Keeps the diff reviewable. Large mechanical changes go in their own PR.

A maintainer will review within a reasonable time. Expect requests for changes;
that is normal, and not a judgement of you.

## Reporting bugs and requesting features

Use the issue templates. For bugs, the most useful information is:

- the exact command and the output,
- the iwiki version (`uv run iwiki --help` is fine as a smoke test),
- whether a live model was involved,
- a minimal source that reproduces the problem, if you can share one.

**Do not include API keys, private source material, or personal data** in an
issue. Redact before pasting logs.

Security issues must not go in public issues. See [SECURITY.md](SECURITY.md).

## Licensing

By contributing, you agree that your contribution is licensed under the
[MIT License](LICENSE) that covers the project.
