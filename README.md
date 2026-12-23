# Databricks AI Functions — Emulators & Shims

This repo recreates Databricks' managed AI building blocks — the `ai_parse_document`
and `ai_prep_search` SQL/Python functions and the managed embedding endpoints that
power Vector Search — on workspaces where they don't exist natively, most notably
**GovCloud**. Each notebook packages the missing capability as a customer-managed
MLflow model behind a Model Serving endpoint, exposing the same interfaces so existing
parse → prep → index → query pipelines keep working unchanged.

## Why "emulators" and "shims"?

The two framings describe the same artifacts from different angles:

- **Shim** — a shim intercepts an expected API call and adapts it to an alternative
  backend. Native `ai_prep_search` / text-splitting workflows need a functional
  embedding endpoint behind the scenes; in GovCloud, managed endpoints like
  `databricks-bge-large-en` don't exist, so the shim would have nothing to target.
  Deploying an OSS embedding model to Model Serving is the prerequisite infrastructure
  that gives the shim an endpoint to talk to. If `ai_prep_search` is the adapter plug,
  the OSS Model Serving deployment is the generator you brought along to supply the
  electricity.

- **Emulator** — an emulator fully duplicates the behavior of a missing system. In
  commercial Databricks, managed embedding endpoints exist under `system.ai` / FMAPI
  as a zero-setup, pay-per-token service. Here, customer-managed Model Serving
  *emulates* that missing managed platform capability, exposing the same standard,
  OpenAI-compatible interface (`/serving-endpoints/{name}/invocations`).

The repo doesn't just emulate the high-level SQL/Python functions — it emulates the
**entire vertical stack**: the high-level functions *plus* the managed model endpoints
that power them.

## Notebooks

### `ai-parse-document-fmapi.ipynb` — `ai_parse_document` 2.0 for PDF, images, Office, Outlook, text, and CSV

**Version 1.2.1.** Builds and deploys an MLflow pyfunc model
(`<catalog>.<schema>.ai-parse-document-fmapi`, endpoint `ai-parse-document-fmapi`) that
parses PDF, PNG, JPEG, DOCX, XLSX, PPTX (and their macro-enabled versions), legacy Word `.doc` (best effort), Outlook `.msg`, plain text (`.txt`), and CSV files into the
`ai_parse_document` 2.0 schema, using Databricks Foundation Model APIs where a model is
needed. Output is the 2.0 JSON string in a `response` column, validated against a strict
Pydantic model (`extra="forbid"`), behind a **CPU** Model Serving endpoint: all inference
is remote FMAPI, so no GPU is needed.

- **PDF, PNG, JPEG** (vision pipeline, as of upstream commit `0111e6b`): pages are
  rasterized locally (`pypdfium2`); a **vision endpoint** returns OCR spans with
  bounding boxes and a **reformat endpoint** groups them into 2.0 elements, both with
  structured outputs. Pages are processed concurrently under a 540 s per-request time
  budget (pages that don't fit are listed in `error_status` as
  `pages_skipped_time_budget`), with at most `MAX_OCR_PAGES` (1024) pages per request.
  See [docs/parsers/raster.md](docs/parsers/raster.md), including what changed from the
  upstream notebook at `0111e6b`.
- **Office files** are read directly from their structure (pure Python). DOCX and XLSX
  make no model calls; pictures on PPTX slides are OCR'd through the same vision
  pipeline as PDF pages.
- **Plain text and CSV** (no dependencies, no model calls): the encoding is detected
  (byte-order mark, UTF-8, or Windows-1252). A `.txt` file's paragraphs become text
  elements, with form feeds as page breaks; a CSV file becomes HTML tables of
  `CSV_ROWS_PER_PAGE` rows per page, each with the header row. Text has no signature,
  so a CSV file is recognized by its declared type (`text/csv`) or its `.csv` name.
  See [docs/parsers/text.md](docs/parsers/text.md).
- **Dispatch by type.** Each file type is a parser class (`PdfParser`, `PngParser`,
  `JpegParser`, `DocxParser`, `DocParser`, `XlsxParser`, `PptxParser`, `MsgParser`, `TextParser`, `CsvParser`) in a `ParserRegistry`. Every file's format is identified from its content;
  the declared `mime_type`, when given, must be a supported type and agree with it.
  Supported: `.pdf`, `.png`, `.jpg`, `.docx` (`.docm`, `.dotm`), `.xlsx` (`.xlsm`, `.xltm`),
  `.pptx` (`.pptm`, `.ppsm`, `.potm`), `.doc`, `.msg`, `.txt`, `.csv`. Macro-enabled files are read like the base
  format; their macros are never opened or run. Everything else that can be
  recognized (non-macro templates and slide shows, legacy `.xls`/`.ppt`, Word 6.0/95,
  password-protected files, other images) is rejected by name. A failed row returns a
  schema-valid envelope with `row_error: <code>: <message>`, using stable codes
  (`unsupported_format`, `content_mismatch`, `unrecognized_format`, `limit_exceeded`,
  `invalid_request`, `invalid_model`, `model_unavailable`, `parse_failed`).
- **Model choice:** an optional `model` column sends a row's OCR and layout calls to
  another model from `ALLOWED_MODELS` (configuration cell), and an optional
  `reformat_model` column sends its layout calls to a different one; without them, the
  defaults (`VISION_ENDPOINT`, `REFORMAT_ENDPOINT`) are used. A name that isn't allowed fails the
  row with `invalid_model`, which lists the allowed names; a model whose endpoint is
  missing or refuses access fails it with `model_unavailable`.
- **DOCX** (`python-docx`): Word styles set the element types, tables become HTML,
  images with alt text become figures, and headers/footers are emitted once. A DOCX
  stores no layout, so bounding boxes only keep reading order, and page numbers are
  estimated from the file's page breaks (files never laid out by Word often have none
  and come back as a single page).
- **Legacy Word .doc** (`olefile`, best effort): the text, simple tables, Heading 1-9,
  fields' results, and page breaks, read from the Word 97-2003 binary format directly.
  Footnotes, headers and footers, text boxes, and pictures are not read; Word 6.0/95
  and password-protected files are rejected by name. See
  [docs/parsers/doc.md](docs/parsers/doc.md).
- **XLSX** (`openpyxl`): one page per worksheet;
  sheet titles, table titles, notes, key/value blocks, and tables become elements, with
  tables as HTML. Merged headers are expanded ("Q1 FY26 | Plan"), formulas use cached
  results or are evaluated for a supported subset, and units are applied ($412.5M,
  94.1%). Bounding boxes are the element's cell range.
- **PPTX** (`python-pptx`): one page per slide; slide titles, text, tables (with
  colspan/rowspan), chart data as tables, and pictures with alt text become elements,
  in reading order, with real bounding boxes in points. Pictures (screenshots,
  diagrams; not logos or icons) are OCR'd through the FMAPI vision pipeline, once per
  distinct picture, and their text and tables are placed on the slide where the picture
  is. Speaker notes are included as a marked text element. SmartArt is not extracted.
- **Outlook .msg** (`olefile`, `compressed-rtf`): page 0 is the message (subject,
  From/To/Cc/Date, body paragraphs from the plain-text, HTML, or RTF body). Supported
  attachments (PDF, images, DOCX, XLSX, PPTX and their macro-enabled versions, `.doc`, nested .msg) are parsed by their own
  parsers and follow as pages, each starting with an `Attachment: <name>` header;
  others are listed in `error_status` as `attachment_skipped`.
- **Versioning.** `EMULATOR_VERSION` (and each parser's `version`, in
  `REGISTRY.versions`) is stamped on the MLflow run, `log_model` metadata, a
  `versions.json` artifact, the registered model version (description and tag), and the
  serving endpoint (tag). The serving logs carry it on a startup line, one line per row
  (`parsed emulator=1.1.0 file=... parser=PdfParser/1.0.0 pages=... total_pages=... truncated=... page_errors=... ms=...`),
  and every row failure. The response keeps the strict 2.0 schema, so
  `metadata.version` is always `"2.0"`. The notebook shows its version at the top, and
  each release updates the same model and endpoint in place; the test notebook
  (`ai-parse-document-fmapi-test.ipynb`) prints the endpoint's `emulator_version` and can
  require a version.
  Changes by version: [docs/parsers/README.md](docs/parsers/README.md#changes-by-version).
- **Large files.** A whole file is parsed in one request: up to 1024 pages, sheets, or
  slides per row by default, and up to `MAX_OCR_PAGES` (1024) PDF pages. A PDF that
  doesn't finish within the time budget returns the pages done and names the rest in
  `error_status`; re-request them with `page_index` or `page_start` and `page_limit`.
  Unpacked package size (zip bombs) and cells per sheet are also capped.
- **File size: about 12 MB.** Model Serving, and `ai_query` calling it, accepts at most
  16 MiB per request, and the file is sent base64-encoded, so the largest file is
  12,000,000 bytes (`MAX_FILE_BYTES`). Larger files get HTTP 400 from Model Serving
  before reaching the endpoint; filter them out first (`WHERE length < 12000000` on
  `read_files`). The managed `ai_parse_document` accepts up to 100 MB. See
  [docs/parsers/README.md](docs/parsers/README.md#request-size-16-mib-per-request).
- **FMAPI rate limits.** OCR and layout calls count against the workspace's Foundation
  Model API limits, mainly output tokens per minute (100,000 by default for
  `databricks-gemini-3-8-flash`). Raising that limit is advised before parsing larger
  files, such as PDFs of 5 MB or more; at the default, pages come back in
  `pages_skipped_time_budget` or as `ocr_failed`. See
  [docs/parsers/README.md](docs/parsers/README.md#foundation-model-api-rate-limits-raise-the-output-token-limit-for-large-files).
- Includes a local check cell (runs before deployment; PDF, PNG, and PPTX pictures
  through the real vision code with a stand-in FMAPI client, and in-memory .msg files).
  Tests against the deployed endpoint are in `ai-parse-document-fmapi-test.ipynb`: REST
  calls with built-in samples (PDF, PNG, text, CSV), the `model` and `reformat_model`
  columns, and SQL `ai_query` over a volume of sample files.

Parser documentation: [docs/parsers/](docs/parsers/README.md) covers the overall parsing
structure and its design decisions, with a page per parser ([PDF and images](docs/parsers/raster.md), [DOCX](docs/parsers/docx.md), [.doc](docs/parsers/doc.md),
[XLSX](docs/parsers/xlsx.md), [PPTX](docs/parsers/pptx.md), [Outlook .msg](docs/parsers/msg.md)) for its
implementation, decisions, and known limits.

Local tests: `tests/test_mock_data.py` loads the notebook's parser and model
cells and runs every file in `mock_data/pdf`, `mock_data/docx`, `mock_data/doc`, `mock_data/xlsx`,
`mock_data/pptx`, `mock_data/msg`, `mock_data/txt`, and `mock_data/csv` through `predict()` (model calls go to a stand-in
FMAPI client), checking schema validity, page selection, raw mode, and text coverage.
For PDFs and PPTX pictures this tests rendering and the OCR and layout code paths, not
OCR quality, which needs a real FMAPI endpoint. `mock_data/` is
git-ignored; supply your own files there. The text and CSV samples are generated:
`python3 tests/make_text_samples.py` writes them to `mock_data/txt` and `mock_data/csv`.

```bash
uv run --no-project --with "python-docx>=1.1.0,<2.0.0" --with "openpyxl>=3.1,<4.0" \
    --with defusedxml --with "python-pptx>=1.0,<2.0" --with "pydantic==2.10.6" --with pandas \
    --with olefile --with compressed-rtf --with pypdfium2 --with "openai>=1.37.0,<2.0.0" \
    python tests/test_mock_data.py
```

### `ai-prep-search-fmapi.ipynb` — `ai_prep_search` emulator

Builds and deploys an MLflow pyfunc model that recreates `ai_prep_search` using FMAPI.

- Accepts structured `ai_parse_document` 2.0 JSON (or plain text/markdown), performs
  semantic chunking, and enriches each chunk with document context, table summaries,
  and related questions via a configurable LLM (`CHUNKING_MODEL`, default
  `databricks-gemini-3-8-flash`).
- Produces output compatible with Databricks AI / Vector Search indexes
  (`chunk_id`, `chunk_position`, `chunk_to_retrieve`, `chunk_to_embed`, `metadata`,
  `source_uri`).
- Served behind a **CPU** Model Serving endpoint.
- Smoke tests are in `ai-prep-search-fmapi-test.ipynb`. Includes helpers to flatten the JSON envelope (Pandas and Spark
  `variant_explode`) into a Delta table for Vector Search, an **end-to-end
  parse → prep → search** pipeline (Python SDK and batch SQL `ai_query`), and a
  **built-in vs custom** side-by-side comparison on the same document.

### `oss-embedding-embeddinggemma-2.ipynb` — managed embedding endpoint emulator

Deploys the open-source `google/embeddinggemma-2` embedding model to Model Serving so
Vector Search (and the prep-search shim) has an embedding backend to target.

- Downloads from Hugging Face Hub, registers to Unity Catalog via MLflow, and serves it.
- Logged with the `mlflow.sentence_transformers` flavor, producing embeddings in the
  standard format expected by Databricks Vector Search managed embedding indexes.
- Text-only config: 270M parameters (vision/audio encoders disabled), 768-dimensional
  embeddings, 8,192-token context, Apache 2.0 license.
- Served on a **GPU_SMALL** endpoint (1× NVIDIA T4). Loaded in float32 — float16 yields
  NaNs/degraded embeddings and the T4 has no native bfloat16 support. Cold start can
  take 10–15 minutes.

## Prerequisites

- A Databricks workspace with Model Serving and Unity Catalog, and Foundation Model API
  endpoints available for the vision, reformat, and chunking models.
- CLI or notebook access with privileges to register models (`USE CATALOG`,
  `USE SCHEMA`, `CREATE MODEL`/`CREATE TABLE`) and create serving endpoints.
- For the embedding notebook: a GPU_SMALL-capable workspace and (optionally) a Hugging
  Face token stored in a Databricks secret scope.

## Usage

1. Open a notebook in your Databricks workspace.
2. Set the workspace configuration: the catalog, schema, and model names
   (`vision_endpoint`, `reformat_endpoint`, `chunking_model`, ...) are widgets at the top
   of each notebook. With the bundle (below), set them as bundle variables instead;
   the jobs pass them to the widgets.
3. Run top to bottom to install dependencies, log and register the model, and create the
   serving endpoint. Then run the notebook's `-test` notebook against the endpoint.
4. Call the resulting endpoints from SQL (`ai_query`), the Python SDK
   (`serving_endpoints.query`), or any OpenAI-compatible client, and wire them into your
   parse → prep → index → query pipelines.

### Deploying with a Declarative Automation Bundle

`databricks.yml` and `resources/` define a bundle with one job per deploy notebook. In
the `dev` and `stage` targets each job has a second task that runs the notebook's
`-test` notebook against the endpoint the first task deployed:

| Job | Deploy task (all targets) | Test task (`dev`, `stage`) | Endpoint (`stage`, `prod` / `dev`) |
|---|---|---|---|
| `ai_parse_document_fmapi` | `ai-parse-document-fmapi.ipynb` | `ai-parse-document-fmapi-test.ipynb` | `ai-parse-document-fmapi` / `dev-<user>-ai-parse-document-fmapi` |
| `ai_prep_search_fmapi` | `ai-prep-search-fmapi.ipynb` | `ai-prep-search-fmapi-test.ipynb` | `ai-prep-search-fmapi` / `dev-<user>-ai-prep-search-fmapi` |
| `embeddinggemma_2` | `oss-embedding-embeddinggemma-2.ipynb` | `oss-embedding-embeddinggemma-2-test.ipynb` | `embeddinggemma-2` / `dev-<user>-embeddinggemma-2` (GPU) |

```bash
databricks bundle validate --strict -t dev
databricks bundle deploy -t dev
databricks bundle run ai_parse_document_fmapi -t dev   # deploy task, then test task
```

#### Targets

| Target | Mode | Names | Test task | Profile |
|---|---|---|---|---|
| `dev` (default) | development | jobs `[dev <user>] ...`, endpoints and models `dev-<user>-...` | yes | `ai-functions-preprod` |
| `stage` | production | plain, as in `prod` | yes | `ai-functions-preprod` |
| `prod` | production | plain | no (deploy only) | `ai-functions-prod` |

- `dev` is your own copy: its names are prefixed with your user name, so a dev run
  never replaces an endpoint other callers use.
- `stage` has the same settings and names as `prod`, in the preprod workspace: the
  check before a release goes to prod.
- With two workspaces (preprod and prod), `dev` and `stage` share preprod; their names
  don't collide. With three (dev, stage, prod), point `ai-functions-preprod` at the stage
  workspace and pass `-p` for your dev workspace when deploying `dev`.
- `stage` and `prod` deploy under the deploying user's home folder (not
  `/Workspace/Shared`, which every workspace user can write to). For a shared deployment,
  deploy as a service principal: set `run_as` and a `root_path` in its folder.
- Promotion: `bundle run <job> -t dev`; after review and merge, `bundle deploy -t stage`
  and `bundle run <job> -t stage`; then `bundle deploy -t prod` and `bundle run <job> -t prod`.

#### Workspaces and profiles

Each target names a CLI profile (`workspace.profile`) instead of a workspace URL, so no
workspace host is committed and a target can only reach the workspace its profile points
at. Create the two profiles once, with the CLI's OAuth sign-in (no secret is stored):

```bash
databricks auth login --host https://<preprod-workspace> -p ai-functions-preprod
databricks auth login --host https://<prod-workspace>    -p ai-functions-prod
databricks auth profiles   # lists profiles and whether their sign-in is still valid
```

- `-p <profile>` on a command overrides the target's profile (for example a dev
  workspace in a three-workspace layout).
- In CI there is no CLI configuration file: create profiles with these names from the CI
  secrets (or GitHub workload identity federation), or pass `-p` and set
  `DATABRICKS_HOST` and credentials as environment variables.
- The CLI configuration file can hold credentials (tokens, client secrets). Never commit it.

#### Variables

- What differs between workspaces is a bundle variable, passed by each job to its
  notebook's widget of the same name: `catalog`, `parse_schema` and `embeddings_schema`
  (the `schema` widget), `vision_endpoint`, `reformat_endpoint`, and
  `extra_allowed_models` (ai-parse-document-fmapi), `chunking_model`
  (ai-prep-search-fmapi), and `<notebook>_endpoint_name` and `<notebook>_model_name`
  (`parse_`, `prep_`, `embedding_`; the `endpoint_name` and `model_name` widgets; models
  are registered in `catalog.schema`). `sample_docs_path` is the volume of sample files
  for ai-parse-document-fmapi's test task (empty: those checks are skipped).
- Set them per target in `databricks.yml` or with `--var="name=value"`. For values
  specific to your workspace, put them in `.databricks/bundle/<target>/variable-overrides.json`
  (git-ignored, read by every bundle command for that target), for example
  `{"catalog": "my_catalog", "extra_allowed_models": "", "sample_docs_path": "/Volumes/my_catalog/parse/docs/"}`.
- Run by hand, a notebook uses its widget defaults, which match the bundle's.
- `ai-parse-document-fmapi` allows `databricks-gemini-3-8` as a row's model besides the
  defaults (`extra_allowed_models`, comma-separated). Every allowed model must be served
  in the workspace, or the endpoint fails to deploy, so where it isn't, set
  `extra_allowed_models` to `""`.

#### What each command does

- `bundle deploy` uploads the notebooks and creates or updates the job definitions; it
  is incremental, and nothing is registered or served until a job runs.
- `bundle run <job>` runs one job. Its deploy task registers a new model version and
  creates or updates the endpoint; in `dev` and `stage` its test task then calls that
  endpoint. A failed test fails the run, but the endpoint has already moved to the new
  version: fix forward, or redeploy the previous version.
- ai-parse-document-fmapi's test task gets the version to expect from the deploy task
  (a task value), and tries `extra_allowed_models` as overrides.
  ai-prep-search-fmapi's test also calls the parse endpoint, so run that job first.
- Jobs run on serverless compute, with each notebook's own environment version. The
  `-test` notebooks can also be run by hand; their widgets default to the prod names.
- The registered models and endpoints are created by the notebooks, not managed by the
  bundle: `bundle destroy` removes the jobs and uploaded files only.

### GovCloud note

The intended environment is AWS GovCloud, where managed AI functions and FMAPI system
endpoints aren't available. On GovCloud you may need to set the S3 region before
registering models — the notebooks include a commented
`os.environ["AWS_DEFAULT_REGION"] = "us-gov-west-1"` line in the relevant config cells.
