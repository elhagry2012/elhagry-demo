# -*- coding: utf-8 -*-
"""تواريخ سندات الخزينة (التصفية بتاريخ السند الفعلي لا تاريخ الإدخال/الاستيراد)، تصحيح تواريخ HansaWorld المقلوبة،
بنود الفواتير المستوردة في طباعة PDF (نفس مصدر نافذة المعاينة)، وحارس هيكل القاعدة للأعمدة الجديدة (reversal_of …)."""
import sqlite3
from datetime import datetime

import pytest

from conftest import bank
from elhagry_core import engine as E
from elhagry_core import hansa_import as H
from test_invoice_item_lines import _inv, _ref


# ------------------------------------------------------------ 1) تواريخ سندات الخزينة
def test_register_filters_and_sorts_by_document_date_not_entry_time(world):
    F, cust = world["F"], world["cust"]
    old = F.save_voucher("قبض", "2026-01-12", bank(F), F.CAT_PARTNER, cust, 100, None, "")   # أُدخل اليوم بتاريخ قديم
    mid = F.save_voucher("قبض", "2026-03-05", bank(F), F.CAT_PARTNER, cust, 50, None, "")
    with F.db() as conn:   # سند مستورد: وقت الإدخال = وقت الاستيراد، وتاريخه = تاريخ الحركة في HansaWorld
        conn.execute("INSERT INTO hw_import_map (role, doc_type, doc_no, party_code, target, target_id, doc_date, amount, "
                     "imported_at) VALUES ('customer','REC','26001839',?,'cash_transactions',?,'2026-03-05',50,"
                     "'2026-12-06 18:56:40')", (cust[0], mid))
    rows = F.cash_register_rows("2026-03-01", "2026-03-31")
    assert [r["trans_id"] for r in rows] == [mid]                     # سند يناير خارج الفترة رغم إدخاله اليوم
    assert rows[0]["date"] == "2026-03-05" and rows[0]["source"] == "REC 26001839"
    assert rows[0]["entered_at"][:4] == datetime.now().strftime("%Y")  # وقت الإدخال بيان ثانوي منفصل
    rows = F.cash_register_rows("2026-01-01", "2026-12-31")
    assert [r["trans_id"] for r in rows] == [mid, old]                # الترتيب بتاريخ السند تنازلياً
    assert not F.cash_register_rows("2026-12-01", "2026-12-31") or all(
        r["date"] >= "2026-12-01" for r in F.cash_register_rows("2026-12-01", "2026-12-31"))
    with pytest.raises(E.UserError):
        F.cash_register_rows("2026-03-31", "2026-03-01")


def test_hansaworld_swapped_excel_dates_are_corrected_without_today_fallback():
    """تصدير HansaWorld يوم/شهر: النص «26/08/2025» يبقى نصاً، و«05/12/2026» يقلبه إكسيل إلى 2026-05-12 (شهر/يوم).
    المستورد يكتشف النمط ويعيد اليوم والشهر ← 2026-12-05 (التاريخ الحقيقي لـ REC 26001839)."""
    raw = ["26/08/2025", datetime(2026, 5, 12), datetime(2026, 6, 12), "13/11/2026"]
    assert H.detect_swapped_dates(raw)
    assert [H.parse_hw_date(v, True) for v in raw] == ["2025-08-26", "2026-12-05", "2026-12-06", "2026-11-13"]
    assert not H.detect_swapped_dates([datetime(2026, 5, 20), "26/08/2025"])   # يوم > 12: ليس تاريخاً مقلوباً
    assert H.parse_hw_date(None) is None and H.parse_hw_date("") is None       # لا رجوع صامت لتاريخ اليوم
    assert H.parse_hw_date("غير تاريخ") is None


# ------------------------------------------------------------ 2) بنود الفاتورة المستوردة في PDF
@pytest.fixture
def spy(monkeypatch):
    cap = {}
    orig = E._render_document

    def render(path, doc):
        cap.clear()
        cap.update(doc)
        return orig(path, doc)

    monkeypatch.setattr(E, "_render_document", render)
    return cap


def test_sales_report_invoice_pdf_has_same_lines_as_preview(world, spy, tmp_path):
    F, cust = world["F"], world["cust"]
    sub = round(312.34 * 26, 2)                                   # 8,120.84 + 15% = 9,338.97
    with F.db() as conn:
        iid = _inv(conn, "10003180", cust, sub)
        _ref(conn, "10003180", cust[0], "100001", 312.34, sub)
    rows, note = F.invoice_document_lines("sales", iid)
    assert rows and rows[0][0] == "100001" and rows[0][2] == 312.34 and rows[0][4] == 26.0
    assert "Sales Report" in note
    preview = F.invoice_item_lines("sales", iid)["rows"]           # مصدر نافذة المعاينة
    assert [(r["sku"], r["qty"], r["subtotal"], r["total"]) for r in preview] == [(r[0], r[2], r[6], r[8]) for r in rows]
    out = tmp_path / "inv.pdf"
    F.build_invoice_pdf(str(out), "sales", iid)
    assert out.stat().st_size > 1000
    assert spy["rows"] == [["1", "100001", "100001", "312.34", "KG", "26.00", "-", "8,120.84", "1,218.13", "9,338.97"]]
    assert "مستوردة من HansaWorld" in spy["notes"]                 # وسم واضح: بنود مرجعية لفاتورة مستوردة


def test_invoice_without_any_line_source_is_labelled_not_blank(world, spy, tmp_path):
    F, cust = world["F"], world["cust"]
    with F.db() as conn:
        iid = _inv(conn, "10009999", cust, 100)
    F.build_invoice_pdf(str(tmp_path / "x.pdf"), "sales", iid)
    assert len(spy["rows"]) == 1 and F.NO_LINES_TEXT in spy["rows"][0][2] and spy["rows"][0][-1] == "115.00"


def test_native_invoice_pdf_lines_unchanged(world, spy, tmp_path):
    from conftest import buy, sell
    F = world["F"]
    buy(F, world["supp"], "ELH-T1", 50, 10)
    sid, _, _ = sell(F, world["cust"], "ELH-T1", 4, 15)
    F.build_invoice_pdf(str(tmp_path / "n.pdf"), "sales", sid)
    assert [r[1] for r in spy["rows"]] == ["ELH-T1"] and "مستوردة" not in (spy["notes"] or "")


# ------------------------------------------------------------ 3) حارس هيكل القاعدة
def _unmigrate(path):
    """قاعدة «قديمة» بلا أعمدة القيد العكسي (كما كانت القاعدة الحية قبل ترقيتها)."""
    raw = sqlite3.connect(path)
    try:
        for (name,) in raw.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name IN "
                                   "('cash_transactions','journal_entries')").fetchall():
            raw.execute(f'DROP TRIGGER "{name}"')
        raw.execute("DROP INDEX IF EXISTS ux_cash_reversal_of")
        raw.execute("DROP INDEX IF EXISTS ux_je_voucher_ref")
        for t, c in (("cash_transactions", "reversal_of"), ("cash_transactions", "reversal_reason"),
                     ("journal_entries", "voucher_ref")):
            raw.execute(f"ALTER TABLE {t} DROP COLUMN {c}")
        raw.commit()
        assert "reversal_of" not in {r[1] for r in raw.execute("PRAGMA table_info(cash_transactions)")}
    finally:
        raw.close()


def test_unmigrated_db_is_healed_before_first_query(world, monkeypatch):
    F, cust = world["F"], world["cust"]
    F.save_voucher("قبض", "2026-01-12", bank(F), F.CAT_PARTNER, cust, 100, None, "")
    _unmigrate(E.DB_FILE)
    with monkeypatch.context() as m:                                # بدون الحارس: نفس عطل سجل الأخطاء
        m.setattr(E, "_schema_guard", lambda conn: None)
        with pytest.raises(sqlite3.OperationalError, match="reversal_of"):
            F.fetch_partner_statement(cust[0])
    # كما بعد إعادة تحميل الكود في Streamlit: وحدة جديدة لم تتحقق من هذه القاعدة بعد
    monkeypatch.setattr(E, "_SCHEMA_CHECKED", set())
    st = F.fetch_partner_statement(cust[0])                         # كان: OperationalError: no such column: reversal_of
    assert round(st[4], 2) == -100.0
    with F.db() as conn:
        assert "reversal_of" in {r[1] for r in conn.execute("PRAGMA table_info(cash_transactions)")}
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='ux_cash_reversal_of'").fetchone()
        assert F.ensure_new_columns(conn) == 0                     # متكرر بأمان
    F.init_db()                                                     # التهيئة الكاملة بعدها تعيد مشغلات التدقيق
    assert F.verify_audit_chain()[0]
    assert not F.missing_audit_triggers()


def test_init_db_is_idempotent_and_keeps_history(world):
    F, cust = world["F"], world["cust"]
    v = F.save_voucher("قبض", "2026-01-12", bank(F), F.CAT_PARTNER, cust, 100, None, "")
    F.reverse_voucher(v, "2026-02-10", "اختبار")
    with F.db() as conn:
        before = conn.execute("SELECT COUNT(*), SUM(amount) FROM cash_transactions").fetchone()
        n_log = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    F.init_db()
    F.init_db()
    with F.db() as conn:
        assert conn.execute("SELECT COUNT(*), SUM(amount) FROM cash_transactions").fetchone() == before
        assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] >= n_log
    assert F.verify_audit_chain()[0]
