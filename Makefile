# nr-copilot — every task a reviewer or an operator needs, in one place.
#
# The important target is `make demo`: from a fresh clone it installs, builds
# the knowledge-base index, trains the models and starts the server. Anything
# that takes more than one command to try does not get tried.

PY      ?= python
PIP     ?= $(PY) -m pip
PORT    ?= 8080
SRC      = src/nrcopilot
export PYTHONPATH := src

.DEFAULT_GOAL := help
.PHONY: help install install-dev index train evaluate test test-fast lint format \
        typecheck check serve serve-dev demo data docs docker docker-run \
        dvc-init pipeline clean distclean

help:  ## Show this help
	@echo ""
	@echo "  nr-copilot"
	@echo ""
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'
	@echo ""

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------
install:  ## Install runtime dependencies
	$(PIP) install -r requirements.txt
	$(PIP) install -e .

install-dev:  ## Install runtime + development dependencies
	$(PIP) install -r requirements-dev.txt
	$(PIP) install -e ".[dev]"

# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------
data:  ## Generate a synthetic multi-vendor log estate
	$(PY) -m nrcopilot.cli generate --out data/samples

index:  ## Chunk, embed and index the 3GPP knowledge base
	$(PY) -m nrcopilot.rag.index build

train: index  ## Train the anomaly detector and RCA classifier
	$(PY) -m nrcopilot.ml.train

evaluate:  ## Score the classifier under degraded observability
	$(PY) -m nrcopilot.ml.evaluate

pipeline: index train evaluate  ## Full reproducible pipeline
	@echo ""
	@echo "  Pipeline complete. Metrics in data/artifacts/."
	@echo ""

# ---------------------------------------------------------------------------
# Quality
# ---------------------------------------------------------------------------
test:  ## Run the whole test suite with coverage
	$(PY) -m pytest tests --cov=nrcopilot --cov-report=term-missing

test-fast:  ## Run unit tests only
	$(PY) -m pytest tests/unit -q

lint:  ## Lint with ruff
	$(PY) -m ruff check src tests

format:  ## Auto-fix lint and format
	$(PY) -m ruff check --fix src tests
	$(PY) -m ruff format src tests

typecheck:  ## Type-check with mypy
	$(PY) -m mypy

check: lint typecheck test  ## Everything CI runs

# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------
serve:  ## Run the FastAPI app (production transport)
	$(PY) -m uvicorn nrcopilot.api.app:app_instance --host 0.0.0.0 --port $(PORT)

serve-dev:  ## Run the dependency-free server (no FastAPI needed)
	$(PY) -m nrcopilot.api.devserver --port $(PORT)

demo: index train  ## One command from clone to a running UI
	@echo ""
	@echo "  Open http://localhost:$(PORT)/ and click 'Load sample'."
	@echo ""
	@$(MAKE) serve

# ---------------------------------------------------------------------------
# Documentation
# ---------------------------------------------------------------------------
docs:  ## Build the architecture PDF
	$(PY) scripts/build_docs.py

# ---------------------------------------------------------------------------
# DVC
# ---------------------------------------------------------------------------
dvc-init:  ## Initialise DVC if this clone has no .dvc directory
	@test -d .dvc || (dvc init --no-scm -q && echo "  DVC initialised")

dvc-repro: dvc-init  ## Reproduce the DVC pipeline
	dvc repro

# ---------------------------------------------------------------------------
# Docker
# ---------------------------------------------------------------------------
docker:  ## Build the container image
	docker build -f docker/Dockerfile -t nr-copilot:latest .

docker-run: docker  ## Build and run the container
	docker run --rm -p $(PORT):8080 nr-copilot:latest

compose:  ## Bring up the full stack (API + MLflow)
	docker compose -f docker/docker-compose.yml up --build

# ---------------------------------------------------------------------------
# Cleaning
# ---------------------------------------------------------------------------
clean:  ## Remove caches and build output
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -rf .pytest_cache .mypy_cache .ruff_cache htmlcov .coverage build dist *.egg-info

distclean: clean  ## Also remove generated data, models and indexes
	rm -rf data/artifacts data/uploads data/samples mlruns
