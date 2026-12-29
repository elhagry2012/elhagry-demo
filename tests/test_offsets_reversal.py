# -*- coding: utf-8 -*-
"""إخفاء العمليات المتقابلة بالكامل في كشوف الحساب + القيد العكسي للخزينة والبنوك.
الأزواج تُخفى كاملة فقط وداخل نفس الطرف/الحساب؛ الرصيد السابق والختامي وصافي الحركة لا تتغير أبداً.
بعد كل عملية تُطابَق حسابات المراقبة في الدفتر العام مع الدفاتر المساعدة، وتُفحص سلسلة بصمات سجل التدقيق."""
import pytest

from conftest import bank, sell
from elhagry_core import engine as E

D_PAY, D_REV = "2026-01-12", "2026-02-10"


def ok_books(F):
    bad = [r for r in F.ledger.ledger_reconciliation(E.today()) if abs(r[3]) > 0.02]
    assert not bad, bad
    errs = [r for r in F.integrity_check() if r[0] == "خطأ"]
    assert not errs, errs
    assert F.verify_audit_chain()[0], "سلسلة بصمات سجل التدقيق مكسورة"


def stmt(F, code, hide, **kw):
    off = {}
    info, rows, td, tc, bal, keys = F.fetch_partner_statement(code, True, kw.pop("scope", "both"), kw.pop("linked", True),
                                                              hide_offsets=hide, offsets=off, **kw)
    return dict(rows=rows, td=round(td, 2), tc=round(tc, 2), bal=round(bal, 2), keys=keys, off=off)


def invariant(F, code, **kw):
    """الكشف بالمفتاح مغلق ومفتوح: نفس الرصيد الختامي ونفس صافي الحركة ونفس الرصيد السابق (سطر «رصيد سابق»)."""
    a, b = stmt(F, code, False, **kw), stmt(F, code, True, **kw)
    assert a["bal"] == b["bal"]
    assert round(a["td"] - a["tc"], 2) == round(b["td"] - b["tc"], 2)
    prior = lambda s: [r for r in s["rows"] if r[2] == "رصيد سابق"]   # noqa: E731
    assert prior(a) == prior(b)
    assert len(b["rows"]) == len(a["rows"]) - sum(len(p["keys"]) for p in b["off"]["pairs"])
    return a, b


def invoice(F, kind, iid):
    c = F.FLOW[kind]
    with F.db() as conn:
        return conn.execute(f"SELECT total_amount, paid_amount, status FROM {c['inv']} WHERE {c['iid']}=?", (iid,)).fetchone()


@pytest.fixture
def w(world):
    from conftest import buy
    F = world["F"]
    buy(F, world["supp"], "ELH-T1", 100, 10)
    world["sid"], _, _ = sell(F, world["cust"], "ELH-T1", 20, 15)   # 300 + 15% = 345
    return world


def opex_account(F):
    with F.db() as conn:
        rows = conn.execute("SELECT account_code, account_name FROM chart_of_accounts WHERE account_type=? "
                            "AND COALESCE(is_group,0)=0 AND account_code LIKE '5%' ORDER BY account_code LIMIT 2",
                            (E.TYPE_EXP,)).fetchall()
    assert len(rows) == 2, "الدليل الافتراضي يحتاج حسابي مصروفات إدارية فرعيين"
    return rows


# ------------------------------------------------------------ المرتجعات: كامل مقابل جزئي
def test_full_return_hides_invoice_and_return_as_one_pair(w):
    F = w["F"]
    rows = F.returnable_lines("sales", w["sid"])["rows"]
    F.save_invoice_return("sales", w["sid"], "2026-02-01", {r["key"]: r["remaining"] for r in rows})
    a, b = invariant(F, w["cust"][0])
    assert b["off"]["count"] == 1 and b["off"]["pairs"][0]["kind"] == "return_full"
    assert not any(k and k[0] in ("sales", "return") for k in b["keys"])
    assert a["bal"] == 0.0
    # المفتاح مغلق: الزوج يبقى ظاهراً مع وسم الربط
    assert any(k and k[0] == "sales" for k in a["keys"]) and a["off"]["marks"]
    ok_books(F)


def test_partial_return_keeps_both_documents_visible(w):
    F = w["F"]
    key = F.returnable_lines("sales", w["sid"])["rows"][0]["key"]
    F.save_invoice_return("sales", w["sid"], "2026-02-01", {key: 5})
    a, b = invariant(F, w["cust"][0])
    assert b["off"]["count"] == 0
    assert any(k and k[0] == "sales" for k in b["keys"]) and any(k and k[0] == "return" for k in b["keys"])
    assert b["bal"] == a["bal"] == round(345 - 5 * 15 * 1.15, 2)


# ------------------------------------------------------------ سداد + قيد عكسي للخزينة
def test_payment_reversal_creates_linked_opposite_voucher_and_reopens_invoice(w):
    F = w["F"]
    v = F.save_voucher("قبض", D_PAY, bank(F), F.CAT_PARTNER, w["cust"], 345, ("sales", w["sid"]), "")
    assert invoice(F, "sales", w["sid"])[2] != "مفتوحة"
    rid = F.reverse_voucher(v, D_REV, "شيك مرتد من البنك")
    with F.db() as conn:
        r = conn.execute("SELECT trans_type, amount, account_bank, party_code, reversal_of, reversal_reason "
                         "FROM cash_transactions WHERE trans_id=?", (rid,)).fetchone()
        info, info_r = F.voucher_link_info(conn, v), F.voucher_link_info(conn, rid)
        orig_amt = conn.execute("SELECT amount FROM cash_transactions WHERE trans_id=?", (v,)).fetchone()[0]
        logged = conn.execute("SELECT old_values, new_values FROM audit_log WHERE action=? AND doc_ref=?",
                              (F.ACT_REVERSAL, str(v))).fetchall()
    assert r == ("صرف", 345, bank(F), w["cust"][0], v, "شيك مرتد من البنك")
    assert info["reversed_by"] == rid and info_r["reversal_of"] == v        # ربط ثنائي الاتجاه
    assert orig_amt == 345                                                   # الأصل لم يُحذف ولم يتغير مبلغه
    assert invoice(F, "sales", w["sid"])[1:] == (0, "مفتوحة")                 # السداد المعكوس لا يسدد الفاتورة
    assert len(logged) == 1 and '"trans_id": %d' % v in logged[0][0] and "شيك مرتد" in logged[0][1]
    a, b = invariant(F, w["cust"][0])
    assert a["bal"] == 345.0
    assert [p["kind"] for p in b["off"]["pairs"]] == ["voucher_rev"]
    assert any(k and k[0] == "sales" for k in b["keys"])                    # الفاتورة المفتوحة تبقى ظاهرة
    ok_books(F)


def test_double_reversal_and_pair_edits_are_blocked(w):
    F = w["F"]
    v = F.save_voucher("قبض", D_PAY, bank(F), F.CAT_PARTNER, w["cust"], 100, None, "")
    rid = F.reverse_voucher(v, D_REV, "خطأ في التسجيل")
    with pytest.raises(E.UserError, match="من قبل"):
        F.reverse_voucher(v, D_REV, "مرة ثانية")
    with pytest.raises(E.UserError, match="لا يُعكس القيد العكسي"):
        F.reverse_voucher(rid, D_REV, "عكس العكس")
    with pytest.raises(E.UserError, match="معكوس"):
        F.delete_voucher(v)
    with pytest.raises(E.UserError, match="معكوس"):
        F.edit_voucher(v, "قبض", D_PAY, bank(F), F.CAT_PARTNER, w["cust"], 150)
    with pytest.raises(E.UserError, match="سند عكسي"):
        F.edit_voucher(rid, "صرف", D_REV, bank(F), F.CAT_PARTNER, w["cust"], 50)
    with F.db() as conn, pytest.raises(Exception):   # حماية القاعدة نفسها: فهرس فريد على reversal_of
        conn.execute("INSERT INTO cash_transactions (trans_type, trans_date, account_bank, category, party_code, "
                     "party_name, amount, reversal_of) VALUES ('صرف',?,?,?,?,?,100,?)",
                     (D_REV, bank(F), F.CAT_PARTNER, w["cust"][0], w["cust"][1], v))
    F.delete_voucher(rid)            # إلغاء العكس = حذف السند العكسي (مُدقَّق)، ثم يُسمح بعكس جديد
    F.reverse_voucher(v, D_REV, "عكس صحيح")
    ok_books(F)


def test_reversal_validation(w):
    F = w["F"]
    v = F.save_voucher("قبض", D_PAY, bank(F), F.CAT_PARTNER, w["cust"], 100, None, "")
    with pytest.raises(E.UserError, match="سبب"):
        F.reverse_voucher(v, D_REV, "  ")
    with pytest.raises(E.UserError, match="قبل تاريخ السند"):
        F.reverse_voucher(v, "2026-01-01", "تاريخ قديم")
    with pytest.raises(E.UserError, match="مستقبلي"):
        F.reverse_voucher(v, "2099-01-01", "تاريخ مستقبلي")
    with pytest.raises(E.UserError, match="غير موجود"):
        F.reverse_voucher(999999, D_REV, "غير موجود")


def test_reversal_of_dual_party_receipt_stays_on_customer_side(w):
    """كيان مزدوج (عميل ومورد بنفس الاسم): عكس قبض العميل يبقى على ذمم العملاء لا الموردين."""
    F = w["F"]
    F.save_partner_record("supplier", None, w["cust"][1])
    v = F.save_voucher("قبض", D_PAY, bank(F), F.CAT_PARTNER, w["cust"], 345, ("sales", w["sid"]), "")
    F.reverse_voucher(v, D_REV, "شيك مرتد")
    cust_only = stmt(F, w["cust"][0], False, scope="customer")
    assert cust_only["bal"] == 345.0 and sum(1 for k in cust_only["keys"] if k and k[0] == "cash") == 2
    ok_books(F)


# ------------------------------------------------------------ مصروف: عكس + إعادة تبويب مربوطة
def test_expense_reversal_nets_opex_and_ledger(w):
    F = w["F"]
    (acc, name), _ = opex_account(F)
    v = F.save_voucher("صرف", D_PAY, bank(F), F.CAT_EXPENSE, (acc, name), 500, None, "")
    before = F.income_figures("2026-01-01", "2026-12-31")["opex"]
    F.reverse_voucher(v, D_REV, "استرداد المصروف")
    assert round(F.income_figures("2026-01-01", "2026-12-31")["opex"], 2) == round(before - 500, 2)
    s_off = F.account_statement(acc, "2026-01-01", "2026-12-31")
    s_on = F.account_statement(acc, "2026-01-01", "2026-12-31", hide_offsets=True)
    assert round(s_on["closing"], 2) == round(s_off["closing"], 2) == 0.0
    assert s_on["offsets"]["count"] == 1 and not s_on["rows"]
    ok_books(F)


def test_payment_with_tied_reclass_journal_is_an_offset_pair(w):
    F = w["F"]
    (acc, name), (acc2, name2) = opex_account(F)
    v = F.save_voucher("صرف", D_PAY, bank(F), F.CAT_EXPENSE, (acc, name), 500, None, "")
    with pytest.raises(E.UserError, match="بالضبط"):
        F.save_gl_journal(D_REV, "إعادة تبويب", "", "مبلغ خاطئ",
                          [(acc2, name2, 400, 0, ""), (acc, name, 0, 400, "")], voucher_ref=v)
    eid, _ = F.save_gl_journal(D_REV, "إعادة تبويب", f"سند {v}", "المصروف يخص حساباً آخر",
                               [(acc2, name2, 500, 0, ""), (acc, name, 0, 500, "")], voucher_ref=v)
    with pytest.raises(E.UserError, match="مربوط بالفعل"):
        F.save_gl_journal(D_REV, "إعادة تبويب", "", "ربط ثان",
                          [(acc2, name2, 500, 0, ""), (acc, name, 0, 500, "")], voucher_ref=v)
    with pytest.raises(E.UserError, match="قيد التسوية"):
        F.reverse_voucher(v, D_REV, "بعد التسوية")
    with F.db() as conn:
        assert F.voucher_link_info(conn, v)["journal"] == eid
    for fn in (F.account_statement, F.gl_account_statement):
        off, on = fn(acc, "2026-01-01", "2026-12-31"), fn(acc, "2026-01-01", "2026-12-31", hide_offsets=True)
        assert round(off["closing"], 2) == round(on["closing"], 2) == 0.0
        assert on["offsets"]["count"] == 1 and on["offsets"]["pairs"][0]["kind"] == "voucher_journal"
        assert not on["rows"]
        moved = fn(acc2, "2026-01-01", "2026-12-31", hide_offsets=True)   # الطرف الآخر لإعادة التبويب يبقى ظاهراً
        assert moved["offsets"]["count"] == 0 and round(moved["closing"], 2) == 500.0
    ok_books(F)


def test_journal_and_its_reversal_hidden_per_account(w):
    F = w["F"]
    (acc, name), (acc2, name2) = opex_account(F)
    eid, _ = F.save_gl_journal("2026-03-01", "تسوية", "", "قيد للتجربة", [(acc, name, 200, 0, ""), (acc2, name2, 0, 200, "")])
    F.reverse_journal(eid, "2026-03-05")
    s = F.account_statement(acc, "2026-01-01", "2026-12-31", hide_offsets=True)
    assert s["offsets"]["count"] == 1 and not s["rows"] and round(s["closing"], 2) == 0.0


# ------------------------------------------------------------ الكشف الموحد: داخل كل كود فقط
def test_consolidated_statement_never_matches_across_codes(w):
    F = w["F"]
    supp = F.save_partner_record("supplier", None, w["cust"][1])   # نفس الاسم ← كيان مزدوج مربوط
    assert supp in F.linked_partner_codes(w["cust"][0])
    b = bank(F)
    F.save_voucher("قبض", D_PAY, b, F.CAT_PARTNER, w["cust"], 100, None, "")            # من العميل
    F.save_voucher("صرف", D_PAY, b, F.CAT_PARTNER, (supp, w["cust"][1]), 100, None, "")  # للمورد: كود آخر
    a, h = invariant(F, w["cust"][0])
    assert h["off"]["count"] == 0, "لا مطابقة بين كود العميل وكود المورد"
    F.save_voucher("صرف", D_REV, b, F.CAT_PARTNER, w["cust"], 100, None, "رد المبلغ للعميل")   # نفس الكود
    a, h = invariant(F, w["cust"][0])
    assert [p["kind"] for p in h["off"]["pairs"]] == ["voucher_match"]
    hidden = {k for p in h["off"]["pairs"] for k in p["keys"]}
    with F.db() as conn:
        codes = {conn.execute("SELECT party_code FROM cash_transactions WHERE trans_id=?", (k[1],)).fetchone()[0]
                 for k in hidden}
    assert codes == {w["cust"][0]}
    ok_books(F)


def test_ambiguous_equal_amounts_stay_visible(w):
    F = w["F"]
    b = bank(F)
    F.save_voucher("قبض", D_PAY, b, F.CAT_PARTNER, w["cust"], 100, None, "")
    F.save_voucher("قبض", "2026-01-13", b, F.CAT_PARTNER, w["cust"], 100, None, "")
    F.save_voucher("صرف", D_REV, b, F.CAT_PARTNER, w["cust"], 100, None, "")
    a, h = invariant(F, w["cust"][0])
    assert h["off"]["count"] == 0 and len(h["rows"]) == len(a["rows"])


def test_pair_spanning_period_start_is_not_hidden(w):
    F = w["F"]
    v = F.save_voucher("قبض", D_PAY, bank(F), F.CAT_PARTNER, w["cust"], 100, None, "")
    F.reverse_voucher(v, D_REV, "عكس في فترة لاحقة")
    a, h = invariant(F, w["cust"][0], d_from="2026-02-01", d_to="2026-12-31")
    assert h["off"]["count"] == 0
    assert any(r[2] == "رصيد سابق" for r in h["rows"])
    a, h = invariant(F, w["cust"][0], d_from="2026-01-01", d_to="2026-12-31")
    assert h["off"]["count"] == 1


def test_statement_pdf_with_hidden_offsets(w, tmp_path):
    F = w["F"]
    v = F.save_voucher("قبض", D_PAY, bank(F), F.CAT_PARTNER, w["cust"], 100, None, "")
    F.reverse_voucher(v, D_REV, "شيك مرتد")
    p = tmp_path / "s.pdf"
    F.build_statement_pdf(str(p), w["cust"][0], "both", None, None, True)
    assert p.stat().st_size > 1000
    st = F.statement_statuses([("cash", v)])
    assert "معكوس" in st[0]
