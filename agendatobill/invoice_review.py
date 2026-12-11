"""Find archived invoices that need a decision before issuing another PDF."""

import re
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import func, select

from agendatobill.billing import STABLE_KEY_PREFIX, fold_name
from agendatobill.models import InvoiceCorrection, InvoiceDocument, InvoiceReview, LegacyInvoiceMatch, db


REVIEW_REQUIRED = "Facturation bloquée : rapprochement ambigu avec une facture historique. Vérifie les archives."
MISSING_ARCHIVE = "Facturation bloquée : rapprochement ambigu avec une ancienne facturation dont le PDF est absent."
_ARCHIVED_CLIENT = re.compile(r"^facture_(.+?)_\d{2}-\d{2}-\d{4}(?:_|\.|$)", re.IGNORECASE)


@dataclass(frozen=True)
class InvoiceCandidate:
    filename: str
    invoice_number: int | None
    linkable: bool


class InvoiceHistory:
    """Read invoice metadata and review decisions without loading the PDF contents."""

    def __init__(self):
        documents = db.session.execute(
            select(InvoiceDocument.filename, InvoiceDocument.invoice_number, InvoiceDocument.event_key)
            .where(func.lower(InvoiceDocument.filename).endswith(".pdf"))
            .where(InvoiceDocument.filename.not_in(
                select(InvoiceCorrection.credit_filename).where(InvoiceCorrection.credit_filename.is_not(None))
            ))
            .order_by(InvoiceDocument.invoice_number.desc().nulls_last(), InvoiceDocument.filename)
        ).all()
        by_filename = {invoice.filename: invoice for invoice in documents}
        by_key = defaultdict(list)
        for invoice in documents:
            by_key[invoice.event_key].append(invoice)

        self.links = {key: invoices[0] for key, invoices in by_key.items() if key}
        self.claimed = {
            invoice.filename for invoice in documents if (invoice.event_key or "").startswith(STABLE_KEY_PREFIX)
        }
        self.historical = [invoice for invoice in documents if invoice.filename not in self.claimed]
        self.conflicts = {}
        for match in LegacyInvoiceMatch.query.all():
            invoices = by_key.get(match.legacy_key, [])
            if not match.confirmed:
                self.conflicts[match.event_key] = {invoice.filename for invoice in invoices}
            elif invoices:
                self.links.setdefault(match.event_key, invoices[0])
                self.claimed.update(invoice.filename for invoice in invoices)

        self.distinct = set()
        for review in InvoiceReview.query.all():
            invoice = by_filename.get(review.filename)
            if invoice is None:
                continue
            if review.linked:
                self.links.setdefault(review.event_key, invoice)
                self.claimed.add(review.filename)
            else:
                self.distinct.add((review.event_key, review.filename))

    def candidates(self, event, student_name=None, parent=None):
        if not event.key.startswith(STABLE_KEY_PREFIX):
            return []
        names = {fold_name(name) for name in (event.title, student_name, parent)} - {""}
        conflicts = self.conflicts.get(event.key, set())
        candidates = []
        for invoice in self.historical:
            if (event.key, invoice.filename) in self.distinct:
                continue
            linkable = invoice.filename not in self.claimed
            if invoice.filename in conflicts or (linkable and self._possibly_same_client(invoice, names)):
                candidates.append(InvoiceCandidate(invoice.filename, invoice.invoice_number, linkable))
        return candidates

    def missing_archive(self, event_key):
        return event_key in self.conflicts and not self.conflicts[event_key]

    @staticmethod
    def _possibly_same_client(invoice, names):
        legacy_parts = (invoice.event_key or "").split("|", 2)
        legacy_name = fold_name(legacy_parts[2]) if len(legacy_parts) == 3 else ""
        archived_client = _ARCHIVED_CLIENT.match(invoice.filename)
        filename_name = fold_name(archived_client[1].replace("_", " ")) if archived_client else ""
        known_names = {legacy_name, filename_name} - {""}
        return not known_names or bool(names & known_names)
