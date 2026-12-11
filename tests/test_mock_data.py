"""Run ai-parse-document-fmapi.ipynb over the mock files in mock_data/pdf, mock_data/docx,
mock_data/doc, mock_data/xlsx, mock_data/pptx, and mock_data/msg (each Office folder also holds the
macro-enabled versions: .docm in docx, .xlsm in xlsx, .pptm and .ppsm in pptx). Model calls (PDF pages, PPTX pictures, and
PDF and image attachments in .msg files) go to a stand-in Foundation Model API client that
returns two fixed OCR lines per image, so the tests check routing, rendering, structure, and
text coverage, not OCR quality (that needs a real FMAPI endpoint).

Loads the schema, parser, and model cells straight from the notebook (mlflow
and the Databricks SDK are stubbed), then for each file checks that:

- the type is detected from content and accepted when declared (its own MIME type),
- the full predict() path returns a schema-valid ai_parse_document 2.0 envelope
  with no errors,
- page_limit / page_index select the right pages (sheets for XLSX),
- requesting the file in page_start batches returns exactly the whole-file result,
- reformat=False returns the raw pages shape,
- extracted text covers the source: DOCX within 90-110% of visible body text; .doc
  contains every word of the main story (read from the piece table by the test itself);
  XLSX contains every text cell; PPTX contains every paragraph on every slide and the
  speaker notes; .msg contains the subject and every paragraph of the plain-text body; every
  PDF page is rendered and goes through OCR and layout (it has elements).
- error_status is empty, except attachment_skipped entries for .msg files.

Usage (from the repo root):
    uv run --no-project --with "python-docx>=1.1.0,<2.0.0" --with "openpyxl>=3.1,<4.0" \
        --with defusedxml --with "python-pptx>=1.0,<2.0" --with "pydantic==2.10.6" --with pandas \
        --with olefile --with compressed-rtf --with pypdfium2 --with "openai>=1.37.0,<2.0.0" \
        python tests/test_mock_data.py [pdf|docx|doc|xlsx|pptx|msg ...]
"""
import base64
import collections
import html
import io
import json
import logging
import re
import sys
import time
import types
import warnings
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
NOTEBOOK = REPO / "ai-parse-document-fmapi.ipynb"
KINDS = sys.argv[1:] or ["pdf", "docx", "doc", "xlsx", "pptx", "msg"]
# Extensions per folder: the base format and its macro-enabled versions.
EXTENSIONS = {"pdf": (".pdf",), "docx": (".docx", ".docm", ".dotm"), "doc": (".doc",), "xlsx": (".xlsx", ".xlsm", ".xltm"),
              "pptx": (".pptx", ".pptm", ".ppsm", ".potm"), "msg": (".msg",)}
# Macro-enabled main-part content types -> the base type, so python-docx and python-pptx
# (which accept only some of them) can read the source text for the coverage checks.
BASE_CONTENT_TYPES = {
    b"application/vnd.ms-word.document.macroEnabled.main+xml": b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    b"application/vnd.ms-word.template.macroEnabledTemplate.main+xml": b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    b"application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml": b"application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
    b"application/vnd.ms-powerpoint.slideshow.macroEnabled.main+xml": b"application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
    b"application/vnd.ms-powerpoint.template.macroEnabled.main+xml": b"application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
}
LARGE = 10_000  # page_limit that covers every page or sheet
BATCH = 2       # pages per request in the batching check


def _stub(name, **attrs):
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    sys.modules[name] = module
    return module


def load_notebook():
    class PythonModel:
        pass

    mlflow = _stub("mlflow", set_registry_uri=lambda *a, **k: None, MlflowClient=object)
    mlflow.pyfunc = _stub("mlflow.pyfunc", PythonModel=PythonModel)
    _stub("mlflow.models", ModelSignature=object)
    _stub("mlflow.models.resources", DatabricksServingEndpoint=object)
    _stub("mlflow.types")
    _stub("mlflow.types.schema", ColSpec=object, DataType=object, Schema=object)
    _stub("databricks")
    _stub("databricks.sdk", WorkspaceClient=object)
    _stub("databricks.sdk.errors", NotFound=Exception)

    cells = ["".join(c["source"]) for c in json.loads(NOTEBOOK.read_text())["cells"]]
    wanted = ("import base64", "# Exact ai_parse_document schema", "# Core: request errors",
              "# Vision pipeline (docs/parsers/raster.md)", "# Raster parsers (docs/parsers/raster.md)",
              "# DOCX parser (docs/parsers/docx.md)", "# Legacy Word .doc parser", "# XLSX parser and its toolkit",
              "# PPTX parser (docs/parsers/pptx.md)", "# Outlook .msg parser", "# Registry and requests",
              "class AiParseDocumentModel")
    ns = {"__name__": "__main__", "CATALOG": "test", "SCHEMA": "test"}
    for marker in wanted:
        matches = [c for c in cells if marker in c and not c.lstrip().startswith("%")]
        assert len(matches) == 1, f"expected one notebook cell containing {marker!r}"
        exec(compile(matches[0], f"<notebook: {marker}>", "exec"), ns)
    # The version shown at the top of the notebook must be the code's version.
    title = next(c for c in cells if c.lstrip().startswith("# FMAPI"))
    assert f"**Version {ns['EMULATOR_VERSION']}**" in title, \
        f"title cell version does not match EMULATOR_VERSION {ns['EMULATOR_VERSION']}"
    return ns


def norm(text):
    return re.sub(r"\s+", " ", text).strip()


def plain_text(element):
    """Element content without table markup, for comparing against source text."""
    content = element.content or ""
    if element.type == "table":
        content = re.sub(r"<br>|</t[dh]>", "\n", content)
        content = html.unescape(re.sub(r"<[^>]+>", "", content))
    return content


def as_base(raw):
    """The package with a macro-enabled main part declared as the base format's."""
    import zipfile
    zin, out = zipfile.ZipFile(io.BytesIO(raw)), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                for macro, base in BASE_CONTENT_TYPES.items():
                    data = data.replace(macro, base)
            zout.writestr(item, data)
    return out.getvalue()


# ---------------------------------------------------------------- DOCX coverage
def docx_source_chars(raw):
    import docx
    document = docx.Document(io.BytesIO(as_base(raw)))
    total = sum(len(p.text.strip()) for p in document.paragraphs)
    for table in document.tables:
        seen = set()  # hold the lxml elements: id() of transient proxies gets reused
        for row in table.rows:
            for cell in row.cells:
                if cell._tc not in seen:
                    seen.add(cell._tc)
                    total += len(cell.text.strip())
    return total


def docx_coverage(raw, elements):
    body_types = {"text", "title", "section_header", "caption", "table"}
    extracted = sum(len(plain_text(e).replace("\n", "")) for e in elements if e.type in body_types)
    source = docx_source_chars(raw)
    ratio = extracted / source if source else 1.0
    assert 0.9 <= ratio <= 1.1, f"text coverage {ratio:.2f} outside [0.9, 1.1]"
    return ratio


def docx_pages(raw):
    return None  # page count comes from the parser itself


# ---------------------------------------------------------------- .doc coverage
def doc_words(raw):
    """Words of the main story, read here from the piece table on its own (MS-DOC 2.4.1),
    with field codes and control characters removed."""
    import struct
    import olefile
    ole = olefile.OleFileIO(io.BytesIO(raw))
    word = ole.openstream("WordDocument").read()
    table = ole.openstream("1Table" if struct.unpack_from("<H", word, 10)[0] & 0x0200 else "0Table").read()
    csw = struct.unpack_from("<H", word, 32)[0]
    cslw = struct.unpack_from("<H", word, 34 + 2 * csw)[0]
    ccp = struct.unpack_from("<i", word, 34 + 2 * csw + 2 + 12)[0]
    fc_clx, lcb_clx = struct.unpack_from("<II", word, 34 + 2 * csw + 2 + 4 * cslw + 2 + 33 * 8)
    clx = table[fc_clx:fc_clx + lcb_clx]
    i = 0
    while clx[i] == 1:
        i += 3 + struct.unpack_from("<h", clx, i + 1)[0]
    plc = clx[i + 5:i + 5 + struct.unpack_from("<I", clx, i + 1)[0]]
    n = (len(plc) - 4) // 12
    text = ""
    for k in range(n):
        cp0, cp1 = struct.unpack_from("<II", plc, 4 * k)
        fc = struct.unpack_from("<I", plc, 4 * (n + 1) + 8 * k + 2)[0]
        if cp0 >= ccp:
            break
        count = min(cp1, ccp) - cp0
        if fc & 0x40000000:
            start = (fc & 0x3FFFFFFF) // 2
            text += word[start:start + count].decode("cp1252", errors="replace")
        else:
            text += word[fc:fc + 2 * count].decode("utf-16-le", errors="replace")
    while True:  # innermost fields first: keep the result, drop the code
        reduced = re.sub(r"\x13[^\x13\x15]*?(?:\x14([^\x13\x15]*))?\x15", lambda m: m.group(1) or "", text)
        if reduced == text:
            break
        text = reduced
    # Anchors for pictures, notes, and comments sit inside words: drop them. Paragraph,
    # cell, line, and page marks separate words.
    text = re.sub(r"[\x00-\x06\x08]", "", text.replace("\x1e", "-").replace("\x1f", ""))
    text = re.sub(r"[\x07\x0a-\x1d]", " ", text)
    return norm(text).split()


def doc_coverage(raw, elements):
    words = doc_words(raw)
    output = set(norm(" ".join(plain_text(e).replace("\n", " ") for e in elements)).split())
    missing = [w for w in words if w not in output]
    assert not missing, f"{len(missing)} of {len(words)} words missing, e.g. {missing[:5]}"
    return 1 - len(missing) / len(words) if words else 1.0


# ---------------------------------------------------------------- XLSX coverage
def xlsx_text_cells(raw):
    """Every non-formula text cell, as the parser should show it."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=False)
    out = []
    for ws in wb.worksheets:
        for cell in ws._cells.values():
            v = cell.value
            if isinstance(v, str) and v.strip() and not v.startswith(("=", "#")):
                out.append(norm(v.replace("\n", " ")).rstrip(":").strip())
    return wb, out


def xlsx_coverage(raw, elements):
    _, strings = xlsx_text_cells(raw)
    output = norm(" ".join(plain_text(e).replace("\n", " ") for e in elements))
    missing = [s for s in strings if s and s not in output]
    ratio = 1 - len(missing) / len(strings) if strings else 1.0
    assert not missing, f"{len(missing)} of {len(strings)} text cells missing, e.g. {missing[:2]}"
    return ratio


def xlsx_pages(raw):
    wb, _ = xlsx_text_cells(raw)
    return len(wb.worksheets)


# ---------------------------------------------------------------- PPTX coverage
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def pptx_paragraphs(raw):
    """Every non-empty paragraph on every slide (text boxes, placeholders, tables, groups)."""
    import zipfile
    from lxml import etree
    out = []
    with zipfile.ZipFile(io.BytesIO(raw)) as package:
        for name in package.namelist():
            if re.match(r"ppt/slides/slide\d+\.xml$", name):
                root = etree.fromstring(package.read(name))
                for para in root.iter(f"{A_NS}p"):
                    # a:br is a line break inside the paragraph: the parser emits it as a newline.
                    text = norm("".join(" " if n.tag == f"{A_NS}br" else (n.text or "")
                                        for n in para.iter(f"{A_NS}t", f"{A_NS}br")))
                    if text:
                        out.append(text)
    return out


def pptx_notes(raw):
    import pptx
    out = []
    for slide in pptx.Presentation(io.BytesIO(as_base(raw))).slides:
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            text = norm(slide.notes_slide.notes_text_frame.text.replace("\v", " "))
            if text:
                out.append(text)
    return out


def pptx_coverage(raw, elements):
    paragraphs = pptx_paragraphs(raw) + pptx_notes(raw)
    output = norm(" ".join(plain_text(e).replace("\n", " ") for e in elements))
    missing = [t for t in paragraphs if t not in output]
    assert not missing, f"{len(missing)} of {len(paragraphs)} paragraphs missing, e.g. {missing[:2]}"
    return 1 - len(missing) / len(paragraphs) if paragraphs else 1.0


def pptx_pages(raw):
    import pptx
    return len(pptx.Presentation(io.BytesIO(as_base(raw))).slides)


# ---------------------------------------------------------------- PDF coverage
def pdf_pages(raw):
    import pypdfium2 as pdfium
    document = pdfium.PdfDocument(raw)
    try:
        return len(document)
    finally:
        document.close()


def pdf_coverage(raw, elements):
    """With the stand-in client every page yields OCR elements, so a page without any was
    not rendered or not sent through OCR and layout."""
    total = pdf_pages(raw)
    covered = {e.bbox[0].page_id for e in elements}
    missing = sorted(set(range(total)) - covered)
    assert not missing, f"{len(missing)} of {total} pages have no elements, e.g. {missing[:5]}"
    return 1.0


# ---------------------------------------------------------------- MSG coverage
def msg_strings(raw):
    """The subject and the plain-text body's paragraphs, read straight from their
    property streams (Unicode, or 8-bit in the declared code page)."""
    import olefile, struct
    ole = olefile.OleFileIO(io.BytesIO(raw))
    found = {}
    props = ole.openstream("__properties_version1.0").read() if ole.exists("__properties_version1.0") else b""
    for off in range(32, len(props) - 15, 16):
        tag, = struct.unpack_from("<I", props, off)
        if tag >> 16 in (0x3FFD, 0x3FDE) and tag & 0xFFFF == 3:
            found[tag >> 16] = struct.unpack_from("<i", props, off + 8)[0]
    codepage = found.get(0x3FFD) or found.get(0x3FDE) or 1252
    named = {20127: "ascii", 65001: "utf-8", **{28590 + n: f"iso8859_{n}" for n in range(1, 16)}}
    encoding = named.get(codepage, f"cp{codepage}")

    def decode8(raw):  # some files declare a code page their 8-bit strings don't use
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            return raw.decode("cp1252", errors="replace")

    def read(prop):
        for kind, decode in (("001F", lambda b: b.decode("utf-16-le")), ("001E", decode8)):
            if ole.exists(f"__substg1.0_{prop}{kind}"):
                return decode(ole.openstream(f"__substg1.0_{prop}{kind}").read()).split("\x00")[0]
        return ""
    body = read("1000").replace("\r\n", "\n").replace("\xa0", " ")
    return [norm(t) for t in [read("0037")] + re.split(r"\n\s*\n", body) if norm(t)]


def msg_coverage(raw, elements):
    strings = msg_strings(raw)
    output = norm(" ".join(plain_text(e).replace("\n", " ") for e in elements if e.bbox[0].page_id == 0))
    missing = [t for t in strings if t not in output]
    assert not missing, f"{len(missing)} of {len(strings)} subject/body paragraphs missing, e.g. {missing[:2]}"
    return 1 - len(missing) / len(strings) if strings else 1.0


class StandInFmapiClient:
    """Answers like the FMAPI endpoints with structured outputs: two OCR lines per image,
    and a layout that makes the first line a title (the second comes back as an orphan)."""

    def __init__(self):
        self.chat = types.SimpleNamespace(completions=self)

    def create(self, model, messages, max_tokens, response_format=None, timeout=None):
        if response_format["json_schema"]["name"] == "ocr_page":
            content = json.dumps({"spans": [
                {"text": "Stand-in heading", "bbox": {"x_min": 50, "y_min": 100, "x_max": 950, "y_max": 200}},
                {"text": "Stand-in body", "bbox": {"x_min": 50, "y_min": 300, "x_max": 950, "y_max": 400}}],
                "region_captions": []})
        else:
            content = json.dumps({"elements": [{"type": "title", "content": "Stand-in heading", "description": None,
                                                "confidence": 0.9, "span_ids": [0], "caption_ids": []}]})
        message = types.SimpleNamespace(content=content)
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message, finish_reason="stop")])


def main():
    warnings.filterwarnings("ignore", module="openpyxl")
    ns = load_notebook()
    import pandas as pd

    Envelope = ns["AiParseDocumentEnvelope"]
    # load_context() is skipped: it connects the vision pipeline to the Foundation Model
    # API. A stand-in client answers the model calls instead.
    vision = ns["VisionPipeline"](max_attempts=1)
    vision.vision_client = StandInFmapiClient()
    model = ns["AiParseDocumentModel"](registry=ns["ParserRegistry"].default(ns["LIMITS"], vision))
    model.log = logging.getLogger("ai_parse_document")
    model.log.setLevel(logging.WARNING)  # quiet per-row lines

    kinds = {
        "pdf": (ns["PdfParser"], pdf_coverage, pdf_pages),
        "docx": (ns["DocxParser"], docx_coverage, docx_pages),
        "doc": (ns["DocParser"], doc_coverage, lambda raw: None),
        "xlsx": (ns["XlsxParser"], xlsx_coverage, xlsx_pages),
        "pptx": (ns["PptxParser"], pptx_coverage, pptx_pages),
        "msg": (ns["MsgParser"], msg_coverage, lambda raw: None),
    }
    allowed_errors = {"msg": ("attachment_skipped: ",)}
    failures, rows, total = [], [], 0
    for kind in KINDS:
        parser_cls, coverage_check, expected_pages = kinds[kind]
        files = sorted(p for p in (REPO / "mock_data" / kind).iterdir() if p.suffix.lower() in EXTENSIONS[kind])
        assert files, f"no {EXTENSIONS[kind]} files in mock_data/{kind}"
        total += len(files)

        def predict(raw, **overrides):
            row = {"file_b64": base64.b64encode(raw).decode(), "mime_type": mime_type,
                   "file_name": f"x{path.suffix.lower()}", "page_limit": 4, "page_index": -1, "reformat": True}
            row.update(overrides)
            return model.predict(None, pd.DataFrame([row]))["response"][0]

        for path in files:
            raw = path.read_bytes()
            try:
                mime_type = ns["REGISTRY"].guess_mime_type(path.name)  # .pptm -> its own MIME type
                assert ns["FormatDetector"]().identify(raw) == mime_type, f"not detected as {path.suffix}"
                assert type(ns["REGISTRY"].resolve(raw, None)) is parser_cls, f"not routed to {parser_cls.__name__}"
                start = time.perf_counter()
                envelope = Envelope.model_validate_json(predict(raw, page_limit=LARGE))
                elapsed = time.perf_counter() - start
                unexpected = [e for e in envelope.error_status if not e.startswith(allowed_errors.get(kind, ("\0",)))]
                assert unexpected == [], unexpected
                # No minimum element count: a file can hold no extractable text (a deck of
                # pictures). The coverage check below fails if any source text is missing.
                elements = envelope.document.elements
                assert [e.id for e in elements] == list(range(len(elements))), "element ids not sequential"
                page_ids = [p.id for p in envelope.document.pages]
                total_pages = len(page_ids)
                assert page_ids == list(range(total_pages)), page_ids
                want = expected_pages(raw)
                if want is not None:
                    assert total_pages == want, f"{total_pages} pages, expected {want}"

                limited = Envelope.model_validate_json(predict(raw))
                assert [p.id for p in limited.document.pages] == list(range(min(4, total_pages)))
                last = Envelope.model_validate_json(predict(raw, page_index=total_pages - 1))
                assert [p.id for p in last.document.pages] == [total_pages - 1]
                assert all(b.page_id == total_pages - 1 for e in last.document.elements for b in e.bbox)
                beyond = Envelope.model_validate_json(predict(raw, page_index=total_pages))
                assert beyond.document.pages == []

                # Batches: page_start + page_limit ranges, combined, equal one whole-file parse.
                def key(env):
                    return [(e.bbox[0].page_id, e.type, e.content, e.description) for e in env.document.elements]
                batched_pages, batched_elements = [], []
                for start in range(0, total_pages, BATCH):
                    part = Envelope.model_validate_json(predict(raw, page_start=start, page_limit=BATCH))
                    assert all(e.startswith(allowed_errors.get(kind, ("\0",))) for e in part.error_status), part.error_status
                    batched_pages += [p.id for p in part.document.pages]
                    batched_elements += key(part)
                assert batched_pages == page_ids, (batched_pages, page_ids)
                assert batched_elements == key(envelope), "batched elements differ from whole-file elements"

                raw_out = json.loads(predict(raw, reformat=False, page_limit=LARGE))
                assert set(raw_out) == {"pages"} and len(raw_out["pages"]) == total_pages

                coverage = coverage_check(raw, elements)
                rows.append({
                    "file": f"{kind}/{path.name[:44]}", "ext": path.suffix.lower(), "kb": len(raw) // 1024, "pages": total_pages,
                    "elements": len(elements), "ms": round(elapsed * 1000), "coverage": round(coverage, 2),
                    "types": dict(collections.Counter(e.type for e in elements)),
                })
            except Exception as exc:  # report every file, then fail at the end
                failures.append((f"{kind}/{path.name}", f"{type(exc).__name__}: {exc}"))

    for r in rows:
        types_str = ", ".join(f"{k}={v}" for k, v in sorted(r["types"].items()))
        print(f"{r['file']:<50} {r['kb']:>5}K p={r['pages']:<3} el={r['elements']:<4} "
              f"{r['ms']:>5}ms cov={r['coverage']:<4} {types_str}")
    by_ext = collections.Counter(r["ext"] for r in rows)
    print(f"\n{len(rows)}/{total} files passed ({', '.join(f'{k} {v}' for k, v in sorted(by_ext.items()))})")
    for name, error in failures:
        print(f"FAIL {name}: {error}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
