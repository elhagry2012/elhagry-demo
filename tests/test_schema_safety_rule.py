# -*- coding: utf-8 -*-
"""قاعدة سلامة الهيكل (docs/schema-safety.md): التحديث لا يكسر قاعدة بيانات قائمة، محلية أو على Turso.
أي ترحيل يجب أن يكون متكرراً بأمان، إضافياً متوافقاً للخلف، متوافقاً مع Turso، ومنفصلاً عن تعديل البيانات التلقائي،
ولا يمس معادلة بصمة سجل التدقيق. هذه الاختبارات تفرض القاعدة آلياً."""
import inspect
import os
import re
import sqlite3

from conftest import ROOT
from elhagry_core import audit as A
from elhagry_core import engine as E


def test_rule_is_documented():
    text = open(os.path.join(ROOT, "docs", "schema-safety.md"), encoding="utf-8").read()
    for must in ("Turso", "Idempotent", "Additive", "backfill", "Audit-chain safe", "test_schema_safety_rule.py"):
        assert must in text, must


def test_new_columns_are_additive_only():
    """أعمدة الترحيل: بلا PRIMARY KEY/UNIQUE/REFERENCES (لا يدعمها ADD COLUMN بأمان)، وNOT NULL فقط مع DEFAULT."""
    seen = set()
    for table, col, ddl in E.NEW_COLUMNS:
        assert (table, col) not in seen, f"عمود مكرر في NEW_COLUMNS: {table}.{col}"
        seen.add((table, col))
        u = ddl.upper()
        assert not re.search(r"PRIMARY\s+KEY|UNIQUE|REFERENCES|AUTOINCREMENT", u), f"{table}.{col}: {ddl}"
        if "NOT NULL" in u:
            assert "DEFAULT" in u, f"{table}.{col}: NOT NULL بلا DEFAULT يكسر الصفوف القائمة"


def test_startup_migrations_never_drop_rename_or_rewrite_data():
    """الترحيل التلقائي عند التشغيل لا يحذف ولا يعيد تسمية جدولاً/عموداً، ولا يعدّل/يحذف بيانات الأعمال."""
    for fn in (E.ensure_new_columns, E._schema_guard, E.migrate_schema):
        src = inspect.getsource(fn).upper()
        for bad in ("DROP TABLE", "DROP COLUMN", "RENAME", "DELETE FROM", "UPDATE "):
            assert bad not in src, f"{fn.__name__}: {bad}"
    for _, _, sql in E.GUARD_INDEXES + E.SCHEMA_GUARD_TRIGGERS:
        assert "IF NOT EXISTS" in sql.upper()


def test_schema_triggers_are_turso_safe():
    """لا مشغلات تستدعي دوال بايثون (libSQL بلا create_function)."""
    for _, _, sql in E.SCHEMA_GUARD_TRIGGERS:
        for udf in ("app_user(", "audit_hash(", "app_now("):
            assert udf not in sql


def test_init_db_is_idempotent_and_keeps_every_row(erp):
    F = erp
    F.save_partner_record("customer", None, "عميل ثابت")

    def snapshot():
        with F.db() as conn:
            schema = sorted(conn.execute("SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"))
            counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                      for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                               "AND name NOT LIKE 'sqlite_%'")}
            audit = conn.execute("SELECT log_id, row_hash FROM audit_log ORDER BY log_id").fetchall()
        return schema, counts, audit
    F.init_db()
    a = snapshot()
    F.init_db()
    b = snapshot()
    assert a == b
    with F.db() as conn:
        assert E.ensure_new_columns(conn) == 0
    assert F.verify_audit_chain()[0]


def test_old_db_without_new_columns_is_upgraded_in_place(erp):
    """قاعدة قديمة بلا الأعمدة/المشغلات الجديدة (حال Turso قبل النشر): أول اتصال يكملها، والسجل يبقى سليماً."""
    F = erp
    F.save_partner_record("customer", None, "قبل الترقية")
    con = sqlite3.connect(E.DB_FILE)
    for trg in ("users_session_bump", "audit_users_u", "audit_users_d"):   # مشغلات الإصدار السابق لا تعرف العمود
        con.execute(f"DROP TRIGGER IF EXISTS {trg}")
    for t, c in (("users", "session_version"), ("audit_log", "row_mac")):
        con.execute(f"ALTER TABLE {t} DROP COLUMN {c}")
    con.commit()
    con.close()
    E._SCHEMA_CHECKED.clear()
    with F.db() as conn:
        assert {"session_version"} <= {r[1] for r in conn.execute("PRAGMA table_info(users)")}
        assert {"row_mac"} <= {r[1] for r in conn.execute("PRAGMA table_info(audit_log)")}
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='users_session_bump'").fetchone()
    assert F.verify_audit_chain()[0]
    F.init_db()   # التهيئة التالية تعيد مشغلات التدقيق بهيكلها الجديد
    assert not F.missing_audit_triggers() and F.verify_audit_chain()[0]
    user = F.authenticate(F.main_admin_user(), os.environ["ELHAGRY_ADMIN_PASSWORD"])
    assert F.session_user(user) is not None


def test_audit_row_hash_formula_is_pinned():
    """معادلة البصمة الأصلية ثابتة للأبد: تغييرها يُبطل كل السجلات القائمة."""
    import hashlib
    payload = "2026-12-19 10:00:00|owner|تعديل|users|owner|{}|{}"
    assert A._hash(None, payload) == hashlib.sha256(("|" + payload).encode("utf-8")).hexdigest()
    assert A._hash("abc", "x") == hashlib.sha256(b"abc|x").hexdigest()
    src = inspect.getsource(A.seal_pending) + inspect.getsource(A._scan_chain)
    assert src.count("f\"{ts}|{u}|{a}|{tn or ''}|{rf or ''}|{o or ''}|{n or ''}\"") == 2
