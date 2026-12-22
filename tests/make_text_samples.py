"""Writes the plain-text and CSV sample files to mock_data/txt and mock_data/csv.

Text files carry no signature and come in many encodings and dialects, so these are
generated to cover what the parsers must handle: byte-order marks, UTF-16, Windows-1252,
form feeds, CRLF and CR line ends, comma, semicolon, tab, and pipe delimiters, quoted
fields with delimiters and line breaks, ragged rows, a CSV large enough for several
pages. (An empty file is rejected before routing: file_b64 is required.) The content is made up.

    python3 tests/make_text_samples.py
"""
import csv
import io
import random
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TXT, CSV = REPO / "mock_data" / "txt", REPO / "mock_data" / "csv"

PARAGRAPHS = [
    "Quarterly operations summary",
    "Intake volumes rose in every region during the quarter. The largest increase was in the "
    "northern office, where two new processing lines opened in August.",
    "Open items:\n- finish the records migration\n- review the retention schedule\n- confirm staffing for Q4",
    "Contact the program office with questions about this summary.",
]
CAFE = "Café résumé, naïve façade – “quoted” — 12 € and 5 £"


def write(path: Path, data: bytes):
    path.write_bytes(data)
    print(f"{path.relative_to(REPO)}: {len(data):,} bytes")


def text_samples():
    body = "\n\n".join(PARAGRAPHS) + "\n"
    write(TXT / "plain_utf8.txt", body.encode("utf-8"))
    write(TXT / "crlf_windows.txt", body.replace("\n", "\r\n").encode("utf-8"))
    write(TXT / "classic_mac_cr.txt", body.replace("\n", "\r").encode("utf-8"))
    write(TXT / "utf8_bom.txt", ("﻿" + CAFE + "\n\n" + body).encode("utf-8"))
    write(TXT / "utf16_le_bom.txt", (CAFE + "\r\n\r\n" + body).encode("utf-16"))
    write(TXT / "utf16_be_bom.txt", b"\xfe\xff" + (CAFE + "\n\n" + body).encode("utf-16-be"))
    write(TXT / "windows1252.txt", (CAFE + "\r\n\r\n" + body.replace("\n", "\r\n")).encode("cp1252"))
    write(TXT / "form_feed_pages.txt", "\f".join(
        f"Page {n + 1}\n\n{PARAGRAPHS[n % len(PARAGRAPHS)]}\n" for n in range(5)).encode("utf-8"))
    rnd = random.Random(7)
    log = "".join(f"2026-11-{1 + i // 400:02d} 0{i % 10}:{i % 60:02d}:00 INFO job={rnd.randint(1, 99)} "
                  f"rows={rnd.randint(0, 99999)} status={'ok' if rnd.random() > 0.1 else 'retry'}\n" for i in range(4000))
    write(TXT / "service_log.txt", log.encode("utf-8"))
    write(TXT / "unicode_mixed.txt", "Ελληνικά, кириллица, 日本語テキスト, עברית, emoji ✅\n\nSecond paragraph.\n".encode("utf-8"))
    write(TXT / "dos_eof_mark.txt", (body.replace("\n", "\r\n") + "\x1a").encode("cp1252"))


def csv_text(rows, **dialect) -> str:
    buf = io.StringIO()
    csv.writer(buf, lineterminator=dialect.pop("lineterminator", "\n"), **dialect).writerows(rows)
    return buf.getvalue()


def csv_samples():
    header = ["Region", "Program", "Quarter", "Amount", "Notes"]
    rnd = random.Random(11)
    rows = [header] + [[rnd.choice(["North", "South", "East", "West"]), rnd.choice(["Alpha", "Beta", "Gamma"]),
                        f"Q{rnd.randint(1, 4)}", f"{rnd.randint(100, 99999)}", rnd.choice(["", "on track", "late, see memo"])]
                       for _ in range(40)]
    write(CSV / "comma.csv", csv_text(rows).encode("utf-8"))
    write(CSV / "comma_crlf_excel.csv", csv_text(rows, lineterminator="\r\n").encode("utf-8"))
    write(CSV / "semicolon_european.csv", csv_text([[c.replace(".", ",") for c in r] for r in rows], delimiter=";").encode("utf-8"))
    write(CSV / "tab_separated.csv", csv_text(rows, delimiter="\t").encode("utf-8"))
    write(CSV / "pipe_separated.csv", csv_text(rows, delimiter="|").encode("utf-8"))
    write(CSV / "utf8_bom_excel.csv", ("﻿" + csv_text([["Name", "City", "Note"], ["Zoë", "Málaga", CAFE],
                                                              ["Jürgen", "Köln", "ok"]], lineterminator="\r\n")).encode("utf-8"))
    write(CSV / "windows1252.csv", csv_text([["Name", "City", "Note"], ["Zoë", "Málaga", "naïve – 12 €"]],
                                             lineterminator="\r\n").encode("cp1252"))
    write(CSV / "utf16_excel_unicode.csv", csv_text([["Name", "City"], ["日本", "東京"], ["Ωmega", "Αθήνα"]],
                                                     delimiter="\t", lineterminator="\r\n").encode("utf-16"))
    write(CSV / "quoted_multiline.csv", csv_text([
        ["id", "description", "amount"],
        ["1", "Line one\nline two of the same field", "1,200.50"],
        ["2", 'He said "approved", then left', "300"],
        ["3", "Commas, inside, quotes", "-15"]], quoting=csv.QUOTE_MINIMAL).encode("utf-8"))
    write(CSV / "ragged_rows.csv", b"a,b,c\n1,2\n3,4,5,6\n\n7\n")
    write(CSV / "header_only.csv", b"Region,Program,Amount\n")
    write(CSV / "single_column.csv", "\n".join(["Name"] + [f"Person {i}" for i in range(25)]).encode("utf-8"))
    big = [["id", "sku", "warehouse", "qty", "updated"]] + [
        [str(i), f"SKU-{rnd.randint(1000, 9999)}", rnd.choice(["A1", "B2", "C3"]), str(rnd.randint(0, 500)),
         f"2026-{rnd.randint(1, 12):02d}-{rnd.randint(1, 28):02d}"] for i in range(3500)]
    write(CSV / "inventory_3500_rows.csv", csv_text(big).encode("utf-8"))


if __name__ == "__main__":
    TXT.mkdir(parents=True, exist_ok=True)
    CSV.mkdir(parents=True, exist_ok=True)
    text_samples()
    csv_samples()
