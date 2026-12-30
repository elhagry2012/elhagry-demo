# -*- coding: utf-8 -*-
"""بيانات عرض وهمية بالكامل (شركة الأفق للتجارة والتوريدات) في clients/demo، تُنشأ بدوال المحرك نفسها.

    python scripts/seed_demo.py             إنشاء بيانات العرض
    python scripts/seed_demo.py --ensure    يستدعيه «Elhagry System.bat»: ينشئها أول مرة فقط، ولا يفعل شيئاً لو كانت جاهزة
                                            أو كان البرنامج مضبوطاً على شركة أخرى

- streamlit_app.py يستدعي boot_demo عند كل بدء: قاعدة جديدة فارغة (مثل Streamlit Cloud) تُملأ تلقائياً بنفس البيانات.
- المدير momar (ومعه ELHAGRY_ADMIN_USER لو كان اسماً آخر) بكلمة ELHAGRY_ADMIN_PASSWORD، ومستخدم العرض demo.viewer بكلمة ELHAGRY_DEMO_PASSWORD
  (من البيئة أو Streamlit Secrets). غير المضبوطة تُولَّد عشوائياً وتُطبع وتُحفظ في initial_admin_password.txt (خارج git).
- لإعادة ضبط المستخدمين لاحقاً: scripts/reset_demo_users.py
- لو لا يوجد ملف .env يُنشأ بسطر ELHAGRY_CLIENT=demo، فتفتح كل طرق التشغيل المعتادة بيانات العرض مباشرة.
- يرفض العمل إذا كان ELHAGRY_TURSO_URL مضبوطاً (في البيئة أو .env أو Streamlit Secrets) أو كانت قاعدة العرض غير فارغة.
  لا يحذف ولا يستبدل أي ملف.
كل الأسماء والأرقام هنا مختلقة: الأرقام الضريبية والهواتف والآيبان أصفار متتابعة لا تخص أحداً."""
import contextvars
import hmac
import os
import re
import secrets
import sqlite3
import sys
import unicodedata
from datetime import date, timedelta
from heapq import heappop, heappush
from itertools import count
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO_DIR = os.path.join(ROOT, "clients", "demo")
DB_PATH = os.path.join(DEMO_DIR, "accounting.db")
TURSO_KEY = "ELHAGRY_TURSO_URL"
DEFAULT_ADMIN = "momar"
VIEWER = "demo.viewer"
ADMIN_USER_KEY = "ELHAGRY_ADMIN_USER"
ADMIN_PW_KEY, VIEWER_PW_KEY = "ELHAGRY_ADMIN_PASSWORD", "ELHAGRY_DEMO_PASSWORD"
ROOT_ENV = os.path.join(ROOT, ".env")
SEEDED_KEY = "demo_seeded"   # يُكتب في app_settings بعد اكتمال البيانات: قاعدة بدونه لم تكتمل


def _env_value(path, key):
    """قيمة مفتاح من ملف .env / secrets.toml، أو "" لو الملف أو المفتاح غير موجود."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            text = f.read()
    except FileNotFoundError:
        return ""
    m = re.search(rf"""^[ \t]*(?:export[ \t]+)?{key}[ \t]*=[ \t]*["']?([^\s"'#]+)""", text, re.M)
    return m.group(1) if m else ""


def other_company_selected():
    """البرنامج مضبوط على شركة أو قاعدة أخرى (البيئة أو .env): بيانات العرض غير مطلوبة."""
    for key in ("ELHAGRY_DATA_DIR", "ELHAGRY_DB", TURSO_KEY, "ELHAGRY_CLIENT"):
        value = (os.environ.get(key) or "").strip() or _env_value(ROOT_ENV, key)
        if value and not (key == "ELHAGRY_CLIENT" and value == "demo"):
            return True
    return os.path.exists(ROOT_ENV) and _env_value(ROOT_ENV, "ELHAGRY_CLIENT") != "demo"


def demo_state():
    """"empty" لا توجد بيانات، "ready" بيانات العرض مكتملة، "other" قاعدة أخرى أو تهيئة لم تكتمل."""
    if not os.path.exists(DB_PATH) or not os.path.getsize(DB_PATH):
        return "empty"
    conn = sqlite3.connect(Path(DB_PATH).as_uri() + "?mode=ro", uri=True)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables:
            return "empty"
        if "app_settings" in tables and conn.execute("SELECT 1 FROM app_settings WHERE key=?", (SEEDED_KEY,)).fetchone():
            return "ready"
        return "other"
    except sqlite3.Error:
        return "other"
    finally:
        conn.close()


def turso_reason():
    """سبب الرفض لو كان البرنامج مضبوطاً على Turso (بلا كشف القيمة)، أو None."""
    if (os.environ.get(TURSO_KEY) or "").strip():
        return f"{TURSO_KEY} مضبوط في البيئة: بيانات العرض محلية فقط. أزل المتغير ثم أعد المحاولة."
    for path in (ROOT_ENV, os.path.join(DEMO_DIR, ".env"), os.path.join(ROOT, ".streamlit", "secrets.toml"),
                 os.path.join(os.path.expanduser("~"), ".streamlit", "secrets.toml")):
        if _env_value(path, TURSO_KEY):
            return f"{TURSO_KEY} مضبوط في {path}: بيانات العرض محلية فقط."
    return None


def refusal():
    """سبب رفض الإنشاء، أو None."""
    reason = turso_reason()
    if reason:
        return reason
    for key in (ADMIN_PW_KEY, VIEWER_PW_KEY):
        if 0 < len(os.environ.get(key) or "") < 8:
            return f"{key} أقصر من 8 أحرف. أطِلها، أو أزل المتغير لتُولَّد كلمة مرور تلقائياً."
    if demo_state() != "empty":
        return f"قاعدة البيانات غير فارغة: {DB_PATH}. لن تُمس؛ لإعادة الإنشاء انقل مجلد clients/demo أو احذفه بنفسك أولاً."
    return None


def load_engine():
    """المحرك على clients/demo حصراً: يُضبط المسار قبل الاستيراد، ولا يُحمَّل أي .env."""
    for k in ("ELHAGRY_DB", "ELHAGRY_ATTACH_DIR", "ELHAGRY_ADMIN_RESET"):
        os.environ.pop(k, None)
    os.environ["ELHAGRY_NO_DOTENV"] = "1"
    os.environ["ELHAGRY_CLIENT"] = "demo"
    os.environ["ELHAGRY_DATA_DIR"] = DEMO_DIR
    os.environ["ELHAGRY_ADMIN_USER"] = (os.environ.get("ELHAGRY_ADMIN_USER") or "").strip() or DEFAULT_ADMIN
    os.makedirs(DEMO_DIR, exist_ok=True)
    sys.path.insert(0, ROOT)
    import elhagry_core as F
    from elhagry_core import engine as E
    if os.path.normcase(os.path.abspath(E.DB_FILE)) != os.path.normcase(DB_PATH):
        raise SystemExit(f"مسار قاعدة بيانات غير متوقع: {E.DB_FILE}")
    return F


DAYS = 90   # مدة البيانات: تنتهي اليوم
CUSTOMERS = ["مطعم المثال الأول", "فندق العينة", "سوبرماركت التجربة الحديثة", "شركة نموذج للإعاشة", "مؤسسة الاختبار للجملة"]
SUPPLIERS = ["مصنع النموذج للأغذية", "شركة العينة للاستيراد", "مؤسسة المثال للنقل والتخزين"]
REPS = [("سامي التجريبي", 1.5), ("نادر النموذجي", 2.0)]
# الاسم، الوحدة، تكلفة الشراء، سعر البيع
ITEMS = [("دجاج مجمد 1000 جم (عرض)", "كرتونة", 90, 118), ("لحم بقري مفروم (عرض)", "KG", 28, 37),
         ("سمك فيليه مجمد (عرض)", "KG", 22, 31), ("بطاطس مقلية مجمدة (عرض)", "كرتونة", 45, 60),
         ("جبن مبرد (عرض)", "KG", 19, 27), ("أرز بسمتي 10 كجم (عرض)", "كيس", 52, 66)]


def _document(F, kind, day, party, lines, **kw):
    """أمر ← استلام/تسليم كامل ← فاتورة. lines = [(الكود، الاسم، الوحدة، الكمية، السعر)]. يرجع (رقم الفاتورة، الإجمالي)."""
    oid = F.create_order(kind, day, party, "بيانات عرض", [F.make_line(*ln) for ln in lines], **kw)
    table = "purchase_order_lines" if kind == "purchase" else "sales_order_lines"
    with F.db() as conn:
        entries = [(lid, qty, None) for lid, qty in conn.execute(f"SELECT line_id, quantity FROM {table} WHERE order_id=? "
                                                                "ORDER BY line_id", (oid,)).fetchall()]
    fid = F.fulfil_order(kind, oid, day, "", entries)
    return F.invoice_from_fulfilments(kind, party[0], [fid], day)


def seed(F, start):
    """يملأ قاعدة جديدة ببيانات DAYS يوماً تبدأ من start (كل التواريخ حتى اليوم)."""
    import pandas as pd
    day = lambda n: (start + timedelta(days=n)).isoformat()   # noqa: E731
    box, bank = F.BANK_ACCOUNTS[:2]

    for name, pct in REPS:
        F.save_rep(None, dict(name=name, commission_pct=pct, active=1))
    F.save_company_info(dict(company_name="شركة الأفق للتجارة والتوريدات", company_name_en="Al-Ofoq Trading & Supplies (Demo)",
                             vat_number="300000000000003", cr_number="1000000000", phone="0500000000",
                             address="مدينة المثال - شارع التجربة", address_en="Example City - Demo Street",
                             bank_name=bank, iban="SA" + "0" * 22, rep_name=REPS[0][0]))

    def partner(role, i, name, **kw):
        kind = 1 if role == "customer" else 2
        return F.save_partner_record(role, None, name, phone=f"050000{kind}{i:03d}", address="مدينة المثال",
                                     vat=f"3{kind}000000000{i:03d}3", **kw), name
    customers = [partner("customer", i, n, rep=REPS[i % 2][0], rep_date=day(0), credit=(100000, "30", "warn"))
                 for i, n in enumerate(CUSTOMERS, 1)]
    suppliers = [partner("supplier", i, n) for i, n in enumerate(SUPPLIERS, 1)]
    F.import_items_center(pd.DataFrame([{"اسم الصنف": n, "الوحدة": u, "سعر البيع": p} for n, u, _cost, p in ITEMS]))
    with F.db() as conn:
        code_of = dict(conn.execute("SELECT item_name, item_code FROM inventory").fetchall())
        name_of = dict(conn.execute("SELECT account_code, account_name FROM chart_of_accounts").fetchall())
        cash = F.cash_accounts(conn)
    bank_code = cash[bank]

    def journal(n, text, *lines):
        """قيد يومية: lines = (كود الحساب، مدين، دائن)."""
        F.save_journal(day(n), text, [(c, name_of[c], float(dr), float(cr), "") for c, dr, cr in lines])

    # الحركات تُسجَّل بترتيب تواريخها (كالتشغيل الفعلي): متوسط التكلفة يُحسب على ما سبق كل حركة فقط
    events, order = [], count()

    def at(n, action, *args):
        heappush(events, (n, next(order), action, args))

    def buy(n, supplier, lines):
        invoice, total = _document(F, "purchase", day(n), supplier, lines)
        at(n + 20, pay, "صرف", bank, supplier, round(total * 0.6, 2), ("purchase", invoice), "دفعة من فاتورة توريد")

    def sell(n, k, cust, picks):
        lines = [(code_of[name], name, u, 50 + 10 * ((k + j) % 5), p) for j, (name, u, _c, p) in enumerate(picks)]
        invoice, total = _document(F, "sales", day(n), cust, lines)
        share = (1, 0.5, 0)[k % 3]   # مسددة بالكامل / جزئياً / مفتوحة بالتناوب
        if share:
            at(n + 2, pay, "قبض", box if k % 4 == 1 else bank, cust, round(total * share, 2), ("sales", invoice), "تحصيل فاتورة")
        name, _u, _c, price = picks[0]
        if k in (4, 15):
            at(n + 1, lambda d: F.save_return(F.SALES_RETURN, day(d), cust, (code_of[name], name), 3, price))
        if k == 8:
            at(n + 3, lambda d: F.save_post_discount("sales", day(d), cust, 250, invoice_id=invoice, reason="خصم كمية"))

    def pay(n, kind, account, party, amount, alloc, text):
        F.save_voucher(kind, day(n), account, F.CAT_PARTNER, party, amount, alloc, text)

    def expense(n, account, code, amount, text):
        F.save_voucher("صرف", day(n), account, F.CAT_EXPENSE, (code, name_of[code]), amount, None, text)

    at(0, journal, "إثبات رأس المال", (cash[box], 50000, 0), (bank_code, 350000, 0), ("21101", 0, 400000))
    at(1, lambda d: F.add_asset("سيارة توزيع (عرض)", "12102", day(d), 60000, counter=bank_code, vat=9000))
    at(1, lambda d: F.add_asset("أجهزة حاسب وطابعات (عرض)", "12105", day(d), 9000, counter=bank_code, vat=1350))
    at(1, journal, "سداد إيجار المستودع مقدماً - ثلاثة أشهر", ("11510", 9000, 0), (bank_code, 0, 9000))
    # دفعتا توريد لكل صنف من موردين
    for batch, n in enumerate((2, 28)):
        for i, supplier in enumerate(suppliers[:2]):
            at(n + i, buy, supplier, [(code_of[name], name, u, 450, round(c * (1 + 0.02 * batch), 2))
                                      for name, u, c, _p in ITEMS[i::2]])
    for k in range(24):   # حتى الأسبوع الجاري
        at(5 + 3 * k + k // 2, sell, k, customers[k % len(customers)], [ITEMS[(k + j) % len(ITEMS)] for j in range(2 + k % 2)])
    at(15, lambda d: F.save_service_invoice(day(d), suppliers[2], [dict(account="43302", description="نقل بضاعة للعملاء",
                                                                        amount=1800.0)], supplier_ref="DEMO-1"))
    at(33, expense, bank, "43301", 2400.0, "حملة تسويقية")
    for n in (28, 58, 88):   # قيود ومصروفات شهرية
        for code, amount in (("52012", 640.0), ("52013", 350.0), ("53002", 780.0)):
            at(n - 3, expense, box, code, amount, name_of[code])
        at(n, journal, "إثبات رواتب الشهر", ("51001", 5000, 0), ("43101", 3500, 0), ("22310", 0, 8500))
        at(n, journal, "استهلاك إيجار المستودع عن الشهر", ("52014", 3000, 0), ("11510", 0, 3000))
        at(n + 1, journal, "صرف رواتب الشهر", ("22310", 8500, 0), (bank_code, 0, 8500))
    while events:
        n, _seq, action, args = heappop(events)
        action(n, *args)


def problems(F):
    """أخطاء فحص سلامة البيانات + توازن الميزانية."""
    out = [" ".join(map(str, row)) for row in F.integrity_check() if row[0] == "خطأ"]
    if not F.balance_sheet(F.today())["balanced"]:
        out.append("الميزانية العمومية غير متوازنة")
    return out


def summary(F):
    with F.db() as conn:
        rows = lambda t, w="1=1": conn.execute(f"SELECT COUNT(*) FROM {t} WHERE {w}").fetchone()[0]   # noqa: E731
        return {"العملاء": rows("business_partners", "is_customer=1"), "الموردون": rows("business_partners", "is_supplier=1"),
                "الأصناف": rows("inventory"), "فواتير المبيعات": rows("sales_invoices"),
                "فواتير المشتريات والخدمات": rows("purchase_invoices"), "السندات": rows("cash_transactions"), "القيود اليومية": rows("journal_entries")}


def viewer_permissions(F):
    """صلاحيات «العرض فقط»: صفحات وتبويبات القراءة وحدها، بلا أي مفتاح إنشاء أو تعديل أو استيراد أو سندات."""
    return ["dashboard", *(k for k, _ in F.DASH_CARDS), "statement", "income", "ledger",
            "reports", *(k for k, _ in F.SUB_PERMISSIONS["reports"]),
            "sales", "sales.orders", "sales.delivery", "sales.customer_fin",
            "purchase", "purchase.orders", "purchase.receipt", "purchase.supplier_fin",
            "cash", "cash.register", "cash.print"]


def act_as_main_admin(F):
    admin = F.main_admin_user()
    F.set_current_user(admin, "seed", user=dict(username=admin, is_admin=True, perms=list(F.ALL_PERMISSION_KEYS)))
    return admin


def reset_users(F, admin_name=None, admin_password=None, viewer_password=None, hide_given=False):
    """ينشئ أو يعيد ضبط المدير الرئيسي + مستخدم العرض + مدير إضافي اختياري، ويفك القفل.
    admin_password للمدير المطلوب (الإضافي لو حُدد، وإلا الرئيسي)، وviewer_password لمستخدم العرض؛ الباقي كلمات عشوائية.
    hide_given: لا تُطبع ولا تُحفظ كلمة جاءت من البيئة / Secrets (تظهر العشوائية فقط).
    يحفظ البيانات في ملف نافذة التشغيل (خارج git) ويرجع [(الدور، المستخدم، كلمة المرور)]."""
    main_admin = act_as_main_admin(F)
    target = (admin_name or main_admin).strip()
    if target.lower() == VIEWER:
        raise F.UserError(f"الاسم «{VIEWER}» محجوز لمستخدم العرض فقط.")
    if target.lower() == main_admin.lower():
        target = main_admin
    F.validate_username(target)
    check_passwords(F, admin_password, viewer_password)
    given = {target: admin_password, VIEWER: viewer_password}
    logins = []
    for role, name, is_admin in dict.fromkeys([("مدير", target, 1), ("مدير", main_admin, 1), ("عرض فقط", VIEWER, 0)]):
        password = given.get(name) or secrets.token_urlsafe(9) + "7a"
        old = next((u for u in F.list_users() if u[1].lower() == name.lower()), None)
        full = old[2] if old and old[2] else {"مدير": "مدير النظام (عرض)"}.get(role, "مستخدم عرض فقط")
        F.save_user_account(old[0] if old else None, name, full, password, password, is_admin, 1,
                            [] if is_admin else viewer_permissions(F))
        logins.append((role, name, "(من البيئة / Secrets)" if hide_given and given.get(name) else password))
    with open(os.path.join(F.DATA_DIR, F.INITIAL_PASSWORD_FILE), "w", encoding="utf-8") as f:
        f.write(logins_text(logins) + "\n")
    return logins


def check_passwords(F, admin_password, viewer_password):
    for key, password in ((ADMIN_PW_KEY, admin_password), (VIEWER_PW_KEY, viewer_password)):
        if password:
            try:
                F.validate_new_password(password)
            except F.UserError as e:
                raise F.UserError(f"{key}: {e}") from None


def admin_names(F):
    """مديرو العرض: momar دائماً، ومعه ELHAGRY_ADMIN_USER لو كان اسماً آخر. كلاهما بكلمة ELHAGRY_ADMIN_PASSWORD."""
    chosen = (os.environ.get(ADMIN_USER_KEY) or "").strip()
    if chosen.lower() == VIEWER:
        raise F.UserError(f"{ADMIN_USER_KEY}: الاسم «{VIEWER}» محجوز لمستخدم العرض فقط.")
    return [DEFAULT_ADMIN] + ([chosen] if chosen and chosen.lower() != DEFAULT_ADMIN else [])


def sync_users(F, admin_password, viewer_password):
    """قاعدة عرض قائمة: كلمة المرور المضبوطة في البيئة / Secrets هي المعتمدة، والحساب نشط وغير مقفول وبصلاحيته الصحيحة.
    ما لم يُضبط لا يُمس، والمطابق لا يُكتب (فلا تنتهي الجلسات المفتوحة)."""
    act_as_main_admin(F)
    for name, is_admin, password in (*((n, 1, admin_password) for n in admin_names(F)), (VIEWER, 0, viewer_password)):
        if not password:
            continue
        with F.db() as conn:
            row = conn.execute("SELECT user_id, password_hash, full_name, username, is_admin, active, locked_until FROM users "
                               "WHERE lower(username)=lower(?)", (name,)).fetchone()
        if (row is None or row[3:6] != (name, is_admin, 1) or row[6] or not F.verify_password(password, row[1])):
            F.save_user_account(row[0] if row else None, name, (row[2] if row else "") or name, password, password,
                                is_admin, 1, [] if is_admin else viewer_permissions(F))


def has_viewer(F):
    """demo.viewer لا ينشئه إلا هذا الملف: وجوده يعني قاعدة عرض، حتى لو لم يكتمل ملء بياناتها."""
    with F.db() as conn:
        return conn.execute("SELECT 1 FROM users WHERE username=?", (VIEWER,)).fetchone() is not None


def is_pristine(F):
    """قاعدة جديدة: لا حركات ولا بيانات أساسية ولم يدخلها أي مستخدم (المدير التلقائي وحده لا يُعد بيانات)."""
    with F.db() as conn:
        used = any(conn.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() for t in (
            "business_partners", "inventory", "sales_invoices", "purchase_invoices", "cash_transactions", "journal_entries"))
        return not used and not conn.execute("SELECT 1 FROM users WHERE last_login IS NOT NULL LIMIT 1").fetchone()


def fill(F, admin_password=None, viewer_password=None):
    """المستخدمون أولاً (الدخول يعمل حتى لو تعثرت البيانات) ثم بيانات العرض. يرجع (بيانات الدخول، الأخطاء)."""
    logins = reset_users(F, admin_names(F)[-1], admin_password, viewer_password, hide_given=True)
    sync_users(F, admin_password, viewer_password)   # momar أيضاً لو كان ELHAGRY_ADMIN_USER اسماً آخر
    seed(F, date.today() - timedelta(days=DAYS))
    found = problems(F)
    if not found:
        F.set_setting(SEEDED_KEY, F.today())
    return logins, found


def select_demo_client():
    """قبل تحميل المحرك: لا شركة محددة ولا قاعدة قائمة في مجلد البرنامج ← clients/demo. يرجع True في وضع العرض."""
    if other_company_selected():
        return False
    if os.environ.get("ELHAGRY_CLIENT") or not os.path.exists(os.path.join(ROOT, "accounting.db")):
        os.environ["ELHAGRY_CLIENT"] = "demo"
        os.makedirs(DEMO_DIR, exist_ok=True)
    os.environ["ELHAGRY_ADMIN_USER"] = (os.environ.get("ELHAGRY_ADMIN_USER") or "").strip() or DEFAULT_ADMIN
    return True


def boot_demo(F, admin_password=None, viewer_password=None):
    """بعد init_db في وضع العرض: يملأ قاعدة جديدة، أو يطابق مستخدمي قاعدة العرض القائمة. أي قاعدة أخرى لا تُمس.
    يعمل في سياق مستقل حتى لا تبقى صلاحية المدير في جلسة الزائر."""
    def run():
        if F.get_setting(SEEDED_KEY, ""):
            sync_users(F, admin_password, viewer_password)
        elif is_pristine(F):
            logins, found = fill(F, admin_password, viewer_password)
            print(logins_text(logins), *found, sep="\n", flush=True)
        elif has_viewer(F):   # ملء البيانات لم يكتمل ثم دخل مستخدم: المستخدمون يتبعون Secrets رغم ذلك
            sync_users(F, admin_password, viewer_password)
    if not other_company_selected() and F.db_driver() == "sqlite3":
        contextvars.copy_context().run(run)


def visible_password(text):
    """النص كما يراه المستخدم: بلا محارف خفية (علامات الاتجاه RLM/LRM التي تأتي مع النسخ من نص عربي) ولا مسافات حوله،
    والأشكال البديلة لنفس الرمز موحدة (＠ ← @، ٢ ← 2). حالة الأحرف وترتيبها لا يتغيران."""
    text = "".join(c for c in unicodedata.normalize("NFKC", text or "") if unicodedata.category(c) not in ("Cf", "Cc"))
    return "".join(str(unicodedata.decimal(c, c)) for c in text).strip()


def password_shape(text):
    """وصف لسجل الخادم بلا القيمة نفسها."""
    if not text:
        return "MISSING"
    clean = visible_password(text)
    return (f"present, length={len(text)}, starts_with_@={clean.startswith('@')}, ends_with_@={clean.endswith('@')}, "
            f"hidden_or_variant_chars={'yes' if clean != text else 'no'}")


def mismatch_kind(typed, expected):
    """نوع الاختلاف بين كلمتين غير متطابقتين، لسجل الخادم."""
    a, b = visible_password(typed), visible_password(expected)
    if a.lower() == b.lower():
        return "letter case only"
    if sorted(a) == sorted(b):
        return "same characters, different order (check the position of @)"
    return "different text"


def prepare_login(F, username, password, admin_password=None, viewer_password=None):
    """شاشة الدخول في وضع العرض: من كتب كلمة المرور المضبوطة في Secrets لحساب عرض يدخل دائماً. يُطابَق الحساب معها
    الآن (إنشاء، بصمة، تفعيل، فك قفل) دون انتظار إعادة التشغيل، ولا فرق بين momar و Momar. كلمة خاطئة لا تغيّر شيئاً.
    يرجع (الاسم، كلمة المرور، سبب الفشل المحتمل لحساب المدير أو "")."""
    typed, given = (username or "").strip(), visible_password(password)
    admins = admin_names(F)
    name = next((n for n in (*admins, VIEWER) if n.lower() == typed.lower()), None)
    if name is None or other_company_selected() or F.db_driver() != "sqlite3" or not (
            F.get_setting(SEEDED_KEY, "") or has_viewer(F)):
        return username, password, ""
    expected = admin_password if name in admins else viewer_password
    if expected and hmac.compare_digest(given.encode("utf-8"), visible_password(expected).encode("utf-8")):
        contextvars.copy_context().run(sync_users, F, admin_password, viewer_password)
        return name, expected, ""
    if name not in admins:
        return name, password, ""
    print(f"Demo admin login failed. {ADMIN_PW_KEY}: {password_shape(expected)} | typed: {password_shape(password)}",
          *([f"| difference: {mismatch_kind(password, expected)}"] if expected else []), flush=True)
    return name, password, ("كلمة المرور المكتوبة لا تطابق القيمة المضبوطة في Secrets للمفتاح" if expected else
                            "لم يجد التطبيق كلمة مرور المدير في Secrets. أضف المفتاح")


def logins_text(logins):
    line = "=" * 52
    return "\n".join([line, "  بيانات الدخول التجريبية / Demo logins", line,
                      *(f"  {'Admin ' if role == 'مدير' else 'Viewer'} | user: {name} | password: {pw}   ({role})"
                        for role, name, pw in logins), line])


def main(argv=None):
    ensure = "--ensure" in (sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if ensure and (other_company_selected() or demo_state() == "ready"):
        return 0
    reason = refusal()
    if reason:
        print(f"توقف: {reason}", file=sys.stderr)
        return 1
    print("تجهيز بيانات العرض لأول مرة (أقل من دقيقة)...", flush=True)
    F = load_engine()
    F.init_db()
    logins, found = fill(F, os.environ.get(ADMIN_PW_KEY), os.environ.get(VIEWER_PW_KEY))
    if found:
        print("فحص بيانات العرض وجد أخطاء:", *found, sep="\n  ", file=sys.stderr)
        return 2
    if not os.path.exists(ROOT_ENV):
        with open(ROOT_ENV, "w", encoding="utf-8") as f:
            f.write("ELHAGRY_CLIENT=demo\n")
    for k, v in summary(F).items():
        print(f"{k}: {v}")
    print(logins_text(logins))
    return 0


if __name__ == "__main__":
    sys.exit(main())
