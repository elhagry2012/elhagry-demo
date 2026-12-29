# -*- coding: utf-8 -*-
"""سجل قيود HansaWorld المرجعي: قراءة التصدير الخام (رؤوس/أسطر/إجماليات/إزاحة)، حفظ معزول عن القيود والدفتر، والفلاتر."""
import io
import os
import re
from datetime import datetime

import openpyxl
import pytest

from elhagry_core import hansa_journal as H

HEAD = [["Trans No", "Reg Date", "Trans. Date", "Reference", "Text", "Signature"],
        ["Account", "Tag/Object", "Description", "Debit", "Credit", None]]
# نفس أشكال صفوف ملف العينة (بأسماء ومبالغ وهمية)
ROWS = HEAD + [
    [2025.25000001, "25/04/2026", "31/12/2025", None, "اثبات مصروفات", "USERB"],
    [43201, None, "عمولات", "عمولة بيع خارجي", 50, None],                 # بيان ← المدين تحت Credit
    [22501, None, "ضريبة", None, None, None],
    [11420, None, "عهد", "بيان العهدة", None, 50],                        # بيان ← الدائن تحت Signature
    [None, None, None, 50, 50, None],
    ["Total: 2025 ", None, None, 50, 50, None],
    [None] * 6,
    *HEAD,                                                              # ترويسة مكررة
    [2026.2600002, datetime(2026, 9, 7), datetime(2026, 5, 4), 183, "محروقات", "USERB"],
    [43319, None, "محروقات", 176.5, None, None],
    [11111, None, "صندوق", None, 176.5, None],
    [None, None, None, 176.5, 176.5, None],
    ["S/INV.10000001", "20/09/2025", "17/08/2025", "أمر 55", "C0007 شركة الأمل, SAR", "USERC"],
    [11210, None, "عملاء", 115, None, None],
    [31110, None, "ايراد", None, 100, 15],                               # 15 = كود ضريبة وليس مبلغاً
    [22502, None, "ضريبة", None, 15, None],
    [None, None, None, 115, 115, None],
    ["S/INV.10000002", "20/09/2025", "18/08/2025", None, "قيد مختل", "USERA"],
    [11210, None, "عملاء", 80, None, None],
    [31110, None, "ايراد", None, 70, None],
    [None, None, None, 80, 70, None],
    ["RETPU.25000001", "20/09/2025", "21/10/2025", None, None, "USERC"],
    [11310, None, "مخزون", None, 155, None],
    [41201, None, "مردود", 155, None, None],
    ["Update Date:", datetime(2025, 1, 11), "Signature: USERC", None, None, None],
    [22380, None, "مستحقة", 155, None, None],
    [None, None, None, 155, 155, None],
    ["PAYMT.25000009", "20/09/2025", "22/10/2025", None, "بيان رقمي", "USERA"],
    [22110, None, "موردون", 777, 40, None],                              # 777 بيان رقمي، والمدين 40
    [11121, None, "بنك", None, 40, None],
    [None, None, None, 40, 40, None],
    ["Total: Transaction Journal", None, None, 616.5, 606.5, None],
    ["Number of entries:", 14, None, None, None, None],
    ["Number of transactions:", 6, None, None, None, None]]


def book(rows=ROWS, sheet="Transaction Journal"):
    wb = openpyxl.Workbook()
    wb.active.title = "غلاف"
    ws = wb.create_sheet(sheet)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def counts(F):
    with F.db() as conn:
        names = [n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {n: conn.execute(f"SELECT COUNT(*) FROM {n}").fetchone()[0] for n in names
                if not n.startswith("hansa_journal") and n != "audit_log"}


def test_parser_links_lines_and_skips_totals_and_headers():
    p = H.parse_journal(book())
    e = {x["trans_no"]: x for x in p["entries"]}
    assert list(e) == ["2025.25000001", "2026.26000020", "S/INV.10000001", "S/INV.10000002", "RETPU.25000001",
                       "PAYMT.25000009"]                                 # الصفر الأخير المفقود من Excel أُعيد
    first = e["2025.25000001"]
    assert (first["debit"], first["credit"], first["signature"], first["text"]) == (50, 50, "USERB", "اثبات مصروفات")
    assert [(x["account"], x["memo"], x["debit"], x["credit"]) for x in first["lines"]] == [
        ("43201", "عمولة بيع خارجي", 50, 0), ("22501", "", 0, 0), ("11420", "بيان العهدة", 0, 50)]
    assert e["2026.26000020"]["trans_date"] == "2026-04-05" and e["2026.26000020"]["reference"] == "183"   # يوم/شهر مقلوب
    assert e["S/INV.10000001"]["lines"][1]["vat"] == "15" and e["S/INV.10000001"]["credit"] == 115
    s = p["stats"]
    assert (s["entries"], s["lines"], s["control_entries"], s["control_lines"]) == (6, 14, 6, 14)
    assert (s["debit"], s["credit"], s["unbalanced"], s["vat_rows"], s["shifted"]) == (616.5, 606.5, 1, 1, 3)


def test_warnings():
    p = H.parse_journal(book())
    by = {}
    for w in p["warnings"]:
        by.setdefault(w["kind"], []).append(w)
    assert [w["row"] for w in by[H.W_SHIFT]] == [4, 6, 32] and "Signature" in by[H.W_SHIFT][1]["message"]
    assert [w["trans_no"] for w in by[H.W_UNBALANCED]] == ["S/INV.10000002"]
    assert {w["account"] for w in by[H.W_UPDATE]} == {"", "41201"}       # السطر القديم قبل التعديل
    assert H.W_CONTROL not in by and H.W_TOTAL not in by
    assert [w["row"] for w in by[H.W_EMPTY]] == [5]                        # سطر بلا مبلغ


def test_truncated_and_foreign_files_are_reported():
    cut = [r for i, r in enumerate(ROWS) if i not in (15, 16, 17, 18, 19)]
    assert H.W_CONTROL in {w["kind"] for w in H.parse_journal(book(cut))["warnings"]}
    sig = HEAD + [["S/INV.1", "20/09/2025", "bad", None, "س", 99], ["S/INV.1", "20/09/2025", "20/09/2025", None, "ص", "A"]]
    kinds = {w["kind"] for w in H.parse_journal(book(sig))["warnings"]}
    assert {H.W_SHIFT, H.W_DATE, H.W_DUP, H.W_TOTAL, H.W_EMPTY} <= kinds
    for bad in (b"x", book([["Account", "Name"], [1, "x"]]), book(HEAD)):
        with pytest.raises(H.UserError):
            H.parse_journal(bad)


def test_saved_as_isolated_batch_only(world):
    F = world["F"]
    before, tb = counts(F), F.run_report("gl_tb", {}).rows
    bid = H.save_journal_reference(book(), "C:/x/tj.xlsx")
    F.init_db()
    assert counts(F) == before and F.run_report("gl_tb", {}).rows == tb   # لا قيد ولا ترحيل
    with F.db() as conn:
        for (sql,) in conn.execute("SELECT sql FROM sqlite_master WHERE type IN ('trigger','view')"):
            assert "hansa_journal" not in (sql or "")
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE doc_type LIKE 'رفع سجل قيود%'").fetchone()[0] == 1
    b = H.journal_batches()[0]
    assert (b["batch_id"], b["file_name"], b["uploaded_by"], b["entries"]) == (bid, "tj.xlsx", "tester", 6) and b["uploaded_at"]
    with pytest.raises(F.UserError, match="نفس الملف"):
        H.save_journal_reference(book())
    assert H.save_journal_reference(book(ROWS[:7])) == bid + 1             # دفعة جديدة لا تمس السابقة
    assert len(H.journal_search(bid)["entries"]) == 6 and len(H.journal_search(bid + 1)["entries"]) == 1


def test_module_never_writes_outside_its_tables():
    src = open(H.__file__, encoding="utf-8").read()
    assert set(re.findall(r'_bulk_insert\(conn, "(\w+)"', src)) == {"hansa_journal_ref", "hansa_journal_ref_lines"}
    assert set(re.findall(r"INSERT INTO (\w+)", src)) == {"hansa_journal_batches"}
    assert not re.search(r"\b(UPDATE \w+ SET|DELETE FROM|DROP )", src)


def test_filters_totals_and_export(erp, tmp_path):
    bid = H.save_journal_reference(book())
    nos = lambda **f: [e["trans_no"] for e in H.journal_search(bid, **f)["entries"]]  # noqa: E731
    assert nos(text="شركه الامل") == ["S/INV.10000001"] and nos(text="أمر 55") == ["S/INV.10000001"]
    assert nos(text="عموله") == ["2025.25000001"] and nos(text="26000020") == ["2026.26000020"]
    assert nos(text="100%") == [] and nos(text="'; --") == []
    assert nos(balance="bad") == ["S/INV.10000002"] and len(nos(balance="ok")) == 5
    assert nos(year="2026") == ["2026.26000020"] and nos(year="2025", months=("08",)) == ["S/INV.10000001", "S/INV.10000002"]
    assert nos(signatures=("USERB",)) == ["2025.25000001", "2026.26000020"]
    r = H.journal_search(bid, accounts=("31110",))
    assert (len(r["entries"]), r["lines"], r["debit"], r["credit"]) == (2, 2, 0, 170)
    assert H.journal_search(bid, accounts=("41201",))["entries"] == []     # الملغى بالتعديل خارج النتائج
    seq = next(e["seq"] for e in H.journal_search(bid)["entries"] if e["trans_no"] == "RETPU.25000001")
    assert "ملغى" in H.journal_entry_lines(bid, seq)[1][-1]
    assert H.journal_facets(bid)["signatures"] == ["USERA", "USERB", "USERC"]
    assert len(H.journal_warnings(bid, True)) == len(H.journal_warnings(bid)) + 1
    path = str(tmp_path / "o.xlsx")
    H.export_journal_xlsx(path, bid, dict(accounts=("31110",)))
    wb = openpyxl.load_workbook(path)
    rows = list(wb["النتائج"].iter_rows(values_only=True))
    assert len(rows) == 3 and sum(x[rows[0].index("دائن")] for x in rows[1:]) == 170
    assert dict(wb["الملخص"].iter_rows(values_only=True))["إجمالي الدائن"] == 170


def test_permissions_and_missing_tables(erp):
    F = erp
    bid = H.save_journal_reference(book())
    for name, perms, can_read in (("clerk.j", ["journal"], True), ("clerk.s", ["coa"], False)):
        F.set_current_user("tester", "test")
        F.save_user_account(None, name, "موظف", "Clerk-1234", "Clerk-1234", False, True, perms)
        F.set_current_user(name, "web", F.authenticate(name, "Clerk-1234"))
        with pytest.raises(F.UserError, match="صلاحية"):
            H.save_journal_reference(book(ROWS[:7]))
        if can_read:
            assert H.journal_search(bid)["entries"]
        else:
            for call in (H.journal_batches, lambda: H.journal_search(bid), lambda: H.export_journal_xlsx("x", bid, {})):
                with pytest.raises(F.UserError, match="صلاحية"):
                    call()
    F.set_current_user("tester", "test")
    with F.db() as conn:                                                 # قاعدة Turso قبل أول تهيئة بعد النشر
        for t in ("hansa_journal_ref_lines", "hansa_journal_ref", "hansa_journal_batches"):
            conn.execute(f"DROP TABLE {t}")
    assert H.journal_batches() == []
    F.init_db()
    assert H.save_journal_reference(book()) == 1


def test_web_view(erp):
    pytest.importorskip("streamlit")
    from test_web import _run
    F = erp
    user = F.authenticate(F.main_admin_user(), os.environ["ELHAGRY_ADMIN_PASSWORD"])
    at = _run(user, "journal", jv_view="hansa")
    assert not at.exception and not at.error, [e.value for e in at.error]
    at.file_uploader(key="hj_up_0").set_value(("tj.xlsx", book(), "application/octet-stream")).run()
    assert not at.exception and not at.error and H.journal_batches() == []
    at.button(key="hj_save").click().run()
    assert not at.exception and not at.error, [e.value for e in at.error]
    assert any("تم حفظ المرجع" in s.value for s in at.success)
    assert [m.value for m in at.metric][:2] == ["6", "14"]
    at.text_input(key="hj_q_1").set_value("الأمل").run()
    at.selectbox(key="hj_b_1").set_value("ok").run()
    assert not at.exception and [m.value for m in at.metric] == ["1", "3", "115.00", "115.00"]
