# Attachment Format Support

Mailarium records both a format profile and an extraction-quality profile for
attachments. The profile keeps lossy or unsupported handling visible to search,
answer-context, evidence, and export workflows.

Some rich-format extractors are optional and are not installed by the base
package. When a parser or system OCR tool is unavailable, the attachment
degrades to reference-only handling instead of being treated as extracted text.

## Enable optional rich-format extraction

Install the Python parsers into the same environment as Mailarium:

```bash
python -m pip install pypdf python-docx openpyxl python-pptx
python -c "import pypdf, docx, openpyxl, pptx"
```

`PyPDF2` is the discontinued predecessor of `pypdf`. It is used only when
`pypdf` is not installed.

OCR is a separate system-tool path. On macOS with Homebrew:

```bash
brew install tesseract tesseract-lang poppler
tesseract --list-langs
pdftoppm -v
```

On Ubuntu or Debian:

```bash
sudo apt-get update
sudo apt-get install -y tesseract-ocr tesseract-ocr-deu poppler-utils
tesseract --list-langs
pdftoppm -v
```

The Homebrew package `tesseract` contains English only; `tesseract-lang` adds
the other languages. `ATTACHMENT_OCR_LANG` sets the languages (default
`deu+eng`) and `ATTACHMENT_OCR_PSM` the Tesseract page-segmentation mode
(default `6`). When a configured language is not installed, Mailarium logs one
warning, uses the remaining ones, and records the languages actually used.

These packages are deliberately outside the base installation. Install only
the capabilities needed for the archive being processed. Successful imports or
binary checks establish availability, not extraction accuracy; verify recovered
text against synthetic samples before processing operator data.

## Current support matrix

| Format class | Typical extensions | Handling | Prerequisite / limit |
| --- | --- | --- | --- |
| Native PDF | `.pdf` | Native text extraction | Optional `pypdf`; otherwise reference-only |
| Scanned PDF | `.pdf` | OCR-recovered text | Local `pdftoppm` and Tesseract; manual review required |
| DOCX | `.docx` | Native document text extraction | Optional `python-docx`; otherwise reference-only |
| Portable word-processing files | `.odt`, `.rtf` | Document text without markup | Layout and tracked changes may be lost |
| Legacy Office files | `.doc`, `.xls` | Printable character runs from the binary file | Words can be missing or out of order; manual review required |
| Spreadsheets | `.csv`, `.tsv`, `.xlsx`, `.xlsm`, `.ods` | Flattened tabular text | XLSX/XLSM use optional `openpyxl`; formulas and workbook structure are lost |
| Calendar files | `.ics`, `.ical`, `.vcs` | Flattened calendar text | Recurrence and richer object semantics are reduced |
| Attached email | `.eml` | Embedded-message text extraction | Degraded or reference-only |
| Presentations | `.pptx` | Text of slides, tables, and grouped shapes | Optional `python-pptx`; otherwise reference-only |
| Text bundles | `.txt`, `.md`, `.log`, `.json`, `.xml`, `.yaml`, `.yml`, `.rst`, `.ini`, `.cfg`, `.conf` | Plain-text ingestion | Supported |
| HTML pages | `.html`, `.htm` | Text without markup | Layout, images, and styling are lost |
| Images | `.png`, `.jpg`, `.jpeg`, `.bmp`, `.tif`, `.tiff`, `.webp` | Image embedding, sidecar text, OCR, or reference-only handling | OCR requires Tesseract; exact wording still needs visual review |
| ZIP archives | `.zip` | Bounded safe-member text or inventory | Nested/binary content may remain unavailable |
| Other archives | `.gz`, `.tar`, `.rar`, `.7z` | Explicit unsupported handling | Unsupported by the current extraction path |
| Other files | `.msg` mails, `.ppt` presentations, `.heic`, `.gif`, and `.svg` images, and any unclassified format | Explicit unsupported/reference handling | Unsupported |

ZIP-backed OLM payloads, ZIP attachment members, and ODS or ODT `content.xml` use
only stored or DEFLATE compression. BZIP2 and LZMA ZIP members are rejected so
the application can enforce expanded-byte limits before decoder allocation.
The same compression rule applies to DOCX, XLSX, XLSM, and PPTX files, which
are not opened when they expand to more than 200 MB in total or 50 MB in one
member (`attachment_expanded_size_exceeds_limit`).
Attachment recovery also applies per-message count and retained-byte budgets;
content rejected by those controls remains visible as unavailable attachment
metadata rather than disappearing from the inventory.

A file whose name has no known extension is handled by its MIME type. An
attachment without extracted text is `reference_only` in every supported
class, whatever the reason.

## Extraction limits

| Limit | Value | Effect |
| --- | --- | --- |
| Text per attachment | 50,000 characters | The text ends with `[... content truncated ...]` |
| Pages read with OCR | 5, set with `ATTACHMENT_PDF_OCR_MAX_PAGES` (1 to 50) | A marker after the last page read |
| Members read per ZIP archive | 20 files | A marker with the number of files left out |
| Members that cannot be read | encrypted, too large, damaged, or unknown compression | A note behind the name in the list |
| PDF pages without text | none | A marker with the page numbers, when other pages have text |
| Size of one ZIP member, or of ODS and ODT `content.xml` | 2 MB expanded | A ZIP member is listed without text; an ODS or ODT file has no text |
| DOCX, XLSX, XLSM, PPTX | 200 MB expanded, 50 MB per member | Not opened, no text |

When one of the first three limits cuts a text, `documentary_support` names
the cut under `limitations` and sets `manual_review_required`. The part that
was cut is not searchable.

## Quality fields

`documentary_support.format_profile` records:

- `format_id`
- `format_family`
- `handling_mode`
- `support_level`
- `lossiness`
- `manual_review_required`
- `degrade_reason`
- `limitations`

`documentary_support.extraction_quality` records the observed result, including
the quality label, quality rank, visible limitations, and whether manual review
is required.

## Important limits

- OCR can change wording and punctuation.
- Image embeddings do not recover exact authored text.
- Sidecar transcripts must be checked against the original file.
- Spreadsheet flattening does not preserve formulas, formatting, or workbook
  structure.
- Archive inventories do not prove the content of archive members.
- An attachment can be discoverable while remaining too weak to support an
  exact-content claim.
