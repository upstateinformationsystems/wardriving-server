# Contributing

Thanks for your interest in the wardriving server. This project is GPL-3.0-or-later.

## Development setup

```bash
python3 -m venv .venv
unset PYTHONPATH && .venv/bin/pip install -r requirements-dev.txt
# or, to match CI byte-for-byte (fully pinned): -r requirements-dev.lock
```

Run without a radio (simulator mode):

```bash
WARD_INGEST_MODE=sim WARD_INGEST_PORT=/dev/null .venv/bin/python -m wardriving
```

## Before you open a pull request

```bash
make test     # pytest, must stay green
make lint     # ruff (config in ruff.toml)
```

Or directly:

```bash
unset PYTHONPATH && .venv/bin/python -m pytest -q
.venv/bin/ruff check .
```

CI runs the same (plus a `pip-audit` dependency check) on every push and PR —
see `.github/workflows/ci.yml`. CI installs the fully-pinned
`requirements-dev.lock` (so a run is reproducible and never goes red on an
unrelated tool release); `ruff` and `pip-audit` versions are pinned there.

## Guidelines

- Keep commits focused and messages in the imperative mood
  (`fix(client): ...`, `feat(server): ...`).
- Match the existing module layout; new behaviour needs a test under `tests/`.
- Do not commit runtime data: databases (`.db`), `.env`, keys, or gate logs.
- If you adapt code from another project, retain its copyright notice and add
  it to `NOTICE`.

## License

By contributing you agree your contributions are licensed under
GPL-3.0-or-later (see `LICENSE`).
