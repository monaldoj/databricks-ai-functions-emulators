# PPTX parser (`PptxParser`)

`PptxParser` (version `1.1.0`) reads PowerPoint `.pptx` files, and the macro-enabled `.pptm`, `.ppsm`, and `.potm`, with `python-pptx`
(`>=1.0,<2.0`). Slide text, tables, and charts are read from the presentation's XML.
Pictures are OCR'd through the FMAPI vision pipeline (`EmbeddedImageOcr`), because
decks often carry their content in screenshots. For the shared structure (routing,
the `parse()` contract, limits, versioning), see the [parsing structure](README.md).

- **MIME type:** `application/vnd.openxmlformats-officedocument.presentationml.presentation`
- **Variants:** `application/vnd.ms-powerpoint.presentation.macroenabled.12` (`.pptm`),
  `application/vnd.ms-powerpoint.slideshow.macroenabled.12` (`.ppsm`),
  `application/vnd.ms-powerpoint.template.macroenabled.12` (`.potm`)
- **Extensions:** `.pptx`, `.pptm`, `.ppsm`, `.potm`
- **Identified by:** `FormatDetector`: the package declares the PowerPoint
  presentation content type, or a macro-enabled one, for its main part. The slide show
  `.ppsx`, the template `.potx`, and legacy `.ppt` are recognized and rejected with
  `unsupported_format` before this parser runs (see
  [Formats and routing](README.md#formats-and-routing)).
- **Macro-enabled files:** read like a `.pptx`. `python-pptx`'s `Presentation()`
  accepts only `.pptx` and `.pptm`, so the parser opens the package itself and maps the
  `.ppsm` and `.potm` main parts to python-pptx's presentation part. The VBA project
  is never read or run.

Unlike Word, PowerPoint stores every shape's position and size, so a slide is
exactly one page and bounding boxes are real.

## How it works

1. **Load:** `pptx.Presentation(bytes)`, after `check_package()`.
2. **Select slides** with `self.select_page_ids(len(slides), ...)`. Each slide is a page,
   in presentation order. Hidden slides are included.
3. **Read each slide's shapes in reading order** (below), recursing into groups.
4. **Turn each shape into zero or more elements** (below), with `confidence = 1.0`
   and the shape's bounding box. Group coordinates are composed with `Affine`, a
   small value class mapping a group's child space to slide space. Each picture
   leaves a placeholder where its OCR elements go.
5. **OCR the pictures** of the selected slides ([Pictures](#pictures-ocr)), and put
   their elements at their placeholders.
6. **Add speaker notes** as the slide's last element ([Speaker notes](#speaker-notes)).

### Reading order

PowerPoint stores shapes in drawing (z) order, not reading order. On each slide, and
within each group, shapes are sorted: title placeholders first, then by top edge,
then by left edge. A group is placed by its own position, and its children are
read in order inside it.

### Element mapping

| Shape | Element | Notes |
|---|---|---|
| Centered title placeholder (title slide) | `title` | |
| Title placeholder (any other slide) | `section_header` | Also vertical titles |
| Footer or date placeholder | `page_footer` | |
| Slide number placeholder | `page_number` | |
| Header placeholder | `page_header` | Rare on slides; used on notes and handouts |
| Any other shape with text | `text` | Paragraphs joined with newlines; line breaks inside a paragraph become newlines |
| Table | `table` | HTML; see [Tables](#tables) |
| Chart | `caption` + `table` | Chart title, then its data; see [Charts](#charts) |
| Picture with alt text | `figure` | `description` is the cleaned alt text |
| Picture (not a logo or icon) | its OCR elements | `text`, `table`, `figure`, `caption`, `footnote`; see [Pictures](#pictures-ocr) |
| Speaker notes | `text` | Last on the slide, starting `Speaker notes: ` |
| Group | its children | Recursively, with the group's coordinate transform |
| SmartArt, embedded objects, media, connectors | nothing | |

Empty shapes produce nothing.

### Tables

Each table becomes one HTML `<table>`:

- **Merged cells:** the merge's first cell gets `colspan` and `rowspan`; the cells it
  covers are left out. Unlike Word, PowerPoint records both directions.
- **Header row:** when the table's "header row" option is on, the first row becomes
  `<thead>` with `<th>` cells.
- **Cell text** is HTML-escaped, with line breaks as `<br>`.

A table with no text produces nothing.

### Charts

A chart becomes up to two elements with the chart's bounding box:

- a `caption` with the chart title, when it has one;
- a `table` of its data: one row per category, one column per series, numbers as
  integers with thousands separators or to 4 significant digits.

The data comes from the chart's cached values in the file. Chart types that
`python-pptx` can't read keep only the title.

### Bounding boxes

`coord = (x_min, y_min, x_max, y_max)` in points (1/72 inch) from the slide's top-left
corner, with the slide's `page_id`:

- **Groups:** a group's children are positioned in the group's own coordinate space.
  The parser composes each group's offset and scale, including nested groups, so a
  child's box is in slide coordinates.
- **Clipping:** boxes are clipped to the slide. Shapes can extend past the slide edge
  or sit entirely off it; their text is kept, and their box covers only the part of
  the slide they touch. In the mock data, 152 shapes extended past the edge and 3 sat
  entirely off the slide.
- **Charts and tables** use their frame's box. Placeholders that inherit their
  position from the slide layout use the inherited position.

### Pictures (OCR)

Pictures are OCR'd when the parser is given a `picture_ocr` (`EmbeddedImageOcr`), which
`ParserRegistry.default()` does unless `PPTX_OCR_PICTURES` is `False`.

1. **Collect** every picture with an embedded image on the selected slides, including
   pictures in groups and picture placeholders. Linked and empty pictures are skipped.
2. **Filter** with `ImageFilter`: images under 5,000 bytes or under 100 px in width or
   height (logos, icons, bullets) and images Pillow can't read (EMF, WMF) are skipped.
3. **Deduplicate:** the same image (by SHA-256) is OCR'd once, however many slides
   show it. In the mock decks, logos and repeated screenshots made this common.
4. **Cap and budget:** at most `MAX_OCR_IMAGES` (256) distinct pictures per request, in
   slide order; the rest are listed as `pictures_not_ocrd: ...`. A picture isn't
   started when less than 20 s of the request's time budget is left; those are listed
   as `pictures_skipped_time_budget: <n> pictures on pages ...; re-run those pages with
   page_index`.
5. **OCR and layout:** each picture goes through `VisionPipeline._process_page`, the
   same OCR and layout calls as a PDF page, `MAX_PAGE_CONCURRENCY` at a time. With
   `reformat = false`, the layout call is skipped and each OCR line is a `text` element
   (confidence 0.5). Failures are listed like PDF pages, as
   `page <n> picture: ocr_failed: ...`, `ocr_truncated`, or `reformat_failed`.
6. **Map onto the slide:** OCR boxes are in image pixels. They are mapped through the
   picture's crop (`crop_left`, `crop_top`, ...) onto the picture's box on the slide, in
   points, and clipped to the slide; text in the cropped-off part isn't visible and is
   dropped. Rotation and flips are not applied.
7. **Types:** `title`, `section_header`, `page_header`, `page_footer`, and
   `page_number` from the layout model become `text`, because a heading inside a
   screenshot isn't a heading of the deck. `table` (HTML), `figure`, `caption`,
   `footnote`, and `text` are kept, with the layout model's confidence.

A picture with alt text keeps its `figure` element, followed by its OCR elements.

### Speaker notes

A slide's notes become one `text` element after the slide's content, with content
`Speaker notes: <notes>` and a zero-height box on the slide's bottom edge
(`(0, height, width, height)`), since notes aren't on the slide. Paragraphs are
joined with newlines.

### Raw mode (`reformat = false`)

Each slide becomes `{"page_id", "width": null, "height": null, "spans",
"region_captions"}`, as for DOCX: non-figure elements become spans and figures
become region captions.

## Design decisions

### One page per slide, with real positions

- **Why:** a slide is the unit people cite ("slide 7"), and PPTX records it exactly,
  so page numbers and boxes are reliable here, unlike DOCX.

### Slide titles are `section_header`; only the title slide is `title`

- **Why:** in the 2.0 taxonomy `title` names the document, and a deck has one title
  slide. Each slide title introduces a section of the deck, like a heading in a
  document.

### Reading order by position

- **Why:** z-order reflects how shapes were drawn, which is often unrelated to how a
  slide reads. Title first, then top-to-bottom, left-to-right matches how most
  slides are read.
- **Cost:** multi-column slides are read across the columns row by row when their
  boxes interleave vertically.

### Charts as data tables

- **Why:** the chart's data is in the file, and a table of it is searchable where a
  picture isn't. The values are read from the file, not estimated from the image.

### Alt text is cleaned, and file names are ignored

- **Why:** real decks are full of alt text that isn't a description. In the mock
  data, the most common was `preencoded.png` (176 pictures), a file name some tools
  write into the field. Office's auto-generated alt text ends with "Description
  automatically generated", which is removed; the description before it is kept.
  The same `AltTextCleaner` is passed to the DOCX parser.
- **Pictures without alt text** are still read, through OCR. Without it, a deck
  exported as pictures (one mock Google Slides export had only images) would return
  its pages with no elements.

### Clip boxes to the slide, keep the text

- **Why:** the box should describe what a viewer sees on the slide, and the schema
  only needs ordered coordinates. Off-slide shapes often hold working notes, so their
  text is kept rather than dropped.

### OCR pictures through the vision pipeline

- **Why:** decks often carry content in screenshots and pasted diagrams. On the 28
  mock decks, OCR of embedded pictures found about 4,550 words that the slide text
  didn't have (about 95,000 characters), concentrated in a few screenshot-heavy decks
  (a partner portal guide, two product decks, a security deck); on about 14 slides it
  was nearly all of the content.
- **Compared with local OCR** ([details](README.md#ocr-pictures-on-pptx-slides-through-the-fmapi-vision-pipeline)):
  RapidOCR on the CPU. On the same decks its text had missing spaces,
  dropped letters, and broken lines, and it took about 93 s in total (42 s for one deck).
  The vision pipeline also returns tables and figures, not only lines.
- **Cost:** two model calls per distinct picture. The filter, deduplication, cap, and
  budget keep it bounded; `PPTX_OCR_PICTURES = False` turns it off.
- **Rejected:** rendering whole slides and OCRing them (needs LibreOffice in the
  serving container, and re-reads text that is exact in the XML).

### Speaker notes are included, marked

- **Why:** notes often carry the talk track: on the mock decks they held about 3,270
  words that weren't on any slide. The 2.0 schema has no element type for notes, so
  the content starts with `Speaker notes: ` to keep them apart from slide text, and the
  box sits on the slide's edge rather than over slide content.

## Known limits

- **SmartArt** text is not extracted. It lives in separate diagram parts that
  `python-pptx` does not expose.
- **Pictures:** OCR quality depends on the FMAPI model. Rotated or flipped pictures are
  mapped as if unrotated. Vector pictures (EMF, WMF) aren't OCR'd. Over
  `MAX_OCR_IMAGES` distinct pictures, the rest are listed and not OCR'd.
- **Not extracted:** comments, embedded objects (Excel, Word), audio
  and video, and placeholders that appear only on the layout or master, not on the
  slide itself (inherited footers and slide numbers).
- **Not supported:** `.ppt`, `.ppsx`, `.potx`; each is rejected by name with
  `unsupported_format`.

## Verification

On 28 real decks in `mock_data/pptx` (1 to 44 slides, up to 22 MB), every paragraph
on every slide, including table cells and grouped shapes, appears in the output; every
bounding box is within its slide; and requesting each deck in 2-slide ranges returns
exactly the whole-deck result. Parsing took 6 to 130 ms per deck without picture OCR.
Every deck's speaker notes appear in the output. The same checks pass on three `.pptm`
decks and one `.ppsm` slide show (Apache POI test files). Picture OCR is tested with a stand-in
FMAPI client (routing, deduplication, crop mapping, the cap, and the budget); its
quality on real decks needs the deployed endpoint.
