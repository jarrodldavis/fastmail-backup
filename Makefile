.PHONY: build test export export-op profile profile-op

EXPORT_OUTPUT ?= /export

build:
	docker compose build

test:
	docker compose run --rm test pytest

export:
	docker compose run --rm app export --output $(EXPORT_OUTPUT)

export-op:
	op run --env-file .env -- docker compose run --rm -e FASTMAIL_API_TOKEN app export --output $(EXPORT_OUTPUT)

profile:
	mkdir -p export/profiles
	docker compose run --rm profile record -o /export/profiles/$$(date -u +%Y%m%dT%H%M%SZ).svg -- fastmail-backup export --output $(EXPORT_OUTPUT)

profile-op:
	mkdir -p export/profiles
	op run --env-file .env -- docker compose run --rm -e FASTMAIL_API_TOKEN profile record -o /export/profiles/$$(date -u +%Y%m%dT%H%M%SZ).svg -- fastmail-backup export --output $(EXPORT_OUTPUT)
