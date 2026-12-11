# DOCX parser (`DocxParser`)

`DocxParser` (version `1.1.0`) reads Word `.docx` files, and the macro-enabled `.docm` and `.dotm`, with `python-docx`
(`>=1.1.0,<2.0.0`). It is text-based: it reads the document's XML, does not render
pages, and makes no model calls. For the shared structure (routing, the `parse()`
contract, versioning), see the [parsing structure](README.md).

- **MIME type:** `application/vnd.openxmlformats-officedocument.wordprocessingml.document`
- **Variants:** `application/vnd.ms-word.document.macroenabled.12` (`.docm`),
  `application/vnd.ms-word.template.macroenabled.12` (`.dotm`)
- **Extensions:** `.docx`, `.docm`, `.dotm`
- **Identified by:** `FormatDetector`: the package declares the Word document content
  type, or a macro-enabled one, for its main part. The template `.dotx` is recognized
  and rejected with `unsupported_format` before this parser runs (see
  [Formats and routing](README.md#formats-and-routing)). Legacy `.doc` files go to
  [`DocParser`](doc.md).
- **Macro-enabled files:** read like a `.docx`. `python-docx`'s `Document()` accepts
  only a `.docx` main part, so the parser opens the package itself and maps the
  `.docm` and `.dotm` main parts to python-docx's document part. The VBA project is
  never read or run (see
  [Macro-enabled files](README.md#macro-enabled-files-are-read-their-macros-are-not)).

## How it works

1. **Load:** `docx.Document(bytes)`.
2. **Choose a page-break source** for the whole document (see [Pages](#pages)).
3. **Walk the body in order** with `document.iter_inner_content()`, which yields
   paragraphs and tables interleaved as they appear. For each block:
   - add the page breaks that come before it, and assign it the current page;
   - turn it into zero or more blocks (below);
   - add the page breaks that come after its text.
4. **Select pages** with `self.select_page_ids(total_pages, page_limit, page_index, page_start)`.
   `total_pages` is the highest page that has content, plus one.
5. **Add headers and footers** to page 0, if it is selected.
6. **Build `Element`s** with sequential `id`s, `confidence = 1.0`, and a placeholder
   bounding box per element.

### Element mapping

| Source | Element | Rule |
|---|---|---|
| Paragraph with style Title | `title` | Style name, or any style it is based on |
| Heading N, Subtitle | `section_header` | Style name, or any style it is based on |
| Paragraph with an outline level other than 9 | `section_header` | `w:outlineLvl` in the paragraph's properties (9 means body text) |
| Caption style | `caption` | Style name, or any style it is based on |
| Other paragraph with text | `text` | Text is `paragraph.text`, which includes hyperlink text, tabs, and line breaks |
| Table with any text | `table` | HTML; see [Tables](#tables) |
| Image with alt text | `figure` | `description` is the drawing's `descr` or `title`, cleaned by `AltTextCleaner` |
| Section header / footer | `page_header` / `page_footer` | One per distinct text, on page 0 |

Empty paragraphs and tables with no text produce nothing.

### Pages

A DOCX stores no page layout; Word works out the pages when it opens the file.
Page numbers are therefore estimated from break information saved in the file:

- **If any `w:lastRenderedPageBreak` exists,** only those markers are counted. Word
  writes one wherever it broke a page the last time it laid out the document. That
  includes page breaks caused by explicit breaks, so explicit breaks are ignored in
  this mode to avoid counting them twice.
- **Otherwise,** explicit breaks are counted: `w:br w:type="page"` and paragraphs
  with "page break before" (`w:pageBreakBefore`, unless its value is off).

Within a block, a break that comes before any text moves the block itself to the
next page (a paragraph that starts a new page). A break after text means the blocks
that follow start on a new page (a paragraph that runs across a page boundary stays
on the page where it starts). A table is assigned to the page where it starts.

### Tables

Each Word table becomes one HTML `<table>` with a `<tr>` per row and a `<td>` per
cell:

- **Horizontal merges** (`gridSpan`) become `colspan`.
- **Vertical merges:** a cell that continues a merge from above (`vMerge="continue"`)
  becomes an empty `<td>` (with its `colspan`), so the grid stays aligned.
- **Cell text** is the cell's paragraphs joined with `<br>`, HTML-escaped.
- **No header row** is marked (`<th>`). Word doesn't reliably record which rows are
  headers.

The rows and cells are read from the underlying XML (`table._tbl.tr_lst`,
`tr.tc_lst`, `tc.grid_span`, `tc.vMerge`) because the `python-docx` row API repeats
merged cells instead of reporting spans. These are internal but long-stable
attributes; the `<2.0.0` pin guards against changes.

### Bounding boxes

The n-th element on a page gets `coord = (0, n, 1, n + 1)` with that page's
`page_id`. It records reading order only. `ai-prep-search-fmapi.ipynb` reads only
`page_id` from bounding boxes.

### Raw mode (`reformat = false`)

Each selected page becomes `{"page_id", "width": null, "height": null, "spans",
"region_captions"}`. Non-figure elements become spans (`text` and the placeholder
`bbox`), and figures become region captions. Element types are not included,
matching the raw OCR shape of the PDF and image parsers.

## Design decisions

### `python-docx`, reading the XML directly where needed

- **Why:** it is pure Python, maintained, and exposes styles, sections, headers, and
  the underlying XML. Version 1.1 added `iter_inner_content()`, which keeps
  paragraphs and tables in document order.
- **Rejected:** converters such as `mammoth`, which produce finished HTML and leave
  out headers and footers, and raw `lxml` on `word/document.xml`, which would mean
  reimplementing style inheritance and section handling.

### Element types come from styles, including inherited ones

- **Why:** Word users mark structure with styles, and documents often use custom
  styles based on the built-in ones ("Report Heading" based on "Heading 1").
  Following the base-style chain, up to 10 levels, classifies those correctly.
  Outline levels catch headings set directly on a paragraph.
- **Rejected:** guessing headings from formatting (bold, font size). It produces
  false positives on emphasized body text.

### Page numbers from saved break markers, one source per document

- **Why:** no layout engine is available without rendering. Word's rendered markers
  are the closest record of real pages. Using only one source per document avoids
  counting an explicit break twice, since Word writes a rendered marker next to it.
- **Cost:** files never laid out by Word often have no markers and no explicit
  breaks, and come back as one page. In testing, 13 of 25 real Word files had no
  breaks at all.

### Headers and footers emitted once per file, on page 0

- **Why:** Word stores them per section, not per page. Repeating them on every page
  would create duplicate chunks downstream in `ai-prep-search`. Attaching them to
  page 0 (not to the first page of the request) means a pipeline that requests a
  file in page ranges gets them exactly once.
- **Cost:** a request that leaves out page 0 (`page_index = 3`, or `page_start = 50`)
  has no headers or footers.
- **Detail:** a section whose header or footer is linked to the previous section has
  none of its own and is skipped; identical text from several sections is emitted
  once.

### Figures only from alt text

- **Why:** the 2.0 schema requires a non-empty `description` for a `figure`, and the
  parser makes no model calls, so it has no way to describe an image. Using only the
  author's alt text means no description is invented.
- **Cost:** most images have no alt text and are skipped. In testing, 2 of 43 had
  alt text.
- **Cleaning:** `AltTextCleaner` (passed to the parser) removes Office's "Description automatically
  generated" line and ignores alt text that is only an image file name, so those
  images are skipped rather than described as `image1.png`.

### Placeholder bounding boxes in a fixed shape

- **Why:** the schema requires at least one bounding box per element, with
  `x_min <= x_max` and `y_min <= y_max`. A fixed `(0, n, 1, n + 1)` shape satisfies
  it, keeps reading order, and is easy to recognize as not real coordinates.

### `confidence = 1.0`

- **Why:** the text is read from the file, not predicted.

## Known limits

- **Pages:** see above. When a file has no breaks, everything is on page 0, so page
  ranges have nothing to split.
- **Images:** images without alt text are skipped. Text inside images (screenshots,
  diagrams, pasted scans, charts saved as pictures) is not extracted.
- **Not extracted:** footnotes and endnotes, text boxes, comments, and first-page or
  even-page headers and footers.
- **Tables:** vertical merges become empty cells instead of `rowspan`. Tables nested
  inside a cell are dropped, because a cell's text includes only its own
  paragraphs. The mock-data coverage test does not catch this, because it counts
  source text the same way.
- **Not supported:** the `.dotx` template, rejected by name with `unsupported_format`.
  Legacy `.doc` is read by [`DocParser`](doc.md), best effort.

All of these except the image text can be fixed in this parser without OCR.

## Text-based vs. image-based OCR

Rendering pages to images and sending them through the vision pipeline (the
[raster parsers'](raster.md) OCR and reformat) would fix
three things:

1. **Real bounding boxes**, for highlighting or citing a region of a rendered page.
2. **Page numbers that match the printed document**, for citations such as "page 7".
3. **Text inside images.**

The text-based parser stays the default because:

- **Exact text:** it reads the characters in the file, so there are no OCR misreads
  in names, numbers, or code.
- **Real structure:** headings, tables, and merged cells come from the document, not
  from a model's guess from pixels.
- **Cost and speed:** no model calls, a few milliseconds per file. Image-based OCR
  costs one vision call and one layout call per page.
- **Deployment:** it needs only pip packages. Rendering a DOCX needs LibreOffice in
  the serving container, which pip can't install and which has not been tested on
  Model Serving.

Recommended path, in order:

1. Keep text-based as the default.
2. For images, add an opt-in step that sends only the embedded images
   (`word/media/*`) to the vision model and returns their descriptions as `figure`
   elements. That is one call per image instead of one per page, using the
   `VisionPipeline` the notebook already has.
3. Add page rendering only if real bounding boxes or printed page numbers become
   requirements. It would be an opt-in mode: convert DOCX to PDF with LibreOffice,
   then use `PdfParser`. The first step is confirming LibreOffice can run in
   a Model Serving container.

## Verification

On 25 real Word files and 3 macro-enabled `.docm` files (Apache POI test files) in
`mock_data/docx`, `tests/test_mock_data.py` finds the visible body text within 90-110%,
and requesting each file in 2-page ranges returns exactly the whole-file result.
