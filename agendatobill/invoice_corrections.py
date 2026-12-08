"""Prepare correction options without changing the invoice archive."""

import re
from dataclasses import dataclass
from decimal import Decimal


_AMOUNT = re.compile(r"[0-9]+(?:[.,][0-9]{1,2})?")
CORRECTION_CASES = {
    "test": "Facture fictive",
    "unpaid": "Facture émise et impayée",
    "paid": "Facture réglée en tout ou partie",
}


@dataclass(frozen=True)
class CorrectionStep:
    label: str
    amount: Decimal | None
    is_document: bool = True


def parse_corrected_amount(value):
    value = value.strip()
    if not value:
        return None
    if not _AMOUNT.fullmatch(value):
        raise ValueError("Saisis un montant en euros avec deux décimales au maximum.")
    return Decimal(value.replace(",", "."))


def correction_steps(case, *, cancelled, original_amount, corrected_amount):
    """Describe the documents to prepare for the selected payment situation."""
    if case == "test":
        label = "Retirer le PDF fictif des archives" if cancelled else "Retirer le PDF fictif et reprendre la facturation"
        return [CorrectionStep(label, None, is_document=False)]
    if cancelled:
        return [CorrectionStep("Avoir intégral", original_amount)]
    if case == "unpaid":
        return [CorrectionStep("Facture rectificative", corrected_amount)]
    return [
        CorrectionStep("Avoir intégral", original_amount),
        CorrectionStep("Nouvelle facture", corrected_amount),
    ]
