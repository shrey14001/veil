PY := .venv/bin/python
Q ?= Who are the top 3 customers by overdue amount, and how do we contact them?

.PHONY: setup serve test test-e2e leak-test bench demo-cli demo-sdk extension landing up down clean

## One command: virtualenv, dependencies, NER model, sample data, extension bundle
setup:
	@command -v uv >/dev/null 2>&1 && uv venv --python 3.12 .venv || python3 -m venv .venv
	@command -v uv >/dev/null 2>&1 && uv pip install --python $(PY) -e ".[search,dev]" || $(PY) -m pip install -e ".[search,dev]"
	$(PY) -m spacy download en_core_web_sm || echo "NER model not installed: Veil falls back to rules + gazetteer"
	$(PY) data/generate_dataset.py
	$(PY) extension/build.py
	@echo "\nReady. Next: make serve  (then open http://127.0.0.1:8765/demo)"

## Local service: extension companion + SDK demo + log viewer on http://127.0.0.1:8765
serve:
	$(PY) -m veil.cli serve

## Unit + leakage tests (no network, no API key)
test:
	$(PY) -m pytest -q -m "not e2e"

## Chrome extension end-to-end on MockChat (needs: $(PY) -m playwright install chromium)
test-e2e: extension
	$(PY) -m pytest -q -m e2e

## Everything that proves no raw PII leaves the boundary
leak-test: extension
	$(PY) -m pytest -v tests/test_leakage.py tests/test_extension_e2e.py

## OpenSearch + Postgres for the log benchmark (docker), then 1M-event benchmark
up:
	docker compose up -d
down:
	docker compose down
bench:
	$(PY) logsearch/benchmark.py --docs 1000000 --runs 200

## SDK from the terminal: three views in your shell
demo-cli:
	$(PY) -m veil.cli ask data/customers.xlsx "$(Q)" --show-payload

## SDK walkthrough in four acts (works offline; uses ANTHROPIC_API_KEY / GEMINI_API_KEY if set)
demo-sdk:
	$(PY) examples/sdk_demo.py

## Installable extension build: extension/ (load unpacked) + dist/veil-extension.zip
extension:
	$(PY) extension/build.py
	@mkdir -p dist && cd extension && zip -qr ../dist/veil-extension.zip . -x "build.py" && echo "wrote dist/veil-extension.zip"

## Static copy of the landing page
landing:
	@mkdir -p landing && sed 's#/static/style.css#style.css#' veil/server/static/index.html > landing/index.html && cp veil/server/static/style.css landing/ && echo "wrote landing/index.html"

clean:
	rm -rf .scratch dist .pytest_cache
