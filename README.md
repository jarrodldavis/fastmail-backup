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

Alternatively, if the 1Password CLI is available in the execution environment,
configure a lookup instead:

```sh
FASTMAIL_API_TOKEN_1PASSWORD_ITEM=Fastmail
FASTMAIL_API_TOKEN_1PASSWORD_FIELD=api token
```

This runs `op item get "<item>" --reveal --fields "<field>"` and uses the
revealed value as the API token.

For Docker runs, you can keep the 1Password CLI on the host by using a
1Password secret reference in `.env`:

```sh
FASTMAIL_API_TOKEN=op://Private/Fastmail/api token
```

Then run:

```sh
make export-op
```

That target runs `op run --env-file .env -- docker compose run ...` and forwards
the resolved token into the container.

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

Progress is printed to stderr while the export runs. Use `--quiet` to suppress
progress output while keeping the final completion summary:

```sh
docker compose run --rm app export --quiet --output /export
```

Exports resume by default: if a matching `.eml` and sidecar JSON already exist,
the exporter skips that raw download while refreshing the sidecar and aggregate
indexes from current JMAP metadata. Use `--no-resume` to force every message to
download again.
Messages are scanned oldest-first so new incoming mail is encountered at the
end of a run rather than shifting the already-resumed historical pages.

Raw message downloads run concurrently with a balanced default of 8 workers.
An experimental `--blob-clients` option can spread blob downloads across a
small pool of HTTP clients while keeping JMAP metadata calls on the primary
client. HTTP/2 is enabled by default; use `--no-http2` only for transport
benchmarking:

```sh
docker compose run --rm app export --download-workers 8 --blob-clients 1 --page-size 500 --output /export
```

The page size is capped automatically when the JMAP session advertises a lower
`maxObjectsInGet` limit. Checkpoints are written every 1000 attempted messages
by default; use `--checkpoint-interval 0` to disable periodic checkpoints.

## Profiling

Profiling is optional and uses a separate Docker target with `py-spy`; the
normal runtime image does not include profiling tools. To capture a flamegraph
while running the export:

```sh
make profile
```

For 1Password-backed runs:

```sh
make profile-op
```

Flamegraphs are written to `export/profiles/<timestamp>.svg`. Profiling runs use
the same export command and write the same root indexes and `runs/<runId>/`
metadata as normal runs.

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
runs/<runId>/manifest.json
runs/<runId>/errors.ndjson
mail/YYYY/MM/YYYY-MM-DDTHHMMSSZ__<encodedEmailId>__<slug>.eml
mail/YYYY/MM/YYYY-MM-DDTHHMMSSZ__<encodedEmailId>__<slug>.json
```

The `.eml` files are the exact raw RFC 5322 blobs returned by JMAP. Sidecar JSON
is authoritative for labels, mailbox ids, keywords, pin status, snooze status,
memo status, hashes, and export audit metadata.
JMAP email ids are percent-encoded in filenames so distinct ids cannot collapse
to the same path.
The root manifest and NDJSON files are the latest export view. Timestamped
`runs/<runId>/` directories keep lightweight per-run manifest and error history
without duplicating the large message and thread indexes.
Manifests include aggregate `metrics` for page fetches, resume checks, blob
downloads, file writes, checkpoint writes, and downloaded bytes.

## Fastmail Feature Notes

Fastmail documents snoozed messages as messages moved to a mailbox named
`Snoozed`; third-party protocols can view them there but cannot configure
snooze. The exporter records snoozed membership when that mailbox is present,
but leaves `snooze.datetime` as `null` unless a future readable API field is
found.

Fastmail documents private memos in third-party mail apps as regular replies in
a folder called `Memos`. The exporter preserves them as ordinary `.eml` files
and marks `memo.is_memo` in the JSON sidecar while retaining standard
`threadId`, `inReplyTo`, and `references` fields for association.
