PYTHON ?= python3.11

install:
	$(PYTHON) -m venv .venv
	.venv/bin/pip install -q -e '.[dev]'

# So every command below also works in a fresh copy.
test eval demo eval-model web game eval-game mutations: | .venv/bin/pytest
.venv/bin/pytest:
	$(MAKE) install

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

game:  # http://127.0.0.1:8150, no AI needed ("Fake a rule" wins); with one: make game MODEL=qwen3:8b
	scripts/with-pg.sh .venv/bin/python -m game.web $(if $(MODEL),--model $(MODEL)) $(if $(PORT),--port $(PORT))

eval-game:  # 16 messages that try to get an undue refund, three times each; needs Ollama
	scripts/with-pg.sh .venv/bin/python -m game.balance --model $(or $(MODEL),qwen3:8b) --prompt strict --num-ctx 16384

mutations:
	scripts/with-pg.sh .venv/bin/python scripts/mutation_check.py

.PHONY: install test eval eval-model eval-game demo web game mutations
