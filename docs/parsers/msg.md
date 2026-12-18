# Outlook .msg parser (`MsgParser`)

`MsgParser` (version `1.2.0`) parses Outlook `.msg` files: emails, and other Outlook
items saved as .msg (meetings, tasks, contacts, notes). The message itself is read
with `olefile` (BSD) and RTF bodies are decompressed with `compressed-rtf` (MIT). Each
attachment is handed to the parser for its format, and its pages follow the message.
For the shared structure (routing, the `parse()` contract, limits, versioning), see the
[parsing structure](README.md).

- **MIME type:** `application/vnd.ms-outlook`
- **Extensions:** `.msg`
- **Identified by:** `FormatDetector`: an OLE2 compound file with
  `__properties_version1.0` at the top of its directory. Outlook messages are checked
  before the legacy Office stream names, because a `.doc` attached to an email is stored
  inside the message.

## How it works

```
bytes -> olefile.OleFileIO
 ├─ OutlookMessage           MAPI properties (MS-OXMSG): __substg1.0_<id><type> streams and
 │                           fixed-length entries in __properties_version1.0
 ├─ plan                     the message, then its attachments, recursively, as parts with page counts:
 │   ├─ nested .msg          its own message part and attachments (up to MAX_MSG_DEPTH deep)
 │   ├─ PDF, PNG, JPEG       page count only (pypdfium2), parsed later for the selected pages
 │   ├─ DOCX, XLSX, PPTX     (and macro-enabled versions), .doc, .txt, .csv: parsed whole (fast), selected pages taken from the result
 │   └─ anything else        attachment_skipped: <name>: <reason>
 ├─ select_page_ids          over the whole message: page 0, then each part's pages in order
 └─ per part with selected pages: its elements, page ids shifted to the message's numbering
```

### The message page

Page 0 (and the first page of each nested message) has, in order:

| Element | Content |
|---|---|
| `title` | The subject |
| `text` | A header block: `From`, `To`, `Cc`, `Date`, each when present. Other Outlook items start with `Item type: meeting` (or `task`, `contact`, `note`, `post`, `journal entry`) |
| `text`, one per paragraph | The body, split at blank lines |

- **From:** the sender's display name, with the SMTP address when it adds
  something. Exchange (X.500) addresses such as `/O=ORG/OU=.../CN=...` are left out.
- **Date:** the submit time, else the delivery time, else the creation time, as
  `YYYY-MM-DD HH:MM UTC`; else the `Date:` line of the internet headers.
- **Body:** the plain-text body when there is one. Otherwise the HTML body, as text
  (scripts, styles, and the head dropped; block elements end lines; table cells
  separated by tabs). Otherwise the RTF body, decompressed and converted to text, best
  effort: control words and font, color, style, and picture groups are dropped, and for
  HTML encapsulated in RTF only the text is kept.
- **Text encodings:** Unicode properties are UTF-16. 8-bit properties use the message's
  code page (`PR_MESSAGE_CODEPAGE`, else `PR_INTERNET_CPID`), with Windows code page
  numbers mapped to Python codecs (20127 ASCII, 28591 ISO-8859-1, 65001 UTF-8, 950
  Big5, ...). Some files declare a code page their strings don't use; those fall back
  to cp1252.
- **bbox:** messages have no layout, so `coord = (0, n, 1, n + 1)` records reading
  order, as for DOCX.

### Attachments

Attachments are read in their stored order. Each one is:

| Attachment | Result |
|---|---|
| Embedded message (attach method 5) | Its own message page and attachments, recursively |
| PDF, PNG, JPEG, DOCX, XLSX, PPTX, their macro-enabled versions (`.docm`, `.xlsm`, `.pptm`, ...), and `.doc` | Parsed by that parser (identified from content, not the name or MIME tag); its pages follow |
| Plain text and CSV | Text content goes to `TextParser`, or to `CsvParser` when the attachment's name ends in `.csv` (the MIME tag is not used: Outlook often tags CSV files as `.xls`); its pages follow. Before 1.2.0, skipped as `unrecognized_format` |
| Image under 5,000 bytes or 100 px (`ImageFilter`) | `attachment_skipped: <name>: small image (logo or icon)` |
| Any other format | `attachment_skipped: <name>: <code>: <reason>`, for example `unsupported_format: legacy Excel workbook (.xls, ...)` |
| S/MIME parts (`multipart/signed`, `application/pkcs7-mime`, signatures) | `attachment_skipped`: signed content (the message body is the readable copy) or encrypted content |
| Linked files (methods 2-4) and OLE objects (method 6) | `attachment_skipped` with the reason |
| Nested deeper than `MAX_MSG_DEPTH` (3) | `attachment_skipped: <name>: nested more than 3 messages deep` |

- The first page of each attachment starts with a `section_header`, `Attachment:
  <name>`; a nested attachment is named by its path, `FW: numbers.msg > budget.xlsx`.
  Its box is `(0, 0, 0, 0)`.
- Inline images (pasted screenshots) are attachments too, and are parsed as image
  pages like any other image. Their position in the body is not recorded.
- An attachment's own partial-result notes are listed with its name:
  `attachment scan.pdf: page 1: ocr_failed: ...`. Page numbers in these entries are
  the attachment's own.
- Images and PDFs go through the vision pipeline, so they share the request's time
  budget and the `MAX_OCR_PAGES` cap (counted over the selected attachment pages).

### Page ranges

`page_start`, `page_limit`, and `page_index` select pages of the whole message, in the
order above. A long PDF attached to an email can be requested in ranges like a PDF on
its own, and only the selected PDF pages are OCR'd. An attachment's `section_header`
is on its first page, so it appears only in the range that includes that page.

### Raw mode (`reformat = false`)

The raw pages shape is built from the elements, as for DOCX. PDF and image
attachments skip the layout call, and each OCR line becomes a `text` element.

## Design decisions

### olefile, not extract-msg

- **Why:** `extract-msg`, the common Python library for .msg files, is GPL-3.0. The properties needed
  here are a small documented set (MS-OXMSG), and `olefile` (BSD) reads the compound
  file. `compressed-rtf` (MIT) decompresses RTF bodies.
- **Check:** on the 25 sample files, the subject and every body word `extract-msg`
  finds are in this parser's output, with the same attachments, except one file whose
  Big5 text `extract-msg` decodes as ISO-8859-15 (this parser uses the code page the
  file declares). `extract-msg` was only used locally, for that comparison.

### Attachments become pages, parsed by the existing parsers

- **Why:** an email's attachments are often its real content. Routing them through
  `ParserRegistry.resolve` gives them the same format detection, parsing, limits, and
  error codes as files sent on their own, so there is one implementation of each format.
- **Why attachments are identified by content:** attachment names and MIME tags are
  often wrong (one sample's `alfresco.gif` is a BMP).

### Plain-text body first

- **Why:** Outlook stores a plain-text body with almost every message, and it is the
  text a reader sees, without markup to strip. HTML and RTF are fallbacks.
- **Cost:** HTML tables in a body become tab-separated lines, not `table` elements.

## Known limits

- RTF-only bodies are converted best effort; unusual RTF may leave stray text.
- Body tables are text, not `table` elements; inline images are separate pages, not
  placed in the body.
- Recipients come from the display fields (`To`, `Cc`), not the recipient tables, so
  addresses are not listed. Bcc is not shown.
- Encrypted (S/MIME or IRM-protected) messages have no readable body.
- Attachment types the registry doesn't support (`.txt`, `.csv`, `.xls`, ...)
  are skipped and listed.

## Verification

- 25 Outlook-produced sample files (the Apache POI `test-data/hsmf` set, Apache
  License 2.0: plain, HTML-only, and RTF bodies; Unicode, Cyrillic, Chinese, and German
  text; meetings, tasks, and contacts; inline images; PDF, `.doc`, `.txt`, and nested
  .msg attachments; a signed message) pass the mock-data test: schema-valid output,
  only `attachment_skipped` entries in `error_status`, the subject and every plain-text
  body paragraph present, page selection, 2-page batches equal to the whole message,
  and raw mode.
- The local check builds .msg files in memory (a small OLE2 writer, `CompoundFile`)
  with DOCX, PDF, XLSX, nested .msg, small-image, and unsupported attachments, and with
  HTML-only and RTF-only bodies.
