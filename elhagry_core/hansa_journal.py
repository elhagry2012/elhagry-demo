# -*- coding: utf-8 -*-
"""
سجل قيود HansaWorld (تقرير Transaction Journal) — مرجع تدقيق للقراءة فقط.

لا قيد ولا ترحيل: الجداول الثلاثة هنا بلا مشغلات، ولا يقرأها أي ترحيل أو تقرير محاسبي، ولا تكتب هذه الوحدة في
journal_entries / journal_lines / gl_* أو أي جدول أعمال. كل رفع دفعة مستقلة (batch_id)، ونفس الملف لا يُرفع مرتين.

شكل التصدير الخام (6 أعمدة، صفوف متداخلة):
    Trans No | Reg Date | Trans. Date | Reference | Text | Signature      ← رأس القيد
    Account  | Tag/Object | Description | Debit | Credit | (كود ضريبة)     ← أسطره
    (فارغ)   |          |             | إجمالي مدين | إجمالي دائن            ← إجمالي القيد: للتحقق فقط، ليس حركة
ثم «Total: <سلسلة>» و«Number of entries / transactions»: تُستخدم للتحقق من اكتمال القراءة.
لو كان للسطر بيان خاص يُكتب مكان المدين وتنزاح المبالغ عموداً: المدين تحت Credit، والدائن تحت Signature. هذا يُصحَّح
ويُذكر في التحذيرات. أما الرقم الصغير تحت Signature مع مبلغ في مكانه فهو كود الضريبة (15) وليس إزاحة.
القيد المعدَّل بعد تسجيله يعرض السطر القديم، ثم «Update Date»، ثم السطر البديل، وإجماليه بلا القديم (مؤكد من دفتر الأستاذ):
القديم يُحفظ معلَّماً superseded ويظهر في تفاصيل القيد، ولا يدخل في أي إجمالي.
"""
import hashlib
import itertools
import json
import os
import re
import sqlite3
from collections import defaultdict
from datetime import datetime

import pandas as pd

from . import engine as E
from . import safe_export
from .coa_import import read_excel_safely
from .engine import UserError, db
from .hansa_import import detect_swapped_dates, parse_hw_date

SHEET = "Transaction Journal"
MAX_ROWS = 300_000
TOL = 0.005
MAX_UPDATED = 40           # أقصى سطور تُفحص في القيد المعدَّل
MAX_AMBIGUOUS = 8          # أقصى سطور ملتبسة في القيد الواحد تُجرَّب احتمالاتها
SQL_PARAMS = 4000          # متغيرات كل أمر إدراج مجمَّع (أقل رحلات شبكة إلى Turso)

DDL = (
    """CREATE TABLE IF NOT EXISTS hansa_journal_batches (
    batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name TEXT, file_hash TEXT NOT NULL UNIQUE,
    uploaded_at TEXT NOT NULL, uploaded_by TEXT,
    entries INTEGER NOT NULL, lines INTEGER NOT NULL,
    debit REAL NOT NULL, credit REAL NOT NULL,
    date_from TEXT, date_to TEXT, stats TEXT, warnings TEXT)""",
    """CREATE TABLE IF NOT EXISTS hansa_journal_ref (
    batch_id INTEGER NOT NULL, seq INTEGER NOT NULL, row_no INTEGER NOT NULL,
    trans_no TEXT NOT NULL, reg_date TEXT, trans_date TEXT, reference TEXT, text TEXT, signature TEXT,
    debit REAL NOT NULL, credit REAL NOT NULL, balanced INTEGER NOT NULL, note TEXT, search_text TEXT,
    PRIMARY KEY (batch_id, seq))""",
    """CREATE TABLE IF NOT EXISTS hansa_journal_ref_lines (
    batch_id INTEGER NOT NULL, seq INTEGER NOT NULL, row_no INTEGER NOT NULL,
    account_code TEXT NOT NULL, account_name TEXT, tag TEXT, memo TEXT,
    debit REAL NOT NULL, credit REAL NOT NULL, vat_code TEXT, shifted INTEGER NOT NULL DEFAULT 0,
    superseded INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (batch_id, seq, row_no))""",
    "CREATE INDEX IF NOT EXISTS idx_hansa_journal_acc ON hansa_journal_ref_lines(batch_id, account_code)",
)

W_SHIFT, W_UNBALANCED, W_TOTAL, W_DATE, W_DUP, W_ROW, W_UPDATE, W_CONTROL, W_EMPTY = (
    "إزاحة أعمدة", "قيد غير متوازن", "اختلاف إجمالي", "تاريخ غير صالح", "رقم قيد مكرر", "صف غير مفهوم",
    "قيد معدَّل بعد تسجيله", "أعداد التقرير", "بلا مبلغ")
W_VAT = "كود ضريبة تحت Signature"
BALANCE_STATES = {"all": "الكل", "ok": "متوازن", "bad": "غير متوازن"}


def setup_hansa_journal(conn):
    for sql in DDL:
        conn.execute(sql)


E.INIT_HOOKS.append(setup_hansa_journal)


# ------------------------------------------------------------ قراءة الخلايا
def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


def _text(v):
    if v is None or v != v:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return E.clean_name(v)


_AMOUNT = re.compile(r"^-?\d{1,3}(,\d{3})*(\.\d+)?$|^-?\d+(\.\d+)?$")
_TRANS = re.compile(r"^(\d{4}|[A-Za-z][A-Za-z/_-]*)\.\d+$")


def _amount(v):
    """رقم، أو نص هو رقم بالكامل («1,250.00»)، وإلا None."""
    if _num(v):
        return round(float(v), 2)
    s = _text(v)
    return round(float(s.replace(",", "")), 2) if s and _AMOUNT.match(s) else None


def _trans_no(v):
    """رقم القيد. السلاسل السنوية يحفظها Excel رقماً فيفقد أصفار النهاية: 2026.2600002 ← 2026.26000020 (8 خانات)."""
    if isinstance(v, float) and not v.is_integer() and 1900 < v < 2200:
        return f"{v:.8f}"
    s = _text(v) if isinstance(v, str) else ""
    return s if _TRANS.match(s) else None


def _account(v):
    s = _text(v)
    return s if s.isdigit() else None


def _is_vat(v):
    return _num(v) and float(v).is_integer() and 0 <= v <= 100


def _line_readings(cells):
    """قراءات ممكنة للسطر [(بيان، مدين، دائن، كود ضريبة، منزاح؟)] من خلايا ما بعد الوصف؛ الأولى هي المرجحة."""
    c3, c4, c5, c6 = (list(cells) + [None] * 4)[:4]
    a3, a4, a5 = _amount(c3), _amount(c4), _amount(c5)
    vat = lambda v: _text(v) if _is_vat(v) else None  # noqa: E731
    shifted = (_text(c3), a4 or 0.0, a5 or 0.0, vat(c6), True)
    plain = ("", a3 or 0.0, a4 or 0.0, vat(c5), False)
    if _text(c3) and a3 is None:                       # نص مكان المدين
        return [shifted if (a4 is not None or a5 is not None) else (_text(c3), 0.0, 0.0, None, False)]
    if a3 is not None and a4 is not None:              # رقمان: مدين ودائن معاً نادر، أو بيان رقمي ثم مدين
        return [plain, shifted]
    if a3 is not None and a5 is not None:              # مدين + كود ضريبة، أو بيان رقمي ثم دائن
        return [plain, shifted] if _is_vat(c5) else [shifted, plain]
    return [plain]


# ------------------------------------------------------------ الـ Parser
def parse_journal(data):
    """يقرأ محتوى الملف بلا أي كتابة. يرجع dict(entries، warnings، stats). كل قيد: رأسه + lines، بأرقام سطور Excel."""
    raw = read_excel_safely(data, sheet=SHEET, na_filter=False)
    if len(raw) > MAX_ROWS:
        raise UserError(f"عدد الصفوف أكبر من {MAX_ROWS:,}.")
    rows = [[None if (isinstance(v, str) and not v.strip()) or v is None or v != v else v for v in r] + [None] * 7
            for r in raw.astype(object).values.tolist()]
    if not any(_text(r[0]) == "Trans No" and _text(r[1]) == "Reg Date" for r in rows[:15]):
        raise UserError("الملف ليس تقرير Transaction Journal من HansaWorld: لم أجد صف العناوين «Trans No | Reg Date | ...».")
    warnings, entries = [], []
    counts = defaultdict(int)
    control = {}
    cur = None
    section = [0.0, 0.0]
    grand = [0.0, 0.0]

    def warn(kind, row, message, trans=None, account=""):
        warnings.append(dict(kind=kind, row=row, trans_no=trans or (cur["trans_no"] if cur else ""), account=account,
                             message=message))

    def close():
        nonlocal cur
        if cur is None:
            return
        _resolve(cur, warn)
        d, c = cur["debit"], cur["credit"]
        section[0] += d
        section[1] += c
        if not cur["lines"]:
            warn(W_EMPTY, cur["row"], "رأس قيد بلا أي حركة (مبلغه صفر)")
        if not cur["balanced"]:
            warn(W_UNBALANCED, cur["row"], f"مدين {d:,.2f} ودائن {c:,.2f}: الفرق {d - c:,.2f}")
        p = cur.pop("printed")
        if p is None:
            warn(W_TOTAL, cur["row"], "لا يوجد صف إجمالي لهذا القيد في الملف")
        elif abs(p[0] - d) > TOL or abs(p[1] - c) > TOL:
            warn(W_TOTAL, cur["row"], f"إجمالي الملف {p[0]:,.2f} / {p[1]:,.2f} والمحسوب {d:,.2f} / {c:,.2f}")
        entries.append(cur)
        cur = None

    for n, r in enumerate(rows, start=1):
        a, b = _text(r[0]), _text(r[1])
        nums = [_amount(v) for v in r if _num(v)]
        if not any(v is not None for v in r):
            counts["blank"] += 1
        elif (a, b) in (("Trans No", "Reg Date"), ("Account", "Tag/Object")):
            counts["headers"] += 1
        elif a.startswith("Total:"):
            close()
            counts["section_totals"] += 1
            name = a[len("Total:"):].strip()
            final = name == SHEET
            want = [round(g + x, 2) for g, x in zip(grand, section)] if final else [round(x, 2) for x in section]
            if len(nums) != 2 or any(abs(x - y) > TOL for x, y in zip(nums, want)):
                warn(W_TOTAL, n, f"إجمالي «{name}» في الملف {nums} والمحسوب {want[0]:,.2f} / {want[1]:,.2f}", " ")
            if _num(r[1]):
                warn(W_SHIFT, n, f"صف إجمالي «{name}» منزاح إلى عمودي التواريخ (لا أثر له: الإجماليات للتحقق فقط)", " ")
            if not final:
                grand[0], grand[1] = round(grand[0] + section[0], 2), round(grand[1] + section[1], 2)
                section[0] = section[1] = 0.0
        elif a.startswith("Number of "):
            close()
            control["lines" if "entries" in a else "entries"] = int(nums[0]) if nums else None
        elif a.startswith("Update Date"):
            counts["updates"] += 1
            if cur is not None:
                cur["note_raw"].append((r[1], _text(r[2])))
                cur["updates"].append(n)
            else:
                warn(W_ROW, n, "صف «Update Date» خارج أي قيد")
        elif _trans_no(r[0]):
            close()
            cur = dict(trans_no=_trans_no(r[0]), row=n, reg_raw=r[1], date_raw=r[2], reference=_text(r[3]), text=_text(r[4]),
                       signature=_text(r[5]), lines=[], printed=None, note_raw=[], updates=[])
            if _num(r[5]):
                warn(W_SHIFT, n, f"رقم ({_text(r[5])}) في عمود Signature برأس القيد")
                cur["signature"] = ""
        elif _account(r[0]) and cur is not None and cur["printed"] is None:
            code = _account(r[0])
            readings = _line_readings(r[3:7])
            if not (readings[0][1] or readings[0][2]):
                warn(W_EMPTY, n, "سطر بلا مبلغ", account=code)
            elif _num(r[5]) and not readings[0][4] and readings[0][3] is None:
                warn(W_SHIFT, n, f"رقم غير معروف ({_text(r[5])}) في عمود Signature لم يُحتسب", account=code)
            cur["lines"].append(dict(row=n, account=code, name=_text(r[2]), tag=b, readings=readings))
        elif not a and not b and len(nums) == 2 and cur is not None and cur["printed"] is None:
            counts["entry_totals"] += 1
            cur["printed"] = nums
        else:
            warn(W_ROW, n, "لم يُحتسب: " + " | ".join(_text(v) for v in r if v is not None)[:150])
    close()
    if not entries:
        raise UserError("لا توجد قيود في الملف.")

    # التواريخ: إكسيل يقلب اليوم والشهر في جزء من الخلايا؛ يُكتشف من الملف كله ثم يُصحَّح (نفس مستورد HansaWorld)
    swap = detect_swapped_dates([v for e in entries for v in (e["reg_raw"], e["date_raw"])])
    seen = {}
    for seq, e in enumerate(entries, start=1):
        e["seq"] = seq
        reg_raw, date_raw = e.pop("reg_raw"), e.pop("date_raw")
        e["reg_date"], e["trans_date"] = parse_hw_date(reg_raw, swap), parse_hw_date(date_raw, swap)
        if not e["trans_date"]:
            warn(W_DATE, e["row"], f"تاريخ القيد: {_text(date_raw) or 'فارغ'}", e["trans_no"])
        if e["trans_no"] in seen:
            warn(W_DUP, e["row"], f"سبق في السطر {seen[e['trans_no']]}", e["trans_no"])
        seen.setdefault(e["trans_no"], e["row"])
        e["note"] = " • ".join(f"عُدّل {parse_hw_date(d, swap) or '-'} {who}".strip() for d, who in e.pop("note_raw"))
        for n in e.pop("updates"):
            warn(W_UPDATE, n, e["note"], e["trans_no"])
    n_lines = sum(not ln["superseded"] for e in entries for ln in e["lines"])
    for key, got, label in (("entries", len(entries), "القيود"), ("lines", n_lines, "أسطر القيود")):
        if control.get(key) is not None and control[key] != got:
            warn(W_CONTROL, 0, f"عدد {label} في آخر التقرير {control[key]:,} والمقروء {got:,}", " ")
    warnings.sort(key=lambda w: w["row"])
    dates = [e["trans_date"] for e in entries if e["trans_date"]]
    stats = dict(entries=len(entries), lines=n_lines, debit=round(sum(e["debit"] for e in entries), 2),
                 credit=round(sum(e["credit"] for e in entries), 2), unbalanced=sum(not e["balanced"] for e in entries),
                 shifted=sum(ln["shifted"] for e in entries for ln in e["lines"]),
                 superseded=sum(ln["superseded"] for e in entries for ln in e["lines"]),
                 vat_rows=sum(ln["vat"] is not None for e in entries for ln in e["lines"]),
                 warnings=len(warnings), control_entries=control.get("entries"), control_lines=control.get("lines"),
                 date_from=min(dates, default=None), date_to=max(dates, default=None), swapped_dates=swap, rows=len(rows),
                 **{f"skipped_{k}": v for k, v in counts.items()})
    return dict(entries=entries, warnings=warnings, stats=stats)


def _resolve(entry, warn):
    """اختيار قراءة كل سطر. السطر الملتبس تُجرَّب قراءاته فقط لو لم يطابق القيد إجماليه (أو لم يتوازن)."""
    lines = entry["lines"]
    printed = entry["printed"]

    def fits(pick):
        d, c = (round(sum(p[i] for p in pick), 2) for i in (1, 2))
        return abs(d - (printed[0] if printed else c)) <= TOL and abs(c - (printed[1] if printed else d)) <= TOL

    pick = [ln["readings"][0] for ln in lines]
    unsure = [i for i, ln in enumerate(lines) if len(ln["readings"]) > 1]
    if unsure and len(unsure) <= MAX_AMBIGUOUS and not fits(pick):
        for combo in itertools.product((0, 1), repeat=len(unsure)):
            trial = list(pick)
            for i, k in zip(unsure, combo):
                trial[i] = lines[i]["readings"][k]
            if fits(trial):
                pick = trial
                break
    dropped = set()
    if entry["updates"] and printed and not fits(pick):    # السطر القديم الملغى بالتعديل: أقل سطور قبل «Update Date» يطابق حذفها
        before = [i for i, ln in enumerate(lines) if ln["row"] < entry["updates"][-1]][:MAX_UPDATED]
        for size in (1, 2, 3):
            found = [c for c in itertools.combinations(before, size) if fits([x for i, x in enumerate(pick) if i not in c])]
            if found:
                if len(found) == 1:                        # أكثر من احتمال: لا نخمّن، ويظهر القيد غير متوازن للمراجعة
                    dropped = set(found[0])
                break
    for i, (ln, (memo, debit, credit, vat, shifted)) in enumerate(zip(lines, pick)):
        ln.pop("readings")
        ln.update(memo=memo, debit=debit, credit=credit, vat=vat, shifted=int(shifted), superseded=int(i in dropped))
        if i in dropped:
            warn(W_UPDATE, ln["row"], f"سطر ملغى بالتعديل (مدين {debit:,.2f} / دائن {credit:,.2f}): لا يدخل في الإجماليات",
                 account=ln["account"])
        if shifted:
            where = "دائن تحت Signature" if credit else "مدين تحت Credit"
            warn(W_SHIFT, ln["row"], f"{where} بسبب بيان في عمود Debit: قُرئ {'دائن' if credit else 'مدين'} "
                 f"{credit or debit:,.2f} (البيان: {memo[:60]})", account=ln["account"])
        elif debit and credit:
            warn(W_SHIFT, ln["row"], f"مدين {debit:,.2f} ودائن {credit:,.2f} في نفس السطر", account=ln["account"])
    entry["debit"] = round(sum(x["debit"] for x in lines if not x["superseded"]), 2)
    entry["credit"] = round(sum(x["credit"] for x in lines if not x["superseded"]), 2)
    entry["balanced"] = abs(entry["debit"] - entry["credit"]) <= TOL


# ------------------------------------------------------------ الحفظ (الجداول المرجعية فقط)
def _bulk_insert(conn, table, cols, rows):
    size = max(1, SQL_PARAMS // len(cols))
    one = "(" + ",".join("?" * len(cols)) + ")"
    for i in range(0, len(rows), size):
        part = rows[i:i + size]
        conn.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES " + ",".join([one] * len(part)),
                     [v for r in part for v in r])


def save_journal_reference(data, filename="", parsed=None):
    """حفظ الملف كدفعة مرجعية جديدة في معاملة واحدة. لا يُنشئ أي قيد. يرجع batch_id."""
    from . import audit
    E.require_perm("import", "رفع سجل قيود HansaWorld المرجعي")
    parsed = parsed or parse_journal(data)
    # بصمة المحتوى المقروء لا بايتات الملف: إعادة حفظ نفس التقرير من Excel لا تُنشئ دفعة مكررة
    digest = hashlib.sha256(json.dumps(parsed["entries"], ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    s = parsed["stats"]
    filename = os.path.basename(str(filename or ""))[:120]
    E.turso_sync_now()
    with db() as conn:
        setup_hansa_journal(conn)
        old = conn.execute("SELECT batch_id, uploaded_at FROM hansa_journal_batches WHERE file_hash=?", (digest,)).fetchone()
        if old:
            raise UserError(f"نفس الملف (نفس القيود) محفوظ من قبل: الدفعة {old[0]} بتاريخ {old[1]}.")
        bid = conn.execute(
            "INSERT INTO hansa_journal_batches (file_name, file_hash, uploaded_at, uploaded_by, entries, lines, debit, credit, "
            "date_from, date_to, stats, warnings) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (filename, digest, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), E.current_user_name(), s["entries"], s["lines"],
             s["debit"], s["credit"], s["date_from"], s["date_to"], json.dumps(s, ensure_ascii=False),
             json.dumps(parsed["warnings"], ensure_ascii=False))).lastrowid
        _bulk_insert(conn, "hansa_journal_ref",
                     ("batch_id", "seq", "row_no", "trans_no", "reg_date", "trans_date", "reference", "text", "signature",
                      "debit", "credit", "balanced", "note", "search_text"),
                     [(bid, e["seq"], e["row"], e["trans_no"], e["reg_date"], e["trans_date"], e["reference"], e["text"],
                       e["signature"], e["debit"], e["credit"], int(e["balanced"]), e["note"],
                       E.search_norm(" ".join([e["trans_no"], e["reference"], e["text"]] + [x["memo"] for x in e["lines"]])))
                      for e in parsed["entries"]])
        _bulk_insert(conn, "hansa_journal_ref_lines",
                     ("batch_id", "seq", "row_no", "account_code", "account_name", "tag", "memo", "debit", "credit", "vat_code",
                      "shifted", "superseded"),
                     [(bid, e["seq"], x["row"], x["account"], x["name"], x["tag"], x["memo"], x["debit"], x["credit"], x["vat"],
                       x["shifted"], x["superseded"]) for e in parsed["entries"] for x in e["lines"]])
        audit.audit_event(conn, audit.ACT_EVENT, "رفع سجل قيود HansaWorld (مرجع فقط)", bid,
                          new=dict(file=filename, entries=s["entries"], lines=s["lines"], debit=s["debit"], credit=s["credit"],
                                   warnings=s["warnings"]))
    try:   # الحفظ تم: تعثر المزامنة هنا لا يُعرض كفشل
        E.turso_sync_now()
    except Exception as e:  # noqa: BLE001
        E.log_error(e, "hansa journal sync")
    return bid


# ------------------------------------------------------------ القراءة والفلاتر
def _guard():
    E.require_perm("journal", "عرض سجل قيود HansaWorld")


def journal_batches():
    """الدفعات المحفوظة، الأحدث أولاً. جدول غير موجود بعد (قبل التهيئة) = لا دفعات."""
    _guard()
    cols = ("batch_id", "file_name", "uploaded_at", "uploaded_by", "entries", "lines", "debit", "credit", "date_from",
            "date_to", "stats")
    try:
        with db() as conn:
            rows = conn.execute(f"SELECT {', '.join(cols)} FROM hansa_journal_batches ORDER BY batch_id DESC").fetchall()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return []
        raise
    return [dict(zip(cols, r), stats=json.loads(r[-1] or "{}")) for r in rows]


def journal_facets(batch_id):
    """قيم الفلاتر الموجودة فعلاً في الدفعة: accounts {كود: اسم}، periods ['YYYY-MM']، signatures."""
    _guard()
    with db() as conn:
        acc = dict(conn.execute("SELECT account_code, MAX(account_name) FROM hansa_journal_ref_lines WHERE batch_id=? "
                                "GROUP BY account_code ORDER BY account_code", (batch_id,)).fetchall())
        per = [p for (p,) in conn.execute("SELECT DISTINCT substr(trans_date,1,7) FROM hansa_journal_ref WHERE batch_id=? "
                                          "AND trans_date IS NOT NULL ORDER BY 1", (batch_id,))]
        sig = [s for (s,) in conn.execute("SELECT DISTINCT signature FROM hansa_journal_ref WHERE batch_id=? "
                                          "AND COALESCE(signature,'')<>'' ORDER BY 1", (batch_id,))]
    return dict(accounts=acc, periods=per, signatures=sig)


def _where(batch_id, text="", accounts=(), year=None, months=(), signatures=(), balance="all"):
    sql, args = ["e.batch_id=?"], [batch_id]

    def among(col, vals):
        sql.append(f"{col} IN ({','.join('?' * len(vals))})")
        args.extend(vals)
    for word in E.search_norm(text).split():           # كل الكلمات مطلوبة بأي ترتيب
        sql.append("instr(e.search_text, ?) > 0")
        args.append(word)
    if year:
        sql.append("substr(e.trans_date,1,4)=?")
        args.append(str(year))
    if months:
        among("substr(e.trans_date,6,2)", [f"{int(m):02d}" for m in months])
    if signatures:
        among("e.signature", list(signatures))
    if balance in ("ok", "bad"):
        sql.append("e.balanced=?")
        args.append(int(balance == "ok"))
    if accounts:
        among("l.account_code", list(accounts))
    return " AND ".join(sql), args


_FROM = ("FROM hansa_journal_ref e LEFT JOIN hansa_journal_ref_lines l ON l.batch_id=e.batch_id AND l.seq=e.seq "
         "AND l.superseded=0 WHERE ")
ENTRY_COLS = ["seq", "trans_no", "trans_date", "reg_date", "reference", "text", "signature", "balanced", "note", "lines",
              "debit", "credit"]


def journal_search(batch_id, **filters):
    """dict(entries [dict]، debit، credit، lines). المبالغ لأسطر القيود المطابقة: مع فلتر الحساب = حركة هذه الحسابات فقط."""
    _guard()
    where, args = _where(batch_id, **filters)
    with db() as conn:
        rows = conn.execute("SELECT e.seq, e.trans_no, e.trans_date, e.reg_date, e.reference, e.text, e.signature, e.balanced, "
                            "e.note, COUNT(l.row_no), COALESCE(SUM(l.debit),0), COALESCE(SUM(l.credit),0) "
                            f"{_FROM}{where} GROUP BY e.seq ORDER BY e.seq", args).fetchall()
    out = [dict(zip(ENTRY_COLS, r)) for r in rows]
    return dict(entries=out, lines=sum(e["lines"] for e in out), debit=round(sum(e["debit"] for e in out), 2),
                credit=round(sum(e["credit"] for e in out), 2))


LINE_HEADERS = ["الحساب", "اسم الحساب", "بيان السطر", "مدين", "دائن", "كود الضريبة", "سطر الملف", "ملاحظة"]


def journal_entry_lines(batch_id, seq):
    _guard()
    with db() as conn:
        rows = conn.execute("SELECT account_code, account_name, memo, debit, credit, COALESCE(vat_code,''), row_no, shifted, superseded "
                            "FROM hansa_journal_ref_lines WHERE batch_id=? AND seq=? ORDER BY row_no", (batch_id, seq)).fetchall()
    return [tuple(r[:7]) + ("ملغى بالتعديل (خارج الإجمالي)" if r[8] else "إزاحة مُصحَّحة" if r[7] else "",) for r in rows]


WARNING_HEADERS = ["سطر الملف", "النوع", "رقم القيد", "الحساب", "التفاصيل"]


def journal_warnings(batch_id, with_vat=False):
    """قائمة المراجعة [(سطر الملف، النوع، رقم القيد، الحساب، التفاصيل)]. with_vat: تشمل سطور كود الضريبة تحت Signature."""
    _guard()
    with db() as conn:
        r = conn.execute("SELECT warnings FROM hansa_journal_batches WHERE batch_id=?", (batch_id,)).fetchone()
        vat = conn.execute("SELECT l.row_no, e.trans_no, l.account_code, l.vat_code FROM hansa_journal_ref_lines l "
                           "JOIN hansa_journal_ref e ON e.batch_id=l.batch_id AND e.seq=l.seq "
                           "WHERE l.batch_id=? AND l.vat_code IS NOT NULL", (batch_id,)).fetchall() if with_vat else []
    out = warning_rows(json.loads(r[0] or "[]") if r else [])
    out += [(n, W_VAT, t, a, f"كود الضريبة {v}: المبلغ في مكانه الصحيح") for n, t, a, v in vat]
    return sorted(out, key=lambda x: x[0])


def warning_rows(warnings):
    return [(w["row"], w["kind"], w["trans_no"].strip(), w["account"], w["message"]) for w in warnings]


def export_journal_xlsx(path, batch_id, filters):
    """تصدير أسطر النتائج المفلترة كلها (سطر لكل حركة مع رأس قيدها) + شيت ملخص."""
    _guard()
    where, args = _where(batch_id, **filters)
    with db() as conn:
        rows = conn.execute("SELECT e.trans_no, e.trans_date, e.reg_date, e.reference, e.text, e.signature, "
                            "CASE e.balanced WHEN 1 THEN 'متوازن' ELSE 'غير متوازن' END, l.account_code, l.account_name, l.memo, "
                            "COALESCE(l.debit,0), COALESCE(l.credit,0), l.vat_code, "
                            "CASE l.shifted WHEN 1 THEN 'إزاحة مُصحَّحة' ELSE '' END, l.row_no, e.batch_id "
                            f"{_FROM}{where} ORDER BY e.seq, l.row_no", args).fetchall()
    df = pd.DataFrame([tuple(r) for r in rows],
                      columns=["رقم القيد", "تاريخ القيد", "تاريخ التسجيل", "المرجع", "البيان", "التوقيع", "التوازن", "الحساب",
                               "اسم الحساب", "بيان السطر", "مدين", "دائن", "كود الضريبة", "ملاحظة", "سطر الملف", "رقم الدفعة"])
    f = filters
    info = pd.DataFrame([
        ("طبيعة البيانات", "مرجع تدقيق فقط من HansaWorld — غير مُرحَّل في النظام"), ("رقم الدفعة", batch_id),
        ("نص البحث", f.get("text") or "-"), ("الحسابات", "، ".join(f.get("accounts") or ()) or "الكل"),
        ("السنة", f.get("year") or "الكل"), ("الأشهر", "، ".join(str(m) for m in f.get("months") or ()) or "الكل"),
        ("التوقيع", "، ".join(f.get("signatures") or ()) or "الكل"), ("التوازن", BALANCE_STATES[f.get("balance") or "all"]),
        ("عدد الأسطر", len(df)), ("إجمالي المدين", round(float(df["مدين"].sum()), 2)),
        ("إجمالي الدائن", round(float(df["دائن"].sum()), 2))], columns=["البند", "القيمة"])
    return safe_export.write_xlsx(path, {"النتائج": df, "الملخص": info})
