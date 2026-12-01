# code-foundry

- Python is **stdlib only** (≥ 3.13). No third-party packages, so the factory runs anywhere without a venv. Config is TOML (`tomllib`).
- `lib/foundry/` holds the logic. `bin/factory-*` are thin shims over `lib/foundry/cli.py`. Scripts print JSON to stdout and errors to stderr, and exit non-zero on failure.
- Risk and gate logic (`lib/foundry/risk.py`) must stay deterministic and free of models. Any change to it or to `profiles/*.toml` needs a test in `tests/test_risk.py`.
- Invariant: `approval.mode = "pr-review"` never merges. It's enforced in `config.enforce_invariants` **and** `risk.gate`, and tested. Don't weaken either one.
- Skills are markdown in `skills/factory*/`. The stages are files without frontmatter in `skills/factory/stages/`, read by the `factory` skill. Shared contracts are in `skills/factory-shared/`. Role agents are in `agents/foundry-*.md`.
- Run the tests with `cd tests && python3 -m unittest` before committing. Install with `./sync.sh`.
