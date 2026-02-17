.PHONY: test test-verbose hook-install

test:
	. .venv/bin/activate && pytest -q

test-verbose:
	. .venv/bin/activate && pytest -v

hook-install:
	./scripts/install_precommit_hook.sh
