# Fastmail Backup

Docker-first Fastmail JMAP mail exporter. It writes raw messages as pristine
`.eml` files and stores Fastmail/JMAP state in JSON sidecars.

## Setup

```sh
cp .env.example .env
```

Put your Fastmail API token in `.env`:

```sh
FASTMAIL_API_TOKEN=fmu1-...
```

Build the image:

```sh
docker compose build
```

## Export

```sh
docker compose run --rm app export --output /export
```

The host receives artifacts in `./export`. Dependencies and caches stay inside
Docker.

## Dry Run

Dry-run writes a complete sample export without contacting Fastmail or requiring
a token:

```sh
docker compose run --rm app export --dry-run --output /export
```

## Tests

```sh
docker compose run --rm test pytest
```

If you already have Python 3.12 available locally:

```sh
python -m pip install -e ".[dev]"
pytest
```

## Output Layout

```text
manifest.json
mailboxes.json
messages.ndjson
threads.ndjson
errors.ndjson
mail/YYYY/MM/YYYY-MM-DDTHHMMSSZ__<emailId>__<slug>.eml
mail/YYYY/MM/YYYY-MM-DDTHHMMSSZ__<emailId>__<slug>.json
```

The `.eml` files are the exact raw RFC 5322 blobs returned by JMAP. Sidecar JSON
is authoritative for labels, mailbox ids, keywords, pin status, snooze status,
memo links, hashes, and export audit metadata.
