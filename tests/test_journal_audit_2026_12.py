# -*- coding: utf-8 -*-
"""ديسمبر 2026: القيد اليدوي GL ↔ GL، عرض كل قيود اليوم (يدوي + آلي + ترحيل المستندات)، نافذة فحص سطر التدقيق،
نشاط كل المستخدمين في يوم (دخول/إنشاء/تعديل/حذف/تصدير)، وإزالة صفحة «الدفتر العام والقوائم المالية» المكررة."""
import os
import time
from datetime import date

import pytest

from conftest import ROOT, buy, sell

D = "2026-03-10"


def _leaf_pair(F):
    """حسابا مصروف فرعيان (خارج النقدية والعملاء والموردين) للقيد اليدوي."""
    accs = [c for c, _ in F.gl_manual_accounts() if c.startswith("4")]
    assert len(accs) >= 2
    with F.db() as conn:
        names = dict(conn.execute("SELECT account_code, account_name FROM chart_of_accounts").fetchall())
    return [(c, names[c]) for c in accs[:2]]


# ---------------------------------------------------------------- القيد اليدوي GL ↔ GL
def test_gl_manual_entry_saves_balanced_reclass(erp):
    F = erp
    (a, an), (b, bn) = _leaf_pair(F)
    eid, total = F.save_gl_journal(D, "إعادة تبويب (Reclass)", "MEMO-7", "إعادة تبويب إيجار",
                                   [(a, an, 250.0, 0.0, ""), (b, bn, 0.0, 250.0, "")])
    assert total == 250.0
    with F.db() as conn:
        desc, src = conn.execute("SELECT description, source_type FROM journal_entries WHERE entry_id=?", (eid,)).fetchone()
        dr, cr = conn.execute("SELECT SUM(debit), SUM(credit) FROM journal_lines WHERE entry_id=?", (eid,)).fetchone()
    assert src is None and dr == cr == 250.0
    assert desc == "إعادة تبويب (Reclass) | مرجع: MEMO-7 | إعادة تبويب إيجار"


def test_gl_manual_entry_rejects_subledger_and_bad_entries(erp):
    F = erp
    (a, an), (b, bn) = _leaf_pair(F)
    with F.db() as conn:
        A = F.gl_accounts(conn)
        cash = conn.execute("SELECT account_code, account_name FROM chart_of_accounts WHERE account_code LIKE '111%' "
                            "AND COALESCE(is_group,0)=0 LIMIT 1").fetchone()
    blocked = [cash[0], A["gl_acc_ar"], A["gl_acc_ap"]]
    allowed = {c for c, _ in F.gl_manual_accounts()}
    assert not (set(blocked) & allowed)
    for code in blocked:
        with pytest.raises(F.UserError):
            F.save_gl_journal(D, "تسوية", "", "x", [(code, "x", 10.0, 0.0, ""), (b, bn, 0.0, 10.0, "")])
    with pytest.raises(F.UserError):   # غير متوازن
        F.save_gl_journal(D, "تسوية", "", "x", [(a, an, 10.0, 0.0, ""), (b, bn, 0.0, 9.0, "")])
    with pytest.raises(F.UserError):   # بلا شرح
        F.save_gl_journal(D, "تسوية", "", " ", [(a, an, 10.0, 0.0, ""), (b, bn, 0.0, 10.0, "")])
    with pytest.raises(F.UserError):   # نفس الحساب في الطرفين
        F.save_gl_journal(D, "تسوية", "", "x", [(a, an, 10.0, 0.0, ""), (a, an, 0.0, 10.0, "")])
    with F.db() as conn:
        n = conn.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0]
    assert n == 0


def test_gl_manual_entry_closed_day_and_permission(erp):
    F = erp
    (a, an), (b, bn) = _leaf_pair(F)
    with F.db() as conn:
        conn.execute("INSERT INTO daily_closures (closure_date) VALUES (?)", (D,))
    lines = [(a, an, 5.0, 0.0, ""), (b, bn, 0.0, 5.0, "")]
    clerk = dict(user_id=99, username="clerk.j", full_name="c", is_admin=False, perms={"journal"})
    F.set_current_user("clerk.j", "web", clerk)
    try:
        with pytest.raises(F.UserError):
            F.save_gl_journal(D, "تسوية", "", "x", lines)
        F.save_gl_journal("2026-03-11", "تسوية", "", "x", lines)   # يوم مفتوح: مسموح
        F.set_current_user("clerk.k", "web", dict(clerk, username="clerk.k", perms=set()))
        with pytest.raises(F.UserError):
            F.save_gl_journal("2026-03-11", "تسوية", "", "x", lines)
    finally:
        F.set_current_user("tester", "test")


# ---------------------------------------------------------------- كل قيود اليوم
def test_day_book_shows_all_entry_types_for_one_day(world):
    F, cust, supp = world["F"], world["cust"], world["supp"]
    buy(F, supp, "ELH-T1", 20, 10, d=D)
    sell(F, cust, "ELH-T1", 5, 20, d=D)
    (a, an), (b, bn) = _leaf_pair(F)
    F.save_gl_journal(D, "تسوية", "", "تسوية يوم", [(a, an, 7.0, 0.0, ""), (b, bn, 0.0, 7.0, "")])
    F.save_gl_journal("2026-03-11", "تسوية", "", "يوم آخر", [(a, an, 3.0, 0.0, ""), (b, bn, 0.0, 3.0, "")])
    rows = F.journal_day_book(D, D)
    assert {r["date"] for r in rows} == {D}
    sources = {r["source"] for r in rows}
    assert "قيد يومية يدوي" in sources
    assert {"فاتورة مبيعات", "فاتورة مشتريات", "إذن تسليم", "إذن استلام"} <= sources   # ليس الإشعارات فقط
    assert {r["nature"] for r in F.journal_day_book(D, D, "auto")} == {"آلي"}
    assert {r["nature"] for r in F.journal_day_book(D, D, "manual")} == {"يدوي"}
    # الحد الأعلى شامل لكامل اليوم (حتى لو خُزّن التاريخ بوقت)
    with F.db() as conn:
        conn.execute("UPDATE journal_entries SET entry_date=? WHERE description LIKE '%يوم آخر'", ("2026-03-11 18:30:00",))
    assert any("يوم آخر" in r["desc"] for r in F.journal_day_book("2026-03-11", "2026-03-11"))
    assert not any("يوم آخر" in r["desc"] for r in F.journal_day_book(D, D))
    gl = next(r for r in rows if r["kind"] == "gl")
    lines = F.gl_entry_lines(gl["id"])
    assert round(sum(x[2] for x in lines), 2) == round(sum(x[3] for x in lines), 2) == gl["total"]


# ---------------------------------------------------------------- سجل التدقيق: الدخول، التفاصيل، نشاط اليوم
def test_login_attempts_are_audited(erp):
    F = erp
    F.authenticate(F.main_admin_user(), os.environ["ELHAGRY_ADMIN_PASSWORD"], "web")
    with pytest.raises(F.UserError):
        F.authenticate(F.main_admin_user(), "wrong-password", "web")
    with pytest.raises(F.UserError):
        F.authenticate("nobody.here", "whatever", "web")
    rows = F.list_audit_log(limit=10)
    acts = [(r[4], r[2], r[3]) for r in rows[:3]]
    assert acts[0] == (F.ACT_LOGIN_FAIL, "(اسم غير مسجل)", "web")
    assert acts[1] == (F.ACT_LOGIN_FAIL, F.main_admin_user(), "web")
    assert acts[2] == (F.ACT_LOGIN, F.main_admin_user(), "web")
    assert "nobody.here" not in str(rows[0])   # الاسم غير المسجل لا يُحفظ نصه
    assert F.verify_audit_chain()[0]


def test_audit_entry_detail_before_after_and_explain(world):
    F, cust = world["F"], world["cust"]
    F.save_partner_record("customer", cust[0], "اسم جديد للعميل")
    lid = next(r[0] for r in F.list_audit_log() if r[4] == F.ACT_UPDATE and r[6] == cust[0])
    d = F.audit_entry_detail(lid)
    ch = [f for f in d["fields"] if f["changed"]]
    assert ch and ch[0]["key"] == "name" and ch[0]["label"] == "الاسم"
    assert ch[0]["before"] == "عميل الاختبار" and ch[0]["after"] == "اسم جديد للعميل"
    assert d["fields"][0]["changed"]   # المتغير أولاً
    assert "عدّل" in d["explain"] and "«الاسم» من عميل الاختبار إلى اسم جديد للعميل" in d["explain"]
    assert F.audit_entry_detail(10 ** 9) is None


def test_daily_activity_all_users(world):
    F, cust, supp = world["F"], world["cust"], world["supp"]
    today = date.today().isoformat()
    F.authenticate(F.main_admin_user(), os.environ["ELHAGRY_ADMIN_PASSWORD"], "web")
    buy(F, supp, "ELH-T1", 5, 10, d=D)
    F.set_current_user("u.sales", "web")
    sell(F, cust, "ELH-T1", 1, 20, d=D)
    F.set_current_user("u.acc", "web")
    F.save_partner_record("customer", cust[0], "تعديل من المحاسب")
    F.record_export("report.xlsx", "تقرير")
    F.set_current_user("tester", "test")
    rows = F.daily_activity(today)
    acts = {(r["user"], r["action"]) for r in rows}
    assert (F.main_admin_user(), F.ACT_LOGIN) in acts
    assert ("u.sales", F.ACT_CREATE) in acts   # إنشاء الفاتورة (من created_by / created_at)
    assert ("u.acc", F.ACT_UPDATE) in acts and ("u.acc", F.ACT_EXPORT) in acts
    assert all(r["at"][:10] == today for r in rows)
    only = F.daily_activity(today, "u.acc")
    assert only and {r["user"] for r in only} == {"u.acc"}
    assert F.daily_activity("2001-01-01") == []
    summ = {s[0]: s for s in F.activity_summary(rows)}
    assert summ["u.acc"][3] >= 1 and summ["u.acc"][5] == 1
    new = next(r for r in rows if r["action"] == F.ACT_CREATE and r["user"] == "u.sales" and r["doc_type"] == "فاتورة مبيعات")
    d = F.creation_detail(new["step"]["tbl"], new["step"]["row"])
    assert d["action"] == F.ACT_CREATE and d["user"] == "u.sales" and d["at"][:10] == today
    assert any(f["key"] == "total_amount" for f in d["fields"])


# ---------------------------------------------------------------- الواجهة
st_testing = pytest.importorskip("streamlit.testing.v1")
APP = os.path.join(ROOT, "streamlit_app.py")


def _at(F, page, **state):
    at = st_testing.AppTest.from_file(APP, default_timeout=120)
    at.session_state["user"] = F.authenticate(F.main_admin_user(), os.environ["ELHAGRY_ADMIN_PASSWORD"])
    at.session_state["last_seen"] = time.time()
    at.session_state["nav"] = page
    for k, v in state.items():
        at.session_state[k] = v
    at.run()
    _ok(at)
    return at


def _ok(at):
    assert not at.exception, [e.message for e in at.exception]
    assert not [e.value for e in at.error], [e.value for e in at.error]


def test_ledger_module_removed_and_alias_to_ifrs(erp):
    F = erp
    src = open(APP, encoding="utf-8").read()
    assert "def page_ledger" not in src and '("ledger", "📚' not in src
    at = _at(F, "ledger")   # جلسة قديمة على الصفحة المحذوفة ← القوائم المالية IFRS
    assert at.session_state["nav"] == "ifrs"
    labels = [b.label for b in at.sidebar.button]
    assert not any("الدفتر العام والقوائم المالية" in x for x in labels)
    assert any("القوائم المالية (IFRS)" in x for x in labels)


def test_ifrs_page_hosts_gl_status_panel(erp):
    F = erp
    at = _at(F, "ifrs", ifrs_gl_panel=True)
    assert any("متوازن" in m.value for m in at.metric)


def test_journal_page_views_and_audit_shortcut(world):
    F, cust, supp = world["F"], world["cust"], world["supp"]
    buy(F, supp, "ELH-T1", 20, 10, d=D)
    at = _at(F, "journal", jv_one_day=True, jv_day=date.fromisoformat(D))
    assert any(m.label == "آلي" and m.value != "0" for m in at.metric)
    at = _at(F, "journal", jv_view="new")
    assert any("حفظ وترحيل القيد" in (b.label or "") for b in at.button)
    at = _at(F, "journal", jv_one_day=True, jv_day=date.fromisoformat(D))
    next(b for b in at.button if "نشاط كل المستخدمين" in (b.label or "")).click().run()
    _ok(at)
    assert at.session_state["nav"] == "audit" and at.session_state["au_view"] == "day"
    assert at.session_state["au_day"] == date.fromisoformat(D)


def test_audit_views_and_inspection_dialog(world):
    F, cust = world["F"], world["cust"]
    F.save_partner_record("customer", cust[0], "اسم آخر")
    lid = next(r[0] for r in F.list_audit_log() if r[4] == F.ACT_UPDATE)
    at = _at(F, "audit")
    at = _at(F, "audit", au_view="day")
    assert any("المستخدمون النشطون" in m.label for m in at.metric)
    at = _at(F, "audit", fz_chain={"stack": [{"t": "audit", "id": lid}], "open": True, "inputs": {}, "seq": 1})
    md = " ".join(m.value for m in at.markdown)
    assert "ما الذي تغيّر" in md and "اسم آخر" in md and "قبل" in md and "بعد" in md


def test_report_total_pinned_below_grid_not_sortable(world):
    """«الإجمالي» لا يكون صفاً في الشبكة (الترتيب/التصفية لا يرفعه لأعلى) ويظهر مثبتاً أسفل الجدول — حركة المخزون."""
    F, cust, supp = world["F"], world["cust"], world["supp"]
    buy(F, supp, "ELH-T1", 20, 10, d=D)
    buy(F, supp, "ELH-T2", 7, 10, d=D)
    sell(F, cust, "ELH-T1", 5, 20, d=D)
    at = _at(F, "reports", rep_section="🏭 المخزون والحركة", rep_group="🏭 المخزون", rep_key="move")
    grid = next(d.value for d in at.dataframe if "الصنف" in d.value.columns)
    assert len(grid) == 2 and not grid.astype(str).isin(["الإجمالي"]).any().any()
    foot = next(m.value for m in at.markdown if 'class="fz-total"' in m.value)
    assert "الإجمالي" in foot and "27.000" in foot and "5.000" in foot   # مشتريات 27 ومبيعات 5
    assert foot.index("الإجمالي") < foot.index("27.000")
