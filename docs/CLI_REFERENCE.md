# CLI reference

Mailarium installs `mailarium` for archive operations and `mailarium-ingest`
for archive construction and maintenance. Use the active environment for the
authoritative command schema:

```bash
mailarium --help
mailarium-ingest --help
mailarium mailbox --help
```

The source-checkout forms are `python -m mailarium.cli` and
`python -m mailarium.ingest`.

## Archive operations

```bash
mailarium search "invoice from vendor" --sender billing@example.test --scope finance --hybrid
mailarium browse --page 1 --page-size 20 --folder Inbox
mailarium analytics stats
mailarium export report --output private/exports/report.html
mailarium evidence list --category decision --min-relevance 3
mailarium evidence list --limit 100 --offset 100
mailarium topics build --n-topics 20
```

The root command accepts `--vector-index-path`, `--sqlite-path`, and
`--log-level`. Search, output, and maintenance options are defined by each
subcommand. Output paths must stay in configured allowlisted roots and do not
overwrite existing files.

`training fine-tune` and `mailbox accounts configure` need no ingested archive;
`configure` creates the database only at the configured path, not at a missing
`--sqlite-path`.

`training fine-tune` exits 1 unless it completes, and `--reextract-entities`
exits 1 when no entity extractor is available. `evidence verify` exits 0 once the
check has run, also when quotes fail it; read the reported verdict and counts.

A quote is verified only when it occurs literally in the subject or body text of
its message. Whitespace, hyphenated line breaks, typographic quotation marks and
dashes, and the Unicode form of umlauts may differ; case, punctuation, numbers
with their signs and separators, and word boundaries may not. Similar wording is
listed separately and does not count as verified. `evidence verify` also reports
items whose stored content hash no longer matches. The custody log is an ordinary
database table: it documents changes, but it does not protect against tampering.

`search --format json` returns all requested results with their full text; the MCP
response budgets do not apply.

`mailarium export thread <ID>` accepts an Exchange conversation id, an inferred
thread id, or the uid of any email in the thread. Archives without Exchange
conversation ids (IMAP/POP accounts) are threaded through In-Reply-To and
References headers; run `mailarium-ingest <archive.olm> --reingest-metadata`
once to link archives ingested before this existed.

## Ingestion and maintenance

```bash
mailarium-ingest private/ingest/archive.olm --max-emails 200
mailarium-ingest private/ingest/archive.olm --incremental --extract-attachments --extract-entities
mailarium-ingest private/ingest/archive.olm --reembed --resume
mailarium admin reset-index --yes
```

`--reset-index` and `mailarium admin reset-index --yes` affect derived vector
state: both clear the dense and sparse vectors and mark every message as not yet
vectorized, so the next `--reembed` or `--incremental` run rebuilds them. Confirm
the target paths before using them. SQLite remains canonical.

Maintenance operations (`--reset-index`, `--reembed`, the `--reingest-*` flags,
`--reextract-entities` and `--reprocess-degraded-attachments`) run one at a time.
They cannot be combined with `--dry-run`, `--max-emails`, `--incremental`,
`--extract-attachments`, `--extract-entities` or `--embed-images`. They need an
existing database and exit 2 without creating one; only a normal ingest creates
it.

## EWS mailbox

EWS is optional and disabled by default. Configuration stores an HTTPS endpoint,
authentication mode, selected folders, and a reference to credential environment
variables, never the credential values themselves.

```bash
mailarium mailbox accounts configure \
  --account local-exchange \
  --mailbox mailbox@example.test \
  --endpoint https://exchange.example.test/EWS/Exchange.asmx \
  --auth ntlm \
  --credential-ref basic-env:EWS_USER:EWS_PASSWORD \
  --folder inbox \
  --read-enabled

mailarium mailbox readiness --account local-exchange
```

Remote reads require both account read enablement and `EWS_READ_ENABLED=true`.
Writes also require account write enablement and `EWS_WRITE_ENABLED=true`.
Attachment content additionally needs `EWS_ATTACHMENT_CONTENT_ENABLED=true` and
the sync `--include-attachment-content` flag. The process bounds are
`EWS_MAX_SYNC_ITEMS`, `EWS_MAX_ATTACHMENT_BYTES`,
`EWS_MAX_ATTACHMENTS_PER_ITEM`, `EWS_MAX_ATTACHMENT_TOTAL_BYTES_PER_ITEM`,
`EWS_MAX_ATTACHMENT_TOTAL_BYTES_PER_SYNC`, and
`EWS_REQUEST_TIMEOUT_SECONDS`. `EWS_FILL_PREVIEWS_ONLY=true` limits a sync to
filling archived messages stored only as Outlook's export preview.

```bash
export EWS_USER='external-runtime-value'
export EWS_PASSWORD='external-runtime-value'
export EWS_READ_ENABLED=true
mailarium mailbox sync --account local-exchange
mailarium mailbox fetch-attachments --account local-exchange --out private/ingest/ews-attachments
mailarium-ingest private/ingest/archive.olm --reprocess-degraded-attachments \
  --attachment-overlay private/ingest/ews-attachments
mailarium mailbox triage --account local-exchange --create-proposals
mailarium mailbox proposals list --state pending
```

The local interactive CLI is the only approval and rejection surface. An
approved proposal can be executed only after `EWS_WRITE_ENABLED=true`. A
connection failure before the request reaches Exchange leaves the proposal
retryable, so it can be executed again. Uncertain draft and send outcomes are
handled through `mailarium mailbox reconcile`. For other uncertain operations,
check the mailbox, then close the proposal with `mailarium mailbox resolve
<proposal-id> --outcome executed|not-executed` (interactive terminal only;
run `mailbox sync` afterwards) and create a new proposal if needed. These commands do
not establish that a live EWS server is reachable or that a write succeeded.
