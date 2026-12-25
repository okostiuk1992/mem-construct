POETRY ?= poetry
PYTHON_VERSION := $(shell cat .python-version)
PYTHON_MINOR := $(basename $(PYTHON_VERSION))
# Prefer Homebrew Python. Its build loads SQLite extensions, which the sqlite-vec index needs.
BREW_PYTHON = $(shell brew --prefix python@$(PYTHON_MINOR) 2>/dev/null)/bin/python$(PYTHON_MINOR)
PYTHON ?= $(if $(wildcard $(BREW_PYTHON)),$(BREW_PYTHON),$(shell PYENV_VERSION=$(PYTHON_VERSION) pyenv which python 2>/dev/null || command -v python3))
EXTRAS ?=
# The test processes that run at the same time. JOBS=1 runs the tests in one process and names each test.
JOBS ?= $(shell getconf _NPROCESSORS_ONLN)
CONTAINER_RUN = HARNESS_UID=$$(id -u) HARNESS_GID=$$(id -g) docker compose run --build --rm harness

.DEFAULT_GOAL := test
.PHONY: setup venv lock lint typecheck pre-commit install-hooks test_unit test build dist docker-test tray

setup: venv

venv:
	"$(PYTHON)" -c 'from platform import python_version; expected = "$(PYTHON_VERSION)"; actual = python_version(); raise SystemExit(0 if actual == expected else f"Use Python {expected}. Found Python {actual}.")'
	"$(PYTHON)" -c 'import sqlite3; raise SystemExit(0 if hasattr(sqlite3.Connection, "enable_load_extension") else "This Python cannot load SQLite extensions. Use Homebrew python@$(PYTHON_MINOR).")'
	$(POETRY) env use "$(PYTHON)"
	$(POETRY) sync --with dev $(if $(EXTRAS),--extras "$(EXTRAS)")

lock:
	$(POETRY) lock

lint:
	$(POETRY) run ruff check src tests skills

pre-commit:
	$(POETRY) run pre-commit run --all-files

install-hooks:
	$(POETRY) run pre-commit install --install-hooks

test_unit:
ifeq ($(JOBS),1)
	$(POETRY) run python -m unittest discover -s tests -v
else
	$(POETRY) run python tests/parallel.py $(JOBS)
endif

typecheck:
	$(POETRY) run mypy
	$(POETRY) run mypy skills/mem-construct-architecture/check_architecture.py

test: lint typecheck test_unit

build: dist

dist:
	$(POETRY) build

# Build the menu bar app in /Applications, and start it now and at each login.
tray:
	macos/install.sh

docker-test:
	$(CONTAINER_RUN)

.PHONY: agensi-skills
agensi-skills:
	mkdir -p dist
	for skill in mem-construct-setup mem-construct-recall mem-construct-learn \
		mem-construct-onboard mem-construct-maintain; do \
		"$(PYTHON)" -m zipfile -c "dist/$$skill.zip" "skills/$$skill/SKILL.md" || exit 1; \
	done
	"$(PYTHON)" -m zipfile -c dist/mem-construct-architecture.zip \
		skills/mem-construct-architecture/SKILL.md skills/mem-construct-architecture/check_architecture.py
	"$(PYTHON)" -c 'from pathlib import Path; from zipfile import ZIP_DEFLATED, ZipFile; \
		archive = ZipFile("dist/mem-construct-starter-kit.zip", "w", ZIP_DEFLATED); \
		[archive.write(path, path.relative_to("skills")) for name in ("SKILL.md", "check_architecture.py") \
		for path in sorted(Path("skills").glob("mem-construct-*/" + name))]; archive.close()'

# This optional check needs Chrome and playwright-core (npm install --no-save --package-lock=false playwright-core@1.58.1).
.PHONY: test-landing
test-landing:
	node --test tests/landing.cjs tests/ui-help.cjs
