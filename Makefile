.DEFAULT_GOAL := help

PACKER ?= packer

define PRINT_HELP_PYSCRIPT
import re, sys

for line in sys.stdin:
	match = re.match(r'^([a-zA-Z_-]+):.*?## (.*)$$', line)
	if match:
		target, help = match.groups()
		print("%-20s %s" % (target, help))
endef
export PRINT_HELP_PYSCRIPT

.PHONY: help
help: ## Show this help
	@python -c "$$PRINT_HELP_PYSCRIPT" < $(MAKEFILE_LIST)

.PHONY: install-hooks
install-hooks: ## Install the git hooks from hooks/
	mkdir -p .git/hooks
	ln -sf ../../hooks/pre-commit .git/hooks/pre-commit

.PHONY: bootstrap
bootstrap: install-hooks ## Install the dependencies into the active virtualenv
	pip install --upgrade pip setuptools
	pip install -r requirements-dev.txt

.PHONY: lint
lint: ## Check formatting and run the linters, without changing files
	black --check .
	pylint al2023_ecs packer-build.py tests
	shellcheck provision.sh hooks/pre-commit
	$(PACKER) fmt -check -diff .
	$(PACKER) init .
	$(PACKER) validate -var-file=tests/fixtures/validate.pkrvars.json .

.PHONY: format
format: ## Reformat the Python and Packer files
	black .
	$(PACKER) fmt .

.PHONY: test
test: ## Run the unit tests
	pytest -v tests

.PHONY: clean
clean: ## Remove caches and build outputs
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -rf .pytest_cache packer_cache manifest.json build-facts.json
