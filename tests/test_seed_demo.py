# -*- coding: utf-8 -*-
"""سكربت بيانات العرض: بيانات متوازنة بلا أخطاء، ورفض العمل على Turso أو قاعدة غير فارغة، و--ensure لا يمس شركة أخرى."""
import importlib.util
import os
import sqlite3
from datetime import date, timedelta

import pytest

from conftest import ROOT, TEST_ADMIN_PASSWORD


@pytest.fixture
def demo(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("seed_demo", os.path.join(ROOT, "scripts", "seed_demo.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for k in ("ELHAGRY_DATA_DIR", "ELHAGRY_DB", "ELHAGRY_CLIENT", "ELHAGRY_TURSO_URL", "ELHAGRY_ADMIN_USER", "ELHAGRY_ADMIN_PASSWORD",
              "ELHAGRY_DEMO_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(mod, "ROOT", str(tmp_path))
    monkeypatch.setattr(mod, "DEMO_DIR", str(tmp_path / "demo"))
    monkeypatch.setattr(mod, "DB_PATH", str(tmp_path / "demo" / "accounting.db"))
    monkeypatch.setattr(mod, "ROOT_ENV", str(tmp_path / ".env"))
    monkeypatch.setattr(mod, "load_engine", lambda: pytest.fail("لا يجوز فتح المحرك"))
    (tmp_path / "demo").mkdir()
    return mod, tmp_path


def test_seeded_books_are_consistent(erp, demo):
    F, mod = erp, demo[0]
    mod.seed(F, date.today() - timedelta(days=mod.DAYS))
    assert mod.problems(F) == []
    start = (date.today() - timedelta(days=mod.DAYS)).isoformat()
    f = F.income_figures(start, F.today())
    assert f["net_sales"] > 0 and f["net_profit"] > 0 and f["stock_value"] > 0
    assert all(abs(r[3]) < 0.05 for r in F.ledger_reconciliation(F.today()))
    with F.db() as conn:
        assert min(o + i - x for o, i, x in F.cash_movements(conn).values()) > 0
        assert conn.execute("SELECT MIN(quantity) FROM inventory").fetchone()[0] >= 0


def test_refuses_turso_from_environment_or_env_file(demo, monkeypatch):
    mod, tmp = demo
    assert mod.refusal() is None
    monkeypatch.setenv("ELHAGRY_TURSO_URL", "libsql://example.invalid")
    assert "ELHAGRY_TURSO_URL" in mod.refusal() and mod.main([]) == 1
    monkeypatch.delenv("ELHAGRY_TURSO_URL")
    (tmp / ".env").write_text("ELHAGRY_TURSO_URL=\n", encoding="utf-8")
    assert mod.refusal() is None                                   # سطر فارغ من النموذج: غير مضبوط
    (tmp / ".env").write_text("ELHAGRY_TURSO_URL=libsql://example.invalid\n", encoding="utf-8")
    assert "example" not in mod.refusal() and mod.main([]) == 1    # الرسالة لا تكشف القيمة


def test_refuses_non_empty_database_and_ensure_is_idempotent(demo):
    mod, tmp = demo
    conn = sqlite3.connect(mod.DB_PATH)
    conn.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    before = open(mod.DB_PATH, "rb").read()
    assert mod.demo_state() == "other" and mod.main([]) == 1 and mod.main(["--ensure"]) == 1
    assert open(mod.DB_PATH, "rb").read() == before
    conn.execute("INSERT INTO app_settings VALUES (?, '1')", (mod.SEEDED_KEY,))
    conn.commit()
    conn.close()
    assert mod.demo_state() == "ready" and mod.main(["--ensure"]) == 0 and mod.main([]) == 1


@pytest.mark.parametrize("env", ["ELHAGRY_CLIENT=acme\n", "ELHAGRY_ADMIN_USER=x\n", "ELHAGRY_TURSO_URL=libsql://example.invalid\n"])
def test_ensure_leaves_other_companies_alone(demo, env):
    mod, tmp = demo
    (tmp / ".env").write_text(env, encoding="utf-8")
    assert mod.main(["--ensure"]) == 0 and os.listdir(tmp / "demo") == []


def test_reset_users_creates_admin_and_read_only_viewer(erp, demo):
    F, mod = erp, demo[0]
    F.set_setting(mod.SEEDED_KEY, "1")
    logins = mod.reset_users(F, "Demo.Boss", "Chosen-Pass-1")
    assert logins[0] == ("مدير", "Demo.Boss", "Chosen-Pass-1") and len(logins) == 3
    for role, name, pw in logins:
        user = F.authenticate(name, pw)
        assert user["is_admin"] == (role == "مدير")
        with pytest.raises(F.UserError):
            F.authenticate(name, pw + "x")
    # مستخدم العرض: لا مفتاح كتابة، والمحرك نفسه يرفض
    perms = F.authenticate(*logins[-1][1:])["perms"]
    assert not [p for p in perms if p.endswith(("_create", "_cancel", ".discount", ".invoices", ".receipt", ".payment"))
                and p != "purchase.receipt"]
    assert not perms & {"modify", "import", "journal", "returns", "assets", "closure", "company", "inventory", "coa",
                        "customers", "suppliers", "reps", "planning", "discounts"}
    F.set_current_user(mod.VIEWER, "web", user=F.authenticate(*logins[-1][1:]))
    with pytest.raises(F.UserError):
        F.save_voucher("صرف", F.today(), F.BANK_ACCOUNTS[0], F.CAT_EXPENSE, ("52012", "x"), 1.0, None, "x")
    # إعادة التشغيل: نفس المستخدمين بكلمات جديدة، والقديمة تتوقف، والقفل يُفك
    with F.db() as conn:
        conn.execute("UPDATE users SET failed_attempts=9, locked_until='2999-01-01 00:00:00' WHERE username=?", (mod.VIEWER,))
    again = mod.reset_users(F)
    assert F.authenticate(*again[-1][1:]) and again[-1][2] != logins[-1][2]
    with pytest.raises(F.UserError):
        F.authenticate(*logins[-1][1:])
    assert F.authenticate("Demo.Boss", "Chosen-Pass-1")        # المدير الإضافي لا يُمس ما لم يُطلب
    with pytest.raises(F.UserError):
        mod.reset_users(F, mod.VIEWER)


def test_boot_fills_only_a_new_database_and_follows_secrets(erp, demo):
    F, mod = erp, demo[0]
    count = lambda: F.fetch_dashboard_metrics()["sales"]   # noqa: E731
    F.set_current_user(None)
    mod.boot_demo(F, "Boss-Pass-1", "View-Pass-1")         # القاعدة فيها المدير التلقائي وحده: تُعد جديدة
    assert count() > 0 and F._CURRENT_PERMS.get() is None   # لا صلاحية مدير متبقية في جلسة الزائر
    assert F.authenticate(mod.DEFAULT_ADMIN, "Boss-Pass-1")["is_admin"]
    assert not F.authenticate(mod.VIEWER, "View-Pass-1")["is_admin"]
    saved = open(os.path.join(F.DATA_DIR, F.INITIAL_PASSWORD_FILE), encoding="utf-8").read()
    assert "Boss-Pass-1" not in saved and "View-Pass-1" not in saved
    before = count()
    mod.boot_demo(F, None, "View-Pass-2")                   # تغيير Secrets لاحقاً: كلمة المرور فقط
    assert count() == before
    assert F.authenticate(mod.VIEWER, "View-Pass-2") and F.authenticate(mod.DEFAULT_ADMIN, "Boss-Pass-1")
    with pytest.raises(F.UserError):
        F.authenticate(mod.VIEWER, "View-Pass-1")
    with pytest.raises(F.UserError, match=mod.VIEWER_PW_KEY):
        mod.check_passwords(F, "Boss-Pass-1", "short")


def test_boot_restores_admin_login_and_keeps_open_sessions(erp, demo, monkeypatch):
    """momar يعمل بكلمة Secrets مهما كانت حالته: مقفول أو موقوف أو محذوف، ومع مدير إضافي في ELHAGRY_ADMIN_USER."""
    F, mod = erp, demo[0]
    monkeypatch.setenv(mod.ADMIN_USER_KEY, "demo.admin")
    mod.boot_demo(F, "Boss-Pass-1", "View-Pass-1")
    session = F.authenticate(mod.DEFAULT_ADMIN, "Boss-Pass-1")
    assert session["is_admin"] and F.authenticate("demo.admin", "Boss-Pass-1")["is_admin"]
    mod.boot_demo(F, "Boss-Pass-1", "View-Pass-1")
    assert F.session_user(session)                          # لا تغيير: الجلسة المفتوحة مستمرة
    for damage in ("UPDATE users SET locked_until='2999-01-01 00:00:00' WHERE username=?",
                   "UPDATE users SET active=0 WHERE username=?", "UPDATE users SET is_admin=0 WHERE username=?",
                   "DELETE FROM users WHERE username=?"):
        with F.db() as conn:
            conn.execute(damage, (mod.DEFAULT_ADMIN,))
        mod.boot_demo(F, "Boss-Pass-1", "View-Pass-1")
        assert F.authenticate(mod.DEFAULT_ADMIN, "Boss-Pass-1")["is_admin"], damage
    monkeypatch.setenv(mod.ADMIN_USER_KEY, mod.VIEWER)      # مستخدم العرض لا يصير مديراً أبداً
    with pytest.raises(F.UserError, match=mod.ADMIN_USER_KEY):
        mod.boot_demo(F, "Boss-Pass-1", "View-Pass-1")
    assert not F.authenticate(mod.VIEWER, "View-Pass-1")["is_admin"]


def test_boot_follows_secrets_when_seeding_did_not_finish(erp, demo, monkeypatch):
    F, mod = erp, demo[0]
    monkeypatch.setattr(mod, "seed", lambda *a: F.save_partner_record("customer", None, "بيانات ناقصة"))
    monkeypatch.setattr(mod, "problems", lambda F: ["خطأ"])
    mod.boot_demo(F, None, "View-Pass-1")                   # كلمة المدير غير مضبوطة بعد
    F.authenticate(mod.VIEWER, "View-Pass-1")
    assert not F.get_setting(mod.SEEDED_KEY, "")
    mod.boot_demo(F, "Boss-Pass-1", "View-Pass-1")
    assert F.authenticate(mod.DEFAULT_ADMIN, "Boss-Pass-1")["is_admin"]


def test_login_with_the_secrets_password_repairs_the_account(erp, demo):
    """القفل أو تغيير كلمة المرور بعد التهيئة لا يمنع من يعرف كلمة Secrets، والكلمة الخاطئة لا تغيّر شيئاً."""
    F, mod = erp, demo[0]
    keys = ("Boss-Pass-1", "View-Pass-1")
    assert mod.prepare_login(F, "Momar", "Boss-Pass-1", *keys) == ("Momar", "Boss-Pass-1", "")   # ليست قاعدة عرض: لا تُمس
    mod.boot_demo(F, *keys)
    F.set_current_user(None)
    with F.db() as conn:
        conn.execute("UPDATE users SET password_hash=?, locked_until='2999-01-01 00:00:00' WHERE username='momar'",
                     (F.hash_password("Visitor-Pass-9"),))
    name, pw, hint = mod.prepare_login(F, "momar", "wrong", *keys)
    assert hint
    with pytest.raises(F.UserError):
        F.authenticate(name, pw)
    with F.db() as conn:
        assert conn.execute("SELECT locked_until FROM users WHERE username='momar'").fetchone()[0].startswith("2999")
    name, pw, hint = mod.prepare_login(F, " Momar ", "Boss-Pass-1 ", *keys)
    assert not hint and F.authenticate(name, pw)["is_admin"] and F._CURRENT_PERMS.get() is None
    assert "Secrets" in mod.prepare_login(F, "momar", "Boss-Pass-1", None, "View-Pass-1")[2]   # المفتاح غير مضبوط
    assert mod.prepare_login(F, mod.VIEWER, "Boss-Pass-1", *keys)[1:] == ("Boss-Pass-1", "")


def test_login_ignores_invisible_differences_and_logs_no_password(erp, demo, capsys):
    F, mod = erp, demo[0]
    plain = "@Sample2031"
    mod.boot_demo(F, plain, "View-Pass-1")
    for secret, typed in ((plain, plain), ("\u200f" + plain, plain), (plain, plain + "\u200e"), ("\uff20Sample2031", plain),
                          (plain, "@Sample٢٠٣١"), (plain, "\u00a0" + plain)):
        name, pw, hint = mod.prepare_login(F, "momar", typed, secret, "View-Pass-1")
        assert not hint and F.authenticate(name, pw)["is_admin"], ascii((secret, typed))
    capsys.readouterr()
    for typed, kind in (("Sample2031@", "different order"), ("@sample2031", "letter case"), ("@Other-77", "different text")):
        assert mod.prepare_login(F, "momar", typed, plain, "View-Pass-1")[2]
        log = capsys.readouterr().out
        assert kind in log and "length=11, starts_with_@=True" in log
        assert plain not in log and typed not in log
    assert mod.password_shape(None) == "MISSING"


@pytest.mark.parametrize("case", ["has_data", "has_login", "other_company"])
def test_boot_never_touches_a_real_database(erp, demo, monkeypatch, case):
    F, mod = erp, demo[0]
    if case == "has_data":
        F.save_partner_record("customer", None, "عميل قائم")
    elif case == "has_login":
        F.authenticate(F.main_admin_user(), TEST_ADMIN_PASSWORD)
    else:
        monkeypatch.setenv("ELHAGRY_CLIENT", "acme")
    users = [u[1] for u in F.list_users()]
    mod.boot_demo(F, "Boss-Pass-1", "View-Pass-1")
    assert [u[1] for u in F.list_users()] == users and F.fetch_dashboard_metrics()["sales"] == 0
