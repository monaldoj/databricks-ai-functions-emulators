# XLSX parser (`XlsxParser`)

`XlsxParser` (version `1.1.0`) reads Excel `.xlsx` workbooks, and the macro-enabled `.xlsm` and `.xltm`, with
`openpyxl` (`>=3.1,<4.0`; `defusedxml` is installed so openpyxl blocks XML entity
attacks). It makes no model calls. For the shared structure (routing, the `parse()`
contract, versioning), see the [parsing structure](README.md).

- **MIME type:** `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`
- **Variants:** `application/vnd.ms-excel.sheet.macroenabled.12` (`.xlsm`),
  `application/vnd.ms-excel.template.macroenabled.12` (`.xltm`)
- **Extensions:** `.xlsx`, `.xlsm`, `.xltm`
- **Identified by:** `FormatDetector`: the package declares the Excel workbook content
  type, or a macro-enabled one, for its main part. `.xltx`, `.xlsb`, and legacy `.xls`
  are recognized and rejected with `unsupported_format` (see
  [Formats and routing](README.md#formats-and-routing)).
- **Macro-enabled files:** `openpyxl` reads `.xlsm` and `.xltm` as it reads `.xlsx`,
  and drops the VBA project (`keep_vba` is off). Macros are never run.

## Structure

`XlsxParser` owns a set of toolkit classes, each passed in through its constructor so a
caller can substitute its own:

| Class | Role |
|---|---|
| `Unit`, `UnitInference` | Units from number formats, column headers, and sheet unit statements |
| `ValueFormatter` | Cell values as text (with units), and tables as HTML |
| `FormulaFunctions` | The allow-listed Excel functions |
| `FormulaTranslator` | An Excel formula to a restricted Python expression |
| `WorkbookEvaluator` | A cell's value: the cached result, else evaluated, else an error (`FormulaUnsupported`, `ExcelError`) |
| `Cell`, `SheetGrid` | Populated cells, merged ranges, and blank-row blocks |
| `SheetReader` | Classifies each block and returns `SheetBlock`s; `XlsxParser.parse` turns them into elements |

## How it works

```
bytes
 ├─ check_package                      package limits, before anything is loaded
 ├─ openpyxl.load_workbook twice      formulas (data_only=False) and cached values (data_only=True)
 ├─ WorkbookEvaluator                  cell value = cached result, else evaluated (FormulaTranslator,
 │                                     FormulaFunctions), else error
 ├─ per selected worksheet:
 │   ├─ cell limit                     populated cells vs Limits.max_sheet_cells
 │   ├─ SheetGrid.from_worksheet       populated cells + merged ranges
 │   ├─ SheetGrid.blocks               split at blank rows
 │   └─ SheetReader.read               classify each block -> [SheetBlock] (UnitInference, ValueFormatter)
 └─ XlsxParser.parse                   SheetBlock -> Element (HTML tables, cell-range bboxes)
```

### Pages

Each worksheet is a page, in workbook order (`wb.worksheets`). Chart sheets are not
worksheets and are skipped. `page_start`, `page_limit`, and `page_index` select
sheets, and only the selected sheets are read. Formula references to other sheets still resolve,
because the evaluator reads any sheet on demand. Hidden sheets are included.

### Grid

- **Cells:** every populated cell (non-empty value), with its resolved value,
  evaluation status, number format, and bold flag. Strings are stripped.
- **Merges:** the top-left cell of a merged range is its master, with the range's
  size. Every other cell in the range points to the master.
- **Bounds:** the highest row and column that hold a value or a merge.

### Blocks

A sheet is split into blocks at rows with no values. A row counts as used if any
cell has a value or belongs to a merged range. Rows that only continue a merge from
above are dropped from the block before it is classified. Each block is then
classified by these rules, in order:

1. **Leading single-text rows** (one text cell in the row) are collected first.
2. **Only single-text rows:** a text block.
   - The sheet's first block, starting in row 1 or 2, becomes a `title` (first line)
     plus `text` (remaining lines).
   - A block whose first line matches a note heading (Notes, Footnotes, Definitions,
     Key findings, Findings, Issues, Risks, Assumptions, Comments, Sources,
     Methodology, Caveats) becomes a `section_header` plus `text`.
   - Otherwise, `text`.
3. **Key/value block:** every remaining row has a text label and a value in the
   next column. The exception is a first row of two text cells followed by rows of
   numbers, which is a two-column table ("Item | Amount"), not key/value pairs.
   Becomes a two-column `table` with no header row.
4. **Otherwise, a table.** The last leading single-text row is the table's title (a
   `section_header`); earlier leading rows become `text`.
   - **Header rows:** up to three. The first must have at least two cells, all text.
     A further row counts only if it hangs off the one above: under a horizontal
     merge in it, or beside label cells merged down from it.
   - **Column labels:** each column's header texts joined with ` | `; a horizontal
     merge applies to every column it spans ("Q1 FY26 | Plan"). Columns without a
     header are labeled by letter.
   - **Label columns:** the leading run of columns with no numbers in the data rows.
     A vertical merge in a label column fills down to every row it covers.
   - **Value columns:** the other columns that have data or a header.
   - **Header rows with no data rows:** a `table` with only a header row.
   - **Rows:** split every 40 data rows into separate `table` elements, each with the
     full header.

### Values

`ValueFormatter.format` renders each cell as text:

- Booleans: `TRUE` / `FALSE`. Dates: ISO 8601 (`2026-04-01`, or with time).
- Numbers with a unit (below): currency as `$412.5M`, `$1,200K`, `-$3.40`; percent
  as `94.1%`.
- Other numbers: integers with thousands separators; others to 2 decimals, or 4
  significant digits below 1.
- Text: newlines become spaces.

**Units** are inferred in this order:

1. The cell's number format: `%`, dates, `$` or `[$...]` currency, scale suffixes
   (`"M"`) and scaling commas (`#,##0,,` is millions).
2. A unit in the column header: `($M)`, `in $ thousands`, `(USD)`, `%`, `(count)`.
3. A sheet-level unit statement ("$ in millions", "dollars in thousands"), from a
   text line or a `Units` / `Currency` / `Amounts in` key. It applies only to columns
   whose label looks like money (Plan, Actual, Budget, Cost, Amount, ...) and not
   like a count or rate (Rate, %, Count, Headcount, FTE, ...).

### Formulas

- **Cached results** saved by Excel are used first.
- **No cached result** (files written by scripts or exports): the formula is
  evaluated. Supported:
  - Arithmetic, `%`, `&` (anywhere, including inside function arguments), and
    comparisons as Excel makes them: text compared without case, a blank cell equal
    to both `""` and `0`, and numbers < text < TRUE/FALSE.
  - References: cells and ranges (including other sheets), whole columns (`A:A`;
    used as a single value outside a function, a whole column means the cell in the
    formula's own row, as in Excel), and defined names that refer to a cell, a range,
    a whole column, a number, or TRUE/FALSE (workbook or sheet scope).
  - Functions: SUM, MIN, MAX, AVERAGE, COUNT, COUNTA, ABS, ROUND, ROUNDUP, ROUNDDOWN,
    CEILING, FLOOR, AND, OR, NOT, IF, IFERROR, IFNA, DATE, DATEVALUE, LEN, UPPER,
    LOWER, TRIM, CONCATENATE, CONCAT; SUMIF, SUMIFS, COUNTIF, COUNTIFS, AVERAGEIF,
    AVERAGEIFS (criteria such as `">=10"`, `"<>West"`, and `"E*"` wildcards, text
    without case); VLOOKUP, HLOOKUP (exact and approximate), INDEX, MATCH (0, 1, -1).
  - Empty arguments (`IF(x, y, )`) count as 0, and error literals (`=#REF!`) are
    Excel's errors.
- **Errors:** Excel errors show as their codes (`#DIV/0!`, `#VALUE!`, `#REF!`,
  `#N/A`; circular references as `#CIRC!`). Anything unsupported (other functions,
  user-defined and add-in functions, array formulas, structured table references,
  names that hold formulas) shows as `#UNSUPPORTED`, never a guessed value, and so
  does every formula that depends on one, including through IFERROR.
- **Text that starts with "="** (a cell typed with a leading apostrophe) is shown as
  text, not evaluated.
- **Safety:** formulas come from untrusted files. Each token is translated
  separately (numbers checked with `float()`, strings and sheet names quoted with
  `repr()`, functions matched against the list above), the resulting expression is
  checked against an AST allow-list, and it is evaluated with no builtins.

### Elements and bounding boxes

| `SheetBlock.kind` | Element `type` | `content` |
|---|---|---|
| `title` | `title` | Sheet title line |
| `section_header` | `section_header` | Table title or note heading |
| `text` | `text` | Lines joined with newlines |
| `table` | `table` | `<table>`, with `<thead><tr><th>` for column labels when there are any, then `<tbody>` |

Every element has `confidence = 1.0` and one bounding box with
`coord = (first column - 1, first row - 1, last column, last row)` in cell units and
the sheet's `page_id`. Cell `B3` alone is `(1, 2, 2, 3)`.

## Implementation notes

| Choice | Reason |
|---|---|
| Output is 2.0 elements with HTML tables. | The endpoint returns the strict `ai_parse_document` 2.0 schema. |
| `SheetReader` returns schema-neutral `SheetBlock`s; `XlsxParser` converts them to elements. | Another output (for example, one fact per cell) could be added later without touching the reader. |
| Grid bounds come from populated cells (`ws._cells`), not `ws.max_row` / `ws.max_column`. | Stray formatting can inflate those to the sheet maximum, and `ws.iter_rows()` then walks every cell in that rectangle. |
| Only the selected sheets are read. | `page_start` / `page_limit` / `page_index` select sheets, so reading the others is wasted work. |
| The package's unpacked size and entry count are checked before loading, and each selected sheet's populated cells are capped (`MAX_SHEET_CELLS`). | openpyxl loads the whole workbook into memory, twice; a small upload can unpack to gigabytes. See [Limits](README.md#limits). |
| A block of header rows with no data becomes a header-only table. | Keeping only each row's first cell would lose every column header but the first in blank templates. |
| A column with a header but no data is kept, with empty cells. | Template columns such as "Executed by" or "Approval date" would otherwise disappear. |
| Helpers are classes passed to `XlsxParser` (table above). | Each helper has an owner, and a caller can substitute one (its own `UnitInference`, say) through the constructor. |
| Table titles and note headings are `section_header` elements. | The 2.0 schema has no element metadata to hold a table's title. |

`ws._cells` is an internal openpyxl attribute. If it's missing, the code falls back
to `ws.iter_rows()`. The `<4.0` pin guards against changes.

## Design decisions

### Formatted values with units, not raw numbers

- **Why:** the 2.0 output is text for search and retrieval, and `$412.5M` or `94.1%`
  reads correctly where `412.5` or `0.941` doesn't.
- **Cost:** raw numbers are not in the output. A per-cell output (value, unit,
  multiplier, formula, row and column labels) would be the place for them.

### Key/value blocks as two-column tables

- **Why:** the pairs keep their structure, and a downstream table summarizer handles
  them like any other table. As plain text, the key/value boundary would be lost.

### Split tables every 40 rows

- **Why:** a chunk size that suits retrieval. Each part repeats the column labels,
  so a chunk is readable on its own.

### Keep everything on the sheet

- **Why:** every text cell on a sheet should reach the output. The mock-data test
  checks exactly that.

### Cell-range bounding boxes

- **Why:** a spreadsheet's real position is its cell range, not pixels. The range
  in cell units satisfies the schema's ordering rules and maps back to the sheet
  directly.

## Verification

On 30 real workbooks in `mock_data/xlsx`, `tests/test_mock_data.py` finds every text cell
of every sheet in the output, and requesting each workbook in 2-sheet ranges returns
exactly the whole-workbook result. The same holds for 14 macro-enabled `.xlsm` workbooks
(Apache POI test files), including one with array formulas saved without cached results.

Formula evaluation was checked by evaluating every formula cell in the 44 mock
workbooks with their cached results ignored, and comparing with the results Excel
saved: 6,116 formula cells; 5,883 evaluated (every one of the 5,876 with a saved
result matches it), 107 Excel errors (each the error Excel saved), and 126
`#UNSUPPORTED` (user-defined functions, array formulas, SLOPE, TEXT, LOOKUP, and
cells that depend on them). The local check cell covers formulas evaluated
without cached results, merged two-row headers, units, key/value blocks, notes, and the
cell limit. The largest mock workbook (about 800 KB, 20 sheets) parses in about 1 s.

## Known limits

- Hidden sheets are included.
- Cell comments, charts, images, shapes, and data-validation lists are not extracted.
- Rich-text formatting and hyperlink targets are dropped; the cell text is kept.
- Array formulas (Ctrl+Shift+Enter) and data-table formulas are not evaluated: they
  show their cached result, or `#UNSUPPORTED` when the file has none.
- Without cached results, functions outside the list above (for example SUMPRODUCT,
  TEXT, LOOKUP, XLOOKUP, OFFSET, INDIRECT) and user-defined functions are
  `#UNSUPPORTED`. On the mock workbooks evaluated with their cached results ignored,
  96% of formula cells are evaluated (all matching Excel's saved results) and 2% are
  `#UNSUPPORTED`; the rest are Excel errors that Excel shows too.
- Not supported: the `.xltx` template, `.xls`, and `.xlsb`; each is rejected by name
  with `unsupported_format`.
- Very large sheets are slower: blocks are found by scanning every row against every
  used column, and the workbook is loaded twice. A sheet over `MAX_SHEET_CELLS`
  (2,000,000 populated cells) rejects the whole file.
