PYTHONPATH ?= src
PYTHON ?= python3

.PHONY: test demo bench fault-replay serve clean

test:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m unittest discover -s tests -p "test_*.py" -v

demo:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m textile_loom_select.cli demo

bench:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m textile_loom_select.cli bench --items 400

fault-replay:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m textile_loom_select.cli fault-replay

serve:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m textile_loom_select.cli serve --host 0.0.0.0 --port 8000

clean:
	rm -rf __pycache__ .pytest_cache src/**/__pycache__ tests/__pycache__
