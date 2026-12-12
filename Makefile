PYTHON ?= python3
BUNDLE ?=

ifdef BUNDLE
ASAR_ARG := --asar $(BUNDLE)
endif

.PHONY: help test status patch dry-run verify revert clean

help:
	@echo "make test     offline unit tests (synthetic archives, no sudo)"
	@echo "make status   inspect the installed bundle"
	@echo "make patch    apply the patch to the installed bundle"
	@echo "make dry-run  build and verify, install nothing"
	@echo "make verify   deep verification of the installed bundle"
	@echo "make revert   restore the managed pristine backup"
	@echo "make clean    drop __pycache__"
	@echo "add BUNDLE=/path/app.asar to operate on a copy"

test:
	$(PYTHON) tests/test_gptcloser.py

status:
	./gptcloser.py status $(ASAR_ARG)

patch:
	./gptcloser.py patch $(ASAR_ARG)

dry-run:
	./gptcloser.py patch --dry-run $(ASAR_ARG)

verify:
	./gptcloser.py verify --deep $(ASAR_ARG)

revert:
	./gptcloser.py revert $(ASAR_ARG)

clean:
	rm -rf __pycache__ tests/__pycache__
