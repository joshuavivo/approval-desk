PYTHON ?= python3.11

install:
	$(PYTHON) -m venv .venv
	.venv/bin/pip install -q -e '.[dev]'

test:
	scripts/with-pg.sh .venv/bin/pytest -q

eval:
	scripts/with-pg.sh .venv/bin/python -m desk.evaluate

demo:
	scripts/with-pg.sh .venv/bin/python -m desk.demo

eval-model:  # needs Ollama and the model (ollama pull qwen3:8b)
	scripts/with-pg.sh .venv/bin/python -m desk.evaluate_model

web:  # http://127.0.0.1:8140, needs Ollama; without it: make web MODEL=scripted
	scripts/with-pg.sh .venv/bin/python -m desk.web $(if $(MODEL),--model $(MODEL)) $(if $(PORT),--port $(PORT))

mutations:
	scripts/with-pg.sh .venv/bin/python scripts/mutation_check.py

.PHONY: install test eval eval-model demo web mutations
