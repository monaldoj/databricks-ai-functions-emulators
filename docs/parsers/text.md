# Plain text and CSV parsers (`TextParser`, `CsvParser`)

`TextParser` and `CsvParser` (version `1.0.0` each) read plain-text (`.txt`) and CSV
(`.csv`) files. They make no model calls and add no dependency: the text is decoded by
`PlainText` (core cell), and CSV is read with Python's `csv` module. For the shared
structure (routing, the `parse()` contract, versioning), see the
[parsing structure](README.md).

| | `TextParser` | `CsvParser` |
|---|---|---|
| MIME type | `text/plain` | `text/csv` (also accepted: `text/x-csv`, `application/csv`, `application/x-csv`, `text/comma-separated-values`) |
| Extension | `.txt` | `.csv` |
| Elements | `text`, one per paragraph | `table`, one per page |
| Pages | Separated by form feeds; one page if there are none | `CSV_ROWS_PER_PAGE` (1000) data rows each |

## Identifying text

Text has no signature, so `PlainText.encoding(raw)` decides from the content. A file
is text when:

- it starts with a Unicode byte-order mark (UTF-8, or UTF-16 little- or big-endian), or
- its first 64 KB have no NUL bytes, decode as UTF-8 (else Windows-1252), and have at
  most 1% control characters other than tab, line ends, form feed, and the DOS
  end-of-file mark.

Office, PDF, image, and other binary files have signatures checked first and nearly
always contain NUL bytes, so they are never taken for text. Empty files are not text;
an empty `file_b64` is rejected as `invalid_request` before routing, for every format.
RTF files (`{\rtf`) are text but markup, so they are recognized and rejected by name
(`unsupported_format`, "save it as .docx").

### Text or CSV

A CSV file's content is plain text, so the content can't tell the two apart.
`CsvParser.content_types = ("text/plain",)` lets the registry route plain-text content
to it when:

- the row declares `text/csv` (or one of its aliases), or
- no type is declared and the file name ends in `.csv`. The model passes the row's
  `file_name`, or its `file_path` when the name has no extension; the .msg parser
  passes each attachment's name.

Anything else that is plain text goes to `TextParser`. A declared type wins over the
name (`text/plain` with a `.csv` name is read as text), and a name never overrides a
real format (a PDF named `x.csv` is a PDF). A declared `text/csv` with PDF content is
`content_mismatch`. Note that browsers and Outlook often label CSV files
`application/vnd.ms-excel` (the legacy `.xls` type); declared that way, a row is
rejected as an unsupported `.xls`, so send `text/csv` or leave the type out.

## Decoding

`PlainText.decode(raw)`: the byte-order mark's encoding, else UTF-8, else
Windows-1252 (the usual encoding of older Windows files). Bytes after the first 64 KB
that don't decode become U+FFFD. Line ends (`\r\n`, `\r`) become `\n`, and a trailing
DOS end-of-file mark is dropped.

## `TextParser`

- Paragraphs are separated by blank lines (lines with only spaces or tabs count as
  blank). Each becomes a `text` element; its line breaks are kept, and trailing spaces
  on each line are removed.
- A form feed (`\f`) starts a new page. Without one, the file is one page.
- No headings or lists are inferred: plain text has no markup to infer them from.
- **bbox:** a placeholder that keeps reading order on its page, as for DOCX:
  `coord = (0, n, 1, n + 1)`.

## `CsvParser`

- **Dialect:** `csv.Sniffer` detects the delimiter (comma, semicolon, tab, or pipe)
  and quoting from the first 64 KB; when it can't tell (one column, very ragged rows),
  commas are used. Quoted fields can contain delimiters, quotes, and line breaks.
- **Rows:** the first row is the header. Rows with no text are dropped. Short rows are
  padded with empty cells to the widest row.
- **Pages:** data rows are split into pages of `CSV_ROWS_PER_PAGE`. Each page is one
  HTML table with the header in `<thead>`, so each page reads on its own and a large
  file can be requested in page ranges. A header-only file is one page with an empty
  body; an empty file is one page with no elements.
- **Cells:** text is HTML-escaped; line breaks in a field become `<br>`. Values are
  kept as written (no number or date formatting).
- **bbox:** the table's cell range in grid units, as for XLSX:
  `(0, first row, columns, last row + 1)`, with the header as row 0.
- **Limit:** more than `MAX_SHEET_CELLS` cells is `limit_exceeded`.

## Not extracted, and known limits

- Text files have no structure beyond paragraphs and form feeds. A long file with no
  blank lines (a log, for example) is one large text element; request it in pieces
  upstream if element size matters.
- CSV values are not typed, and no header detection is done: a file without a header
  row has its first data row in `<thead>`.
- Encodings other than UTF-8, UTF-16 with a byte-order mark, and Windows-1252 are read
  as Windows-1252, so text in other legacy code pages (for example Shift JIS) can come
  out garbled.
- `.tsv`, `.log`, and other text extensions are not mapped to these parsers by name;
  send them as `text/plain` (or `text/csv` for tab-separated values) or rename them.
  Undeclared, their content is plain text and goes to `TextParser`.

## Design decisions

### Identify text from the content, and route CSV by type or name

- **Why:** every other format is identified from its content, so a mislabeled file is
  caught. Text has no signature, but it can be told from binary content reliably
  enough (no NUL bytes, decodable, few control characters). CSV can't be told from
  other text, so the caller's declared type or file name decides, which is what the
  SQL examples already send.
- **Rejected:** trusting the extension or declared type alone. A binary file named
  `.txt` would be decoded into noise instead of being reported.

### Pages of rows, with the header on every page

- **Why:** a CSV export can have hundreds of thousands of rows. Pages keep each table
  element a manageable size and let a pipeline request a large file in ranges, as for
  PDFs. Repeating the header makes each page's table readable on its own, for search
  and chunking.

## Verification

- **Mock files:** 11 `.txt` and 13 `.csv` files in `mock_data/txt` and `mock_data/csv`,
  generated by `tests/make_text_samples.py`: UTF-8, UTF-8 with BOM, UTF-16 LE and BE,
  Windows-1252, CRLF and CR line ends, form-feed pages, a 4,000-line log, mixed scripts,
  a DOS end-of-file mark; comma, semicolon, tab, and pipe delimiters, quoted fields
  with line breaks, ragged rows, a header-only file, one column, and a 3,500-row file
  (4 pages). They pass `tests/test_mock_data.py`: detection as plain text, routing by
  name, schema-valid output with no errors, page selection and batches, raw mode, and
  every word of the source in the output (the test decodes and reads the CSV on its
  own).
- **Local check:** the cases in [Testing](README.md#testing).
