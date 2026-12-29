# -*- coding: utf-8 -*-
"""رفع شيت شجرة حسابات جديد: إضافة/تحديث برقم الحساب بلا حذف ولا تكرار، والمعاينة لا تكتب، وحماية الحركات القائمة."""
import io
import os

import openpyxl
import pytest

from conftest import ROOT, buy, sell

HEAD = ["Account", "Name", "VAT Code", "Auto", "Type"]


def book(*rows, head=HEAD, title=True):
    wb = openpyxl.Workbook()
    ws = wb.active
    if title:
        ws.append(["Chart of Accounts"])
    ws.append(head)
    for r in rows:
        ws.append(list(r))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def leaf(code, name, typ="Liability"):
    return (code, name, None, None, typ, None)


def group(code, name, typ="Liability"):
    return (code, name, None, None, 1, typ)


def chart(F):
    with F.db() as conn:
        return {r[0]: tuple(r[1:]) for r in conn.execute(
            "SELECT account_code, account_name, account_type, parent_code, COALESCE(is_group,0) FROM chart_of_accounts")}


def cash(F):
    with F.db() as conn:
        return F.cash_balances(conn)


def run(F, data):
    return F.apply_coa_upload(data, F.preview_coa_upload(data)["token"], "new.xlsx")


def test_partial_sheet_adds_and_updates_without_deleting(erp):
    F, before = erp, chart(erp)
    data = book(leaf(21101, "راس مال الشريك الأول"), leaf(21102, "راس مال الشريك الثاني"), leaf("21220", "جاري الشريك الثاني"))
    plan = F.preview_coa_upload(data)
    assert chart(F) == before and F.coa_import_history() == []          # المعاينة لا تكتب
    assert (plan["stats"]["added"], plan["stats"]["updated"], plan["stats"]["errors"]) == (2, 1, 0)
    F.apply_coa_upload(data, plan["token"], "C:/x/new.xlsx")
    after = chart(F)
    assert after["21102"] == ("راس مال الشريك الثاني", F.TYPE_EQUITY, "21100", 0)
    assert after["21220"][2] == "21200"
    assert after["21101"] == ("راس مال الشريك الأول",) + before["21101"][1:]      # الأب لم يُفقد رغم أن الشيت جزئي
    assert {k: v for k, v in after.items() if k not in ("21101", "21102", "21220")} == \
           {k: v for k, v in before.items() if k != "21101"}
    h = F.coa_import_history()
    assert len(h) == 1 and h[0]["file"] == "new.xlsx" and h[0]["user"] == "tester" and h[0]["added"] == 2
    again = F.preview_coa_upload(data)["stats"]                         # رفع نفس الملف: لا تكرار
    assert (again["added"], again["updated"], again["unchanged"]) == (0, 0, 3)
    with pytest.raises(F.UserError):
        run(F, data)
    F.init_db()
    assert chart(F) == after                                            # إعادة التشغيل لا تغيّر شيئاً


def test_original_file_and_template_are_noop(erp, tmp_path):
    F = erp
    with open(os.path.join(ROOT, "charts of account.xlsx"), "rb") as f:
        s = F.preview_coa_upload(f.read())["stats"]
    assert (s["added"], s["updated"], s["errors"], s["duplicates"]) == (0, 0, 0, 0) and s["unchanged"] == 277
    path = str(tmp_path / "t.xlsx")
    F.write_coa_template(path)
    ws = openpyxl.load_workbook(path).active
    assert [c.value for c in ws[2]][:5] == HEAD
    with open(path, "rb") as f:
        s = F.preview_coa_upload(f.read())["stats"]
    assert (s["added"], s["updated"], s["errors"], s["unchanged"]) == (0, 0, 0, 2)


def test_original_import_result_is_unchanged(erp):
    before = chart(erp)
    assert erp.import_chart_of_accounts() == 277
    assert chart(erp) == before


def test_errors_and_duplicates_are_reported_and_skipped(erp):
    F = erp
    data = book(leaf(21102, "أ"), leaf(21102, "أ"), leaf(21103, "ب"), leaf(21103, "ج"), leaf("ABC", "د"), leaf(21104, None),
                leaf(None, "هـ"), (None,) * 6, leaf("٢١١٠٥", "أرقام عربية"))
    plan = F.preview_coa_upload(data)
    assert plan["stats"] == dict(added=2, updated=0, unchanged=0, errors=3, duplicates=3)
    assert [i["line"] for i in plan["issues"]] == [4, 5, 6, 7, 8, 9]     # أرقام السطور كما في Excel
    run(F, data)
    c = chart(F)
    assert "21102" in c and "21105" in c and "21103" not in c and "21104" not in c


def test_new_group_with_children(erp):
    F = erp
    run(F, book(group(21150, "شركاء جدد"), leaf(21151, "شريك س")))
    c = chart(F)
    assert c["21150"][2:] == ("21100", 1) and c["21151"][2] == "21150"
    assert "21151" in [r[0] for r in F.account_tree_rows()]


def test_manual_sub_account_keeps_parent(erp):
    F = erp
    sub = F.create_sub_account("21210", "أرباح سنة سابقة")
    run(F, book(leaf(sub, "أرباح 2025"), leaf(21210, "ارباح مرحلة")))    # الشيت يعتبر 21210 فرعياً وتحته حساب
    c = chart(F)
    assert c[sub][0] == "أرباح 2025" and c[sub][2] == "21210" and c["21210"][3] == 1


def test_circular_numbering_is_rejected(erp):
    F = erp
    n = len(F.account_tree_rows())
    plan = F.preview_coa_upload(book(group("211", "متعارض"), group(21100, "راس المال")))
    assert plan["stats"]["errors"] == 1 and plan["stats"]["added"] == 0
    assert len(F.account_tree_rows()) == n


def test_accounts_with_movements_are_protected(world):
    F = world["F"]
    buy(F, world["supp"], "ELH-T1", 20, 10)
    sell(F, world["cust"], "ELH-T1", 5, 20)
    F.save_voucher("صرف", "2026-01-15", "بنك 1", F.CAT_EXPENSE, ("52014", chart(F)["52014"][0]), 100.0)
    before, bal, tb = chart(F), cash(F), F.run_report("gl_tb", {}).rows
    data = book(leaf(11121, "بنك 1 - اسم جديد", "Asset"), group(52014, before["52014"][0], "Expense"),
                leaf(11129, "بنك 1", "Asset"), leaf(21102, "شريك جديد"))
    plan = F.preview_coa_upload(data)
    assert plan["stats"]["added"] == 1 and plan["stats"]["updated"] == 0
    assert plan["stats"]["duplicates"] == 1 and len(plan["notes"]) == 2
    run(F, data)
    assert {k: v for k, v in chart(F).items() if k != "21102"} == before
    assert cash(F) == bal and F.run_report("gl_tb", {}).rows == tb


def test_stale_preview_is_refused(erp):
    F = erp
    data = book(leaf(21102, "شريك"))
    token = F.preview_coa_upload(data)["token"]
    F.create_sub_account("21100", "أضيف من مستخدم آخر")                  # أخذ الكود 21102
    before = chart(F)
    with pytest.raises(F.UserError, match="بعد المعاينة"):
        F.apply_coa_upload(data, token)
    assert chart(F) == before and F.coa_import_history() == []


def test_xls_and_bad_files(erp):
    F = erp
    with open(os.path.join(ROOT, "tests", "fixtures", "coa_new.xls"), "rb") as f:
        run(F, f.read())
    assert chart(F)["21102"][0] == "رأس مال شريك XLS" and chart(F)["21220"][2] == "21200"
    assert F.preview_coa_upload(book(leaf(21109, "س"), title=False))["issues"] == []   # بدون سطر العنوان
    for bad in (b"", b"not excel", b"PK\x03\x04broken", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1broken", book(),
                book(leaf(1, "x"), head=["Name", "Account", "VAT Code", "Auto", "Type"])):
        with pytest.raises(F.UserError):
            F.preview_coa_upload(bad)


def test_permission_and_audit(erp):
    F, data = erp, book(leaf(21102, "شريك"))
    token = F.preview_coa_upload(data)["token"]
    F.save_user_account(None, "clerk.c", "موظف", "Clerk-1234", "Clerk-1234", False, True, ["coa"])
    F.set_current_user("clerk.c", "web", F.authenticate("clerk.c", "Clerk-1234"))
    for call in (lambda: F.preview_coa_upload(data), lambda: F.apply_coa_upload(data, token)):
        with pytest.raises(F.UserError, match="صلاحية"):
            call()
    F.set_current_user("tester", "test")
    F.apply_coa_upload(data, token, "a.xlsx")
    with F.db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE doc_type='استيراد شجرة الحسابات'").fetchone()[0] == 1
    assert F.verify_audit_chain()[0]


def test_web_upload_flow(erp):
    pytest.importorskip("streamlit")
    from test_web import _run
    F = erp
    user = F.authenticate(F.main_admin_user(), os.environ["ELHAGRY_ADMIN_PASSWORD"])
    at = _run(user, "coa")
    assert not at.exception and not at.error, [e.value for e in at.error]
    at.file_uploader(key="coa_up_0").set_value(("شجرة.xlsx", book(leaf(21102, "شريك الويب"), leaf("X", "خطأ")),
                                               "application/octet-stream")).run()
    assert not at.exception and "21102" not in chart(F)
    assert [m.value for m in at.metric][:5] == ["1", "0", "0", "1", "0"]
    at.button(key="coa_up_go").click().run()
    assert not at.exception and not at.error
    assert chart(F)["21102"][0] == "شريك الويب"
    assert any("تم تحديث شجرة الحسابات" in s.value for s in at.success)
    assert not [b for b in at.button if b.key == "coa_up_go"]            # خانة الرفع فُرغت
    assert any("21102" in d.value.astype(str).to_string() for d in at.dataframe)   # الشجرة أعيد تحميلها
