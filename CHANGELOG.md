# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows semantic versioning principles for public interfaces.

## [Unreleased]

### Changed

- Unknown values of `RUNTIME_PROFILE`, `EMBEDDING_LOAD_MODE` and
  `MCP_MODEL_PROFILE` are now an error instead of silently becoming the
  default. Unreadable numbers and booleans are logged. `OLM_MAX_*` and
  `MPS_CACHE_CLEAR_*` are now also read from `.env`.
- An evidence quote counts as verified only when the message contains it
  literally, as whole words with the same case, punctuation and numbers. Run
  `mailarium evidence verify` once: some quotes may lose their mark. The check
  names every item whose mark changed and compares the stored content hashes.
- MCP tools refuse filters that the selected mode would ignore, page thread
  lookups, proposals and categories, and name everything a shortened answer
  leaves out. Only one ingest, maintenance or mailbox sync job runs at a time.
- An archive written by a newer release is refused and not changed. Schema
  upgrades run in one transaction.
- Archive schema 37: an index for the check of the embedding model, and a mark
  for messages without entities, so that `--incremental --extract-entities`
  does not analyse them again. An archive is upgraded when it is first opened;
  earlier releases then refuse it, so make a backup before.
- Attachment text is stored once. The table `attachment_surfaces` is no longer
  written or read.
- `transformers` 5.25.1 (closes CVE-2026-145808), `sentence-transformers` 6.2.0
  and `huggingface-hub` 2.8.0. `rank_bm25` is only a development dependency.
- The spreadsheet record type `time system_export` is now `time_system_export`.
- `--resume` continues only the newest unfinished run of a file of the same
  size. It starts over after a failure recorded by an earlier release and after
  `reset-index`.
- Reranked scores now use the range from 0 to 1 instead of 0.50 to 0.73, so a
  saved `min_score` for reranked searches selects differently.
- Dates in quoted mail headers without a time zone stay local times instead of
  being stored as UTC.
- The network view counts sent and received messages, not one per recipient.

- General CI runs automatically for Dependabot-authored pull requests and
  remains manually dispatchable. Read-only security checks run independently
  on pushes, pull requests and a weekly schedule; Pages deployment is manual.
- New visual identity for the web app, the Pages demo, the HTML and PDF exports
  and the README, with a new logo. Marker yellow stands only for quoted words
  that were found in the stored message. Colors, fonts and logo come from one
  module; nothing is fetched.
- The web app follows the light or dark setting of the operating system until
  the theme is switched. It started in the dark theme before.
- Inspect shows Capture finding above the message, and candidate previews start
  with the message text instead of its header. The Sources & tools menu closes
  after a page was chosen.
- A quote is marked in its source only where the literal check finds it, also
  across line breaks. Earlier the marking ignored upper and lower case.
- Evidence report, dossier, archive report and thread export share one layout.
  The evidence report lists findings one below the other instead of in a
  ten-column table, and both evidence documents mark each found quote inside
  the source message. Relevance is written as "4 of 5" instead of stars.
- Streamlit 1.68 is the minimum version, because the stylesheet matches its
  component structure.
- CLI colors are readable on light and dark terminals; categories and entity
  types are no longer colored.
- The Evidence page's inline export form now hands its filters to the Export
  page, which previews the selection first. Several web labels moved to
  sentence case.

- Reorganised internal modules into explicit platform, model, archive,
  retrieval, ingestion, investigation, mailbox, and interface packages. CLI
  commands, MCP tool schemas, the archive schema, and environment variables
  are unchanged.
- The `mailarium` and `mailarium-ingest` console scripts now target
  `mailarium.interfaces.cli.main:main` and `mailarium.interfaces.cli.ingest:main`;
  command names are unchanged.
- The MCP server loads `.env` inside `main()` instead of at import time. Code
  that imports `mailarium.mcp_server` without running it no longer loads
  `.env`.
- HTML export, report, and dossier templates ship under
  `mailarium/investigation/templates/`.

### Removed

- The publication privacy scanner is release tooling under
  `scripts/release/privacy/` and is no longer included in the wheel.
- Removed unused code: the never-returned answer-context evidence bank, topic
  model save/load (pickle), and superseded HTML regexes. The unused coverage
  floor script `scripts/check_critical_coverage.py` is gone; `verify.py pr`
  runs a local `tests/` suite when one is present.
- Removed further dead code: unused helpers, constants, loggers, package
  re-exports, dataclass fields and parameters, the never-called
  `invalidate_runtime_cache()` web hook, CSS rules no markup can match, the
  unreferenced `scripts/ops/private_runtime_current_env.sh`, the unused
  `coverage` dev dependency, stale pytest warning filters, and
  `ALPHA_KNOWN_ISSUES.md`.

### Fixed

- Charts no longer fail with "partially initialized module 'pandas'" when
  several browser sessions open the first one at the same moment.
- Data that could be lost or changed: `--resume` skipped messages that were
  parsed but not stored; `--reingest-bodies --force`, `--reingest-metadata`,
  `--reprocess-degraded-attachments` and a mailbox sync could replace full
  bodies, attachment text and identities by a preview or nothing. Existing
  content now stays unless the new source is more complete.
- Mailbox writes: an action whose outcome is unknown is never repeated by
  itself and never reported as failed. The approval screen shows the message
  or draft as it is now, with hidden characters made visible, and outdated
  targets are refused. Marking mail as read or deleting it no longer triggers a
  read receipt.
- Mailbox sync: an unreadable item or folder is reported and the rest is
  synchronized; server errors never skip mail; attachments over the budget are
  loaded by later runs; different text under one Message-ID stays separate.
- Web pages show text from messages as text. Names, subjects and bodies can no
  longer be read as Markdown or HTML.
- Ingest: one message with illegal characters, oversized values or a malformed
  attachment is skipped or marked and no longer stops the run. Vectors missing
  after `reset-index` are restored by ingesting again. A locked archive is
  waited for, an interrupted ingest stops after the current batch, and the
  vector index is published once per job and updated in place.
- Text: inline answers, lists, postscripts, short replies and forwarded
  content are no longer cut with quoted history. German dates, footers,
  headers, encodings and calendar time zones are read correctly. A legal footer
  no longer takes the text above it along, and text after an attachment inside
  a message is read. Header, HTML and address parsing takes linear time.
- Attachments: ODT, RTF, legacy Office, UTF-16 and grouped presentation text
  is extracted; expansion of Office, PDF and ZIP files is bounded; every cut is
  marked, including pages and archive members that gave no text; empty table
  cells keep their place; each chunk names its page, sheet and archive member.
- Search: filters are resolved before ranking, so rare senders, folders and
  dates are found in large archives. Repeated terms count in keyword search,
  keyword indexes need a fraction of the memory, reranked scores use the full
  range, image search works with Transformers 5, and parallel first searches
  load each model once. The web search keeps the engine's order. A search that
  could not check every match says so. Searches go on while another process
  writes or builds the index.
- Answer context shows matched passages verbatim with their offsets, marks
  quoted history as quoted and attributes it only on visible proof. A scan
  session reaches every match, not only those ranked first.
- Evidence exports show the stored text unchanged and say where each quote was
  found. The dossier lists the complete custody log of its items. An export is
  logged before its file is written, and a failed one leaves no partial file.
  The CSV makes formulas harmless for every separator.
- Analytics: addresses that differ only in case are one person, duplicates are
  searched in every subject group, actions and decisions need whole, unnegated
  trigger words, and clusters have a representative message.
- `email_report` with `type="writing"` beside a search could block the MCP
  server for good. Locks are now taken in one documented order.
- Strictly redacted reports also hide people in entity lists and response
  times, and state how much was redacted. Dates and periods stay readable.
- `scripts/ops/clean_workspace.sh` keeps database copies in `.cache/` and notes
  in `.agents/`; the reset script recognises archives by content; the release
  checks also find agent files, ledgers, private tests and mail exports.
- Word attachments keep their table content on extraction. Forms such as job
  descriptions store their text in tables and previously came out as headings
  only.
- A recovered attachment no longer keeps the failure reason stored for it
  before; a fresh extraction result replaces it.
- Reprocessing an email without the folder its attachment content came from
  no longer marks the recovered attachments as failed or deletes their
  vectors.
- Attachment text extracted during ingest and `--reprocess-degraded-attachments`
  is stored on the attachment it came from. When an earlier attachment of the
  same email had no content in the OLM export, the text of the following
  attachments was written onto the row before it.
- `--reprocess-degraded-attachments` no longer copies the whole email record
  (bodies and every attachment text) into the metadata of each recovered
  attachment chunk. On an archive with 23,000 emails this had added 2 GB to
  the SQLite file for 7,000 new chunks.
- A calendar attachment with a whitespace-only iCalendar field (for example
  `LOCATION: `) no longer raises `IndexError` when its email is read. The
  error stopped `--reembed` and any read of that message.
- Body cleaning no longer drops a short reply written above a quoted
  `From:`/`Sent:`/`To:` block. When the header followed within three lines,
  the greeting was kept and the reply text and sign-off were cut with the
  quote. Body normalization version is now 12; earlier archives keep the old
  cleaned text until their bodies are re-cleaned and re-embedded.
- EWS sync now resolves to the same canonical message as an OLM import: the
  EWS `InternetMessageId` is stored without angle brackets (as the OLM parser
  does), EWS `...Z` timestamps are compared with OLM's zone-less UTC dates as
  one instant, sender addresses are compared case-insensitively, and bodies
  that differ only in whitespace match. Previously every synced item became a
  second record.
- EWS NTLM authentication now sends channel binding tokens. The response size
  bound hid the TLS connection from `requests_ntlm`, so Exchange servers with
  Extended Protection rejected NTLM with `EWSAuthenticationError`.
- EWS sync now fills an OLM-imported message whose body is only Outlook's
  ~256-character export preview, instead of storing the full remote copy as a
  separate possible duplicate. Message-ID, sender and date must still match,
  and the remote body must begin with the stored preview.
- Attachment OCR no longer aborts the whole ingest when Tesseract or
  `pdftoppm` writes non-UTF-8 bytes to stderr; undecodable bytes are replaced.
- Ingest no longer splits one email into thousands of chunks when long
  attachment names shrink the chunk window, keeps emails whose MIME words use
  an unknown charset, counts entities once for a message stored twice in one
  batch, and embeds before taking the SQLite write lock.
- EWS sync no longer stalls on one refused item: non-mail items in mail
  folders are skipped and counted, and over-limit attachments are stored as
  metadata only (`skipped_items`, `attachments_metadata_only`). Calendar,
  contacts and tasks folders still fail closed.
- `scripts/ops/clean_ingest_reset.sh` refuses while an MCP server holds its
  lock, or while a database holds evidence, custody or mailbox state, unless
  `--discard-evidence` is given.
- Search: `min_score` compares similarity, not fused rank, when image search
  is on; reranking with `min_score` no longer refetches; topic and cluster
  filters no longer stop at 10,000 emails; keyword indexes rebuild only when
  the published index revision changes and keep one BM25 index instead of two.
- `topics build` replaces earlier topics; the MCP network graph refreshes
  after archive changes; near-duplicate detection is no longer quadratic per
  subject group; PDF dossiers report the hash of the PDF; custody records
  exports, dossiers and verification.
- MCP: `evidence_remove` is marked destructive and its custody record keeps
  the full item; reembed `batch_size` is capped at 5,000; mailbox proposals
  reject text Exchange cannot accept; diagnostics report the server's own
  paths. Installed (non-checkout) packages no longer write exports into
  site-packages. The release artifact check flags root-level dot files.
- `--reset-index` deletes only derived `*.usearch` index files and validates
  both paths first. A vector path that pointed at a data root could previously
  delete the archive and the original `.olm`.
- `--resume` resumes from the last committed batch instead of the last queued
  one, so a crash or Ctrl-C no longer skips unsaved messages.
- A failed ingest batch no longer deletes vectors of messages stored earlier.
- Searches during an ingest no longer rebuild the vector index or hold the
  SQLite write lock; they search the last published index plus not-yet-published
  rows. Paged vector reads load one page instead of the whole table, and large
  filtered searches no longer fail with "too many SQL variables".
- Body cleaning keeps text after an early "Thanks" or a `--` divider, keeps
  replies containing "… wrote …" mid-sentence, and keeps small-print text
  (`font-size:0.9em`, `opacity:0.7`). Existing archives keep the old cleaned
  text until `mailarium-ingest <olm> --reingest-bodies --force` and `--reembed`.
- Dossier and evidence-report appendices no longer strip `<addresses>` and
  `<`/`>` comparisons from plain-text bodies.
- Time charts and reports count dates in every ISO form.
- CLI output escapes Rich markup in email text, so `[/quote]` and similar no
  longer crash `search`, `browse`, `analytics` or `evidence`.
- MCP `email_admin` validates `olm_path` like `email_ingest`; MCP ingest and
  admin actions use the server's `--sqlite-path`/`--vector-index-path`.
- Date filters normalise compact forms such as `20240101` to `2024-01-01`.
- A broken PDF or Office attachment no longer aborts an ingest.
- Ingest no longer keeps raw attachment bytes for queued batches.
- Hitting `OLM_MAX_XML_FILES` or the new `OLM_MAX_TOTAL_XML_BYTES` is reported
  as an incomplete ingest (exit code 1) instead of passing silently.
- `scripts/ops/clean_workspace.sh` no longer deletes files under `private/`.

- Updated the locked dependency graph and security floors for the November
  dependency alerts, including Pillow 13 and its compatible Streamlit release.
  The dependency audit no longer suppresses the former NLTK advisory.
- Updated NumKong to 7.8.6, which fixes loading its SME kernels on macOS 14.
- Hardened untrusted archive, attachment, image, HTML, address, and body-tail
  processing with pre-decode size checks, aggregate budgets, safe ZIP-method
  restrictions, and bounded traversal. EWS response, pagination, folder
  discovery, and approved-draft identity checks now fail closed at their
  respective protocol boundaries.
- Closed report-redaction, plain-terminal, maintenance-path, local-only
  reranker, and publication privacy-scan gaps. Security floors were raised for
  dependencies with fixed releases.
- MCP tools that resolve a runtime dependency no longer fail with `NameError`,
  a regression since the 0.5 modularization.
- Thread and email HTML export and dossier generation find their templates
  again; they previously looked in a non-existent directory.
- Sender e-mail addresses are read from the nested `emailAddress` record of
  OLM sender elements; they were previously stored empty, which left sender,
  contact, network, and response-time views blank. Rebuild archives ingested
  before this fix from the `.olm` into a fresh runtime: messages without a
  Message-ID derive their identifier from the sender and would otherwise be
  stored twice.
- Re-running ingestion with `--extract-attachments` or `--extract-entities`
  now adds attachment text, attachment vectors, and entities to messages that
  are already stored, with or without `--incremental`.
- `--reembed` rebuilds attachment-text vectors from SQLite, so
  `admin reset-index` followed by `--reembed` keeps attachment search.
- `mailarium topics build` stores clusters instead of failing with
  `KeyError: 'cluster_id'`.
- Path-policy violations and a missing `.olm` file are reported as one-line
  errors before any model is loaded.
- EWS proposals whose request never reached Exchange (DNS, refused connection,
  proxy, or connect timeout) become retryable instead of uncertain.
- Raised security floors for `fsspec`, `multidict`, and `mcp` (kept below 2).
- A failed first-run model download names the model instead of reporting an
  unreadable archive, and local-only model loading no longer sends a metadata
  request to the Hugging Face Hub.
- `--reembed` also rebuilds attachment text of messages with an empty body.
- Re-extracted entities keep their per-message occurrence counts, and messages
  completed without vector writes no longer stay `pending`.
- A send interrupted after its draft was tagged becomes conflicted instead of
  offering a retry that could not succeed.
- Help, usage, and the missing-archive hint use the `mailarium` and
  `mailarium-ingest` entry points; a fresh archive logs one schema line instead
  of one per migration; PDF export explains a blocked HTML fallback.
- The README notes the tri-licensed `pyphen` dependency (via `textstat`).
- IMAP and POP archives without Exchange conversation ids are threaded through
  their In-Reply-To and References headers; `export thread` also accepts an
  email uid, and `--reingest-metadata` links archives ingested earlier.
- Allowlisted paths typed with different letter case than on disk (on
  case-insensitive macOS volumes) are accepted when they name the same
  directory; the tracked-file guard compares the same way.

### Added

- `EWS_FILL_PREVIEWS_ONLY=true` limits an EWS sync to completing archived
  messages whose body is only Outlook's export preview. Other items are
  skipped, so an OLM archive gains no EWS duplicates and keeps its bodies.
- `mailarium mailbox resolve <proposal-id> --outcome executed|not-executed`
  closes an uncertain EWS proposal after the local operator has checked the
  mailbox. It requires an interactive terminal and is not exposed over MCP.
- `mailarium mailbox fetch-attachments --account ID --out DIR` downloads from
  EWS the attachments the OLM export left without content
  (`failure_reason=attachment_payload_unresolved`) into
  `DIR/<email_uid>/<index>__<name>` with a `manifest.jsonl`. It is read-only
  for the archive and the mailbox: no SQLite, vector index or sync-cursor
  writes. It needs `EWS_ATTACHMENT_CONTENT_ENABLED=true` and keeps the sync's
  per-file and per-run byte limits; a rerun skips files already downloaded.
  Embedded pictures are skipped; a document the mail client flagged as inline
  because it carries a Content-ID is fetched.
- `mailarium-ingest <archive.olm> --reprocess-degraded-attachments
  --attachment-overlay DIR` takes the content of those attachments from such
  a folder and reprocesses only the emails it covers. Email bodies are not
  touched.

## [0.5.0a1] - Unreleased

### Added

- Added explicit retrieval scope and query-shape weighting across CLI, MCP, and
  Streamlit search.
- Added optional on-premises EWS synchronization, bounded attachment handling,
  and proposal-controlled actions.
- Added current public guidance for architecture, answer grounding, attachment
  support, privacy, runtime tuning, and alpha release operations.

### Changed

- Organised the runtime as a modular monolith with model, archive, ingestion,
  retrieval, investigation, mailbox, interface, and composition boundaries.
- Kept SQLite authoritative for archive data and vectors, with USearch as
  rebuildable acceleration.
- Made CLI subcommands and the separate `mailarium-ingest` entry point the
  supported terminal interface.
- Raised the supported interpreter to Python 3.14.6 and aligned the locked
  environment, tooling, and release procedure with that baseline.

### Fixed

- Kept EWS proposal execution fail-closed on configuration or expected-state
  drift and kept Streamlit bound to loopback in documented examples.
- Corrected public references to the current package layout and canonical
  verification profiles.

## [0.2.0] - 2026-04-21

### Added

- Added SQLite-backed archive metadata, analytics, attachment records, evidence
  collections, provenance, and relationship analysis.
- Added hybrid search, reranking, query expansion, thread intelligence, model
  diagnostics, and response budgeting.
- Added HTML/PDF-capable export paths, archive reporting, and a local Streamlit
  browsing interface.
- Expanded the MCP surface for search, browsing, analytics, entities, threads,
  attachments, evidence, reports, and administration.

### Changed

- Introduced the subcommand-oriented CLI while retaining transitional legacy
  compatibility.
- Adopted BGE-M3-family multilingual retrieval defaults.
- Tightened runtime path validation, transaction handling, output sanitization,
  and package-template inclusion.
- Documented a canonical local-first runtime layout under `private/`.

### Fixed

- Corrected attachment chunk identity, image-embedding retention, thread
  lookup, query expansion, response budgeting, and evidence update behavior.
- Prevented partial ingestion and re-embedding failures from silently
  discarding previously committed state.
- Improved OLM metadata recovery, quoted-content handling, and attachment text
  extraction.

## [0.1.0] - 2026-03-02

### Added

- Initial public release for local Outlook email RAG.
- Added CLI search and operational commands, MCP integration, and an optional
  local Streamlit UI.
- Added linting, typing, tests, static security analysis, and dependency-audit
  gates.

### Security

- Added input validation, terminal/output sanitization, and safe XML parsing
  constraints for OLM ingestion.
