"""A realistic KDP report for tests (AK-39), built from KDP's documented columns.

Layout follows the Royalties Estimator / Sales and Royalties download as described in
KDP help G201488550 and G6BZ4M9PVJ8YSCW8 (read 2026-11-07): a Summary sheet, a
Combined Sales tab that repeats the per-format tabs, one royalty tab per format,
and a KENP tab. Rows are daily, per title, per marketplace.

    python tests/kdp_sample.py out.xlsx      # write one to look at
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

HEAD = ["Royalty Date", "Title", "Author Name", "ISBN", "Marketplace", "Royalty Type",
        "Transaction Type", "Units Sold", "Units Refunded", "Net Units Sold",
        "Avg. List Price without tax", "Avg. Offer Price without tax",
        "Avg. Manufacturing Cost", "Royalty", "Currency"]

ISBN_A = "9798765432108"   # not 978-, so it has no ISBN-10/ASIN
ISBN_B = "9781234567897"   # 978- -> ASIN 123456789X
TITLE_A = "Cottagecore Kitchen"
TITLE_B = "Cottagecore Garden"


def paperback_rows(start: dt.date, days: int, per_day: int = 2, title=TITLE_A, isbn=ISBN_A,
                   market="Amazon.com", ccy="USD", price=9.99, royalty_each=3.15, refund_on=None):
    rows = []
    for i in range(days):
        d = start + dt.timedelta(days=i)
        ref = 1 if refund_on == i else 0
        net = per_day - ref
        rows.append([d, title, "the owner", isbn, market, "60%", "Standard", per_day, ref, net,
                     price, price, 2.84, round(net * royalty_each, 2), ccy])
    return rows


def make_report(path: Path, paperback: list[list], *, head=HEAD, combined=True,
                ebook: list[list] | None = None) -> Path:
    import openpyxl
    wb = openpyxl.Workbook()
    s = wb.active
    s.title = "Summary"
    s.append(["Sales and Royalties Report"])
    s.append(["Generated", dt.date.today().isoformat()])
    if combined:
        c = wb.create_sheet("Combined Sales")
        c.append(["Royalty Date", "Title", "Author Name", "ASIN/ISBN", "Marketplace", "Royalty Type",
                  "Transaction Type", "Units Sold", "Units Refunded", "Net Units Sold",
                  "Avg. List Price without tax"])
        for r in paperback + (ebook or []):
            c.append(r[:11])
    e = wb.create_sheet("eBook Royalty")
    e.append(head)
    for r in ebook or []:
        e.append(r)
    p = wb.create_sheet("Paperback Royalty")
    p.append(["Paperback royalty"])          # a title line above the header, as KDP does
    p.append([])
    p.append(head)
    for r in paperback:
        p.append(r)
    p.append(["Total", None, None, None, None, None, None,
              *(sum(r[i] for r in paperback if isinstance(r[i], int)) for i in (7, 8, 9))])
    h = wb.create_sheet("Hardcover Royalty")
    h.append(head)
    k = wb.create_sheet("KENP Read")
    k.append(["Date", "Title", "Author Name", "ASIN", "Marketplace", "KENP Read"])
    wb.save(path)
    return path


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "kdp_sample.xlsx")
    make_report(out, paperback_rows(dt.date(2026, 11, 10), 30, refund_on=3)
                + paperback_rows(dt.date(2026, 11, 20), 5, per_day=1, market="Amazon.co.uk",
                                 ccy="GBP", price=8.99, royalty_each=2.40))
    print(out)
