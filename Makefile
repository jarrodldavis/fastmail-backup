.PHONY: build test export export-op

EXPORT_OUTPUT ?= /export

build:
	docker compose build

test:
	docker compose run --rm test pytest

export:
	docker compose run --rm app export --output $(EXPORT_OUTPUT)

export-op:
	op run --env-file .env -- docker compose run --rm -e FASTMAIL_API_TOKEN app export --output $(EXPORT_OUTPUT)
