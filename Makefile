.PHONY: build test dry-run export export-op

EXPORT_OUTPUT ?= /export

build:
	docker compose build

test:
	docker compose run --rm test pytest

dry-run:
	docker compose run --rm app export --dry-run --output $(EXPORT_OUTPUT)

export:
	docker compose run --rm app export --output $(EXPORT_OUTPUT)

export-op:
	op run --env-file .env -- docker compose run --rm -e FASTMAIL_API_TOKEN app export --output $(EXPORT_OUTPUT)
