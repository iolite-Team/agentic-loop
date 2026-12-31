.PHONY: test doctor dry-run once daemon

test:
	python3 -m unittest discover -s tests -v
	python3 -m unittest discover -s tui/tests -v

doctor:
	python3 loop.py --doctor

dry-run:
	python3 loop.py --dry-run

once:
	python3 loop.py --once

daemon:
	python3 loop.py --daemon
