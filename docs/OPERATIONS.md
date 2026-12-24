# Operations and configuration

This is the operator source of truth for runtime paths, configuration
precedence, ingestion maintenance, recovery boundaries, EWS readiness, and
troubleshooting. Run commands from the repository root unless noted otherwise.

## Configuration sources and precedence

Most settings and their defaults are defined in
`mailarium/platform/settings.py`. These are read elsewhere:

| Variables | Read in | When |
| --- | --- | --- |
| `MAILARIUM_*` | `platform/repo_paths.py` | on use |
| `EWS_*` and the named credential variables | `mailbox/policy.py`, `mailbox/accounts.py` | on use |
| `INGEST_BATCH_COOLDOWN`, `INGEST_WAL_CHECKPOINT_INTERVAL`, `INGEST_CHECKPOINT_BUSY_TIMEOUT_MS`, `INGEST_RECORD_OLM_SHA256` | `ingestion/` | per ingest |
| `ATTACHMENT_OCR_LANG`, `ATTACHMENT_OCR_PSM`, `ATTACHMENT_PDF_OCR_MAX_PAGES` | `ingestion/attachments/` | on use |
| `SPACY_AUTO_DOWNLOAD`, `SPACY_AUTO_DOWNLOAD_DURING_INGEST` | `ingestion/api.py` | per ingest |
| `SCAN_SESSION_TTL` | `retrieval/scan_session.py` | on use |
| `TZ` | `investigation/temporal_analysis.py` | on use |
| `OLM_MAX_XML_BYTES`, `OLM_MAX_XML_FILES`, `OLM_MAX_TOTAL_XML_BYTES` | `ingestion/olm/parser.py` | per ingest |
| `ENTITY_TEXT_MAX_CHARS` | `ingestion/enrichment/language_analytics.py` | at import |
| `MPS_CACHE_CLEAR_ENABLED`, `MPS_CACHE_CLEAR_INTERVAL` | `retrieval/multi_vector_embedder.py` | on use |

A value read at import can come too early for `.env`; set it in the process
environment. All variables are described in [runtime tuning](RUNTIME_TUNING.md) or below.

The CLI, ingestion entry point, and MCP
server load `.env` when they start (inside their `main()` functions), without
replacing variables already present in the process. Streamlit does not load `.env`; it
uses the launch environment and optional validated path overrides entered in
its sidebar.

For the entry points that load `.env`, effective settings resolve in this
order:

1. an explicit process environment value;
2. the corresponding value loaded from `.env`;
3. the selected `RUNTIME_PROFILE` or `MCP_MODEL_PROFILE` default; and
4. the application default in `mailarium/platform/settings.py`.

Field-specific environment variables override profile values. The tracked
`.env.example` is the starting template, not a record of the effective
runtime. Use ingestion startup logs or MCP
`email_admin(action="diagnostics")` to inspect resolved model, device, batch,
retrieval-stage, and profile settings.

For Streamlit, export the required variables first or provide them in the
launch command:

```bash
VECTOR_INDEX_PATH=private/runtime/current/vector-index \
SQLITE_PATH=private/runtime/current/email_metadata.db \
python -m streamlit run mailarium/web_app.py --server.address 127.0.0.1
```

## Runtime data and paths

Use this layout in a source checkout:

```text
private/
├── ingest/archive.olm
├── runtime/current/email_metadata.db
├── runtime/current/vector-index/
└── exports/
```

`SQLITE_PATH` selects the canonical SQLite archive.
`VECTOR_INDEX_PATH` selects derived index files. Relative source-checkout
paths resolve below the repository root and must remain in an allowed runtime
root. An empty value means the default. `~` stands for your home directory in
runtime, output, and read paths. A relative read path is looked up in the
working directory first, then below the repository root or runtime home.

An installed package resolves relative runtime data below the operating
system's per-user data directory. Set an absolute `MAILARIUM_RUNTIME_HOME` to
override that base. Additional roots must also be absolute:

- `MAILARIUM_ALLOWED_RUNTIME_ROOTS` for databases and indexes;
- `MAILARIUM_ALLOWED_LOCAL_READ_ROOTS` for local inputs; and
- `MAILARIUM_ALLOWED_OUTPUT_ROOTS` for exports.

In a source checkout, configured runtime and local-read roots extend the
built-in `private/` and `data/` roots; for output only `private/` is built in.
For installed runtime storage, configured runtime roots extend
`MAILARIUM_RUNTIME_HOME`. An installed operator should configure explicit
absolute local-read and output roots before using file import or export tools.
No override disables path validation. Output creation rejects paths outside the
allowlist and does not overwrite existing files.

## First and incremental ingestion

Begin with a bounded run:

```bash
mailarium-ingest private/ingest/archive.olm --max-emails 200
```

After checking the resulting archive, run a complete or incremental ingest:

```bash
mailarium-ingest private/ingest/archive.olm
mailarium-ingest private/ingest/archive.olm --incremental
```

`--incremental` skips source records already committed to SQLite. Attachment
and entity extraction are optional ingest stages; see
[attachment support](ATTACHMENT_SUPPORT.md) before enabling rich-format parsing
or OCR. Re-running with `--extract-attachments` or `--extract-entities`, with
or without `--incremental`, adds attachment text and entities to messages that
were stored without them; existing body vectors are kept.

## Offline operation

Pre-seed required Hugging Face and spaCy models before disconnecting the
machine. Set both spaCy controls to prevent an ingestion-triggered model
download:

```dotenv
RUNTIME_PROFILE=offline-test
EMBEDDING_LOAD_MODE=local_only
SPACY_AUTO_DOWNLOAD_DURING_INGEST=0
SPACY_AUTO_DOWNLOAD=0
```

`SPACY_AUTO_DOWNLOAD_DURING_INGEST=0` prevents ingestion from initiating the
download path when models are absent. `SPACY_AUTO_DOWNLOAD=0` prevents the
downloader from fetching models if it is invoked. When spaCy models are
unavailable, entity extraction falls back to the built-in regex extractor.
Local-only embedding mode fails if required embedding or reranking weights are
absent.

See [runtime tuning](RUNTIME_TUNING.md) for profiles, pinned model identities,
devices, retrieval stages, and performance controls.

## Index maintenance and recovery

Explicit SQLite paths supplied to body, metadata, analytics, or entity
maintenance operations pass through the same runtime-root allowlist as normal
ingestion. Add an absolute root with `MAILARIUM_ALLOWED_RUNTIME_ROOTS` before
maintaining a synthetic or operator-approved archive outside the defaults.

SQLite remains canonical during index maintenance. Retain the original `.olm`
and take a consistent SQLite backup before resetting or reconstructing derived
state.

```bash
mailarium-ingest private/ingest/archive.olm --reembed --resume
mailarium admin reset-index --yes
```

`--reembed --resume` reconstructs vector state from stored corrected text
while retaining matching committed vectors. `reset-index` (like
`mailarium-ingest --reset-index`) removes the dense and sparse vectors of the
configured runtime and marks every message as not yet vectorized; confirm the
resolved paths before accepting it. `--reembed` rebuilds body and
attachment-text vectors from SQLite. Image-embedding vectors need the original
image bytes: ingest the original `.olm` again with `--embed-images` to restore
them. Neither `--reembed` nor `--reprocess-degraded-attachments` creates them.
Ingesting again after `reset-index` also restores the text vectors, from the
text stored in SQLite.

The first program of a newer release that opens an older archive upgrades its
schema in one transaction. A failed or interrupted upgrade leaves the archive
as it was. Other programs wait for the upgrade and report a locked database if
it takes longer than their timeout, usually five seconds. An archive written
by a newer release is refused and not changed.

Analytics backfills read at most 256 candidate messages per page and aggregate
their attachment and segment surfaces together. Completed pages remain durable
if the job stops; running the backfill again selects records still missing
analytics.

For a fully clean source-checkout ingestion reset, inspect the destructive
repository helper first:

```bash
bash scripts/ops/clean_ingest_reset.sh --dry-run
bash scripts/ops/clean_ingest_reset.sh --yes
```

The helper preserves `private/files/`, `private/context.md`,
`private/ingest/`, and `private/README.local.md`. It deletes listed runtime
stores, ledgers, run history, stale `data/` databases and indexes, and common
workspace caches. The dry run is the required way to confirm the exact
candidate paths before using `--yes`.
It refuses while an MCP server holds `mcp_server.lock`, while any other process
has a database open, and while a metadata database holds evidence items or mailbox (EWS) state; deleting that database
also deletes the custody chain. Export what you need first, then pass
`--discard-evidence` to purge it.

The repository does not automate backup, restore, retention, encryption at
rest, or disaster recovery. Copy the original archive and a quiescent SQLite
database with operating-system tools appropriate to the storage environment.
After restoration, rebuild derived indexes and verify important records against
the original source.

## EWS operation

EWS is optional and disabled by default. Account configuration stores an HTTPS
endpoint, authentication mode, selected folders, and a credential reference.
Credential values remain in the named environment variables.

Run a local readiness check before network activity:

```bash
mailarium mailbox readiness --account ACCOUNT_ID
```

Readiness validates local configuration and credential references without
performing network I/O. Remote reads require both account read enablement and
`EWS_READ_ENABLED=true`. Writes require account write enablement and
`EWS_WRITE_ENABLED=true`. Attachment bodies additionally require
`EWS_ATTACHMENT_CONTENT_ENABLED=true` and the sync
`--include-attachment-content` option.

Set bounded EWS limits in the process environment when the defaults are not
appropriate:

- `EWS_MAX_SYNC_ITEMS`;
- `EWS_MAX_ATTACHMENT_BYTES`;
- `EWS_MAX_ATTACHMENTS_PER_ITEM`;
- `EWS_MAX_ATTACHMENT_TOTAL_BYTES_PER_ITEM`;
- `EWS_MAX_ATTACHMENT_TOTAL_BYTES_PER_SYNC`; and
- `EWS_REQUEST_TIMEOUT_SECONDS`.

`EWS_FILL_PREVIEWS_ONLY=true` restricts a sync to completing archived
messages whose stored body is only Outlook's ~256-character export preview:
Message-ID, sender and date must match, and the remote body must begin with
the preview. Every other item is counted as `skipped_items` and leaves the
archive unchanged; the folder cursor still advances past it.

An attachment over a size, count, or per-sync byte limit is stored as metadata
only (`extraction_state=binary_only`, `failure_reason` names the limit) and
counted as `attachments_metadata_only`. Files postponed only by the per-sync
limit (`attachment_content_exceeds_sync_budget`) are loaded by later syncs that
request attachment content, as far as their limit allows. Calendar, contact, and task items in
mail folders are skipped and counted as `skipped_items`; selecting the
`calendar`, `contacts`, or `tasks` folder still fails the sync.

A sync adds what Exchange delivers and leaves the rest of an archived message
alone: thread topic, references, display names, extracted attachment text and
image vectors stay. An empty remote body never replaces an archived one, and an
attachment that came from the OLM export stays when the mailbox no longer has
it. A single item that Exchange cannot deliver is listed with its error code
under `unavailable` and skipped. A folder that fails is reported with `error`
while the other folders continue; the command then exits with status 1.

Attachments that the OLM export left without content
(`failure_reason=attachment_payload_unresolved`) can be recovered from EWS
without touching bodies or any other archive data:

```bash
EWS_ATTACHMENT_CONTENT_ENABLED=true mailarium mailbox fetch-attachments --account ACCOUNT_ID --out DIR
mailarium-ingest ARCHIVE.olm --reprocess-degraded-attachments --attachment-overlay DIR
```

`fetch-attachments` walks every mail folder (or the `--folder` selection) from
an in-memory watermark, matches items by Message-ID, pairs attachments by name,
and writes `DIR/<email_uid>/<index:03d>__<name>` plus `DIR/manifest.jsonl`.
It writes nothing to SQLite, the vector index, or stored sync cursors, applies
the per-file and per-sync attachment byte limits, and skips files a previous
run already downloaded. The reprocessing run then handles only the emails with
a subdirectory in `DIR`.

Use the local interactive CLI to approve or reject proposals. MCP may inspect
and execute an already approved proposal, but cannot approve one. A proposal
needs a target that was synchronized in its current version. The approval
screen names the affected message (subject, sender, recipients, or the text of
a draft) above the raw proposal; control and direction characters appear there
as escapes. No update or deletion sends a read receipt. See the
[CLI reference](CLI_REFERENCE.md) for account, sync, triage, proposal, and
reconciliation commands.

## Backup and disclosure checks

Back up at least:

- the original `.olm` or other controlled source;
- the SQLite database; and
- the effective non-secret configuration needed to reconstruct the runtime.

Derived indexes may be rebuilt and do not replace those backups. Exports,
SQLite files, indexes, and logs can contain mailbox data. Keep them under
private storage, review them before sharing, and apply the
[privacy and redaction](PRIVACY_AND_REDACTION.md) guidance.

## Troubleshooting

- **No indexed messages:** confirm the `.olm` path is readable and the
  configured SQLite and vector paths are writable. Retry with
  `--max-emails 200`.
- **MCP cannot start:** use the intended environment interpreter, confirm the
  resolved absolute paths, and check whether another live MCP process holds the
  archive lock. Stale process locks are detected during startup.
- **Search or model loading fails:** inspect
  `email_admin(action="diagnostics")`, then check the runtime profile, model
  identity and revision, load mode, device, and derived-index state.
- **Entity extraction tries to use the network:** set both spaCy no-download
  controls shown above and confirm the effective environment before ingestion.
- **EWS readiness fails:** correct local account configuration, the HTTPS
  endpoint, selected folders, credential references, and process gates before
  attempting a sync.
- **PDF export returns HTML:** HTML is the baseline export. Install and verify
  WeasyPrint in the active environment before relying on PDF output.
- **An export path is rejected:** use an absolute path inside
  `MAILARIUM_ALLOWED_OUTPUT_ROOTS` or a source-checkout path below
  `private/`; choose a path that does not already exist.

Local checks cannot establish live EWS interoperability, model-download
availability, manual browser behavior, remote deployment, or publication.
