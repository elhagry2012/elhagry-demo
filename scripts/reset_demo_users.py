# -*- coding: utf-8 -*-
"""إعادة ضبط مستخدمي نسخة العرض (clients/demo فقط) وطباعة بيانات الدخول. لا يمس أي بيانات محاسبية.

    python scripts/reset_demo_users.py                                    المدير الرئيسي + demo.viewer (عرض فقط)
    python scripts/reset_demo_users.py --admin NAME                       ينشئ مديراً إضافياً بهذا الاسم أو يعيد ضبطه
    python scripts/reset_demo_users.py --admin NAME --admin-password PW   بكلمة مرور تختارها (وإلا عشوائية)

يرفض العمل على Turso أو على قاعدة ليست قاعدة العرض. كلمات المرور تُخزَّن مشفرة (PBKDF2) ولا تُكتب في الكود."""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import seed_demo as S   # noqa: E402


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="إعادة ضبط مستخدمي نسخة العرض")
    ap.add_argument("--admin", metavar="NAME", help="اسم مدير إضافي يُنشأ أو يُعاد ضبطه")
    ap.add_argument("--admin-password", metavar="PW", help="كلمة مرور هذا المدير (بدونها: عشوائية)")
    a = ap.parse_args(argv)
    reason = S.turso_reason()
    if not reason and S.demo_state() != "ready":
        reason = f"لا توجد بيانات عرض مكتملة في {S.DB_PATH}. شغّل أولاً: python scripts/seed_demo.py"
    if reason:
        print(f"توقف: {reason}", file=sys.stderr)
        return 1
    F = S.load_engine()
    try:
        logins = S.reset_users(F, a.admin, a.admin_password)
    except F.UserError as e:
        print(f"توقف: {e}", file=sys.stderr)
        return 1
    print(S.logins_text(logins))
    return 0


if __name__ == "__main__":
    sys.exit(main())
