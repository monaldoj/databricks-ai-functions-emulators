# Raster parsers (`PdfParser`, `PngParser`, `JpegParser`) and the vision pipeline

PDF, PNG, and JPEG files are parsed by rendering page images and sending them to
Databricks Foundation Model API (FMAPI) endpoints: a vision endpoint for OCR, and a
reformat endpoint that groups each page's OCR lines into the `ai_parse_document` 2.0
element taxonomy. This is the pipeline of this notebook at upstream commit `0111e6b`
("large pdfs"), kept with its code and names inside the notebook's parser structure. For
routing, the `parse()` contract, limits, and versioning, see the
[parsing structure](README.md).

| Parser | MIME type | Extensions | Version |
|---|---|---|---|
| `PdfParser` | `application/pdf` | `.pdf` | `1.0.0` |
| `PngParser` | `image/png` | `.png` | `1.0.0` |
| `JpegParser` | `image/jpeg` (aliases `image/jpg`, `image/pjpeg`) | `.jpg`, `.jpeg` | `1.0.0` |

- **Identified by:** `FormatDetector`, from the file's first bytes (`%PDF`, the PNG
  signature, the JPEG signature). GIF, TIFF, WebP, and BMP are recognized and rejected with
  `unsupported_format` ("convert it to PNG or JPEG").
- **Text layer:** not used. Every page is OCR'd from its rendered image, as upstream
  does, so scanned and born-digital PDFs are handled the same way.

## How it works

```
bytes
 ├─ page_count                 pypdfium2 (PDF) or 1 (image)
 ├─ select_page_ids            page_start / page_limit / page_index
 ├─ MAX_OCR_PAGES check        more selected pages than the limit -> limit_exceeded
 ├─ _iter_pages                render lazily on the request thread (pdfium is not thread-safe);
 │                             stop when < 20 s of the request budget is left -> pages skipped
 └─ per page, MAX_PAGE_CONCURRENCY at a time (at most ~2x that many images alive):
     ├─ _extract_page          image shrunk to fit FMAPI's 16 MiB request limit if needed;
     │                         vision endpoint, structured output: one span per text line,
     │                         named-key bboxes on a 0-1000 scale -> rescaled to image pixels
     └─ _layout_page           reformat endpoint, structured output, this page only: elements
                               that reference span and caption numbers; bboxes computed locally
                               as exact unions; spans left out become text elements (conf 0.4)
 -> ParseResult(page_ids, elements (ids renumbered across pages), total_pages, errors, raw_pages)
```

- **Structured outputs:** both calls send `response_format` = `json_schema` (strict),
  so replies are always valid JSON, including LaTeX-heavy pages. The layout schema
  limits `type` to the 2.0 element types.
- **Retries:** only for transient errors (rate limit 429, timeout, connection, 5xx),
  up to `LLM_MAX_ATTEMPTS`, with exponential backoff and jitter, and never past the
  request's time budget. A reply cut off at `max_tokens` is never retried.
- **Time budget:** each request gets `REQUEST_BUDGET_SECONDS` (540 s, below the 597 s
  Model Serving timeout), shared by all rows in the request. Pages not started in time
  are skipped, and `error_status` gets
  `pages_skipped_time_budget: <first>-<last> (<n> pages); re-run those pages with page_index`.
  The request returns the pages finished so far instead of timing out, which would
  make `ai_query` retry the whole document.
- **`reformat = false`:** the layout call is skipped, and the response is the OCR
  output, `{"pages": [{"page_id", "width", "height", "spans", "region_captions"}]}`.
- **Images:** a page image is sent as PNG if it fits FMAPI's 16 MiB request limit,
  otherwise as JPEG at decreasing quality, otherwise downscaled until it fits. Pillow
  refuses images over its decompression-bomb limit (`Image.MAX_IMAGE_PIXELS`),
  reported as `limit_exceeded`.

### Per-page results and `error_status`

A page never fails the whole row. Each problem adds an entry to `error_status`:

| Entry | Cause | What the page returns |
|---|---|---|
| `page <n>: ocr_failed: <Type>: <message>` | The vision call failed after retries, or the budget ran out mid-page | No elements |
| `page <n>: ocr_truncated (max_tokens=16384)` | The OCR reply hit `VISION_MAX_TOKENS` | Every complete span recovered from the cut-off reply |
| `page <n>: reformat_failed: <Type>: <message>` | The layout call failed | One `text` element per OCR span, confidence 0.5 |
| `pages_skipped_time_budget: ...` | The request's time budget ran out | Those pages are left out |

### `VisionPipeline`

One instance is shared by the three raster parsers, and by `EmbeddedImageOcr` for
pictures on PPTX slides ([PPTX page](pptx.md#pictures-ocr)), and held by the registry
(`ParserRegistry.vision`). It is created with its settings when the notebook runs and
pickled with the model without a client; `load_context()` calls `connect()` in the
serving container, which creates an OpenAI-compatible client for
`<workspace>/serving-endpoints` (`max_retries=0`, so retries respect the budget) with
the scoped credential that MLflow's `DatabricksServingEndpoint` resources provide.
`predict()` calls `refresh_token()` on every request. The deadline is passed into each
call, not stored, because concurrent requests share one model instance.

Its code is upstream's, with the same method and attribute names (`_chat_json`,
`_encode_image_for_request`, `_extract_page`, `_layout_page`, `_process_page`,
`vision_client`), so a later upstream change can be applied as a diff.
`to_elements()` turns upstream's element dicts into schema `Element`s, dropping any
that break the strict 2.0 contract, as upstream does when it builds the envelope.

| Setting (configuration cells) | Default | Use |
|---|---|---|
| `VISION_ENDPOINT` (widget and bundle variable `vision_endpoint`) | `databricks-gemini-3-8-flash` | OCR |
| `REFORMAT_ENDPOINT` (widget and bundle variable `reformat_endpoint`) | `databricks-gemini-3-8-flash` | Layout |
| `ALLOWED_MODELS` | the two above, plus `extra_allowed_models` (widget and bundle variable; default `databricks-gemini-3-8`) | Models a row may choose with its `model` column (both calls) and `reformat_model` column (layout calls) ([Choosing the model](README.md#choosing-the-model)) |
| `RENDER_DPI` | 200 | PDF render resolution |
| `VISION_MAX_TOKENS` | 16384 | OCR reply, per page |
| `REFORMAT_MAX_TOKENS` | 16384 | Layout reply, per page |
| `LLM_MAX_ATTEMPTS` | 4 | Attempts per call, transient errors only |
| `MAX_PAGE_CONCURRENCY` | 6 | Pages processed in parallel (FMAPI has a workspace-wide output-token rate limit) |
| `REQUEST_BUDGET_SECONDS` | 540 | Time budget per request |
| `LLM_TIMEOUT_SECONDS` | 150 | Timeout per call |
| `MAX_OCR_PAGES` (`Limits.max_ocr_pages`) | 1024 | Pages per request (to be revisited) |

The values are upstream's.

## Changes from the upstream notebook at `0111e6b`

The upstream notebook at `0111e6b` and this one were run side by side on the same
inputs, with the same stand-in FMAPI client, and their JSON compared (element `id`s
and `metadata.id` aside).

**Identical:** a multi-page PDF with `page_limit` set, a PNG, `reformat = false`, a
`page_index` past the end, a layout reply that isn't valid JSON (`reformat_failed`
fallback), a truncated OCR reply (`ocr_truncated` salvage), an OCR endpoint failure
(`ocr_failed`), a 60-page request, and a request whose time budget runs out
(`pages_skipped_time_budget`). The prompts, schemas, image handling, bounding boxes,
element types, confidence, error entries, `image_uri`, and metadata are the same.

**Changed, by design:**

| Case | Upstream at `0111e6b` | 1.0.0 | Why |
|---|---|---|---|
| `page_limit` omitted | First 4 pages | All pages (default 1024) | The expected use is "send the whole file"; 4 cut most documents short silently |
| `mime_type` doesn't match the content (a PDF sent as `image/png`) | Ignored; parsed by content | `row_error: content_mismatch: sent as PNG image (...), but the content is PDF (...)` | A wrong label is reported instead of silently ignored |
| GIF, TIFF, WebP, BMP | Parsed through Pillow as one page | `row_error: unsupported_format: GIF image ... convert it to PNG or JPEG` | The supported list is PDF, PNG, JPEG |
| More than `MAX_OCR_PAGES` (1024) pages selected | Attempted, within the time budget | `row_error: limit_exceeded` | A hard cap on a single request |
| File over `MAX_FILE_BYTES` (12,000,000 bytes) | Parsed | `row_error: limit_exceeded`; files over about 12.5 MB are rejected by Model Serving (HTTP 400) before they reach the model | The 16 MiB Model Serving request limit ([Request size](README.md#request-size-16-mib-per-request)) |
| Row-level errors (corrupt file, bad base64) | `row_error: <message>` | `row_error: <code>: <message>` | Stable error codes |
| Page selection | `page_limit`, `page_index` | Also `page_start`, for ranges | Re-running skipped pages, or batching |

The log line also changed: the endpoint logs one line per row with its version,
parser, pages, and error count.

## Design decisions

### Keep upstream's pipeline code and names

- **Why:** one notebook, one endpoint, and one set of versions, limits, error codes,
  and logs for every supported type. The pipeline code is upstream's at `0111e6b`, with
  the same method and attribute names, so PDF and image behavior matches and anyone who
  knows the upstream model cell can find the same code in the `VisionPipeline` cell.
- **Driver:** upstream's `_iter_pages` and `_handle_row` are now `RasterParser._iter_pages`
  and `RasterParser.parse`.

### Partial results under a time budget, plus a hard page cap

- **Why (budget, from upstream):** a request that runs past the 597 s serving timeout
  fails, and `ai_query` retries the whole document, so a long PDF could never finish.
  Returning the pages finished so far, with the skipped range in `error_status`, lets
  the pipeline re-run just those pages.
- **Why (cap):** `MAX_OCR_PAGES` rejects a request clearly before any work, for
  requests far larger than any budget could finish. At 1024 it rarely applies; the
  budget is what normally limits a long PDF.

### Inject the vision pipeline

- **Why:** the raster parsers receive the `VisionPipeline` they use. The notebook's
  local check passes one with a stand-in client, so the real OCR, layout, truncation
  salvage, fallback, time budget, and image shrinking code is tested without calling
  FMAPI.

## Known limits

- No PDF text layer, form fields, or annotations are read; every page is OCR'd.
- Multi-page TIFF and other image formats are not supported.
- OCR quality and element typing depend on the configured FMAPI model.
- Password-protected and corrupt PDFs fail to open in pypdfium2 (`PdfiumError`) and return
  `parse_failed`.
- Pages skipped by the time budget have to be re-requested (`page_index`, or
  `page_start` and `page_limit`).
- Throughput is bounded by the workspace's Foundation Model API rate limits, mainly
  output tokens per minute (100,000 by default for `databricks-gemini-3-8-flash`).
  Raising it is advised before parsing larger files, such as PDFs of 5 MB or more; see
  [Foundation Model API rate limits](README.md#foundation-model-api-rate-limits-raise-the-output-token-limit-for-large-files).

## Verification

- **Local check cell:** a generated PDF and PNG run through the real rendering, OCR,
  layout, fallback, truncation-salvage, time-budget, and image-shrinking code with a
  stand-in FMAPI client, plus the side-by-side comparison with the upstream notebook.
- **Mock data:** 26 PDFs in `mock_data/pdf` (2 to 96 pages; product guides, whitepapers,
  security best-practice guides, datasheets, an arXiv research paper with figures and
  equations, and one image-only file) pass
  `tests/test_mock_data.py` with the stand-in client: every page is rendered and goes
  through OCR and layout, page ranges and 2-page batches match the whole file, and raw
  mode returns every page. The whole set takes under a minute.
- **Not covered locally:** OCR and layout quality. That needs a real FMAPI endpoint:
  the test notebook (`ai-parse-document-fmapi-test.ipynb`) after deployment, or the parsers called with a
  connected `VisionPipeline` in a workspace notebook.
