# Parsing structure: `ai-parse-document-fmapi.ipynb`

The notebook turns PDF, PNG, JPEG, DOCX, XLSX, PPTX (and their macro-enabled versions), legacy Word .doc (best effort), Outlook .msg, plain text (.txt), and CSV files into the
Databricks `ai_parse_document` 2.0 schema. It is deployed as one MLflow model,
`<catalog>.<schema>.ai-parse-document-fmapi`, and one serving endpoint,
`ai-parse-document-fmapi`, which each release updates in place (see
[Versioning and logs](#versioning-and-logs)). It is for workspaces where the managed
`ai_parse_document` function isn't available and only the
Foundation Model API endpoints the workspace allows can be used. PDF and images go
through FMAPI vision OCR. Office files are read from their structure, except that
pictures on PPTX slides are OCR'd through the same vision pipeline. A .msg file's
message is read from its properties, and its attachments are handed to their own
parsers. Text and CSV files are decoded and read directly.

This page covers the structure shared by all parsers and the reasons behind it. Each
parser has its own page:

- [PDF, PNG, and JPEG (raster parsers and vision pipeline)](raster.md)
- [DOCX parser](docx.md)
- [Legacy Word .doc parser (best effort)](doc.md)
- [XLSX parser](xlsx.md)
- [PPTX parser](pptx.md)
- [Outlook .msg parser](msg.md)
- [Plain text and CSV parsers](text.md)

Version 1.0.0 built on this notebook's PDF and image emulator at upstream commit
`0111e6b`, whose vision pipeline it keeps; later versions are listed in
[Changes by version](#changes-by-version). The input columns and output schema are the
same; what changed for PDF and images is listed in the
[raster page](raster.md#changes-from-the-upstream-notebook-at-0111e6b).

## Request flow

```
row (file_b64, mime_type, page_start, page_limit, page_index, reformat, file metadata)
 │
 ├─ RowRequest.from_row        decode file_b64 within Limits.max_file_bytes; read page and file columns
 ├─ ParserRegistry.resolve     FormatDetector identifies the content; declared type and content must
 │                             both be a supported format, and agree
 ├─ parser.parse               limits, then -> ParseResult(page_ids, elements, total_pages, errors, raw_pages)
 │                             PDF/images: render -> VisionPipeline OCR + layout, per page, under a time budget
 │                             PPTX: slide structure; pictures -> EmbeddedImageOcr -> the same OCR + layout
 │                             .msg: message page, then each attachment through ParserRegistry.resolve and its parser
 ├─ reformat = true            -> AiParseDocumentEnvelope (strict 2.0 Pydantic model) -> JSON;
 │                             error_status lists failed, truncated, or skipped pages and pictures,
 │                             and skipped .msg attachments
 │  reformat = false           -> raw pages shape {"pages": [{"page_id", "spans", "region_captions"}]}
 ├─ log line                   emulator version, parser/version, file, pages, total_pages, range, truncated, elements, ms
 └─ any exception              -> schema-valid envelope, error_status ["row_error: <code>: <message>"], logged
```

The model class is `AiParseDocumentModel` (`mlflow.pyfunc.PythonModel`).
`predict()` takes a DataFrame, a dict, or a list of rows and returns a DataFrame with
one `response` column of JSON strings.

## Notebook layout

Code lives in classes; the notebook has no free-standing helper functions outside
the local check and test cells. Each class receives the objects it works with
through its constructor, with the notebook's defaults, so a test or caller can pass
its own (for example, a parser with lower `Limits`).

| Cell | Classes | Role |
|---|---|---|
| Configuration | (constants) | `EMULATOR_VERSION`, names, FMAPI endpoints and vision settings, `DEFAULT_PAGE_LIMIT`, `MAX_*` limits |
| Schema | `AiParseDocumentEnvelope`, `Element`, ... | The strict `ai_parse_document` 2.0 Pydantic model |
| Core | `Limits`, `FormatDetector`, `FileFormat`, `PlainText`, `AltTextCleaner`, `ImageFilter`, `ParseRequestError` and subclasses, `ParseResult`, `DocumentParser`, `OoxmlParser` | Shared by every parser |
| Vision | `VisionPipeline`, `PageResult`; `EmbeddedImageOcr`, `ImageJob`, `ImageOcrResult` | FMAPI OCR and reformat ([raster page](raster.md)); OCR of pictures inside a document ([PPTX page](pptx.md)) |
| Raster | `RasterParser`, `PdfParser`, `ImageParser`, `PngParser`, `JpegParser` | [Raster parsers](raster.md) |
| DOCX | `DocxParser` | [DOCX parser](docx.md) |
| XLSX | `XlsxParser` and its toolkit: `UnitInference`, `ValueFormatter`, `FormulaFunctions`, `FormulaTranslator`, `WorkbookEvaluator`, `SheetGrid`, `SheetReader` | [XLSX parser](xlsx.md) |
| PPTX | `PptxParser`, `Affine` | [PPTX parser](pptx.md) |
| MSG | `MsgParser`, `OutlookMessage`, `OutlookAttachment`, `MessageText` | [Outlook .msg parser](msg.md) |
| Text and CSV | `TextParser`, `CsvParser` (`PlainText` is in Core) | [Plain text and CSV parsers](text.md) |
| Registry | `ParserRegistry`, `RowRequest`; instances `LIMITS`, `VISION`, `REGISTRY` | Routing and input rows |
| Model | `AiParseDocumentModel` | The served pyfunc |

What is passed to what:

```
AiParseDocumentModel(registry=REGISTRY, limits=LIMITS)
└── ParserRegistry(parsers, detector, vision)   ParserRegistry.default(limits, vision) builds:
    ├── FormatDetector(limits)
    ├── VisionPipeline(settings)                 connect() in load_context; refresh_token() per predict
    ├── PdfParser(limits, vision), PngParser(limits, vision), JpegParser(limits, vision)
    ├── DocxParser(limits, alt_text)
    ├── XlsxParser(limits, alt_text, units, formatter, functions)
    │       per file: WorkbookEvaluator(workbooks, FormulaTranslator(functions))
    │       per sheet: SheetReader(SheetGrid.from_worksheet(...), units, formatter)
    ├── PptxParser(limits, alt_text, picture_ocr)
    │       picture_ocr = EmbeddedImageOcr(vision, limits, image_filter)   (None when PPTX_OCR_PICTURES is False)
    ├── MsgParser(limits, MessageText(), image_filter)
    │       .registry = the registry itself (set by ParserRegistry), to route attachments
    ├── TextParser(limits)
    └── CsvParser(limits, rows_per_page=CSV_ROWS_PER_PAGE)
```

## Parser classes

```
DocumentParser            base: type metadata, select_page_ids(), parse(raw, page_limit, page_index, page_start, reformat, deadline, model)
├── RasterParser          page images -> VisionPipeline (OCR + reformat), a window of pages at a time
│   ├── PdfParser         pypdfium2
│   └── ImageParser       Pillow
│       ├── PngParser
│       └── JpegParser
└── OoxmlParser           Office Open XML: a ZIP package; check_package(raw) enforces package limits
    ├── DocxParser        python-docx
    ├── XlsxParser        openpyxl
    └── PptxParser        python-pptx; pictures -> EmbeddedImageOcr
DocParser                 olefile; legacy Word .doc, best effort (text, tables, headings)
MsgParser                 olefile; attachments -> ParserRegistry -> their own parsers
TextParser                PlainText; paragraphs, form-feed pages
CsvParser                 PlainText + csv; HTML tables, CSV_ROWS_PER_PAGE rows per page
```

| Parser | MIME type | Extensions | Version |
|---|---|---|---|
| `PdfParser` | `application/pdf` | `.pdf` | `1.0.0` |
| `PngParser` | `image/png` | `.png` | `1.0.0` |
| `JpegParser` | `image/jpeg` | `.jpg`, `.jpeg` | `1.0.0` |
| `DocxParser` | `application/vnd.openxmlformats-officedocument.wordprocessingml.document` | `.docx`; variants `.docm`, `.dotm` | `1.1.0` |
| `DocParser` | `application/msword` | `.doc` (best effort) | `1.0.0` |
| `XlsxParser` | `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` | `.xlsx`; variants `.xlsm`, `.xltm` | `1.1.0` |
| `PptxParser` | `application/vnd.openxmlformats-officedocument.presentationml.presentation` | `.pptx`; variants `.pptm`, `.ppsm`, `.potm` | `1.1.0` |
| `MsgParser` | `application/vnd.ms-outlook` | `.msg` | `1.2.0` |
| `TextParser` | `text/plain` | `.txt` | `1.0.0` |
| `CsvParser` | `text/csv` (aliases `text/x-csv`, `application/csv`, `application/x-csv`, `text/comma-separated-values`) | `.csv` | `1.0.0` |

Variants are the macro-enabled formats (`DocumentParser.variants`, by their own MIME
types, such as `application/vnd.ms-powerpoint.presentation.macroenabled.12` for
`.pptm`). Each is a supported format: detected, accepted when declared, and listed in
error messages like the main one.

What a page is: a PDF page (the image is page 0), an estimated page for DOCX, a
worksheet for XLSX, a slide for PPTX. For .msg, page 0 is the message, and each
attachment's own pages follow it. A text file's pages are separated by form feeds (one
page if it has none); a CSV file's are `CSV_ROWS_PER_PAGE` rows each.

Each parser class holds its type's details (`mime_type`, `extensions`, `aliases`,
`variants`, `version`) and its parse logic. Whether a file is that type is decided by
`FormatDetector`, not by the parser. `ParserRegistry.versions` maps each MIME type to
`"<Class>/<version>"`.

### Contract for `parse()`

`parse(raw, page_limit, page_index, page_start, reformat)` returns a `ParseResult`
(a named tuple, so `result[0]` is `page_ids`):

- `page_ids` are the selected pages, from `select_page_ids(total, page_limit,
  page_index, page_start)`: `page_index` alone when it is set (none if it is past
  the end), otherwise up to `page_limit` pages starting at `page_start`. Pages past
  the end are left out, never an error.
- `total_pages` is the file's page count, so the caller can tell a range from the
  whole file.
- `errors` are partial-result notes for `error_status`, such as
  `page 3: reformat_failed: ...` or `pages_skipped_time_budget: ...` for PDF pages,
  `pictures_skipped_time_budget: ...` for PPTX pictures, and `attachment_skipped: ...`
  for .msg attachments. Empty for DOCX and XLSX.
- `deadline` (argument): the request's `time.monotonic()` budget; the raster parsers
  and PPTX picture OCR stop starting work as it runs out, and DOCX and XLSX ignore it.
- `raw_pages` is the OCR output for `reformat = false` (raster parsers); `None` means
  the model builds the raw shape from the elements.
- `elements` are schema `Element`s in reading order, with sequential `id`s,
  `confidence` in [0, 1], and at least one bounding box whose `page_id` is in
  `page_ids`. Tables are complete HTML. A `figure` has no `content` and a non-empty
  `description`; every other type has `content` and no `description`. The Pydantic
  model enforces all of this when the envelope is built.
- Limits are raised as `LimitExceeded`; anything else that goes wrong is reported as
  `parse_failed` (see [Errors](#errors)).

What a "page" and a bounding box mean is up to each parser. See its page.

## Formats and routing

### Recognized formats

`FormatDetector.identify(raw)` names a file's format from its bytes alone, whatever
the file is called or labeled:

| Content | Identified by | Formats |
|---|---|---|
| Office Open XML (ZIP) | The content type `[Content_Types].xml` declares for the main part (found through `_rels/.rels`) | `.docx`, `.docm`, `.dotm`, `.xlsx`, `.xlsm`, `.xltm`, `.pptx`, `.pptm`, `.ppsm`, `.potm` (supported); `.dotx`, `.xltx`, `.xlsb`, `.ppsx`, `.potx` |
| OLE2 compound file | Names at the top of the file's directory (read with `olefile`) | Outlook `.msg` (`__properties_version1.0`) and legacy Word `.doc` (`WordDocument`) (supported); legacy `.xls`, `.ppt`; password-protected Office files (`EncryptedPackage`); other OLE2 files |
| Signature bytes | First bytes | PDF, PNG, JPEG (supported); GIF, TIFF, WebP, BMP |
| Other ZIP | No Office main part | ZIP archive |
| Text | `{\rtf` at the start | RTF document (rejected; save it as .docx) |
| Text | A Unicode byte-order mark; or no NUL bytes in the first 64 KB, which decode as UTF-8 or Windows-1252 with at most 1% control characters (`PlainText`) | Plain text (supported). A CSV file is plain text by content: see [Routing](#routing) |

Each format has its registered MIME type, a display name, and, when unsupported, a
hint saying what to do instead (`FormatDetector.FORMATS`). The package index is read
with `defusedxml` and capped at 1 MiB, before any other part of the file.

### Routing

`ParserRegistry.resolve(raw, mime_type, file_name)`. The declared `mime_type` is lowercased and
stripped of parameters (`; charset=...`). Generic values (`application/octet-stream`,
`binary/octet-stream`, `application/zip`, `application/x-zip-compressed`) count as
not declared.

| Declared `mime_type` | Content | Result |
|---|---|---|
| Not supported (in the list or not) | anything | `unsupported_format`, naming the declared type |
| Supported | the same format, or another format of the same parser (`.pptm` sent as `.pptx`), or a content type it reads (`text/csv` with plain-text content) | the parser |
| Supported | a known unsupported format (`.ppsx` sent as `.pptx`) | `unsupported_format`, naming the content's format |
| Supported | another supported format, or unrecognized | `content_mismatch` |
| Not declared | plain text, with a `.csv` file name | `CsvParser` |
| Not declared | a supported format | the parser |
| Not declared | a known unsupported format | `unsupported_format` |
| Not declared | unrecognized | `unrecognized_format` |

Supported: `.pdf`, `.png`, `.jpg`/`.jpeg`, `.docx` (`.docm`, `.dotm`), `.xlsx` (`.xlsm`,
`.xltm`), `.pptx` (`.pptm`, `.ppsm`, `.potm`), `.doc` (best effort), `.msg`, `.txt`, and `.csv`, each by its own MIME type.
The file name is only used for plain-text content, which can't name its own format:
the model passes the row's `file_name` (or, when it has no extension, `file_path`), and
the .msg parser passes each attachment's name. A name never overrides a real format: a
PDF named `x.csv` is a PDF.
Non-macro templates and slide shows (`.dotx`, `.xltx`, `.ppsx`, `.potx`), binary
`.xlsb`, legacy `.xls` and `.ppt`, Word 6.0/95 files, password-protected Office files, and other images are
recognized and rejected by name.

### Errors

A failed row returns an envelope with no pages and
`error_status = ["row_error: <code>: <message>"]`. The codes are stable, so a pipeline
can filter or count by them:

| Code | Meaning | Example message |
|---|---|---|
| `unsupported_format` | A recognized format this endpoint doesn't parse | `PowerPoint slide show (.ppsx, application/vnd.openxmlformats-officedocument.presentationml.slideshow) is not supported; save it as .pptx. Supported: .docx (...), .xlsx (...), .pptx (...)` |
| `content_mismatch` | Declared a supported type; the content is a different one | `sent as Excel workbook (.xlsx, ...), but the content is Word document (.docx, ...)` |
| `unrecognized_format` | The content matches no known format | `the content matches no known file format. Supported: ...` |
| `limit_exceeded` | Over a configured limit (see [Limits](#limits)) | `package unpacks to 629,146,060 bytes; limit 536,870,912`, or `request selects 1,100 pages for OCR; limit 1,024 per request. Request page ranges with page_start and page_limit` |
| `invalid_request` | A required column is missing or malformed | `file_b64 is required`, or `model must be a string, got 7` |
| `invalid_model` | The `model` or `reformat_model` column names a model this endpoint doesn't allow (see [Choosing the model](#choosing-the-model)) | `model 'gpt-4o' is not available on this endpoint. Available: databricks-gemini-3-8-flash, databricks-gemini-3-8. Omit model (or send null) to use the default, databricks-gemini-3-8-flash` |
| `model_unavailable` | An allowed model's endpoint doesn't exist or refused access (HTTP 401, 403, or 404) | `model 'databricks-gemini-3-8' could not be called (HTTP 404): ... Check that the serving endpoint 'databricks-gemini-3-8' exists in this workspace and that this endpoint was deployed with it in ALLOWED_MODELS` |
| `parse_failed` | Anything else, such as a corrupt file | `parse_failed: PdfiumError: ...` |

Problems with individual PDF pages are not row errors. The row returns its other
pages, and `error_status` gets one entry per problem: `page <n>: ocr_failed: ...`,
`page <n>: ocr_truncated (...)`, `page <n>: reformat_failed: ...` (that page comes back
as spans-only text), or `pages_skipped_time_budget: ...` (see the
[raster page](raster.md#per-page-results-and-error_status)). PPTX pictures are reported
the same way (`page <n> picture: ocr_failed: ...`, `pictures_skipped_time_budget: ...`,
`pictures_not_ocrd: ...`; see the [PPTX page](pptx.md)), and so are .msg attachments
that are skipped (`attachment_skipped: <name>: <reason>`) or that have their own
problems (`attachment <name>: page 1: ocr_failed: ...`; see the [.msg page](msg.md)). Expected rejections are
logged as one warning line with the code; `parse_failed` is logged with a traceback.
Library messages can contain object addresses (`<_io.BytesIO object at 0x...>`); they
are replaced with `<file>` so the same failure always reads the same.

### Input columns

| Column | Effect |
|---|---|
| `file_b64` | Required. Base64 file content; a `data:` URI prefix is accepted. |
| `mime_type` | Optional. See routing. |
| `page_start` | First page of a range, 0-based. Default 0. |
| `page_limit` | Number of pages to return, starting at `page_start`. Default `DEFAULT_PAGE_LIMIT` (1024). |
| `page_index` | A single page, 0-based. When set, `page_start` and `page_limit` are ignored. |
| `reformat` | `true` (default): the 2.0 envelope. `false`: the raw pages shape; for PDF and images, the OCR output with no reformat call. |
| `model` | Optional. A model from `ALLOWED_MODELS` for this row's OCR and layout calls (PDF, images, PPTX pictures, and those in .msg attachments). Null or missing: the defaults, `VISION_ENDPOINT` and `REFORMAT_ENDPOINT`. See [Choosing the model](#choosing-the-model). |
| `reformat_model` | Optional. A model from `ALLOWED_MODELS` for this row's layout calls only; it takes precedence over `model` for those. Null or missing: `model`, else `REFORMAT_ENDPOINT`. |
| `file_path`, `file_name`, `file_size`, `file_modification_time` | Copied to `metadata.file_metadata`; defaults when missing. |

For the three page columns, `-1` or null means not set. Pages past the end are left
out with no error, so a range that starts past the last page returns an envelope with
no pages. A non-integer page column is an `invalid_request`.

### Choosing the model

By default, every OCR call goes to `VISION_ENDPOINT` and every layout call to
`REFORMAT_ENDPOINT` (both `databricks-gemini-3-8-flash`). A row can choose other
models with two optional columns:

| `model` | `reformat_model` | OCR calls | Layout calls |
|---|---|---|---|
| missing | missing | `VISION_ENDPOINT` | `REFORMAT_ENDPOINT` |
| A | missing | A | A |
| missing | B | `VISION_ENDPOINT` | B |
| A | B | A | B |

```sql
-- the larger model for both calls
named_struct('file_b64', base64(content), 'mime_type', 'application/pdf',
             'model', 'databricks-gemini-3-8')
-- the larger model for OCR, the default for layout
named_struct('file_b64', base64(content), 'mime_type', 'application/pdf',
             'model', 'databricks-gemini-3-8', 'reformat_model', 'databricks-gemini-3-8-flash')
```

Layout calls take OCR text, not images, so a separate layout model is a way to spend
less on that step, or to spread a large file's calls over two models' rate limits
(FMAPI limits are per model). Both columns are checked against the same
`ALLOWED_MODELS`, so every allowed model must accept images, even one only used for
layout.

- **Allowed models.** `ALLOWED_MODELS` in the configuration cell lists the models a
  row may choose: the two defaults, which are always allowed, plus the
  `extra_allowed_models` widget (comma-separated; default `databricks-gemini-3-8`), which
  the bundle job passes as a parameter. Leave out a model the workspace doesn't serve
  (see Deployment below). The names are matched without
  case, after trimming spaces.
- **Before any work.** A name outside the list fails the row with `invalid_model`,
  which names the column and lists the allowed names and the default. It is checked for every row, so a
  wrong name is reported for an Office file too, though Office files make no model
  calls.
- **When an allowed model can't be called.** If its endpoint doesn't exist in the
  workspace, or refuses the served model's credential (HTTP 401, 403, or 404), the row
  fails with one `model_unavailable` error naming the model, and the remaining pages
  are not attempted. Other model errors (rate limits, timeouts, a page the model can't
  read) stay per page, as for the defaults.
- **Deployment.** The logging cell declares every allowed model as a serving-endpoint
  resource, so the served model gets credentials for exactly these endpoints.
  Each must exist in the workspace, accept images and structured outputs
  (`response_format` with a JSON schema), and be one that whoever runs the endpoint
  cell can query; one that is missing fails the endpoint's deployment. Changing
  `ALLOWED_MODELS` means re-running the logging and endpoint cells.
- **Logs.** Each row's log line has `model=<name>`, or `model=default`. The startup
  line lists the allowed models.

### Adding a type

1. Add its formats to `FormatDetector.FORMATS` (and `OOXML_MAIN_CONTENT_TYPES` for an
   Office Open XML format) if they aren't there yet.
2. Subclass `DocumentParser`, or `OoxmlParser` for an Office Open XML format. Set
   `mime_type`, `extensions`, and `version` (and `variants` for other formats it reads), and take any toolkit it needs as
   constructor arguments with defaults.
3. Implement `parse()` to the contract above: call `check_package()` (or your own
   size checks) first, select pages with `self.select_page_ids()`, and return the
   total page count.
4. Add it to `ParserRegistry.default()`, add its pip dependency to the `%pip` cell and
   to `pip_requirements` in the logging cell, and bump `EMULATOR_VERSION` (MINOR).
5. Write `docs/parsers/<type>.md`, and add sample files under `mock_data/<type>/` and
   a coverage check in `tests/test_mock_data.py`.

Alt text for figures goes through `AltTextCleaner`, which drops Office's "Description
automatically generated" line and alt text that is only an image file name.

## Large documents

One request returns one JSON envelope for the selected pages. To process a large
file in pieces, the pipeline requests page ranges, `page_start` and `page_limit`,
one row per range, and combines the results. Requesting a file in ranges returns
exactly the elements of one whole-file request, in the same order; the mock-data
test checks this for every file.

DOCX and XLSX parsing makes no model calls, so a single request for a whole file is
usually fine: hundreds of pages parse in well under a second. PPTX is fast too, except
for its pictures, each of which is OCR'd like a PDF page (once per distinct picture,
at most `MAX_OCR_IMAGES` per request). A .msg file's pages include its attachments' pages,
so a PDF attached to an email is paged and budgeted like a PDF. PDFs are different:
each page is one OCR and one layout call, and a request has a 540 s time budget
(below the 597 s serving timeout). A PDF too long to finish in the budget comes back
with the pages done so far and `pages_skipped_time_budget: <first>-<last> ...` in
`error_status`; the pipeline re-requests those pages with `page_index`, or with
`page_start` and `page_limit` (see the
[raster page](raster.md#per-page-results-and-error_status)). A request may select at
most `MAX_OCR_PAGES` pages (1024). For Office files, ranges matter only when the
response is too large to handle in one piece.

The page count is not in the response (the 2.0 schema has no field for it). A
pipeline can:

- **Request fixed ranges up to a ceiling** and keep the non-empty results. A range
  past the end returns no pages and no error.
- **Read the count from the file in Spark** with a UDF: sheet count for XLSX
  (`openpyxl` `sheetnames`), or `DocxParser().parse(raw)[2]` for DOCX. Word's own
  page count in `docProps/app.xml` is cheaper, but it is whatever Word last saved
  and may not match the parser's estimate.

```sql
-- Ranges of 50 pages, up to 1,000 pages per file; empty ranges dropped.
WITH ranges AS (
  SELECT path, content, length, modificationTime, page_start
  FROM read_files('/Volumes/<catalog>/<schema>/docs/', format => 'binaryFile', pathGlobFilter => '*.docx')
  LATERAL VIEW explode(sequence(0, 950, 50)) r AS page_start
)
SELECT path, page_start,
  ai_query('ai-parse-document-fmapi',
    named_struct(
      'file_b64', base64(content),
      'mime_type', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
      'file_path', path, 'file_name', regexp_extract(path, '[^/]+$', 0),
      'file_size', CAST(length AS LONG), 'file_modification_time', CAST(modificationTime AS STRING),
      'page_start', CAST(page_start AS LONG), 'page_limit', CAST(50 AS LONG),
      'page_index', CAST(-1 AS LONG), 'reformat', true),
    returnType => 'STRUCT<response: STRING>').response AS parsed
FROM ranges
```

Each range's elements keep their file-wide `page_id`s; element `id`s restart at 0
in each response. Every row re-sends the whole file, so ranges do not reduce the
request size, only the response size.

### Foundation Model API rate limits: raise the output-token limit for large files

PDF pages, images, and PPTX pictures go through Foundation Model API pay-per-token
endpoints (`VISION_ENDPOINT`, `REFORMAT_ENDPOINT`), which have per-workspace rate
limits shared by every caller of the same model. The one large files run into is
**output tokens per minute**: for `databricks-gemini-3-8-flash`, the default is
100,000 output tokens per minute (input is 1,000,000). Every page uses output tokens
twice: the OCR reply lists each text line with its bounding box, and the layout reply
groups the lines into elements. A dense page can take a few thousand output tokens, so
a long PDF, or several requests at once, can use a minute's limit in seconds.

**Raising the output-token limit is advised before parsing larger files, such as
PDFs of 5 MB or more, or decks with many screenshots, especially in volume.** At the
default limit:

- Calls are rejected with HTTP 429. The serving logs (logger
  `ai_parse_document.vision`) show `ocr_page call attempt N failed` or
  `page_layout call attempt N failed` warnings, and each call is retried with backoff,
  up to `LLM_MAX_ATTEMPTS` (4) times.
- The waiting uses up the 540 s time budget, so pages come back in
  `pages_skipped_time_budget` (to re-request), and pages whose retries run out come
  back as `page N: ocr_failed: RateLimitError ...`.

To raise it, check the model's current limits in the workspace's AI Gateway page for
the model, and ask the Databricks account team for a higher output-token limit for
the model in `VISION_ENDPOINT` (and `REFORMAT_ENDPOINT`, if it is a different model).
`system.serving.endpoint_usage` records the input and output tokens of each call, which
shows how much a typical file uses. Until the limit is raised:

- Lower `MAX_PAGE_CONCURRENCY` (default 6), and send fewer large files at once.
- Request large PDFs in page ranges (`page_start`, `page_limit`), and re-request
  pages listed in `pages_skipped_time_budget`.
- Point `REFORMAT_ENDPOINT` at a different model: limits are per model, so the
  layout calls then use their own limit.
- For pictures in PPTX files, `PPTX_OCR_PICTURES = False` stops their OCR (their alt
  text is still used).

## Limits

Files come from users and are treated as untrusted. A row over any limit returns a
`limit_exceeded` error and is logged; nothing is partly parsed.

| `Limits` field | Configuration constant | Default | Checked |
|---|---|---|---|
| `max_file_bytes` | `MAX_FILE_BYTES` | 12,000,000 bytes | On the base64 length before decoding, then on the decoded bytes. Set by the Model Serving request limit: see [Request size](#request-size-16-mib-per-request) |
| `max_uncompressed_bytes` | `MAX_UNCOMPRESSED_BYTES` | 512 MiB | Total unpacked size of the Office ZIP package, before any part is read (zip bombs) |
| `max_zip_entries` | `MAX_ZIP_ENTRIES` | 10,000 | Entries in the Office ZIP package |
| `max_sheet_cells` | `MAX_SHEET_CELLS` | 2,000,000 | Populated cells in each selected worksheet (XLSX) |
| `max_ocr_pages` | `MAX_OCR_PAGES` | 1024 | Pages selected for OCR in one request (PDF, and PDF and image attachments in a .msg), before any page is rendered |
| `max_ocr_images` | `MAX_OCR_IMAGES` | 256 | Distinct pictures OCR'd in one request (PPTX). Over it, the rest are listed in `error_status` (`pictures_not_ocrd`) and the file is still parsed |
| `max_msg_depth` | `MAX_MSG_DEPTH` | 3 | Nested .msg attachments followed; deeper ones are listed as `attachment_skipped` |
| `max_package_index_bytes` | | 1 MiB | `[Content_Types].xml` and `_rels/.rels`, read to identify the format |

### Request size: 16 MiB per request

Model Serving rejects any request to a custom-model endpoint over 16 MiB (16,777,216
bytes), and so does `ai_query`, which sends rows to the endpoint in requests of its own
(Databricks documents the limit in "Model Serving limits and regions"). The file travels
base64-encoded, a third larger than the file, so:

- **The largest file is about 12 MB.** `MAX_FILE_BYTES` is 12,000,000 bytes, which is
  about 16,000,000 base64 characters and leaves room for the other columns.
- **A larger file never reaches the model.** Model Serving returns HTTP 400 (`Request
  size cannot exceed 16777216 bytes`) before the emulator can return a `row_error`, so
  the caller sees that error, not `limit_exceeded`. Through `ai_query`, the query
  fails, unless it is run with `failOnError => false`, which returns the error for
  that row.
- **A file just under the limit** (12,000,000 bytes up to about 12,500,000) reaches the
  model and gets `row_error: limit_exceeded: file is ... bytes; limit 12,000,000`.
- **Filter before calling.** A pipeline over a volume should leave out files the
  endpoint can't receive, for example
  `WHERE length < 12000000` on `read_files(..., format => 'binaryFile')`, and report
  them separately.
- `ai_query` groups rows into requests itself, and the number of rows per request is
  not documented or configurable. Each request must still fit in 16 MiB.

The managed `ai_parse_document` accepts documents up to 100 MB. Larger files need a
different way to reach the endpoint (for example a volume path instead of the bytes),
which is not implemented.

`ImageFilter` (`MIN_OCR_IMAGE_BYTES` 5,000 and `MIN_OCR_IMAGE_SIDE` 100 px) skips logos
and icons before OCR: PPTX pictures and .msg image attachments under either size.

The constants in the configuration cell are the defaults of the `Limits` dataclass;
`LIMITS = Limits()` is passed to the registry, its parsers, and the model. A test can
pass its own, such as `XlsxParser(Limits(max_sheet_cells=5))`.

## Versioning and logs

- `EMULATOR_VERSION` (configuration cell) versions the notebook's code. Each parser
  has its own `version`. Bump a parser's `version` when its output changes, and bump
  `EMULATOR_VERSION` with it: MAJOR for output-contract changes, MINOR for new types
  or features, PATCH for fixes.
- Where versions are recorded: the MLflow run name and tags, `log_model` metadata, a
  `versions.json` artifact, the registered model version (description and
  `emulator_version` tag), and the serving endpoint (`emulator_version` tag).
- Names: one registered model and one endpoint, `ai-parse-document-fmapi`, with no version
  in either name. Each run adds a model version, moves the `Production` alias to it,
  and updates the endpoint in place, so callers never change the name they call.
- Which version is running: the notebook shows its version at the top (the title cell
  must match `EMULATOR_VERSION`; the mock-data test checks it). The endpoint's
  `emulator_version` tag and the `emulator=` field of every serving log line show what
  is deployed. The test notebook, `ai-parse-document-fmapi-test.ipynb`, prints the
  endpoint's version and, given `expected_version`, requires it.
- Serving logs: logger `ai_parse_document`, at INFO (vision retries:
  `ai_parse_document.vision`). It writes a startup
  line with the emulator and parser versions, one line per row, and the version on
  every failure:

  ```
  parsed emulator=1.1.0 file=report.xlsx parser=XlsxParser/1.1.0 bytes=5700 reformat=True pages=1 total_pages=2 range=0-0 truncated=True elements=6 page_errors=0 ms=2
  row failed emulator=1.1.0 file=a.gif error=unsupported_format: GIF image (.gif, image/gif) is not supported; convert it to PNG or JPEG. ...
  ```

## Changes by version

- **1.2.1**
  - `MAX_FILE_BYTES` is 12,000,000 bytes (was 64 MiB), the largest file that fits in a
    Model Serving request once base64-encoded. Larger files never reached the model:
    Model Serving rejects them with HTTP 400. See
    [Request size](#request-size-16-mib-per-request).
  - Parsing and output are otherwise unchanged, and so are the parser versions.
- **1.2.0**
  - Plain text (`.txt`, `TextParser` 1.0.0) and CSV (`.csv`, `CsvParser` 1.0.0). Text
    content is identified by `PlainText` (a byte-order mark, or UTF-8 or Windows-1252
    without NUL bytes); a CSV file by its declared type or `.csv` name. Before, text
    files were `unrecognized_format`. RTF is recognized and rejected by name. See the
    [text and CSV page](text.md).
  - `.txt` and `.csv` attachments in .msg files are parsed, routed by the attachment's
    name (`MsgParser` 1.2.0); before, they were skipped as `unrecognized_format`.
  - Optional `model` and `reformat_model` columns choose a row's models, from
    `ALLOWED_MODELS` (configuration cell): `model` for OCR and layout calls, and
    `reformat_model`, when set, for layout calls. Rows without them use
    `VISION_ENDPOINT` and `REFORMAT_ENDPOINT`, as before. `ALLOWED_MODELS` adds `databricks-gemini-3-8`.
    See [Choosing the model](#choosing-the-model).
  - New error codes: `invalid_model` for a name that isn't allowed, and
    `model_unavailable` when a model's endpoint doesn't exist or refuses access (HTTP
    401, 403, or 404). Before, a missing endpoint gave an `ocr_failed: NotFoundError`
    entry for every page.
  - Parser output for rows without `model` is unchanged, and so are the parser
    versions. `parse()` takes a `model` argument, which parsers that make no model
    calls ignore.
- **1.1.1**
  - Deployment only; parsing and output are unchanged, and so are the parser versions.
  - The logging cell pins `numpy`, `pydantic`, and `cloudpickle` in `pip_requirements` to
    the versions installed where the notebook runs, read with `importlib.metadata`,
    instead of fixed versions (`numpy<2.3`, `pydantic==2.10.6`, `cloudpickle==3.1.2`).
    The fixed pins differed from serverless environment versions 5 and 6, and the
    served model then failed to load (`DEPLOYMENT_FAILED`, `TypeError`). The pinned
    versions are recorded in the run's `versions.json`.
- **1.1.0**
  - Macro-enabled Office files: `.docm`, `.dotm` (`DocxParser` 1.1.0), `.xlsm`, `.xltm`
    (`XlsxParser` 1.1.0), `.pptm`, `.ppsm`, `.potm` (`PptxParser` 1.1.0), on their own
    and as .msg attachments (`MsgParser` 1.1.0). Macros are never run. They were
    rejected as `unsupported_format` in 1.0.0.
  - A `.pptm` (or other variant) sent with its base format's MIME type is parsed, not
    rejected.
  - Legacy Word `.doc` (Word 97-2003), best effort: `DocParser` 1.0.0 reads the text,
    simple tables, Heading 1-9, fields' results, and page breaks with `olefile`; no
    new dependency. Footnotes, headers and footers, text boxes, and pictures are not
    read. Word 6.0/95 and password-protected files are rejected by name. In 1.0.0,
    `.doc` was rejected (and skipped as a .msg attachment).
  - XLSX array formulas (Ctrl+Shift+Enter) and data-table formulas saved without a
    cached result show as `#UNSUPPORTED`. In 1.0.0 they showed the openpyxl object's
    name.
  - XLSX formulas without cached results (files written by scripts or exports): adds
    SUMIF, SUMIFS, COUNTIF, COUNTIFS, AVERAGEIF, AVERAGEIFS, VLOOKUP, HLOOKUP, INDEX,
    MATCH, IFNA, CEILING, FLOOR; defined names; whole-column references; empty
    arguments; `&` inside function arguments; error literals; and Excel's text
    comparisons (without case; blank equals "" and 0). A formula that depends on an
    unsupported one is now `#UNSUPPORTED` instead of `#VALUE!`, and text that starts
    with "=" is shown as text. On the mock workbooks with cached results ignored, 96%
    of formula cells are evaluated (79% in 1.0.0), all matching Excel. Workbooks
    saved by Excel use their cached results, as before.
  - Output for `.docx`, `.xlsx`, `.pptx`, PDF, and image files is otherwise unchanged
    (the 85 Office mock files give identical elements in 1.0.0 and 1.1.0).
- **1.0.0**: first release (PDF, PNG, JPEG, DOCX, XLSX, PPTX, .msg).

## Testing

- **Local check cell** (in the notebook, before logging the model): builds a PDF, a
  PNG, a DOCX, an XLSX, two PPTX decks (one with a screenshot, a cropped copy of it, a
  logo, and speaker notes), and .msg files in memory (`SampleFiles`; .msg files are
  written by a small OLE2 writer, `CompoundFile`). PDF and PNG run through
  the real vision pipeline code with a stand-in FMAPI client (`StandInFmapiClient`):
  structured-output OCR and layout, orphan spans, the layout fallback, truncated OCR
  salvage, the time budget, image shrinking, raw mode, and the OCR page limit. PPTX
  pictures run through the same client: one OCR call per distinct picture, the logo
  skipped, boxes mapped through the crop, the picture cap, and the time budget. The
  .msg checks cover the header and body, plain-text, HTML, and RTF bodies, DOCX, PDF,
  XLSX, and nested .msg attachments as pages, skipped attachments, page ranges across
  attachments, and the depth and OCR limits. It also checks each parser's output, page
  ranges, each input limit (with injected `Limits`), and that every unsupported or
  mislabeled format (template, slide show, legacy, password-protected, PDF, PNG, plain
  ZIP) gets its named error. Each macro-enabled format is built from the DOCX, XLSX,
  and PPTX samples (with a VBA project part, as Office saves it) and must be detected,
  accepted undeclared, as itself, and as its base type, give the same elements as the
  base file, and parse as a .msg attachment. A `.doc` is built in memory
  (`SampleFiles.doc`) and checked element by element, with the Word 95 and password
  rejections. Text and CSV checks cover detection (and that binary samples are not
  text), routing by declared type and by file name, RTF rejection, paragraphs and
  form-feed pages, BOM, UTF-16, and Windows-1252 decoding, CSV quoting, delimiters,
  ragged rows, paging with the header repeated, the cell limit, and text and CSV
  attachments in a .msg.
- **`tests/test_mock_data.py`** loads the schema, parser, and model cells from the
  notebook (MLflow and the Databricks SDK are stubbed; a stand-in FMAPI client answers
  model calls). It runs every file in `mock_data/pdf`, `mock_data/docx`, `mock_data/doc`, `mock_data/xlsx`,
  `mock_data/pptx`, `mock_data/msg`, `mock_data/txt`, and `mock_data/csv` through `predict()` and checks: content
  detection, schema validity with no errors (other than skipped .msg attachments), sequential element IDs, page selection
  (`page_limit`, last `page_index`, past the end), that 2-page `page_start` batches
  combine to the whole-file result, raw mode, and text coverage. For PDFs, coverage
  means every page was rendered and went through OCR and layout; with the stand-in
  client it says nothing about OCR quality, which needs a real FMAPI endpoint.
  `mock_data/` is git-ignored; supply your own files. The .msg and `.doc` samples
  (`mock_data/doc`), and the macro-enabled `.docm`, `.xlsm`, `.pptm`, and `.ppsm`
  samples in the docx, xlsx, and pptx folders, are Apache POI test files (`test-data`,
  Apache License 2.0). The `.txt` and `.csv` samples are generated by
  `tests/make_text_samples.py` (made-up content in several encodings and dialects).
- **Test notebook** (`ai-parse-document-fmapi-test.ipynb`; in the bundle's `dev` and
  `stage` targets it runs as the job's second task, after the deploy task, and it can be
  run by hand; it is a separate notebook because it depends on the workspace) calls the
  deployed endpoint as a client does: REST with built-in samples (a one-page PDF and a
  PNG through OCR and layout, a text file, and a CSV), the endpoint's version, the
  `model` and `reformat_model` columns (rejected names, and an allowed override), and
  SQL `ai_query` over a volume of sample files. It imports nothing from the deploy
  notebook. Widgets: `endpoint_name`, `expected_version` (the test task passes the
  version the deploy task published), `override_model` (comma-separated), and
  `sample_docs_path`.

## Design decisions

### One library and endpoint for every supported type

PDF, images, Office files, and .msg files are parsed by one notebook and one endpoint,
`ai-parse-document-fmapi`.

- **Why:** one routing layer, one set of limits and error codes, one version, and one
  log stream for every document a pipeline sends. A pipeline sends every file to the
  same endpoint and gets the same schema back.
- **Cost:** the endpoint carries the vision dependencies (`openai`, `pypdfium2`, the
  two FMAPI endpoint resources) even for Office-only traffic; Office requests never
  call them.
- **Name:** the notebook, model, and endpoint keep the upstream name,
  `ai-parse-document-fmapi`, so callers of the PDF and image endpoint get the new
  types under the name they already use.

### Read Office files' structure; OCR only the pictures

The three Office parsers read the Office XML directly instead of rendering pages
and running vision OCR. Pictures on PPTX slides are the exception (next decision).

- **Why:** the text and structure are exact, with no OCR misreads and no guessing
  headings or tables from pixels. Parsing takes milliseconds and costs nothing per
  page. It needs only pip packages; rendering Office files would need LibreOffice in
  the serving container.
- **Cost:** no real page layout for DOCX: its bounding boxes are placeholders and its
  page numbers are estimates; text inside images is not read. The
  [DOCX page](docx.md) covers when image-based OCR would be worth adding, and how. PDF
  and images have no structure to read, so they use the vision pipeline.

### OCR pictures on PPTX slides, through the FMAPI vision pipeline

Each distinct picture on a slide (not logos or icons) goes through the same OCR and
layout calls as a PDF page, and its elements are placed on the slide where the picture
is.

- **Why:** decks often carry their content in screenshots and pasted diagrams. On the
  28 mock decks, OCR of embedded pictures added about 4,550 words the slide text didn't
  have (95,000 characters), and on about 14 slides it was nearly all the content.
  Without it those slides came back almost empty.
- **FMAPI rather than local OCR:** the alternative compared was local OCR on the CPU
  with RapidOCR (`rapidocr-onnxruntime`). Its output had missing spaces,
  dropped letters, and broken lines ("alernaive", "SECURITYCONTROLSTO"), took about 93 s
  of CPU for the 28 decks, and would add onnxruntime and bundled models derived from
  Baidu PaddleOCR, which would need a security review. The vision pipeline is
  already a dependency here, with credentials, retries, and a time budget, and returns
  layout (tables, figures) as well as text.
- **Cost:** two model calls per distinct picture, and time: a deck of many screenshots
  is slower and can hit the time budget. Mitigations: the small-image filter, one call
  per distinct picture, the `MAX_OCR_IMAGES` cap, and `PPTX_OCR_PICTURES` to turn it off.
- **Rejected:** rendering whole slides to images and OCRing them. It would need
  LibreOffice in the serving container, and slide text is read exactly from the XML.

### Read .msg with olefile, and parse attachments with the existing parsers

- **Why olefile:** an Outlook .msg is an OLE2 compound file of MAPI property streams,
  and the properties needed (subject, sender, recipients, date, bodies, attachments) are
  a small, documented set (MS-OXMSG). `olefile` is BSD-licensed and `compressed-rtf` is
  MIT. `extract-msg`, the common Python library for .msg files, is GPL-3.0, so it isn't
  used here (it was only used locally, to check this parser's output).
- **Why attachments become pages:** an email's attachments are often the actual
  content (the report, the deck). Routing them through the registry gives them the same
  parsing, limits, and errors as files sent on their own, and page ranges work across
  the whole message.

### Parser classes that own their type's details

Each file type is a class with its MIME type, extensions, aliases, version, and parse
logic. Routing works only through the base-class interface.

- **Why:** adding a type means adding a class and registering it, with no edits to the
  model or routing code. Each type's details stay in one place, and a shared base
  (`OoxmlParser`) holds what Office formats have in common.
- **Rejected:** branching on the type inside the model (`if pdf ... elif image ...`),
  which is what the upstream notebook did with its `%PDF` check.

### Classes for every toolkit, passed in through constructors

Everything is a method of the class that owns it: format detection
(`FormatDetector`), limits (`Limits`), alt-text cleanup (`AltTextCleaner`), routing
(`ParserRegistry`), row parsing (`RowRequest`), and each parser's own helpers (the XLSX
toolkit, PPTX `Affine`). Each class receives what it uses through its constructor,
with defaults.

- **Why:** a helper's owner and callers are explicit, and a test or caller can
  substitute one piece without editing globals: a parser with lower limits, a registry
  with fewer parsers, an XLSX parser with its own `UnitInference`. Module-level
  functions and global limits made both harder.
- **Cost:** the XLSX port no longer mirrors upstream's module layout. Its logic is
  unchanged (see the [XLSX page](xlsx.md)); the module-to-class mapping makes syncing
  with upstream a matter of applying diffs to the matching classes.

### Identify the format from the content; check the declared type against it

Every file's format is identified from its bytes (`FormatDetector`), and the declared
`mime_type`, when given, must be a supported type and agree with the content.

- **Why:** a file name or label can be wrong, and a parser library given the wrong
  format fails with an error that doesn't say why. Identifying the real format means
  every rejection names it: "PowerPoint slide show (.ppsx)", not
  "not a PowerPoint file" from inside `python-pptx`. Detection also keeps callers
  working that send no type or a generic one.
- **Detail:** `.pptx`, `.pptm`, `.ppsx`, and `.potx` have the same parts; they differ
  only in the content type the package declares for its main part, so that is what is
  read. Checking for the main part alone would treat a slide show or template as
  a `.pptx`.

### Unsupported formats are recognized, not just refused

The detector knows the formats people send by mistake (variants, legacy binary,
password-protected, PDF, images), with a hint for each.

- **Why:** "save it as .pptx" or "convert it to PNG or JPEG" turns a failed row into a
  fix instead of an investigation.

### Macro-enabled files are read; their macros are not

`.docm`, `.dotm`, `.xlsm`, `.xltm`, `.pptm`, `.ppsm`, and `.potm` are parsed by the
parser for their base format (`variants`).

- **Why:** they have the same parts as `.docx`, `.xlsx`, and `.pptx`, plus a VBA
  project (`vbaProject.bin`). The content is what callers want, and asking them to
  re-save files from a source system isn't practical.
- **Macros:** the VBA project is never opened, decoded, or run. `openpyxl` drops it
  (`keep_vba` is off); `python-docx` and `python-pptx` load it as an opaque part and
  nothing reads it. No library used here can run VBA.
- **Detail:** `python-docx` accepts only a `.docx` main part, and `python-pptx` only
  `.pptx` and `.pptm`, so `DocxParser` and `PptxParser` open the package directly
  and map the other macro-enabled main parts to the library's document or
  presentation part class. Output for the same content is identical to the base
  format's (the local check compares them).
- **Not included:** non-macro templates and slide shows (`.dotx`, `.xltx`, `.ppsx`,
  `.potx`) and binary `.xlsb` are still rejected with a hint. The first four could be
  added the same way.

### Strict 2.0 output; versions outside the response

The response is validated against the exact 2.0 Pydantic model (`extra="forbid"`)
before it is returned. Nothing is added to it, including versions.

- **Why:** consumers of `ai_parse_document` 2.0, such as `ai-prep-search`, get
  exactly the schema they expect. `metadata.version` must be `"2.0"`, so the emulator
  version is recorded in MLflow, on the endpoint, and in the logs instead.

### Every row returns a schema-valid response

A row that fails (unsupported type, mismatched content, corrupt file) returns an
envelope with no pages and `error_status = ["row_error: <code>: <message>"]`. The
failure is logged with the emulator version, file name, and code.

- **Why:** one bad file doesn't fail a batch `ai_query` over a whole volume, and the
  error is visible in the output table next to the path. The stable codes let a
  pipeline count or route failures without parsing messages.

### A `model` column, an optional `reformat_model`, and one allowlist

A row chooses one model for both of its calls with `model`, and can choose a different
layout model with `reformat_model`, only from `ALLOWED_MODELS`.

- **Why `model` sets both:** the two calls use the same model by default, and most
  callers think of "the model", not the two steps; one column keeps their rows simple.
- **Why `reformat_model` too:** the layout call reads OCR text, not images, so it can
  use a cheaper or faster model, or a different model's rate limit. It is optional and
  takes precedence over `model` for layout calls only.
- **Rejected:** two required columns (`vision_model`, `reformat_model`), which make
  every caller learn the two steps; and named profiles (`profile`: `"accurate"` ->
  a model pair), which hide endpoint names but add a concept to maintain.
- **One allowlist for both:** simpler to configure. The cost is that every allowed
  model must accept images, including one meant only for layout.
- **Why an allowlist:** the served model can only call endpoints declared as resources
  when it is logged; any other name would fail with a permission error after the file
  was rendered. Checking the name first gives one clear `invalid_model` error and costs
  nothing. It also keeps callers to models that have been checked to return this
  output.
- **Why `model_unavailable` fails the row:** a model that doesn't exist or refuses
  access fails the same way on every page, so one error naming the model is clearer
  than one per page, and the rest of the pages aren't attempted.
- **Cost:** adding a model means editing `ALLOWED_MODELS` and re-running the logging
  and endpoint cells.

### Keep the `reformat` column

For PDF and images, `false` skips the reformat call and returns the OCR output, as
in the upstream notebook. For other types there is no model step to skip; `false`
returns the same raw pages shape, built from the elements.

- **Why:** rows built for the upstream notebook work unchanged.

### All code inside the notebook

The parsers are notebook cells, not an installed package.

- **Why:** the notebook deploys on its own, like the other notebooks in this repo.
  MLflow pickles the model class and the functions it uses by value (cloudpickle),
  so the served model carries the exact code it was logged with, and the only
  serving dependencies are public pip packages.
- **Cost:** a long notebook. Each parser's cell is self-contained, with a header
  pointing to its page in `docs/parsers/`.
- **Rejected:** a separate Python package (`code_paths` or a wheel). It would add a
  build and release step, and the notebook would no longer deploy on its own.

### Pin the pickling libraries to the notebook's environment

`numpy`, `pydantic`, and `cloudpickle` are pinned in `pip_requirements` to the exact
versions installed where the logging cell runs, read at logging time.

- **Why:** the model is pickled with those libraries and loaded with them in the
  serving container. If the container installs other versions, the model can fail to
  load. Fixed pins in the notebook go stale as serverless environment versions (and
  Databricks Runtime versions) change; reading the versions keeps them equal to the
  ones the model was pickled with.
- **Cost:** the serving container's versions follow whatever environment the notebook
  ran in, so two runs on different environments register models with different pins.
  The pins are recorded in each run's `versions.json`.

### The pipeline owns large documents

The endpoint parses the pages a row asks for. Splitting a large file into ranges,
and combining the results, is the pipeline's job.

- **Why:** one row returns one envelope, and that envelope can't say "this is part
  of a larger file". Only the pipeline sees every range of a file, so only it can
  decide how to split and combine them. Ranges (`page_start` + `page_limit`) give
  it that control, and `page_index` is kept for single-page requests.
- **Default of 1024 pages:** the expected use is to send a whole file and get the
  whole file back, so the default is set high enough that real documents are not
  cut short. It was 4, which silently cut most documents short. Page ranges are
  available but not needed for that use; the default may be refined later. PDFs are
  capped separately by `MAX_OCR_PAGES`, because each page costs model calls.

### Truncation goes to the logs, not `error_status`

When a request returns fewer pages than the file has, the log line records
`total_pages`, the `range` returned, and `truncated=True`.

- **Why:** the strict 2.0 schema has no field for it, and putting it in
  `error_status` would make a correct partial result look like a failure to
  consumers that check that field.
- **Contrast:** per-page PDF problems (`page <n>: reformat_failed`, `ocr_failed`,
  `ocr_truncated`, `pages_skipped_time_budget`) do go in `error_status`. That content
  is degraded or missing, which consumers should see, and the upstream notebook reports
  them the same way.

### Hard limits on untrusted input

File size, unpacked package size, package entries, and cells per sheet are capped,
and a file over a limit is rejected whole.

- **Why:** an Office file is a ZIP package. A small upload can unpack to gigabytes
  (a 600 KB test package declares 600 MB), and openpyxl loads the whole workbook
  into memory, twice. Without limits, one file can exhaust the serving container's
  memory and fail every request on that replica. The package check reads only the
  ZIP directory, so a zip bomb is rejected in milliseconds.
- **Rejected:** partial parsing up to the limit. A silently truncated document is
  harder to detect downstream than a clear error.

### A logging handler that serving can see

`load_context()` attaches a stream handler to the model's logger at INFO and turns
off propagation.

- **Why:** Model Serving captures stdout and stderr, but Python loggers have no
  handler by default, so INFO lines would never reach the endpoint's logs.
  Propagation is off so lines aren't printed twice if the container configures the
  root logger.
