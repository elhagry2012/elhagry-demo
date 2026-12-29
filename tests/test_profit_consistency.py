# -*- coding: utf-8 -*-
"""صافي الربح في لوحة المؤشرات = صافي الربح في قائمة الدخل IFRS (الدفتر العام) لنفس الفترة، بنداً بنداً.

السببان الجذريان للاختلاف (ديسمبر 2026):
1. الفترة: اللوحة كانت تراكمية «من بداية العمل» بلا اختيار، والقوائم المالية IFRS تفتح على «أول السنة ← اليوم».
2. القيود اليدوية على حسابات يحسبها النظام آلياً (تكلفة المبيعات 4111، مردودات المشتريات 412، الإهلاك 42) كانت مستبعدة
   من أرقام اللوحة (journal_pl) بينما يحتسبها الدفتر العام؛ والقيود على حسابات الإيرادات 31 كانت «إيرادات أخرى» لا إيرادات.
"""
import os
import time
from datetime import date

import pytest

from conftest import ROOT, buy, sell

Y = date.today().year
D1, D2 = f"{Y}-03-01", f"{Y}-03-20"
PRIOR = f"{Y - 1}-11-15"


def _names(F):
    with F.db() as conn:
        return dict(conn.execute("SELECT account_code, account_name FROM chart_of_accounts").fetchall())


def _leaf(F, prefix):
    with F.db() as conn:
        return conn.execute("SELECT account_code FROM chart_of_accounts WHERE account_code LIKE ? AND COALESCE(is_group,0)=0 "
                            "ORDER BY account_code LIMIT 1", (prefix + "%",)).fetchone()[0]


def _je(F, d, dr, cr, amt, names):
    F.save_journal(d, f"اختبار {dr} → {cr}", [(dr, names[dr], amt, 0.0, ""), (cr, names[cr], 0.0, amt, "")])


def _assert_same(F, a, b):
    f = F.engine.income_figures(a, b)
    g = F.pl_totals(a, b)
    assert round(f["net_sales"], 2) == g["revenue"], "صافي المبيعات ≠ الإيرادات IFRS"
    assert round(f["cogs"], 2) == g["cost_of_sales"], "تكلفة المبيعات"
    assert round(f["gross"], 2) == g["gross"], "مجمل الربح"
    assert round(f["total_other"], 2) == g["other_income"], "إيرادات أخرى"
    assert round(f["opex"] + f["dep"], 2) == round(g["selling"] + g["admin"] + g["depreciation"] + g["other_expenses"]
                                                   + g["finance_costs"] + g["zakat"], 2), "إجمالي المصروفات"
    assert round(f["net_profit"], 2) == g["profit"], "صافي الربح"
    m = F.fetch_dashboard_metrics(a, b)
    assert round(m["profit"], 2) == g["profit"] and m["period"] == (a, b)
    return g


@pytest.fixture
def busy(world):
    """سنة فيها كل أنواع الحركات المؤثرة على الربح، وجزء في السنة السابقة (يظهر في التراكمي فقط)."""
    F, cust, supp = world["F"], world["cust"], world["supp"]
    names = _names(F)
    buy(F, supp, "ELH-T1", 100, 10, d=PRIOR)
    sell(F, cust, "ELH-T1", 10, 25, d=PRIOR)
    buy(F, supp, "ELH-T2", 50, 8, d=D1)
    inv, _, _ = sell(F, cust, "ELH-T1", 20, 30, d=D1)
    sell(F, cust, "ELH-T2", 5, 20, d=D2)
    F.save_voucher("صرف", D2, "صندوق نقدية الفرع الرئيسي", F.CAT_EXPENSE, (_leaf(F, "43"), names[_leaf(F, "43")]), 300.0)
    F.save_voucher("صرف", D2, "صندوق نقدية الفرع الرئيسي", F.CAT_EXPENSE, (None, "مواصلات ونقل"), 75.0)   # بلا حساب محدد
    adm, sel_, dep, cogs, rev = _leaf(F, "5"), _leaf(F, "43"), _leaf(F, "42"), "41110", _leaf(F, "311")
    _je(F, D2, adm, _leaf(F, "22"), 450.0, names)        # مصروف إداري بقيد (مستحق)
    _je(F, D2, dep, adm, 120.0, names)                   # إعادة تبويب إداري ← إهلاك (أثرها على الربح صفر)
    _je(F, D2, cogs, sel_, 80.0, names)                  # إعادة تبويب بيعي ← تكلفة مبيعات (أثرها صفر)
    _je(F, D2, _leaf(F, "22"), rev, 60.0, names)          # تسوية إيراد مبيعات على 31 (إيراد لا «إيرادات أخرى»)
    (a, an), (b, bn) = [(c, names[c]) for c in (adm, sel_)]
    F.save_gl_journal(D2, "إعادة تبويب (Reclass)", "R-1", "من إداري إلى بيعي", [(b, bn, 40.0, 0.0, ""), (a, an, 0.0, 40.0, "")])
    _je(F, PRIOR, adm, _leaf(F, "22"), 1000.0, names)    # مصروف السنة السابقة
    return F


def test_dashboard_equals_ifrs_ytd_and_cumulative(busy):
    F = busy
    today = date.today().isoformat()
    ytd = _assert_same(F, f"{Y}-01-01", today)
    cum = _assert_same(F, F.DASH_FROM, today)
    assert cum["profit"] != ytd["profit"]   # الفرق الظاهر للمستخدم = نتيجة السنوات السابقة فقط
    prior = _assert_same(F, F.DASH_FROM, f"{Y - 1}-12-31")
    assert round(cum["profit"] - ytd["profit"], 2) == prior["profit"]
    _assert_same(F, D1, D2)


def test_reclass_entries_do_not_change_profit(busy):
    """إعادة التبويب بين حسابات المصروفات (ومنها حسابات يحسبها النظام) أثرها صفر على صافي الربح في الشاشتين."""
    F = busy
    before = F.pl_totals(f"{Y}-01-01", f"{Y}-12-31")["profit"]
    names = _names(F)
    _je(F, D2, "41110", _leaf(F, "5"), 33.0, names)
    _je(F, D2, _leaf(F, "42"), _leaf(F, "43"), 17.0, names)
    g = _assert_same(F, f"{Y}-01-01", f"{Y}-12-31")
    assert g["profit"] == before


def test_monthly_pnl_total_matches_ifrs(busy):
    F = busy
    rep = F.run_report("pnl", dict(d_from=f"{Y}-01-01", d_to=f"{Y}-12-31"))   # قائمة الدخل الشهرية
    profit_col = [h for h, _ in rep.columns].index("صافي الربح")
    assert round(rep.total[profit_col], 2) == F.pl_totals(f"{Y}-01-01", f"{Y}-12-31")["profit"]


# ---------------------------------------------------------------- الواجهة
st_testing = pytest.importorskip("streamlit.testing.v1")
APP = os.path.join(ROOT, "streamlit_app.py")


def _at(F, **state):
    at = st_testing.AppTest.from_file(APP, default_timeout=120)
    at.session_state["user"] = F.authenticate(F.main_admin_user(), os.environ["ELHAGRY_ADMIN_PASSWORD"])
    at.session_state["last_seen"] = time.time()
    at.session_state["nav"] = "dashboard"
    for k, v in state.items():
        at.session_state[k] = v
    at.run()
    assert not at.exception, [e.message for e in at.exception]
    assert not [e.value for e in at.error], [e.value for e in at.error]
    return at


def _card(at, label):
    return float(next(m.value for m in at.metric if m.label == label).replace(",", ""))


def test_dashboard_default_period_matches_ifrs_page(busy):
    F = busy
    today = date.today().isoformat()
    at = _at(F)
    assert at.session_state["dash_period"] == "ytd"
    g = F.pl_totals(f"{Y}-01-01", today)
    assert _card(at, "صافي الربح") == g["profit"]
    assert any("مطابق لصافي الربح في قائمة الدخل IFRS" in c.value for c in at.caption)
    at = _at(F, dash_period="all")
    assert _card(at, "صافي الربح") == F.pl_totals(F.DASH_FROM, today)["profit"]
    assert any("مطابق لصافي الربح في قائمة الدخل IFRS" in c.value for c in at.caption)
