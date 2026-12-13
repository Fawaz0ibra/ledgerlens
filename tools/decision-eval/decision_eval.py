"""How well Laya makes LedgerLens decisions with no training on our data (lesson 2.6, ADR 0013).

Two tasks, with answers known from the generator's ground truth:

  flag  the page's text -> "does this invoice contain a mistake?" (yes/no). Half the invoices asked about
        carry an anomaly, half are clean. Spotting most anomalies takes arithmetic or another document, so
        this measures what we should not ask an encoder.
  kind  an evidence note, the finding our code checks would write, in English and in Arabic -> which of the
        seven anomaly types it describes (choice). The arithmetic is already done; the model only has to
        understand the finding. The options are described in English either way.

For each checkpoint: accuracy next to guessing, calibration (ECE) and milliseconds per question on this GPU.

    uv run --group decisions python tools/decision-eval/decision_eval.py data/release-0.3.0
"""

import argparse
import base64
import gc
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from laya_model import CHECKPOINTS, LayaDecisions  # this folder's adapter; decisions.py is the interface

from ledgerlens_datagen.labels import ANOMALY_TYPES
from ledgerlens_datagen.layout import GroundTruth

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "kv-budget"))
from kv_budget import page_text  # the page's text in reading order, as in lessons 2.1-2.5

FLAG = {
    "question": "Does this invoice contain a mistake?",
    "yes": "an amount, the VAT, the total, a price, a quantity or the QR code is wrong, or it was already billed",
    "no": "every amount is consistent and the invoice is correct",
}
KIND_QUESTION = "Which problem does this finding describe?"
KINDS = {
    "duplicate_exact": "the same invoice, with the same invoice number, was already received",
    "duplicate_near": "the same bill was sent again under a new invoice number",
    "price_above_agreed": "a unit price is higher than the price agreed on the purchase order",
    "quantity_above_ordered": "a quantity is more than the purchase order ordered",
    "vat_wrong": "the VAT amount is wrong for the amount before VAT",
    "total_inflated": "the total is more than the amount before VAT plus the VAT",
    "qr_mismatch": "the QR code holds a different total from the printed one",
}
assert set(KINDS) == set(ANOMALY_TYPES)

# What our checks would write for each finding. Both duplicates share one note: only whether the two invoice
# numbers match tells them apart.
DUPLICATE = {
    "en": "Invoice {number} from {seller}, issued {date}, total {total} SAR. Our records already hold invoice {orig_number} from the same seller, "
    "with {match}, issued {orig_date}, total {orig_total} SAR.",
    "ar": "الفاتورة {number} من {seller}، بتاريخ {date}، الإجمالي {total} ريال. في سجلاتنا الفاتورة {orig_number} من نفس البائع، مع {match}، "
    "بتاريخ {orig_date}، الإجمالي {orig_total} ريال.",
}
NOTES = {
    "en": {
        "duplicate_exact": DUPLICATE["en"],
        "duplicate_near": DUPLICATE["en"],
        "price_above_agreed": "Line {n}, {item}: unit price {price} SAR. Purchase order {po} agreed a unit price "
        "of {agreed} SAR for this item.",
        "quantity_above_ordered": "Line {n}, {item}: quantity {quantity}. Purchase order {po} ordered {ordered} "
        "of this item.",
        "vat_wrong": "Amount before VAT {subtotal} SAR. VAT printed {vat} SAR; 15% of the amount before VAT is "
        "{expected} SAR.",
        "total_inflated": "Amount before VAT {subtotal} SAR plus VAT {vat} SAR makes {expected} SAR; the printed "
        "total is {total} SAR.",
        "qr_mismatch": "The QR code's total is {qr_total} SAR; the printed total is {total} SAR.",
    },
    "ar": {
        "duplicate_exact": DUPLICATE["ar"],
        "duplicate_near": DUPLICATE["ar"],
        "price_above_agreed": "البند {n}، {item}: سعر الوحدة {price} ريال. أمر الشراء {po} اتفق على سعر وحدة "
        "{agreed} ريال لهذا الصنف.",
        "quantity_above_ordered": "البند {n}، {item}: الكمية {quantity}. أمر الشراء {po} طلب {ordered} من هذا الصنف.",
        "vat_wrong": "المبلغ قبل الضريبة {subtotal} ريال. ضريبة القيمة المضافة المطبوعة {vat} ريال؛ و15% من "
        "المبلغ قبل الضريبة تساوي {expected} ريال.",
        "total_inflated": "المبلغ قبل الضريبة {subtotal} ريال مضافًا إليه الضريبة {vat} ريال يساوي {expected} "
        "ريال؛ والإجمالي المطبوع {total} ريال.",
        "qr_mismatch": "الإجمالي في رمز QR هو {qr_total} ريال؛ والإجمالي المطبوع {total} ريال.",
    },
}
CENT = Decimal("0.01")


@dataclass(frozen=True)
class Asked:
    """One question put to the model, and how it went."""

    truth: str  # the right answer
    answer: str  # the model's answer
    confidence: float  # the probability it gave its own answer
    ms: float
    truncated: bool

    @property
    def right(self) -> bool:
        return self.answer == self.truth


def qr_total(qr_code: str) -> str:
    """The total inside a ZATCA QR code: Base64 of tag-length-value fields, where tag 4 is the total."""
    data, i = base64.b64decode(qr_code), 0
    while i < len(data):
        tag, length = data[i], data[i + 1]
        if tag == 4:
            return data[i + 2 : i + 2 + length].decode()
        i += 2 + length
    raise ValueError("no total in the QR code")


def note(truth: GroundTruth, by_index: dict[int, GroundTruth], lang: str) -> str:
    """The evidence note for an invoice's anomaly, in English ("en") or Arabic ("ar")."""
    assert truth.anomaly is not None
    invoice, kind = truth.invoice, truth.anomaly.type
    ar = lang == "ar"
    values: dict[str, object] = {"total": invoice.total, "subtotal": invoice.subtotal, "vat": invoice.vat_total}
    if kind in ("duplicate_exact", "duplicate_near"):
        assert truth.anomaly.duplicate_of is not None
        original = by_index[truth.anomaly.duplicate_of].invoice
        same = invoice.invoice_number == original.invoice_number
        match = (
            ("the same invoice number" if same else "a different invoice number")
            if not ar
            else ("رقم الفاتورة نفسه" if same else "رقم فاتورة مختلف")
        )
        values |= {"match": match}
        seller = invoice.seller.name_ar if ar else invoice.seller.name_en
        values |= {"number": invoice.invoice_number, "seller": seller, "date": invoice.issue_date,
                   "orig_number": original.invoice_number, "orig_date": original.issue_date,
                   "orig_total": original.total}  # fmt: skip
    elif kind in ("price_above_agreed", "quantity_above_ordered"):
        n = int(truth.anomaly.fields[0].split(".")[2])  # "invoice.lines.2.quantity" -> 2
        line = invoice.lines[n]
        assert truth.purchase_order is not None
        ordered = next(o for o in truth.purchase_order.lines if o.description_en == line.description_en)
        values |= {"n": n + 1, "item": line.description_ar if ar else line.description_en,
                   "price": line.unit_price, "agreed": ordered.unit_price, "quantity": line.quantity,
                   "ordered": ordered.quantity, "po": truth.purchase_order.order_number}  # fmt: skip
    elif kind == "vat_wrong":
        values["expected"] = (invoice.subtotal * Decimal("0.15")).quantize(CENT, ROUND_HALF_UP)
    elif kind == "total_inflated":
        values["expected"] = invoice.subtotal + invoice.vat_total
    elif kind == "qr_mismatch":
        values["qr_total"] = qr_total(truth.qr_code)
    return NOTES[lang][kind].format(**values)


def ms_since(start: float) -> float:
    return (time.perf_counter() - start) * 1000


def run_flag(model: LayaDecisions, invoices: list[GroundTruth]) -> list[Asked]:
    asked = []
    for truth in invoices:
        text = page_text(truth)  # built before the clock starts: we time the model, not our own code
        start = time.perf_counter()
        answer = model.yes_no(text, FLAG["question"], FLAG["yes"], FLAG["no"])
        ms = ms_since(start)
        says = "yes" if answer.p_yes >= 0.5 else "no"
        confidence = max(answer.p_yes, 1 - answer.p_yes)
        asked.append(Asked("yes" if truth.anomaly else "no", says, confidence, ms, answer.truncated))
    return asked


def run_kind(
    model: LayaDecisions, invoices: list[GroundTruth], by_index: dict[int, GroundTruth], lang: str
) -> list[Asked]:
    asked = []
    for truth in invoices:
        assert truth.anomaly is not None
        text = note(truth, by_index, lang)
        start = time.perf_counter()
        answer = model.choice(text, KIND_QUESTION, KINDS)
        ms = ms_since(start)
        asked.append(Asked(truth.anomaly.type, answer.label, answer.confidence, ms, answer.truncated))
    return asked


def ece(asked: list[Asked], bins: int = 10) -> float:
    """Expected calibration error: sort answers into bins by stated confidence (0.5-0.6, 0.6-0.7, ...); in each
    bin, compare the average confidence with the share actually right; average the gaps, weighted by bin size.
    0 means "when it says 80%, it is right 80% of the time"."""
    gap = 0.0
    for b in range(bins):
        inside = [a for a in asked if b / bins < a.confidence <= (b + 1) / bins]
        if inside:
            stated = statistics.mean(a.confidence for a in inside)
            actual = statistics.mean(a.right for a in inside)
            gap += len(inside) * abs(stated - actual)
    return gap / len(asked)


def summary(name: str, asked: list[Asked]) -> dict[str, str]:
    truths = Counter(a.truth for a in asked)
    ms = sorted(a.ms for a in asked)
    return {
        "task": name,
        "n": str(len(asked)),
        "accuracy": f"{statistics.mean(a.right for a in asked):.3f}",
        "random": f"{1 / (2 if name == 'flag' else len(KINDS)):.3f}",
        "majority": f"{truths.most_common(1)[0][1] / len(asked):.3f}",
        "mean conf": f"{statistics.mean(a.confidence for a in asked):.3f}",
        "ECE": f"{ece(asked):.3f}",
        "p50 ms": f"{statistics.median(ms):.1f}",
        "p95 ms": f"{ms[int(0.95 * (len(ms) - 1))]:.1f}",
        "cut": f"{sum(a.truncated for a in asked)}",
    }


def print_table(rows: list[dict[str, str]]) -> None:
    widths = {k: max(len(k), *(len(r[k]) for r in rows)) for k in rows[0]}
    print("  ".join(k.ljust(w) for k, w in widths.items()))
    for row in rows:
        print("  ".join(row[k].ljust(w) for k, w in widths.items()))


def print_kinds(asked: list[Asked]) -> None:
    """For each true type: how many were right, and what the model said most often."""
    for kind in KINDS:
        mine = [a for a in asked if a.truth == kind]
        said = Counter(a.answer for a in mine).most_common(2)
        print(f"    {kind:<24} {sum(a.right for a in mine):>3}/{len(mine):<3} said: "
              + ", ".join(f"{k} {c}" for k, c in said))  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="a folder written by ledgerlens-datagen --out")
    parser.add_argument("--checkpoints", nargs="+", default=list(CHECKPOINTS), choices=list(CHECKPOINTS))
    parser.add_argument("--limit", type=int, default=None, help="ask about at most this many invoices per task")
    args = parser.parse_args()

    truths = [
        GroundTruth.model_validate_json(p.read_text(encoding="utf-8")) for p in sorted(args.folder.glob("[0-9]*.json"))
    ]
    by_index = {t.index: t for t in truths}
    anomalous = [t for t in truths if t.anomaly][: args.limit]
    clean = [t for t in truths if not t.anomaly][: len(anomalous)]  # as many clean invoices as anomalous ones
    print(f"{len(truths)} invoices; asking about {len(anomalous)} with an anomaly and {len(clean)} clean")

    rows = []
    for checkpoint in args.checkpoints:
        start = time.perf_counter()
        model = LayaDecisions.load(checkpoint)
        print(f"\n== {checkpoint}: loaded in {time.perf_counter() - start:.1f} s")
        model.choice("warm-up", KIND_QUESTION, KINDS)  # the first call pays one-time GPU setup; not timed
        results = {
            "flag": run_flag(model, anomalous + clean),
            "kind en": run_kind(model, anomalous, by_index, "en"),
            "kind ar": run_kind(model, anomalous, by_index, "ar"),
        }
        for name, asked in results.items():
            rows.append({"checkpoint": checkpoint} | summary(name, asked))
            if name.startswith("kind"):
                print(f"  {name}:")
                print_kinds(asked)
        del model
        gc.collect()  # free this checkpoint's GPU memory before loading the next

    print()
    print_table(rows)


if __name__ == "__main__":
    main()
