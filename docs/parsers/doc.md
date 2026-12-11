# Legacy Word .doc parser (`DocParser`): best effort

`DocParser` (version `1.0.0`) reads legacy Word 97-2003 `.doc` files (the MS-DOC binary
format) with `olefile`, which the .msg parser already uses. It makes no model calls and
adds no dependency. Support is **best effort**: it extracts the text, simple tables,
headings, and page breaks, which is what most older documents hold, and leaves out the
rest (see [Not extracted](#not-extracted)). For the shared structure (routing, the
`parse()` contract, versioning), see the [parsing structure](README.md).

- **MIME type:** `application/msword`
- **Extensions:** `.doc`
- **Identified by:** `FormatDetector`: an OLE2 compound file with a `WordDocument`
  stream at the top of its directory (Outlook messages are checked first, because a
  `.doc` attached to an email is stored inside the message).
- **Rejected by name** (`unsupported_format`): Word 6.0 and Word 95 files (`nFib`
  below Word 97's), and password-protected files (the FIB's encryption flag).

## How it works

```
bytes -> olefile.OleFileIO
 ├─ WordDocument stream      FIB: version, flags, ccpText (main story length), where the tables are
 ├─ 0Table / 1Table stream   Clx: the piece table (which bytes hold which characters)
 │                           PlcBtePapx: the FKP pages with each paragraph's properties
 ├─ text                     characters 0 to ccpText, cp1252 (8-bit pieces) or UTF-16 (Unicode pieces)
 ├─ fields                   0x13 code 0x14 result 0x15: only the result is kept; fields nest
 └─ paragraphs               split at paragraph (0x0D) and cell (0x07) marks; each looked up in the FKP pages
     ├─ in a table           cells and rows from the in-table and row-end properties -> HTML table
     ├─ Heading 1-9          (istd 1-9) or an outline level -> section_header
     └─ otherwise            text
```

| Element | From |
|---|---|
| `section_header` | A paragraph in a built-in Heading 1-9 style (style indexes 1-9 are always the headings in Word's stylesheet), or with an outline level set directly |
| `text` | Any other paragraph with visible text. Line breaks inside a paragraph become newlines |
| `table` | Consecutive table paragraphs: cells end at a cell mark, rows at the row-end mark. HTML `<table><tr><td>`, no header row, no merges |

- **Pages:** `page_id` counts page breaks and section breaks in the text, and
  paragraphs set to start on a new page. Word stores no other page layout in the file,
  so long documents without explicit breaks come back as one page, as for DOCX.
- **bbox:** a placeholder that keeps reading order on its page, as for DOCX:
  `coord = (0, n, 1, n + 1)`.
- **Characters:** non-breaking hyphens become `-`; optional hyphens are dropped;
  non-breaking spaces become spaces; anchors for pictures, footnotes, and comments are
  dropped.

## Not extracted

- Footnotes, endnotes, comments, headers and footers, and text boxes. They are stored
  as separate stories after the main text; only the main story is read.
- Pictures and embedded objects, including their alt text.
- Table structure beyond rows and cells: merged cells come out as separate cells, and a
  table nested inside a cell is flattened into that cell's text.
- Styles other than the built-in headings (a custom "Title" style reads as `text`), and
  heading levels or "page break before" set in a style rather than on the paragraph.
- Word 6.0/95 files and password-protected files (rejected by name).
- Rarely, a paragraph property list in its long form (a tab-stop change that deletes
  many tabs): the properties after it are not read, so that paragraph may lose its
  table or heading flags.

## Design decisions

### Read the binary format directly, with olefile

- **Why:** there is no maintained, permissively licensed, pure-Python `.doc` reader.
  antiword is GPL and C; Apache Tika needs a Java runtime; LibreOffice is a large native
  install that may not run in a Model Serving container, and converting files outside
  the endpoint means a second copy of every document. The text, the piece table, and the paragraph properties are a small, documented
  part of MS-DOC, and `olefile` (BSD) is already a dependency.
- **Cost:** only what is listed above is read. Older documents usually hold text and
  simple tables, so this covers most of their content; anything else should be
  re-read from the source system as `.docx` if it matters.

### Only the main story

- **Why:** headers, footers, and footnotes are stored as separate stories with their
  own index tables. Reading them correctly needs more of the format; reading them
  approximately would mix them into the body.

## Verification

- **Mock files:** 30 `.doc` files in `mock_data/doc` (Apache POI test files, Apache
  License 2.0: plain text, lists, simple, merged, and nested tables, fields and
  hyperlinks, page breaks and page-break-before, Unicode and Cyrillic text, forms, a
  5-page report, documents with pictures and embedded objects, and an empty document)
  pass `tests/test_mock_data.py`: schema-valid output with no errors, page selection,
  2-page batches equal to the whole file, raw mode, and every word of the main story in
  the output. The test reads the main story from the piece table on its own, so this
  checks that paragraphs, tables, and fields lose no text; it does not check the
  piece-table reading itself against another implementation.
- **Local check:** builds a `.doc` in memory (`SampleFiles.doc`: a FIB, one Unicode
  piece, one FKP page) with a heading, a field, a table, and a page break, and checks
  the exact elements, page selection, the Word 95 and password rejections, and a
  `.doc` attached to a .msg file.
- Word 6.0/95 and password-protected samples are rejected with `unsupported_format`.
