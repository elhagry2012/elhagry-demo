# -*- coding: utf-8 -*-
"""
تصدير آمن لملفات Excel و CSV (حماية من حقن المعادلات — CSV / Formula Injection).

النص الذي يكتبه المستخدمون أو يأتي من الاستيراد (أسماء العملاء والموردين والأصناف، البيان، سبب القيد العكسي،
الملاحظات...) قد يبدأ بعلامة = أو + أو - أو @. Excel يفسّر مثل هذا النص معادلةً تعمل عند فتح الملف
(روابط تسرّب بيانات الخلايا المجاورة، أو قيم مضللة). كل كاتب xlsx/csv في البرنامج يمر من هنا:

- xlsx: كل خلية نصية تُحفظ نصاً (data_type = "s") فتظهر كما هي حرفياً ولا تُنفَّذ أبداً. المعادلات المقصودة التي
  يكتبها البرنامج نفسه (مثل عمود «الفرق» في قائمة الجرد) تُستثنى صراحةً بعناوين خلاياها فقط.
- csv: لا أنواع في CSV، فالنص الخطِر يُسبق بعلامة ' (توصية OWASP). الأرقام الحقيقية (مثل -125.50) لا تتغير.

لا يعتمد على المحرك (لا استيراد دائري)، ويُستخدم من المحرك والواجهات معاً.
"""
import re

import pandas as pd

FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_NUMBER = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")


def is_risky_text(v):
    """نص يبدأ بعلامة قد يفسّرها برنامج الجداول معادلة (والأرقام المكتوبة كنص مثل -12.5 ليست خطراً)."""
    return isinstance(v, str) and v.startswith(FORMULA_START) and not _NUMBER.match(v.strip())


def csv_safe(v):
    """قيمة خلية CSV آمنة: النص الخطِر يُسبق بـ ' ، وغيره كما هو."""
    return "'" + v if is_risky_text(v) else v


def csv_frame(df):
    """نسخة من الجدول بأعمدة نصية آمنة لـ CSV (الأعمدة الرقمية لا تُلمس)."""
    out = df.copy()
    for c in out.columns:   # pandas 3 يخزن النص بنوع str لا object: كل عمود غير رقمي/تاريخي يُفحص
        s = out[c]
        if not (pd.api.types.is_numeric_dtype(s) or pd.api.types.is_datetime64_any_dtype(s)):
            out[c] = s.map(csv_safe)
    return out


def neutralize_workbook(wb, keep=()):
    """كل خلية صُنّفت معادلة (data_type 'f') تصبح نصاً حرفياً، عدا المعادلات المقصودة في keep: {(اسم الشيت، "G6")}.
    يرجع عدد الخلايا التي حُيّدت."""
    keep = set(keep)
    n = 0
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f" and (ws.title, cell.coordinate) not in keep:
                    cell.data_type = "s"
                    n += 1
    return n


def save_workbook(wb, target, keep=()):
    """حفظ مصنف openpyxl بعد تحييد كل المعادلات غير المقصودة."""
    neutralize_workbook(wb, keep)
    wb.save(target)
    return target


def write_xlsx(target, frames, sheet_name="Sheet1", index=False):
    """كتابة جدول (DataFrame) أو عدة جداول {اسم الشيت: DataFrame} إلى xlsx (مسار أو BytesIO) بلا معادلات منفَّذة.
    أسماء الشيتات تُقص لـ 31 حرفاً (حد Excel)."""
    if isinstance(frames, pd.DataFrame):
        frames = {sheet_name: frames}
    with pd.ExcelWriter(target, engine="openpyxl") as xw:
        for name, df in frames.items():
            df.to_excel(xw, sheet_name=str(name)[:31], index=index)
        neutralize_workbook(xw.book)
    return target


def write_csv(df, target, index=False, encoding="utf-8-sig", **kw):
    """كتابة CSV بنص آمن (UTF-8 مع BOM افتراضياً ليفتحه Excel بالعربي)."""
    csv_frame(df).to_csv(target, index=index, encoding=encoding, **kw)
    return target
