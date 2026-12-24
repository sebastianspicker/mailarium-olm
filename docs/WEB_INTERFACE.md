# Web interfaces

Mailarium has two unrelated web-facing surfaces:

- a trusted-local Streamlit application over a real local archive; and
- a dependency-free static demonstration built only from synthetic data.

The static demo is not a deployment of the Streamlit application and must
never be described as connected to Mailarium runtime state.

## Trusted-local Streamlit application

Streamlit does not load `.env` itself. Start the application from the
repository root with the runtime paths exported or supplied in the launch
environment:

```bash
VECTOR_INDEX_PATH=private/runtime/current/vector-index \
SQLITE_PATH=private/runtime/current/email_metadata.db \
python -m streamlit run mailarium/web_app.py --server.address 127.0.0.1
```

`mailarium/web_app.py` is a thin launcher for `mailarium/interfaces/web/app.py`,
which validates optional path overrides, obtains one cached
`ApplicationRuntime` for the path pair, and passes runtime-owned services to
the web adapters. Pages do not open their own archive databases, search
engines, or mailbox services.

The navigation destinations are:

| Page | Purpose |
| --- | --- |
| Search | Enter an investigation question with archive filters and retrieval options. |
| Inspect | Read candidate messages and full canonical sources, inspect provenance, follow threads, and download sources or results. |
| Export | Preview evidence selected by category and minimum relevance, then prepare an HTML report or CSV. |
| Overview | Display archive-level counts and derived analytics. |
| People | Browse extracted entities, which remain review aids rather than source facts. |
| Connections | Inspect relationships derived from retained correspondence. |
| Evidence | Review and manage local evidence collections. |
| Mailbox | Inspect configured EWS state and proposal-gated workflows. |

- The primary task navigation follows Search, Inspect, Evidence, and Export.
  Overview, People, Connections, Mailbox, runtime paths, and theme selection
  remain available under Sources & tools.
- Without a database at the configured path, the application shows the empty
  state with that path and creates nothing.
- Quoted history in a stored body (lines beginning with `>`) is set apart from
  the authored text.
- The Evidence page lists saved findings as a ledger, newest first in pages of
  100, and hands its filters to
  Export, which previews the exact selection before preparing a report.
- Inspect places candidate messages beside the full canonical source. Capture
  finding and the thread view sit above it; provenance and downloads expand below.
- Search mode, applied filters, scope, sort order, attachments, and result
  counts remain visible.
- The selected source body is never replaced by a derived summary.

Capture finding opens a source-linked evidence draft with a required quote,
analyst summary, category, relevance, and optional notes. Quote matching uses the
archive normalization rules; a text match does not establish factual truth.
Unmatched quotes can still be saved with their verification state. Repeated
rerenders of a saved draft do not create duplicate evidence.

Export selects across saved archive evidence, independently of the search
filters.

- A preview shows the selected findings before generation.
- HTML includes analyst summaries and source context; CSV contains structured
  evidence fields.
- Browser downloads are the default. Optional local output validates the
  configured runtime roots and rejects existing files.
- Success text distinguishes a prepared download from an actual local write.
- Changing runtime paths clears archive-specific search, draft, and export
  session state.

### Interface invariants

- Show source content beside derived ranks, entities, relationships, and
  provenance.
- Keep visible keyboard focus and readable contrast.
- Preserve operation at narrow viewport widths; multi-column content must
  collapse without horizontal clipping.
- Respect reduced-motion preferences.
- Provide explicit empty, warning, and error states.
- Validate runtime paths before opening application services.
- Keep destructive or remote mailbox actions behind the same process, account,
  proposal, and confirmation gates as the CLI and MCP interfaces.
- Communicate status in text as well as color.

### Visual design

The design follows one idea, the marked passage. `mailarium/platform/design.py`
holds the colors, the font stack and the logo for the web app, the HTML exports,
the demo and the README.

- **Marker yellow means one thing:** a person marked these words, and the
  literal quote check found them in the stored message. It appears only on
  quotes and in the logo. A quote that was not found gets a dashed underline.
- **Stored mail sits on a sheet.** Everything else sits on the desk around it.
  The analyst writes in one bordered panel, "Your finding". Derived values are
  small and labelled. None of this relies on color alone.
- **Marked text is always dark on yellow with an underline**, so it stays
  recognizable in greyscale prints.
- **Charts** use neutral tones from the same palette (`figures.py`).
- **Fonts** are installed system fonts: Avenir Next, then Segoe UI and Noto
  Sans. The interface fetches no fonts or assets. Monospace is used only for
  hashes, identifiers and commands.
- **Light and dark** follow the operating system until the theme is switched
  under Sources & tools.

After a change to `design.py`, write the copies that cannot import it (the demo,
`.streamlit/config.toml` and the logo files in `docs/brand/`):

```bash
uv run python scripts/design_assets.py
```

`verify.py fast` fails when a copy differs. Field colors come from the Streamlit
theme configuration; layout selectors in `mailarium/interfaces/web/styles.py` match the
Streamlit version in `uv.lock`, so check the pages in a browser after a
Streamlit update.

Style changes must not weaken the interaction and trust invariants above.

Run the existing source smoke after web changes:

```bash
uv run python scripts/smoke/streamlit.py
```

This AppTest executes the application body and checks the initial surface. It
does not replace manual browser, responsive, keyboard, or assistive-technology
review.

## Static synthetic demonstration

`demo/` is a standalone HTML, CSS, and JavaScript representation of the
interface. It contains synthetic correspondence and has no network requests,
mailbox, archive, credentials, runtime paths, or dependency on the Python
package.

Preview it locally:

```bash
python3 -m http.server --directory demo 8000
```

Then open <http://localhost:8000>. Verify its privacy and interaction markers
with:

```bash
python3 scripts/smoke/pages_demo.py
```

The Pages workflow publishes only `demo/` after that static check, through manual
dispatch on `main`. The repository's Pages source must be **GitHub Actions**;
legacy branch publishing can deploy on a push without running this workflow.
Switch that setting before an approved push if it is still using a branch.
A successful local check does not prove that GitHub Pages is configured or that
a remote deployment completed.
