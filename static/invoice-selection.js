const invoiceSelection = document.getElementById("invoice-selection");
const selectionSummary = document.getElementById("invoice-selection-summary");
const issueInvoices = document.getElementById("issue-invoices");
const euroFormat = new Intl.NumberFormat("fr-FR", { style: "currency", currency: "EUR" });

function updateInvoiceSelection() {
    const selected = invoiceSelection.querySelectorAll('input[name="event_ids"][data-amount-cents]:checked:not(:disabled)');
    const count = selected.length;
    let totalCents = 0;
    for (const course of selected) {
        totalCents += Number(course.dataset.amountCents);
    }

    issueInvoices.disabled = count === 0;
    if (count === 0) {
        selectionSummary.textContent = "Aucun cours sélectionné";
        issueInvoices.textContent = "Émettre les factures";
    } else {
        const courses = count === 1 ? "1 cours sélectionné" : `${count} cours sélectionnés`;
        selectionSummary.textContent = `${courses} · ${euroFormat.format(totalCents / 100)}`;
        issueInvoices.textContent = count === 1 ? "Émettre 1 facture" : `Émettre ${count} factures`;
    }
}

invoiceSelection.addEventListener("change", updateInvoiceSelection);
window.addEventListener("pageshow", updateInvoiceSelection);
updateInvoiceSelection();
