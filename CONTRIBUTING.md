# Contributing to meta-tronome

Contributions are welcome. Here is how to get started.

## Prerequisites

- Python 3.12+
- Docker (for containerized runs)
- A checkout of this repository

## Development Workflow

1. Fork this repository and clone your fork.
2. Create a feature branch from `main`:
   ```bash
   git checkout -b feature/your-feature
   ```
3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   # or: uv sync --all-groups
   ```
4. Make your changes.
5. Run the test suite:
   ```bash
   pytest -q
   ```
6. Run the linter:
   ```bash
   ruff check .
   ```
7. Commit and push to your fork, then open a pull request against `main`.

## Commit Style

Use conventional commit prefixes where helpful:
- `fix:` — bug fixes
- `feat:` — new features
- `docs:` — documentation changes
- `refactor:` — code restructure without behavior change
- `test:` — adding or updating tests

## Review

All pull requests are reviewed and merged by the maintainer. Never push to the default branch without explicit approval.
