PYTHON ?= python3

.PHONY: test
test:
	$(PYTHON) -SB -m unittest discover -s tests -b
