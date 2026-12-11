const invoiceSelection = document.getElementById("invoice-selection");
const selectionSummary = document.getElementById("invoice-selection-summary");
const issueInvoices = document.getElementById("issue-invoices");
const issueLabel = document.getElementById("issue-invoices-label");
const toggleInvoices = invoiceSelection.querySelector("[data-toggle-invoices]");
const billableCourses = [...invoiceSelection.querySelectorAll('input[name="event_ids"][data-amount-cents]:not(:disabled)')];
const euroFormat = new Intl.NumberFormat("fr-FR", { style: "currency", currency: "EUR" });

function updateInvoiceSelection() {
    const selected = billableCourses.filter(course => course.checked);
    const count = selected.length;
    const totalCents = selected.reduce((total, course) => total + Number(course.dataset.amountCents), 0);
    toggleInvoices.textContent = count === billableCourses.length ? "Tout décocher" : "Tout sélectionner";
    issueInvoices.disabled = count === 0;
    if (count === 0) {
        selectionSummary.textContent = "Aucun cours sélectionné";
        issueLabel.textContent = "Émettre les factures";
    } else {
        const courses = count === 1 ? "1 cours sélectionné" : `${count} cours sélectionnés`;
        selectionSummary.textContent = `${courses} · ${euroFormat.format(totalCents / 100)}`;
        issueLabel.textContent = count === 1 ? "Émettre 1 facture" : `Émettre ${count} factures`;
    }
}

toggleInvoices.hidden = billableCourses.length < 2;
toggleInvoices.addEventListener("click", () => {
    const selectAll = billableCourses.some(course => !course.checked);
    for (const course of billableCourses) course.checked = selectAll;
    updateInvoiceSelection();
});
invoiceSelection.addEventListener("change", updateInvoiceSelection);
window.addEventListener("pageshow", updateInvoiceSelection);
updateInvoiceSelection();
