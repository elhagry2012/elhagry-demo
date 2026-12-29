# -*- coding: utf-8 -*-
"""
رفع شيت شجرة حسابات جديد (إضافة / تحديث) من ملف Excel يختاره المستخدم.

- نفس أعمدة ملف الدليل «charts of account.xlsx» وترتيبها (COA_COLUMNS + عمود بلا عنوان لنوع الحساب الرئيسي)، ونفس قارئ
  الصفوف والتصنيف المستخدم في الاستيراد الأصلي (engine.parse_chart_rows / classify_account / _parent_from_groups).
- المفتاح رقم الحساب: الجديد يُضاف، والموجود تُحدَّث بياناته المتغيرة فقط، وما ليس في الشيت لا يُلمس ولا يُحذف أبداً.
- الشيت قد يكون جزئياً: الحساب الرئيسي يُبحث عنه في الشيت وفي الشجرة المسجلة معاً، والحساب الموجود يبقى تحت أبيه الحالي.
- حماية الحركات والتقارير القائمة: حساب عليه حركات لا يتغير نوعه ولا يتحول لحساب رئيسي، وحسابات الخزينة والبنوك (مربوطة
  بالسندات بالاسم) لا يتغير اسمها. البيان المحمي يبقى كما هو مع ملاحظة في المعاينة، وبقية بيانات الصف تُحدَّث.
- المعاينة لا تكتب شيئاً. التنفيذ معاملة واحدة، ويُرفض لو تغيرت الشجرة بعد المعاينة (token).
- لا جداول جديدة: سجل الاستيراد في app_settings (COA_HISTORY_KEY) + سطر في سجل التدقيق.
"""
import hashlib
import io
import json
import os
import zipfile
from collections import defaultdict
from datetime import datetime

import pandas as pd

from . import engine as E
from . import safe_export
from .engine import UserError, db

COA_COLUMNS = ["Account", "Name", "VAT Code", "Auto", "Type"]   # نفس ملف الدليل؛ العمود السادس بلا عنوان
COA_TITLE = "Chart of Accounts"
COA_HISTORY_KEY = "coa_import_history"
COA_HISTORY_MAX = 20
MAX_BYTES = 10 * 1024 * 1024
MAX_UNZIPPED = 100 * 1024 * 1024
MAX_ROWS = 20000
HEADER_SEARCH_ROWS = 10
_XLSX_MAGIC, _XLS_MAGIC = b"PK\x03\x04", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_TYPE_EN = {E.TYPE_ASSET: "Asset", E.TYPE_LIAB: "Liability", E.TYPE_EQUITY: "Equity", E.TYPE_REV: "Income",
            E.TYPE_EXP: "Expense"}
FIELD_LABELS = {"name": "الاسم", "type": "النوع", "parent": "الحساب الرئيسي", "group": "المستوى"}


# ------------------------------------------------------------ القراءة
def read_excel_safely(data, sheet=None, **kw):
    """شيت خام (الشيت المسمى إن وُجد، وإلا الأول). نوع الملف من محتواه لا من امتداده، مع حد للحجم قبل فك الضغط."""
    if not data:
        raise UserError("الملف فارغ.")
    if len(data) > MAX_BYTES:
        raise UserError("حجم الملف أكبر من 10 ميجابايت.")
    if data.startswith(_XLSX_MAGIC):
        engine = "openpyxl"
    elif data.startswith(_XLS_MAGIC):
        engine = "xlrd"
    else:
        raise UserError("الملف ليس ملف Excel صالحاً (xlsx أو xls).")
    try:
        if engine == "openpyxl":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED:
                    raise UserError("محتوى الملف أكبر من المسموح.")
        with pd.ExcelFile(io.BytesIO(data), engine=engine) as xl:
            return xl.parse(sheet if sheet in xl.sheet_names else 0, header=None, dtype=object, **kw)
    except UserError:
        raise
    except Exception as e:  # noqa: BLE001 — ملف تالف أو محمي بكلمة مرور: لا نكشف التفاصيل التقنية
        E.log_error(e, "excel upload read")
        raise UserError("تعذرت قراءة ملف Excel (تالف أو محمي بكلمة مرور). احفظه من جديد ثم أعد الرفع.") from e


def read_coa_upload(data):
    """يرجع (الصفوف، المشاكل) من محتوى الملف بعد التحقق من أن الأعمدة هي نفس أعمدة الدليل بالترتيب."""
    raw = read_excel_safely(data)
    if len(raw) > MAX_ROWS:
        raise UserError(f"عدد الصفوف أكبر من {MAX_ROWS:,}.")
    for i in range(min(HEADER_SEARCH_ROWS, len(raw))):
        head = [E.clean_name(v) if pd.notna(v) else "" for v in raw.iloc[i]]
        if head[:len(COA_COLUMNS)] == COA_COLUMNS:
            break
    else:
        raise UserError("أعمدة الشيت الأول يجب أن تكون بنفس أسماء وترتيب ملف الدليل: " + " | ".join(COA_COLUMNS)
                        + " ثم عمود نوع الحساب الرئيسي (بلا عنوان).\nحمّل القالب وانسخ البيانات فيه.")
    df = raw.iloc[i + 1:].copy()
    df.columns = COA_COLUMNS + [f"Unnamed: {n}" for n in range(len(COA_COLUMNS), raw.shape[1])]
    rows, problems = E.parse_chart_rows(df, first_line=i + 2)
    if not rows and not problems:
        raise UserError("لا توجد حسابات في الملف.")
    return rows, problems


def _split_duplicates(rows):
    """تكرار رقم الحساب داخل الشيت: المتطابق يُحسب مرة واحدة، والمتعارض لا يُنفَّذ منه شيء (لا نخمّن أيها الصحيح)."""
    by_code = defaultdict(list)
    for r in rows:
        by_code[r["code"]].append(r)
    good, issues = [], []
    for code, group in by_code.items():
        same = len({(r["name"], r["hint"], r["group"]) for r in group}) == 1
        if same:
            good.append(group[0])
        for r in (group[1:] if same else group):
            msg = (f"مكرر (نفس بيانات السطر {group[0]['line']}): يُحسب مرة واحدة" if same else
                   "رقم الحساب مكرر ببيانات مختلفة في السطور " + "، ".join(str(x["line"]) for x in group)
                   + ": لن يُنفَّذ أي منها")
            issues.append(dict(line=r["line"], code=code, name=r["name"], kind="تكرار", message=msg))
    return good, issues


# ------------------------------------------------------------ الخطة (مشتركة بين المعاينة والتنفيذ)
def _used_accounts(conn, info):
    """أكواد عليها حركات: قيود يومية، دفتر عام، سندات بالكود، أو سندات باسم حساب الخزينة/البنك."""
    used = {c for (c,) in conn.execute("SELECT DISTINCT account_code FROM journal_lines")}
    used |= {c for (c,) in conn.execute("SELECT DISTINCT account_code FROM gl_lines")}
    used |= {c for (c,) in conn.execute("SELECT DISTINCT party_code FROM cash_transactions WHERE category != ?",
                                        (E.CAT_PARTNER,)) if c}
    banks = {b for (b,) in conn.execute("SELECT DISTINCT account_bank FROM cash_transactions")}
    return used | {c for c, d in info.items() if d["name"] in banks}


def _name_is_linked(code, d):
    """حسابات يصل إليها البرنامج بالاسم لا بالكود: الخزينة والبنوك (السندات)، ووسيط وأرصدة HansaWorld."""
    return ((code.startswith(E.CASH_PREFIX) and not d["group"]) or d["name"] in E.DEFAULT_CASH_CODES
            or d["name"] == E.HW_CLEARING_NAME or d["name"].endswith("— رصيد HansaWorld"))


def _has_cycle(code, parent, info, final):
    seen, p = {code}, parent
    while p:
        if p in seen:
            return True
        seen.add(p)
        p = final[p]["parent"] if p in final else (info[p]["parent"] if p in info else None)
    return False


def _build_plan(conn, rows, issues):
    info, children = E._account_maps(conn)
    used = _used_accounts(conn, info)
    issues, notes, final = list(issues), [], {}

    def note(r, msg):
        notes.append(dict(line=r["line"], code=r["code"], name=r["name"], message=msg))

    def reject(r, msg, kind="خطأ"):
        issues.append(dict(line=r["line"], code=r["code"], name=r["name"], kind=kind, message=msg))

    # 1) الاسم والنوع والمستوى
    cash_names = {d["name"]: c for c, d in info.items() if c.startswith(E.CASH_PREFIX) and not d["group"]}
    for n, c in E.DEFAULT_CASH_CODES.items():
        cash_names.setdefault(n, c)
    for r in rows:
        code, old = r["code"], info.get(r["code"])
        new = dict(name=r["name"], type=E.classify_account(code, r["hint"]), group=r["group"], parent=None)
        if old is None:
            if code.startswith(E.CASH_PREFIX) and not new["group"]:
                if cash_names.setdefault(new["name"], code) != code:   # السندات تُربط باسم الخزينة: لا بد أن يكون فريداً
                    reject(r, f"اسم حساب الخزينة/البنك مستخدم للحساب {cash_names[new['name']]}", "تكرار")
                    continue
        else:
            if not r["has_type"]:   # خلية النوع فارغة: لا تغيّر نوع أو مستوى حساب موجود
                new["type"], new["group"] = old["type"], old["group"]
            if new["name"] != old["name"] and _name_is_linked(code, old):
                note(r, f"الاسم يبقى «{old['name']}»: السندات والاستيراد مربوطة باسم هذا الحساب")
                new["name"] = old["name"]
            if new["type"] != old["type"] and code in used:
                note(r, f"النوع يبقى «{old['type']}»: على الحساب حركات وتغييره يغيّر تقارير سابقة")
                new["type"] = old["type"]
            if new["group"] and not old["group"] and code in used:
                note(r, "يبقى حساباً فرعياً: عليه حركات مباشرة فلا يتحول لحساب رئيسي")
                new["group"] = False
            if not new["group"] and old["group"] and children.get(code):
                note(r, "يبقى حساباً رئيسياً: تحته حسابات فرعية")
                new["group"] = True
        final[code] = new

    # 2) الحساب الرئيسي: من الشيت + الشجرة المسجلة. الموجود يبقى تحت أبيه إلا لو أُضيف حساب رئيسي أقرب إليه
    old_groups = {c for c, d in info.items() if d["group"] or children.get(c)}
    groups = {c for c in old_groups if c not in final} | {c for c, d in final.items() if d["group"]}
    ordered = sorted(groups)
    for r in rows:
        code = r["code"]
        if code not in final:
            continue
        near = E._parent_from_groups(code, ordered)
        cur = info[code]["parent"] if code in info else None
        final[code]["parent"] = cur if cur in groups and (near is None or near in old_groups) else near
    for r in rows:
        code = r["code"]
        if code in final and _has_cycle(code, final[code]["parent"], info, final):
            reject(r, "رقم الحساب يتعارض مع ترقيم حساب رئيسي آخر (كل منهما يقع تحت الآخر)")
            del final[code]
    # صف رُفض وكان أباً لصف آخر: الابن يعود لأقرب أب متاح
    alive = [g for g in ordered if g in final or g in info]
    for code, d in final.items():
        if d["parent"] and d["parent"] not in final and d["parent"] not in info:
            d["parent"] = E._parent_from_groups(code, alive)

    # 3) المقارنة بالمسجل
    line = {r["code"]: r for r in rows}
    names = {(d["parent"], d["name"]): c for c, d in info.items()}
    added, updated, unchanged = [], [], 0
    for code, d in final.items():
        rec = dict(line=line[code]["line"], code=code, **d)
        if code in info:
            changes = {k: (info[code][k], d[k]) for k in FIELD_LABELS if (info[code][k] or None) != (d[k] or None)}
            if changes:
                updated.append(dict(rec, changes=changes))
            else:
                unchanged += 1
            continue
        added.append(rec)
        if d["parent"] is None:
            note(line[code], "لا يوجد حساب رئيسي مناسب لترقيمه: سيظهر في أعلى مستوى بالشجرة")
        twin = names.setdefault((d["parent"], d["name"]), code)
        if twin != code:
            note(line[code], f"نفس اسم الحساب {twin} تحت نفس الحساب الرئيسي: تأكد أنه ليس تكراراً")
    token = hashlib.sha256(json.dumps([added, updated], ensure_ascii=False, sort_keys=True, default=str)
                           .encode("utf-8")).hexdigest()
    issues.sort(key=lambda x: x["line"])
    return dict(added=added, updated=updated, unchanged=unchanged, issues=issues, notes=notes, token=token,
                stats=dict(added=len(added), updated=len(updated), unchanged=unchanged,
                           errors=sum(x["kind"] == "خطأ" for x in issues),
                           duplicates=sum(x["kind"] == "تكرار" for x in issues)))


def _parsed(data):
    rows, problems = read_coa_upload(data)
    good, dups = _split_duplicates(rows)
    return good, [dict(p, kind="خطأ") for p in problems] + dups


def preview_coa_upload(data):
    """معاينة بلا أي كتابة: dict(added, updated, unchanged, issues, notes, stats, token)."""
    E.require_perm("import", "رفع شيت شجرة الحسابات")
    rows, issues = _parsed(data)
    with db() as conn:
        return _build_plan(conn, rows, issues)


def apply_coa_upload(data, token, filename=""):
    """تنفيذ ما عُرض في المعاينة (نفس token) في معاملة واحدة بعد نسخة احتياطية. لا حذف لأي حساب. يرجع stats."""
    from . import audit
    E.require_perm("import", "رفع شيت شجرة الحسابات")
    rows, issues = _parsed(data)
    E.turso_sync_now()   # المقارنة بأحدث شجرة على Turso
    E.backup_database("before_coa_import")
    filename = os.path.basename(str(filename or ""))[:120]
    with db() as conn:
        plan = _build_plan(conn, rows, issues)
        if plan["token"] != token:
            raise UserError("تغيرت شجرة الحسابات أو الملف بعد المعاينة. راجع المعاينة المحدّثة ثم أكّد من جديد. لم يُحفظ شيء.")
        if not plan["added"] and not plan["updated"]:
            raise UserError("لا توجد حسابات جديدة أو تعديلات للحفظ.")
        for d in plan["added"]:
            conn.execute("INSERT INTO chart_of_accounts (account_code, account_name, account_type, parent_code, is_group) "
                         "VALUES (?,?,?,?,?)", (d["code"], d["name"], d["type"], d["parent"], int(d["group"])))
        for d in plan["updated"]:
            conn.execute("UPDATE chart_of_accounts SET account_name=?, account_type=?, parent_code=?, is_group=? "
                         "WHERE account_code=?", (d["name"], d["type"], d["parent"], int(d["group"]), d["code"]))
        entry = dict(at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), user=E.current_user_name(), file=filename,
                     **plan["stats"])
        history = [entry] + _history(conn)
        conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?,?)",
                     (COA_HISTORY_KEY, json.dumps(history[:COA_HISTORY_MAX], ensure_ascii=False)))
        audit.audit_event(conn, audit.ACT_EVENT, "استيراد شجرة الحسابات", filename or "Excel",
                          new=dict(plan["stats"], file=filename, added_codes=[d["code"] for d in plan["added"]],
                                   updated_codes=[d["code"] for d in plan["updated"]]))
    try:   # الحفظ تم: تعثر المزامنة هنا لا يُعرض كفشل
        E.turso_sync_now()
    except Exception as e:  # noqa: BLE001
        E.log_error(e, "coa import sync")
    return plan["stats"]


def _history(conn):
    r = conn.execute("SELECT value FROM app_settings WHERE key=?", (COA_HISTORY_KEY,)).fetchone()
    try:
        out = json.loads(r[0]) if r and r[0] else []
    except ValueError:
        return []
    return out if isinstance(out, list) else []


def coa_import_history():
    """آخر عمليات رفع شيت الشجرة (الأحدث أولاً)."""
    with db() as conn:
        return _history(conn)


def write_coa_template(path):
    """قالب بنفس شكل ملف الدليل: سطر العنوان ثم الأعمدة، مع حسابي مثال مسجلين فعلاً (رفع القالب كما هو لا يغيّر شيئاً)."""
    with db() as conn:
        info, children = E._account_maps(conn)
    group = next((c for c in ["21100"] + sorted(info) if c in info and info[c]["group"] and children.get(c)), None)
    sample = [group, sorted(children[group])[0]] if group else []
    out = [[COA_TITLE] + [None] * 5, COA_COLUMNS + [None]]
    for c in sample:
        typ = _TYPE_EN.get(info[c]["type"], "")
        out.append([int(c) if c.isdigit() else c, info[c]["name"], None, None] + ([1, typ] if info[c]["group"] else [typ, None]))
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = COA_TITLE
    for row in out:
        ws.append(row)
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 14, 44
    return safe_export.save_workbook(wb, path)
