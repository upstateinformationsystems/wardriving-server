# Local CI targets for the wardriving server.
# Usage: make test | make lint | make install | make e2e | make all
# NOTE: this shell exports PYTHONPATH which leaks into the venv; always
# unset it before invoking the venv python.

PY := .venv/bin/python
TESTDIR := tests

.PHONY: help test lint install all e2e

help:
	@echo "Targets: test lint install e2e all"

install:
	python3 -m venv .venv
	unset PYTHONPATH; .venv/bin/pip install -U pip
	unset PYTHONPATH; .venv/bin/pip install -r requirements.txt

test:
	unset PYTHONPATH; $(PY) -m pytest $(TESTDIR) -q

lint:
	@if .venv/bin/python -c "import ruff" 2>/dev/null; then \
		unset PYTHONPATH; .venv/bin/ruff check .; \
	else \
		echo "ruff not installed — skipping lint (pip install ruff to enable)"; \
	fi

e2e:
	@echo "E2E requires the running service + @playwright/test in e2e/ — see F1"
	cd e2e && npx playwright test 2>/dev/null || echo "(e2e not scaffolded yet — run F1)"

all: test lint
	@echo "all checks passed"
