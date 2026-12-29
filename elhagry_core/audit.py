# -*- coding: utf-8 -*-
"""
سجل التدقيق والرقابة الداخلية (Audit Log).

- كل تعديل أو حذف على المستندات والبيانات الأساسية يُسجَّل تلقائياً بمشغلات SQLite (Triggers)، فلا يمكن لأي شاشة
  (سطح المكتب أو الويب) أو أي كود أن يعدّل/يحذف دون أن يُسجَّل: اسم المستخدم، التوقيت، الواجهة، نوع المستند ورقمه،
  القيم قبل التعديل وبعده، والحقول التي تغيّرت.
- بنود المستندات المركبة (بنود الفواتير وأسطر القيود) تُسجَّل كلقطة كاملة قبل/بعد من المحرك نفسه (audit_event).
- السجل غير قابل للتعديل أو الحذف: مشغلات تمنع UPDATE و DELETE على الجدول نفسه. الاستثناء الوحيد: سطر «معلّق»
  كتبه مشغّل في المعاملة الجارية (بلا بصمة بعد) يُختم مرة واحدة قبل الحفظ (المستخدم والواجهة والوقت والبصمة فقط).
- المشغلات لا تستدعي أي دالة مسجلة من بايثون (غير مدعومة في libSQL/Turso): seal_pending يختم من بايثون.
- سلسلة بصمات SHA-256 (كل سطر يحمل بصمة السطر السابق): أي تلاعب خارجي بالملف (حذف/تعديل سطر أو إسقاط المشغلات)
  يكشفه verify_audit_chain().
"""
import hashlib
import hmac
import json
import os
import sqlite3
import threading
from datetime import datetime

from . import engine as E
from .engine import db, Report

# جدول السجل وفهارسه: كل عبارة تُنفَّذ وحدها (لا executescript) فتعمل بنفس الشكل على SQLite و libSQL/Turso
AUDIT_TABLE_SQL = (
    """CREATE TABLE IF NOT EXISTS audit_log (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    logged_at TEXT NOT NULL,
    username TEXT,
    source TEXT,
    action TEXT NOT NULL,
    doc_type TEXT,
    table_name TEXT,
    doc_ref TEXT,
    old_values TEXT,
    new_values TEXT,
    changed_fields TEXT,
    row_hash TEXT,
    row_mac TEXT
)""",
    "CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(logged_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_doc ON audit_log(table_name, doc_ref)",
    "CREATE INDEX IF NOT EXISTS idx_audit_pending ON audit_log(log_id) WHERE row_hash IS NULL",
)
# مشغلا حماية السجل (منع التعديل والحذف)، بالاسم ← نص الإنشاء
GUARD_TRIGGERS = {
    "audit_log_no_update": (
        "CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log "
        "WHEN OLD.row_hash IS NOT NULL OR NEW.log_id IS NOT OLD.log_id OR NEW.action IS NOT OLD.action "
        "OR NEW.doc_type IS NOT OLD.doc_type OR NEW.table_name IS NOT OLD.table_name OR NEW.doc_ref IS NOT OLD.doc_ref "
        "OR NEW.old_values IS NOT OLD.old_values OR NEW.new_values IS NOT OLD.new_values "
        "OR NEW.changed_fields IS NOT OLD.changed_fields OR NEW.row_hash IS NULL "
        "BEGIN SELECT RAISE(ABORT, 'سجل التدقيق غير قابل للتعديل'); END"),
    "audit_log_no_delete": (
        "CREATE TRIGGER audit_log_no_delete BEFORE DELETE ON audit_log "
        "BEGIN SELECT RAISE(ABORT, 'سجل التدقيق غير قابل للحذف'); END"),
}
# أخطاء آخر تهيئة للمشغلات [(الاسم، الرسالة)]: مشغّل لم يُنشأ على هذه القاعدة (مثلاً عدم توافق في Turso) لا يوقف
# التشغيل؛ يُسجَّل هنا وفي سجل الأخطاء المحلي ويظهر في فحص سلامة البيانات.
TRIGGER_ERRORS = []

ACT_UPDATE, ACT_DELETE, ACT_EVENT = "تعديل", "حذف", "حدث إداري"
# أحداث الجلسات والتصدير (تُكتب بـ audit_event فتدخل سلسلة البصمات نفسها)
ACT_LOGIN, ACT_LOGIN_FAIL, ACT_LOGOUT, ACT_EXPORT = "تسجيل دخول", "محاولة دخول فاشلة", "تسجيل خروج", "تصدير ملف"
ACT_CREATE = "إنشاء"   # لا يُكتب في السجل: يُستنتج في نشاط اليوم من created_by / created_at للمستند

# الجدول ← (اسم المستند، تعبير الرقم المرجعي، أعمدة لا تُعد تعديلاً إدارياً (تتغير آلياً)، أعمدة تُخفى قيمتها، شرط إضافي)
AUDITED = {
    "sales_invoices": ("فاتورة مبيعات", "COALESCE(R.invoice_no, R.invoice_id)", {"paid_amount", "status"}, set(), None),
    "purchase_invoices": ("فاتورة مشتريات", "COALESCE(R.invoice_no, R.purchase_id)", {"paid_amount", "status"}, set(), None),
    "returns_invoices": ("مرتجع", "R.return_id", set(), set(), None),
    "cash_transactions": ("سند قبض/صرف", "R.trans_id", set(), set(), None),
    "journal_entries": ("قيد يومية", "R.entry_id", set(), set(), "R.source_type IS NULL"),
    "post_discounts": ("خصم لاحق / إشعار دائن", "COALESCE(R.discount_no, R.discount_id)",
                       {"journal_entry_id", "stock_applied"}, set(), None),
    "sales_orders": ("أمر بيع", "R.order_id", {"status"}, set(), None),
    "purchase_orders": ("أمر شراء", "R.order_id", {"status"}, set(), None),
    "sales_order_lines": ("بند أمر بيع", "R.order_id || '/' || R.line_id", {"delivered_qty", "invoiced_qty"}, set(), None),
    "purchase_order_lines": ("بند أمر شراء", "R.order_id || '/' || R.line_id", {"received_qty", "invoiced_qty"}, set(), None),
    "sales_deliveries": ("إذن تسليم", "R.delivery_id", {"invoice_id"}, set(), None),
    "purchase_receipts": ("إذن استلام", "R.receipt_id", {"invoice_id"}, set(), None),
    "sales_delivery_lines": ("بند إذن تسليم", "R.delivery_id || '/' || R.line_id", {"unit_cost"}, set(), None),
    "purchase_receipt_lines": ("بند إذن استلام", "R.receipt_id || '/' || R.line_id", set(), set(), None),
    "business_partners": ("عميل / مورد", "R.partner_code", set(), set(), None),
    "inventory": ("صنف", "R.item_code", {"quantity", "cost_price"}, set(), None),
    "fixed_assets": ("أصل ثابت", "R.asset_code", set(), set(), None),
    "chart_of_accounts": ("حساب بالدليل", "R.account_code", {"is_group"}, set(), None),
    "users": ("مستخدم", "R.username", {"failed_attempts", "locked_until", "last_login", "session_version"},
              {"password_hash"}, None),
    "sales_reps": ("مندوب", "COALESCE(R.rep_code, R.name)", set(), set(), None),
    "company_profile": ("بيانات المنشأة", "R.id", set(), set(), None),
    "cash_closures": ("إغلاق يومي للخزينة", "R.closure_date", set(), set(), None),
    "stock_counts": ("تسوية جردية", "R.count_no", {"journal_entry_id"}, set(), None),
    "stock_count_lines": ("بند تسوية جردية", "R.count_id || '/' || R.item_code", {"unit_cost"}, set(), None),
    "daily_closures": ("إغلاق يومي", "R.closure_date", set(), set(), None),
    "attachments": ("مرفق", "R.doc_type || '#' || R.doc_id || ' ' || R.file_name", set(), {"data"}, None),
    "budgets": ("موازنة تقديرية", "R.period || ' ' || R.line_key", set(), set(), None),
    "sequences": ("تسلسل ترقيم", "R.name", {"next_value"}, set(), None),
}
SECRET_TEXT = "*** (مخفي)"


def _hash(prev, payload):
    """بصمة السلسلة الأصلية (SHA-256 بلا مفتاح). معادلتها ثابتة لا تتغير: كل السجلات القائمة تُتحقق بها كما هي."""
    return hashlib.sha256(((prev or "") + "|" + (payload or "")).encode("utf-8")).hexdigest()


# ============================================================
# التوقيع المفتاحي (HMAC) والمرساة الخارجية — طبقة إضافية للأمام فقط
# ============================================================
# - row_mac = HMAC-SHA256 بمفتاح من خارج القاعدة (ELHAGRY_AUDIT_KEY في .env المحلي / Streamlit Secrets) فوق رقم السطر
#   وبصمته والحقول التي لا تغطيها البصمة الأصلية (الواجهة، نوع المستند، الحقول المتغيرة). من يملك ملف القاعدة وحده
#   لا يستطيع إعادة حساب توقيع صحيح بعد التلاعب. السطور القديمة (قبل المفتاح) row_mac = NULL وتبقى صحيحة بسلسلتها.
# - المرساة: آخر (رقم سطر، بصمة) يُكتب بعد كل حفظ في ملف خارج القاعدة (DATA_DIR/audit_anchor_<db>.json)، فحذف آخر
#   السطور أو استبدال القاعدة بنسخة أقدم أو نزع التوقيعات يظهر كتنبيه في صفحة التدقيق.
# - بلا مفتاح: يعمل كل شيء كما كان (سلسلة SHA-256 + مرساة غير موقّعة) مع تنبيه بضبط المفتاح.
AUDIT_KEY_ENV = "ELHAGRY_AUDIT_KEY"
AUDIT_KEY_MIN_LEN = 32
MAC_VERSION = "v1"
ANCHOR_PREFIX = "audit_anchor_"
_ANCHOR_LOCK = threading.Lock()
_ANCHOR_DIRTY = set()   # اتصالات ختمت سطوراً في معاملتها الحالية (id) ← تُحدَّث المرساة بعد الحفظ
_ANCHOR_FORCE = set()   # بداية سلسلة جديدة مقصودة (تصفير السجل / استعادة نسخة): المرساة تُستبدل ولا تُقارن


def audit_key():
    """مفتاح التوقيع (bytes) أو None لو غير مضبوط أو أقصر من الحد الأدنى."""
    k = (os.environ.get(AUDIT_KEY_ENV) or "").strip()
    return k.encode("utf-8") if len(k) >= AUDIT_KEY_MIN_LEN else None


def key_id(key):
    """معرّف قصير للمفتاح (لا يكشفه): يميّز «توقيع بمفتاح آخر» عن «توقيع مزوّر»."""
    return hashlib.sha256(b"elhagry-audit-key-id|" + key).hexdigest()[:8]


def _mac(key, payload):
    return f"{MAC_VERSION}:{key_id(key)}:" + hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def row_mac(key, lid, row_hash, source, doc_type, changed):
    return _mac(key, f"{lid}|{row_hash}|{source or ''}|{doc_type or ''}|{changed or ''}")


def _mac_state(key, stored, payload):
    """'ok' / 'bad' / 'other_key' (موقّع بمفتاح غير الحالي) / 'no_key' (لا مفتاح للتحقق)."""
    try:
        ver, kid, _ = str(stored).split(":", 2)
    except ValueError:
        return "bad"
    if ver != MAC_VERSION:
        return "bad"
    if key is None:
        return "no_key"
    if kid != key_id(key):
        return "other_key"
    return "ok" if hmac.compare_digest(stored, _mac(key, payload)) else "bad"


def _sql_quote(s):
    return "'" + str(s).replace("'", "''") + "'"


def _json_expr(alias, cols, secret):
    parts = []
    for c in cols:
        if c in secret:
            parts.append(f"{_sql_quote(c)}, CASE WHEN {alias}.{c} IS NULL THEN NULL ELSE {_sql_quote(SECRET_TEXT)} END")
        else:
            parts.append(f"{_sql_quote(c)}, {alias}.{c}")
    return f"json_object({', '.join(parts)})" if parts else "'{}'"


def _norm_sql(sql):
    return " ".join((sql or "").split()).rstrip(";").strip()


def _record_error(name, exc):
    TRIGGER_ERRORS.append((name, str(exc)[:300]))
    try:
        E.log_error(exc, f"audit trigger {name}")
    except Exception:  # noqa: BLE001  التسجيل لا يوقف التهيئة أبداً
        pass


def _existing_triggers(conn):
    try:
        return {n: q for n, q in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'")}
    except Exception as e:  # noqa: BLE001
        _record_error("sqlite_master", e)
        return {}


def _ensure_trigger(conn, name, sql, existing):
    """ينشئ المشغّل أو يحدّثه فقط إذا تغيّر نصه (لا أوامر هيكلية مع كل تشغيل). لو فشل الإنشاء (SQLite أو libSQL)
    يُسجَّل الخطأ ويُعاد المشغّل السابق كما كان إن وُجد، ويكمل التشغيل. يرجع True عند النجاح."""
    old = existing.get(name)
    if old and _norm_sql(old) == _norm_sql(sql):
        return True
    try:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute(sql)
        return True
    except Exception as e:  # noqa: BLE001  ValueError من libsql أو sqlite3.Error: لا يوقف init_db
        _record_error(name, e)
        if old:
            try:
                conn.execute(old)   # الإبقاء على الحماية/التسجيل السابق بدل تركه بلا مشغّل
            except Exception:  # noqa: BLE001
                pass
        return False


def trigger_sql(conn, table):
    """نصا مشغلي التعديل والحذف لجدول مدقَّق {الاسم: الإنشاء}، أو {} لو الجدول غير موجود.
    تعبيرات SQL أساسية متوافقة مع SQLite و libSQL/Turso: بلا دوال بايثون وبلا 'localtime' (وقت السطر يُختم من بايثون
    في seal_pending)، و WHEN فقط عند وجود شرط."""
    label, ref, ignore, secret, cond = AUDITED[table]
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    if not cols:
        return {}
    tracked = [c for c in cols if c not in ignore and c != "created_by"]   # تعبئة المنشئ ليست تعديلاً
    changed = " || ".join(f"CASE WHEN OLD.{c} IS NOT NEW.{c} THEN {_sql_quote(c + ', ')} ELSE '' END" for c in tracked)
    when_u = " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in tracked) or "0"
    cond_old = f"({cond.replace('R.', 'OLD.')})" if cond else ""

    def body(action, old_json, new_json, ch, ref_alias):
        r = ref.replace("R.", f"{ref_alias}.")
        # سطر معلّق: المستخدم والواجهة والوقت والبصمة تُختم من بايثون قبل الحفظ (seal_pending)
        return (f"INSERT INTO audit_log (logged_at, username, source, action, doc_type, table_name, doc_ref, old_values, "
                f"new_values, changed_fields, row_hash) VALUES (datetime('now'), NULL, NULL, {_sql_quote(action)}, "
                f"{_sql_quote(label)}, {_sql_quote(table)}, CAST({r} AS TEXT), {old_json}, {new_json}, {ch}, NULL);")

    when_upd = f"({when_u})" + (f" AND {cond_old}" if cond_old else "")
    return {
        f"audit_{table}_u": (f"CREATE TRIGGER audit_{table}_u AFTER UPDATE ON {table} WHEN {when_upd} BEGIN "
                             + body(ACT_UPDATE, _json_expr("OLD", tracked, secret), _json_expr("NEW", tracked, secret),
                                    f"rtrim({changed or chr(39) * 2}, ', ')", "NEW") + " END"),
        f"audit_{table}_d": (f"CREATE TRIGGER audit_{table}_d AFTER DELETE ON {table} "
                             + (f"WHEN {cond_old} " if cond_old else "")
                             + "BEGIN " + body(ACT_DELETE, _json_expr("OLD", cols, secret), "NULL", "NULL", "OLD") + " END"),
    }


def _create_triggers(conn):
    """جدول السجل + مشغلات الحماية + مشغلات التعديل/الحذف لكل جدول مدقَّق. كل عبارة مستقلة: فشل واحدة (مثلاً عدم
    توافق في libSQL/Turso) يُسجَّل في TRIGGER_ERRORS وسجل الأخطاء ولا يوقف init_db ولا يمنع بقية المشغلات."""
    del TRIGGER_ERRORS[:]
    for stmt in AUDIT_TABLE_SQL:
        try:
            conn.execute(stmt)
        except Exception as e:  # noqa: BLE001
            _record_error(stmt.split("(")[0].strip()[:60], e)
    existing = _existing_triggers(conn)
    for name, sql in GUARD_TRIGGERS.items():
        _ensure_trigger(conn, name, sql, existing)
    for table in AUDITED:
        try:
            wanted = trigger_sql(conn, table)
        except Exception as e:  # noqa: BLE001
            _record_error(f"audit_{table}", e)
            continue
        for name, sql in wanted.items():
            _ensure_trigger(conn, name, sql, existing)


def setup_audit(conn):
    _create_triggers(conn)


def _register(conn):
    """للتوافق مع مشغلات قاعدة قديمة لم تُرقَّ بعد (sqlite3 فقط)."""
    if hasattr(conn, "create_function"):
        conn.create_function("audit_hash", 2, _hash)


def seal_pending(conn):
    """يختم سطور سجل التدقيق المعلّقة في المعاملة الجارية بترتيبها: المستخدم والواجهة ووقت بايثون المحلي لسطور
    المشغلات، ثم بصمة SHA-256 متسلسلة (نفس معادلة verify_audit_chain). آخر خطوة قبل الحفظ."""
    try:
        rows = conn.execute("SELECT log_id, logged_at, username, source, action, table_name, doc_ref, old_values, "
                            "new_values, doc_type, changed_fields FROM audit_log WHERE row_hash IS NULL "
                            "ORDER BY log_id").fetchall()
    except sqlite3.OperationalError:
        return
    if not rows:
        return
    prev = conn.execute("SELECT row_hash FROM audit_log WHERE row_hash IS NOT NULL AND log_id < ? "
                        "ORDER BY log_id DESC LIMIT 1", (rows[0][0],)).fetchone()
    prev = prev[0] if prev else None
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    user, src = E.current_user_name(), E.current_user_source()
    key = audit_key()
    for lid, ts, u, s, a, tn, rf, o, n, dt, ch in rows:
        if u is None:   # سطر من مشغّل: يُختم بالمستخدم الحالي ووقت البرنامج (لا وقت خادم Turso)
            ts, u, s = now, user, src
        h = _hash(prev, f"{ts}|{u}|{a}|{tn or ''}|{rf or ''}|{o or ''}|{n or ''}")   # المعادلة الأصلية كما هي
        mac = row_mac(key, lid, h, s, dt, ch) if key else None
        try:
            conn.execute("UPDATE audit_log SET logged_at=?, username=?, source=?, row_hash=?, row_mac=? WHERE log_id=?",
                         (ts, u, s, h, mac, lid))
        except sqlite3.OperationalError as e:   # قاعدة بلا العمود row_mac بعد: الختم الأصلي بدون توقيع
            if "row_mac" not in str(e):
                raise
            conn.execute("UPDATE audit_log SET logged_at=?, username=?, source=?, row_hash=? WHERE log_id=?",
                         (ts, u, s, h, lid))
        prev = h
    _ANCHOR_DIRTY.add(id(conn))


E.CONNECT_HOOKS.append(_register)
E.INIT_HOOKS.append(setup_audit)   # آخر وحدة تُهيأ: بعد إنشاء كل الجداول
E.FINALIZE_HOOKS.append(seal_pending)


def audit_event(conn, action, doc_type, doc_ref="", old=None, new=None, table_name="", changed="", user=None, source=None):
    """تسجيل حدث من المحرك (لقطة بنود مستند قبل/بعد، تصفير، استعادة، إعادة ترحيل، دخول/خروج، تصدير...).
    داخل نفس المعاملة. user/source: لأحداث تسبق تعيين المستخدم الحالي (مثل تسجيل الدخول)."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    u = user or E.current_user_name()
    src = source if source is not None else E.current_user_source()
    o = json.dumps(old, ensure_ascii=False, default=str) if old is not None else None
    n = json.dumps(new, ensure_ascii=False, default=str) if new is not None else None
    ref = str(doc_ref or "")
    try:   # البصمة تُحسب عند الختم قبل الحفظ (seal_pending) بترتيب السجل
        conn.execute("INSERT INTO audit_log (logged_at, username, source, action, doc_type, table_name, doc_ref, "
                     "old_values, new_values, changed_fields, row_hash) VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                     (ts, u, src, action, doc_type, table_name, ref, o, n, changed))
    except sqlite3.OperationalError:
        return


def clear_audit_log(conn, backup_name, deleted=None):
    """مسح سجل التدقيق بالكامل عند التصفير فقط (داخل معاملة التصفير وبعد نسخته الاحتياطية).
    يُرفع مشغل منع الحذف مؤقتاً ثم يُعاد فوراً، ويُصفَّر الترقيم، ويُكتب سطر افتتاحي يبدأ سلسلة بصمات جديدة.
    يرجع عدد السطور الممسوحة."""
    (n,) = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()
    conn.execute("DROP TRIGGER IF EXISTS audit_log_no_delete")
    conn.execute("DELETE FROM audit_log")
    for name, sql in GUARD_TRIGGERS.items():   # إعادة الحماية فوراً (نفس المشغلين)
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute(sql)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
        conn.execute("DELETE FROM sqlite_sequence WHERE name='audit_log'")
    force_anchor(conn)   # سلسلة جديدة مقصودة: المرساة تبدأ من السطر الافتتاحي بدل تنبيه «حذف آخر السجل»
    audit_event(conn, ACT_EVENT, "تصفير الحركات ومسح سجل التدقيق", "بداية سجل جديد",
                new={"backup": backup_name, "audit_rows_cleared": n,
                     "documents_deleted": sum((deleted or {}).values())})
    return n


def _chain_rows(conn):
    """سطور السجل للتحقق، مع row_mac لو العمود موجود (قاعدة لم تُرقَّ بعد: NULL)."""
    base = ("SELECT log_id, logged_at, username, action, table_name, doc_ref, old_values, new_values, row_hash, "
            "source, doc_type, changed_fields, {mac} FROM audit_log ORDER BY log_id")
    try:
        return conn.execute(base.format(mac="row_mac")).fetchall()
    except sqlite3.OperationalError as e:
        if "row_mac" not in str(e):
            raise
        return conn.execute(base.format(mac="NULL")).fetchall()


def _scan_chain(rows, key):
    """(سليم؟، أول رقم مخالف، إحصاء التوقيعات). السلسلة الأصلية تُفحص لكل السطور كما كانت؛ التوقيع يُفحص لكل سطر موقّع
    بالمفتاح الحالي (سطر موقّع بمفتاح آخر أو بلا مفتاح متاح يُعد «غير قابل للتحقق» لا «مزوّراً»)."""
    stats = dict(signed=0, first_signed=None, unsigned_after=0, other_key=0, unverified=0)
    prev, expect_id = None, None
    for lid, ts, u, a, tn, rf, o, n, h, src, dt, ch, mac in rows:
        if expect_id is not None and lid != expect_id:
            return False, lid, stats
        if _hash(prev, f"{ts}|{u}|{a}|{tn or ''}|{rf or ''}|{o or ''}|{n or ''}") != h:
            return False, lid, stats
        if mac:
            stats["signed"] += 1
            if stats["first_signed"] is None:
                stats["first_signed"] = lid
            state = _mac_state(key, mac, f"{lid}|{h}|{src or ''}|{dt or ''}|{ch or ''}")
            if state == "bad":
                return False, lid, stats
            if state == "other_key":
                stats["other_key"] += 1
            elif state == "no_key":
                stats["unverified"] += 1
        elif stats["first_signed"] is not None:
            stats["unsigned_after"] += 1
        prev, expect_id = h, lid + 1
    return True, None, stats


def verify_audit_chain():
    """يتحقق من سلسلة البصمات (والتوقيع المفتاحي للسطور الموقّعة): (سليم؟، عدد السجلات، أول رقم سجل مخالف أو None)."""
    with db() as conn:
        rows = _chain_rows(conn)
        triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'audit_log_no_%'")}
    ok, bad, _ = _scan_chain(rows, audit_key())
    if not ok:
        return False, len(rows), bad
    if {"audit_log_no_update", "audit_log_no_delete"} - triggers:
        return False, len(rows), None
    return True, len(rows), None


# ---------------------------------------------------------- المرساة الخارجية
def anchor_path():
    """ملف المرساة لقاعدة البيانات الحالية بعينها (اسمها + بصمة مسارها الكامل): قاعدتان في نفس المجلد لا تتشاركان مرساة."""
    db_path = os.path.abspath(E.DB_FILE) if E.DB_FILE else "turso"
    stem = os.path.splitext(os.path.basename(db_path))[0] or "db"
    tag = hashlib.sha256(os.path.normcase(db_path).encode("utf-8")).hexdigest()[:8]
    return os.path.join(E.DATA_DIR, f"{ANCHOR_PREFIX}{stem}_{tag}.json")


def read_anchor():
    """محتوى ملف المرساة (dict)، أو None لو غير موجود، أو {"corrupt": True} لو تالف."""
    try:
        with open(anchor_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {"corrupt": True}
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"corrupt": True}


def _anchor_payload(d):
    return f"anchor|{d.get('log_id')}|{d.get('row_hash')}|{d.get('mac_from')}"


def force_anchor(conn):
    """بداية سلسلة جديدة مقصودة داخل هذه المعاملة (تصفير / استعادة): بعد الحفظ تُستبدل المرساة بدل مقارنتها."""
    _ANCHOR_FORCE.add(id(conn))


def update_anchor(conn):
    """POST_COMMIT_HOOK: بعد حفظ معاملة ختمت سطوراً يُسجَّل آخر (رقم، بصمة) في ملف المرساة خارج القاعدة.
    تتقدم المرساة فقط (لا تعود لرقم أقدم من جلسة متزامنة) إلا عند بداية سلسلة جديدة مقصودة."""
    cid = id(conn)
    force = cid in _ANCHOR_FORCE
    if cid not in _ANCHOR_DIRTY and not force:
        return
    _ANCHOR_DIRTY.discard(cid)
    _ANCHOR_FORCE.discard(cid)
    try:
        head = conn.execute("SELECT log_id, row_hash, row_mac FROM audit_log WHERE row_hash IS NOT NULL "
                            "ORDER BY log_id DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError as e:
        if "row_mac" not in str(e):
            raise
        head = conn.execute("SELECT log_id, row_hash, NULL FROM audit_log WHERE row_hash IS NOT NULL "
                            "ORDER BY log_id DESC LIMIT 1").fetchone()
    if not head:
        return
    with _ANCHOR_LOCK:
        cur = read_anchor() or {}
        if not force and not cur.get("corrupt") and (cur.get("log_id") or 0) >= head[0]:
            return
        mac_from = None if force or cur.get("corrupt") else cur.get("mac_from")
        if mac_from is None and head[2]:
            mac_from = conn.execute("SELECT MIN(log_id) FROM audit_log WHERE row_mac IS NOT NULL").fetchone()[0]
        data = dict(log_id=head[0], row_hash=head[1], mac_from=mac_from,
                    updated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    db=os.path.basename(E.DB_FILE or "turso"))
        key = audit_key()
        data["sig"] = _mac(key, _anchor_payload(data)) if key else None
        path = anchor_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)


E.POST_COMMIT_HOOKS.append(update_anchor)


ANCHOR_STATES = {
    "ok": "المرساة الخارجية مطابقة لآخر سجل ✓",
    "missing": "لا توجد مرساة خارجية بعد (تُنشأ مع أول عملية مسجلة؛ على Streamlit Cloud تُفقد مع إعادة التشغيل)",
    "corrupt": "ملف المرساة الخارجية تالف أو غير مقروء",
    "bad_sig": "توقيع ملف المرساة غير صحيح: الملف عُدّل خارج البرنامج",
    "behind": "السجل أقصر من المرساة: حُذفت آخر السطور أو استُبدلت القاعدة بنسخة أقدم خارج البرنامج",
    "mismatch": "بصمة السطر المسجّل في المرساة تغيّرت: السجل أُعيد كتابته خارج البرنامج",
    "mac_stripped": "سطور موقّعة سابقاً أصبحت بلا توقيع: التوقيعات نُزعت خارج البرنامج",
}


def _anchor_state(conn, anchor, key):
    if anchor is None:
        return "missing"
    if anchor.get("corrupt"):
        return "corrupt"
    if anchor.get("sig") and key is not None and _mac_state(key, anchor["sig"], _anchor_payload(anchor)) == "bad":
        return "bad_sig"
    lid = anchor.get("log_id")
    try:
        row = conn.execute("SELECT row_hash, row_mac FROM audit_log WHERE log_id=?", (lid,)).fetchone()
    except sqlite3.OperationalError:
        row = conn.execute("SELECT row_hash, NULL FROM audit_log WHERE log_id=?", (lid,)).fetchone()
    if row is None:
        return "behind"
    if row[0] != anchor.get("row_hash"):
        return "mismatch"
    mf = anchor.get("mac_from")
    if mf is not None:
        try:
            r = conn.execute("SELECT row_mac FROM audit_log WHERE log_id=?", (mf,)).fetchone()
        except sqlite3.OperationalError:
            r = (None,)
        if r is None or not r[0]:
            return "mac_stripped"
    return "ok"


def audit_integrity_status():
    """تقرير السلامة الكامل لصفحة التدقيق (قراءة فقط): السلسلة، التوقيع المفتاحي، والمرساة الخارجية.
    dict(chain_ok, rows, bad, triggers_ok, key_set, key_short, key_id, signed, first_signed, unsigned_after, other_key,
         unverified, anchor, anchor_text, anchor_info)."""
    key = audit_key()
    raw_key = (os.environ.get(AUDIT_KEY_ENV) or "").strip()
    with db() as conn:
        rows = _chain_rows(conn)
        triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'audit_log_no_%'")}
        anchor = read_anchor()
        a_state = _anchor_state(conn, anchor, key)
    ok, bad, stats = _scan_chain(rows, key)
    return dict(chain_ok=ok, rows=len(rows), bad=bad,
                triggers_ok=not ({"audit_log_no_update", "audit_log_no_delete"} - triggers),
                key_set=key is not None, key_short=bool(raw_key) and key is None,
                key_id=key_id(key) if key else "", anchor=a_state, anchor_text=ANCHOR_STATES[a_state],
                anchor_info={k: anchor.get(k) for k in ("log_id", "updated_at", "mac_from")} if anchor and not anchor.get("corrupt") else {},
                **stats)


def missing_audit_triggers():
    """مشغلات التدقيق المتوقعة وغير الموجودة في القاعدة الحالية (مثلاً تعذّر إنشاؤها على Turso)، مع سبب آخر تهيئة إن
    عُرف: [(الاسم، السبب)]. قائمة فارغة = التسجيل التلقائي يعمل على كل الجداول المدقَّقة."""
    with db() as conn:
        have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    want = list(GUARD_TRIGGERS) + [f"audit_{t}_{k}" for t in AUDITED if t in tables for k in ("u", "d")]
    why = dict(TRIGGER_ERRORS)
    return [(n, why.get(n, "")) for n in want if n not in have]


def _diff_text(old, new):
    try:
        o = json.loads(old) if old else {}
        n = json.loads(new) if new else {}
    except (TypeError, ValueError):
        return ""
    if not isinstance(o, dict) or not isinstance(n, dict):
        return ""
    return " | ".join(f"{k}: {o.get(k)} ← {n.get(k)}" for k in n if o.get(k) != n.get(k))


def list_audit_log(d_from=None, d_to=None, user="", doc_type="", action="", q="", limit=2000):
    """[(رقم، التوقيت، المستخدم، الواجهة، العملية، نوع المستند، الرقم، الحقول المتغيرة، قبل، بعد)] الأحدث أولاً."""
    where, args = ["1=1"], []
    if d_from:
        where.append("logged_at >= ?")
        args.append(d_from)
    if d_to:
        where.append("logged_at <= ?")
        args.append(d_to + " 23:59:59")
    for col, v in (("username", user), ("doc_type", doc_type), ("action", action)):
        if v:
            where.append(f"{col} = ?")
            args.append(v)
    if q:
        where.append("(COALESCE(doc_ref,'') LIKE ? OR COALESCE(old_values,'') LIKE ? OR COALESCE(new_values,'') LIKE ?)")
        args += [f"%{q}%"] * 3
    with db() as conn:
        try:
            rows = conn.execute(f"SELECT log_id, logged_at, COALESCE(username,''), COALESCE(source,''), action, "
                                f"COALESCE(doc_type,''), COALESCE(doc_ref,''), COALESCE(changed_fields,''), "
                                f"COALESCE(old_values,''), COALESCE(new_values,'') FROM audit_log WHERE {' AND '.join(where)} "
                                f"ORDER BY log_id DESC LIMIT ?", args + [int(limit)]).fetchall()
        except sqlite3.OperationalError:
            return []
    return rows


def audit_filter_options():
    with db() as conn:
        try:
            users = [r[0] for r in conn.execute("SELECT DISTINCT username FROM audit_log WHERE username IS NOT NULL ORDER BY 1")]
            types = [r[0] for r in conn.execute("SELECT DISTINCT doc_type FROM audit_log WHERE doc_type IS NOT NULL ORDER BY 1")]
        except sqlite3.OperationalError:
            return [], []
    return users, types


def audit_report(**filters):
    rows = list_audit_log(**filters)
    out = [(r[0], r[1], r[2], {"web": "الويب", "desktop": "سطح المكتب"}.get(r[3], r[3] or "-"), r[4], r[5], r[6],
            r[7] or ("كل الحقول" if r[4] == ACT_DELETE else ""), _diff_text(r[8], r[9]) or r[8][:300], r[9][:300])
           for r in rows]
    cols = [("رقم السجل", "i"), ("التوقيت", "t"), ("المستخدم", "t"), ("الواجهة", "t"), ("العملية", "t"), ("نوع المستند", "t"),
            ("رقم المستند", "t"), ("الحقول المتغيرة", "t"), ("القيمة قبل ← بعد", "t"), ("القيمة بعد (كاملة)", "t")]
    ok, n, bad = verify_audit_chain()
    notes = ["السجل غير قابل للتعديل أو الحذف، ومحمي بسلسلة بصمات SHA-256.",
             f"فحص سلامة السلسلة: {'سليمة ✓' if ok else 'تنبيه: تلاعب محتمل عند السجل ' + str(bad)} ({n} سجل)."]
    return Report("سجل التدقيق والرقابة الداخلية", cols, out, None, notes, "")


# ============================================================
# أحداث الجلسات والتصدير
# ============================================================
SOURCE_LABELS = {"web": "الويب", "desktop": "سطح المكتب", "test": "اختبار", "": "النظام"}


def source_label(src):
    return SOURCE_LABELS.get(src or "", src or "-")


def record_session_event(action, username, source="", detail=None):
    """دخول/خروج/انتهاء جلسة من الواجهة (الدخول الناجح والفاشل يُسجَّلان من authenticate نفسها)."""
    with db() as conn:
        audit_event(conn, action, "جلسة مستخدم", username or "-", new=detail or None, user=username or None,
                    source=source)


def record_export(filename, label=""):
    """تصدير ملف (Excel / PDF) بواسطة المستخدم الحالي: لا يمنع التصدير لو تعذّر التسجيل."""
    try:
        with db() as conn:
            audit_event(conn, ACT_EXPORT, "تصدير ملف", filename, new={"file": filename, "label": label})
    except Exception as e:  # noqa: BLE001
        E.log_error(e, "audit export")


# ============================================================
# تفاصيل سطر السجل (نافذة الفحص المبسطة) ونشاط كل المستخدمين في يوم
# ============================================================
FIELD_LABELS = {
    "invoice_id": "رقم الفاتورة (داخلي)", "invoice_no": "رقم الفاتورة", "invoice_date": "تاريخ الفاتورة",
    "purchase_id": "رقم فاتورة الشراء (داخلي)", "purchase_date": "تاريخ فاتورة الشراء", "supplier_ref": "رقم فاتورة المورد",
    "customer_code": "كود العميل", "customer_name": "اسم العميل", "supplier_code": "كود المورد", "supplier_name": "اسم المورد",
    "subtotal": "الصافي قبل الضريبة", "vat_amount": "ضريبة القيمة المضافة", "total_amount": "الإجمالي",
    "paid_amount": "المسدد", "status": "الحالة", "notes": "ملاحظات", "description": "البيان", "memo": "بيان السطر",
    "entry_id": "رقم القيد", "entry_date": "تاريخ القيد", "source_type": "نوع المصدر", "source_id": "رقم المصدر",
    "trans_id": "رقم السند", "trans_date": "تاريخ السند", "trans_type": "نوع السند", "amount": "المبلغ",
    "party_code": "كود الطرف", "party_name": "اسم الطرف", "category": "التصنيف", "bank_account": "الخزينة / البنك",
    "account_code": "رقم الحساب", "account_name": "اسم الحساب", "account_type": "نوع الحساب", "parent_code": "الحساب الأب",
    "debit": "مدين", "credit": "دائن", "is_group": "حساب تجميعي",
    "partner_code": "كود العميل/المورد", "name": "الاسم", "phone": "الهاتف", "address": "العنوان", "vat_no": "الرقم الضريبي",
    "is_customer": "عميل؟", "is_supplier": "مورد؟", "opening_debit": "رصيد افتتاحي مدين", "opening_credit": "رصيد افتتاحي دائن",
    "opening_date": "تاريخ الرصيد الافتتاحي", "credit_limit": "حد الائتمان", "active": "نشط؟", "is_active": "نشط؟",
    "item_code": "كود الصنف", "item_name": "اسم الصنف", "unit": "الوحدة", "quantity": "الكمية", "cost_price": "سعر التكلفة",
    "sale_price": "سعر البيع", "opening_qty": "كمية أول المدة", "opening_cost": "تكلفة أول المدة", "unit_price": "سعر الوحدة",
    "unit_cost": "تكلفة الوحدة", "discount": "الخصم", "return_id": "رقم المرتجع", "return_date": "تاريخ المرتجع",
    "return_type": "نوع المرتجع", "reason": "السبب", "discount_id": "رقم الإشعار (داخلي)", "discount_no": "رقم الإشعار",
    "discount_date": "تاريخ الإشعار", "kind": "النوع", "order_id": "رقم الأمر", "order_date": "تاريخ الأمر",
    "delivery_id": "رقم إذن التسليم", "delivery_date": "تاريخ التسليم", "receipt_id": "رقم إذن الاستلام",
    "receipt_date": "تاريخ الاستلام", "asset_code": "كود الأصل", "asset_name": "اسم الأصل", "cost": "التكلفة",
    "useful_life": "العمر الإنتاجي", "username": "اسم الدخول", "full_name": "الاسم الكامل", "is_admin": "مدير؟",
    "permissions": "الصلاحيات", "password_hash": "كلمة المرور", "closure_date": "تاريخ الإغلاق", "file_name": "اسم الملف",
    "doc_type": "نوع المستند", "doc_id": "رقم المستند", "data": "محتوى الملف", "created_by": "أنشأه", "created_at": "وقت الإنشاء",
    "rep_code": "كود المندوب", "rep_id": "المندوب", "period": "الفترة", "line_key": "البند", "next_value": "الرقم التالي",
    "count_no": "رقم الجرد", "count_date": "تاريخ الجرد", "book_qty": "الكمية الدفترية", "counted_qty": "الكمية الفعلية",
    "diff": "الفرق", "line_id": "رقم السطر", "file": "الملف", "label": "الوصف", "reason_text": "السبب",
}


def field_label(key):
    return FIELD_LABELS.get(key, key)


def _loads(v):
    if v in (None, ""):
        return None
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return v


def _fmt_val(v):
    if v is None or v == "":
        return "—"
    if isinstance(v, float):
        return f"{v:,.2f}" if abs(v - round(v)) > 1e-9 else f"{int(round(v)):,}"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def _attention(action, table, fields):
    """سبب لفت الانتباه (نص فارغ = عادي): حذف، دخول فاشل، صلاحيات/بيانات دخول، إيقاف/إخفاء، أحداث حساسة."""
    if action == ACT_DELETE:
        return "حذف بيانات"
    if action == ACT_LOGIN_FAIL:
        return "محاولة دخول فاشلة"
    if table in ("users", "company_profile", "chart_of_accounts", "sequences", "attachments", "daily_closures",
                 "cash_closures") and action == ACT_UPDATE:
        return "تعديل بيانات حساسة"
    if {"active", "is_active", "status"} & set(fields or ()):
        return "تغيير حالة / إيقاف أو إخفاء"
    return ""


def explain_entry(d):
    """جملة عربية مبسطة تشرح السطر."""
    who, where = d["user"] or "النظام", source_label(d["source"])
    doc = f"{d['doc_type'] or 'مستند'}" + (f" رقم {d['doc_ref']}" if d.get("doc_ref") else "")
    a = d["action"]
    if a == ACT_UPDATE:
        ch = [f"«{c['label']}» من {c['before']} إلى {c['after']}" for c in d["fields"] if c["changed"]]
        body = f"عدّل {doc}، وغيّر {len(ch)} حقل" + (": " + "، ".join(ch[:6]) + (" …" if len(ch) > 6 else "") if ch else "")
    elif a == ACT_DELETE:
        body = f"حذف {doc} نهائياً؛ القيم المحذوفة محفوظة في عمود «قبل»"
    elif a == ACT_CREATE:
        body = f"أنشأ {doc}"
    elif a == ACT_LOGIN:
        body = "سجّل الدخول إلى النظام"
    elif a == ACT_LOGIN_FAIL:
        body = "حاول الدخول بكلمة مرور أو حساب غير صحيح"
    elif a == ACT_LOGOUT:
        body = "سجّل الخروج / انتهت جلسته"
    elif a == ACT_EXPORT:
        body = f"صدّر الملف «{d.get('doc_ref') or '-'}»"
    else:
        body = f"نفّذ حدثاً إدارياً: {doc}"
    return f"في {d['at']} قام المستخدم «{who}» من {where} بالتالي: {body}."


def _fields(old, new, changed_csv, secret=()):
    o = old if isinstance(old, dict) else {}
    n = new if isinstance(new, dict) else {}
    changed = {c.strip() for c in (changed_csv or "").split(",") if c.strip()}
    keys = list(dict.fromkeys(list(o) + list(n)))
    rows = []
    for k in keys:
        b, a = o.get(k), n.get(k)
        is_ch = (k in changed) if changed else (bool(o) and bool(n) and b != a)
        rows.append(dict(key=k, label=field_label(k), before=_fmt_val(b) if o else "—",
                         after=_fmt_val(a) if n else "—", changed=is_ch))
    rows.sort(key=lambda r: not r["changed"])   # الحقول المتغيرة أولاً
    return rows


def audit_entry_detail(log_id):
    """كل تفاصيل سطر في السجل بشكل مقروء: البيانات الوصفية + جدول الحقول (قبل/بعد) + لقطات البنود + شرح عربي."""
    with db() as conn:
        r = conn.execute("SELECT log_id, logged_at, COALESCE(username,''), COALESCE(source,''), action, COALESCE(doc_type,''), "
                         "COALESCE(table_name,''), COALESCE(doc_ref,''), old_values, new_values, COALESCE(changed_fields,''), "
                         "COALESCE(row_hash,'') FROM audit_log WHERE log_id=?", (int(log_id),)).fetchone()
    if r is None:
        return None
    old, new = _loads(r[8]), _loads(r[9])
    d = dict(log_id=r[0], at=r[1], user=r[2], source=r[3], source_label=source_label(r[3]), action=r[4], doc_type=r[5],
             table=r[6], doc_ref=r[7], changed_csv=r[10], hash=r[11], old=old, new=new,
             fields=_fields(old, new, r[10]) if isinstance(old, dict) or isinstance(new, dict) else [],
             old_rows=old if isinstance(old, list) else None, new_rows=new if isinstance(new, list) else None)
    d["attention"] = _attention(d["action"], d["table"], [f["key"] for f in d["fields"] if f["changed"]])
    d["explain"] = explain_entry(d)
    return d


def _creation_tables(conn):
    """جداول مدقَّقة فيها created_by و created_at: {الجدول: (اسم المستند، تعبير الرقم)}."""
    out = {}
    for t, (label, ref, *_r) in AUDITED.items():
        cols = {c[1] for c in conn.execute(f"PRAGMA table_info({t})")}
        if {"created_by", "created_at"} <= cols:
            out[t] = (label, ref.replace("R.", ""))
    return out


def _utc_bounds(day):
    """حدود اليوم المحلي بتوقيت UTC (created_at = CURRENT_TIMESTAMP بتوقيت UTC، وسجل التدقيق بالتوقيت المحلي)."""
    from datetime import timedelta, timezone
    start = datetime.fromisoformat(str(day)[:10])
    fmt = "%Y-%m-%d %H:%M:%S"
    to_utc = lambda x: x.astimezone().astimezone(timezone.utc).strftime(fmt)  # noqa: E731
    return to_utc(start), to_utc(start + timedelta(days=1))


def _utc_to_local(ts):
    from datetime import timezone
    try:
        return datetime.fromisoformat(str(ts)[:19]).replace(tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return str(ts or "")


def creation_detail(table, rowid):
    """تفاصيل مستند أُنشئ (من نشاط اليوم): القيم الحالية في عمود «بعد»، و«قبل» فارغ."""
    if table not in AUDITED:
        return None
    with db() as conn:
        tables = _creation_tables(conn)
        if table not in tables:
            return None
        label, ref = tables[table]
        cols = [c[1] for c in conn.execute(f"PRAGMA table_info({table})")]
        row = conn.execute(f"SELECT CAST({ref} AS TEXT), {', '.join(cols)} FROM {table} WHERE rowid=?",
                           (int(rowid),)).fetchone()
    if row is None:
        return None
    ref_val, vals = row[0], dict(zip(cols, row[1:]))
    secret = AUDITED[table][3]
    new = {k: (SECRET_TEXT if k in secret and v is not None else v) for k, v in vals.items()}
    d = dict(log_id=None, at=_utc_to_local(vals.get("created_at")), user=E.created_by_label(vals.get("created_by")),
             source="", source_label="-", action=ACT_CREATE, doc_type=label, table=table, doc_ref=str(ref_val or rowid),
             changed_csv="", hash="", old=None, new=new, fields=_fields(None, new, ""), old_rows=None, new_rows=None,
             rowid=int(rowid), attention="")
    d["explain"] = explain_entry(d)
    return d


def daily_activity(day, user=""):
    """كل ما فعله كل المستخدمين في يوم (أو مستخدم واحد): الدخول والخروج والمحاولات الفاشلة، الإنشاء، التعديل،
    الحذف، التصدير والأحداث الإدارية. [dict(at, user, source, action, doc_type, doc_ref, summary, attention, step)]
    مرتبة زمنياً (الأحدث أولاً). step: {"t":"audit","id":log_id} أو {"t":"audit","tbl":جدول,"row":rowid}."""
    day = str(day)[:10]
    out = []
    with db() as conn:
        try:
            args = [day, day + " 23:59:59"] + ([user] if user else [])
            rows = conn.execute("SELECT log_id, logged_at, COALESCE(username,''), COALESCE(source,''), action, "
                                "COALESCE(doc_type,''), COALESCE(table_name,''), COALESCE(doc_ref,''), "
                                "COALESCE(changed_fields,''), old_values, new_values FROM audit_log "
                                "WHERE logged_at >= ? AND logged_at <= ?" + (" AND username = ?" if user else "")
                                + " ORDER BY log_id DESC", args).fetchall()
        except sqlite3.OperationalError:
            rows = []
        for lid, at, u, src, act, dt, tbl, ref, ch, o, n in rows:
            fields = [c.strip() for c in ch.split(",") if c.strip()]
            summary = ("الحقول: " + "، ".join(field_label(f) for f in fields)) if fields else \
                (_diff_text(o, n)[:160] if act == ACT_UPDATE else (_fmt_val(_loads(n))[:160] if n else ""))
            out.append(dict(at=at, user=u or "النظام", source=source_label(src), action=act, doc_type=dt, doc_ref=ref,
                            summary=summary, attention=_attention(act, tbl, fields), step={"t": "audit", "id": lid}))
        a, b = _utc_bounds(day)
        for t, (label, ref) in _creation_tables(conn).items():
            q = f"SELECT rowid, created_at, created_by, CAST({ref} AS TEXT) FROM {t} WHERE created_at >= ? AND created_at < ?"
            qa = [a, b]
            if user:
                q += " AND created_by = ?"
                qa.append(user)
            try:
                for rid, ca, by, rf in conn.execute(q, qa):
                    out.append(dict(at=_utc_to_local(ca), user=E.created_by_label(by), source="-", action=ACT_CREATE,
                                    doc_type=label, doc_ref=rf or str(rid), summary="مستند جديد", attention="",
                                    step={"t": "audit", "tbl": t, "row": rid}))
            except sqlite3.OperationalError:
                continue
    out.sort(key=lambda r: r["at"], reverse=True)
    return out


def activity_summary(rows):
    """ملخص لكل مستخدم: [(المستخدم، دخول، إنشاء، تعديل، حذف، تصدير، أحداث أخرى، تنبيهات، أول نشاط، آخر نشاط)]."""
    agg = {}
    for r in rows:
        a = agg.setdefault(r["user"], dict(login=0, create=0, update=0, delete=0, export=0, other=0, flag=0,
                                           first=r["at"], last=r["at"]))
        key = {ACT_LOGIN: "login", ACT_CREATE: "create", ACT_UPDATE: "update", ACT_DELETE: "delete",
               ACT_EXPORT: "export"}.get(r["action"], "other")
        a[key] += 1
        a["flag"] += bool(r["attention"])
        a["first"], a["last"] = min(a["first"], r["at"]), max(a["last"], r["at"])
    return [(u, v["login"], v["create"], v["update"], v["delete"], v["export"], v["other"], v["flag"], v["first"], v["last"])
            for u, v in sorted(agg.items(), key=lambda x: -sum(v for k, v in x[1].items() if k not in ("first", "last")))]
