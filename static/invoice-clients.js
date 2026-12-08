const associationDialog = document.getElementById("client-association-dialog");
const associationForm = document.getElementById("client-association-form");
const creationPanel = document.getElementById("client-creation-panel");
const creationForm = document.getElementById("client-creation-form");
const creationError = document.getElementById("client-creation-error");
const submitCreation = creationForm.querySelector('button[type="submit"]');
const closeDialog = associationDialog.querySelector("[data-close-dialog]");
const searchInput = document.getElementById("client-association-search");
const studentList = document.getElementById("client-association-student");
const emptyMessage = document.getElementById("client-association-empty");
const submitAssociation = associationForm.querySelector('button[type="submit"]');
const courseTitle = document.getElementById("client-association-course");

function searchText(value) {
    return value.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase().trim();
}

const clientChoices = Array.from(studentList.options, option => ({
    option,
    searchableName: searchText(option.dataset.name)
}));

function filterClients(selectedName) {
    const query = searchText(searchInput.value);
    const matches = clientChoices.filter(client => client.searchableName.includes(query));
    studentList.replaceChildren(...matches.map(client => client.option));
    studentList.value = selectedName;
    emptyMessage.hidden = matches.length > 0;
    submitAssociation.disabled = !studentList.value;
}

for (const button of document.querySelectorAll(".associate-client")) {
    button.addEventListener("click", () => {
        associationForm.elements.event_key.value = button.dataset.eventKey;
        creationForm.reset();
        creationForm.elements.event_key.value = button.dataset.eventKey;
        creationForm.elements.eleve.value = button.dataset.suggestedName;
        creationPanel.open = false;
        creationError.hidden = true;
        courseTitle.textContent = button.dataset.eventTitle;
        searchInput.value = "";
        filterClients(button.dataset.studentName);
        associationDialog.showModal();
        const firstControl = searchInput.disabled ? creationPanel.querySelector("summary") : searchInput;
        firstControl.focus();
    });
}

searchInput.addEventListener("input", () => filterClients(studentList.value));
studentList.addEventListener("change", () => {
    submitAssociation.disabled = !studentList.value;
});
closeDialog.addEventListener("click", () => associationDialog.close());
creationPanel.addEventListener("toggle", () => {
    if (creationPanel.open) {
        creationForm.elements.eleve.focus();
    }
});

associationDialog.addEventListener("cancel", event => {
    if (submitCreation.disabled) {
        event.preventDefault();
    }
});

function showCreationError(message) {
    creationError.textContent = message;
    creationError.hidden = false;
    creationError.focus();
}

creationForm.addEventListener("submit", async event => {
    event.preventDefault();
    creationError.hidden = true;
    submitCreation.disabled = true;
    closeDialog.disabled = true;
    const fallback = "Impossible d’enregistrer la fiche. Réessaie.";
    try {
        const response = await fetch(creationForm.getAttribute("action"), {
            method: "POST",
            headers: { Accept: "application/json" },
            body: new FormData(creationForm)
        });
        const result = await response.json();
        if (response.ok && result.redirect) {
            window.location.assign(result.redirect);
        } else {
            showCreationError(result.error || fallback);
        }
    } catch {
        showCreationError(fallback);
    } finally {
        submitCreation.disabled = false;
        closeDialog.disabled = false;
    }
});
