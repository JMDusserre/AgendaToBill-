(() => {
    const editor = document.getElementById("client-editor");
    const form = editor.querySelector("form");
    const title = document.getElementById("client-editor-title");
    let opener;

    function edit(button, data = {}) {
        opener = button;
        form.reset();
        form.elements.original.value = data.nom || "";
        form.elements.eleve.value = data.displayName || "";
        form.elements.tarif.value = data.tarif || "";
        form.elements.parent.value = data.parent || "";
        form.elements.adresse.value = data.adresse || "";
        title.textContent = data.nom ? "Modifier la fiche" : "Nouveau client";
        editor.showModal();
        form.elements.eleve.focus();
    }

    for (const button of document.querySelectorAll("[data-new-client], [data-edit-client]")) {
        button.addEventListener("click", () => edit(button, button.dataset));
    }
    for (const button of editor.querySelectorAll("[data-close-editor]")) {
        button.addEventListener("click", () => editor.close());
    }
    editor.addEventListener("close", () => opener?.focus());

    for (const deletion of document.querySelectorAll("form[data-confirm]")) {
        deletion.addEventListener("submit", event => {
            if (!window.confirm(deletion.dataset.confirm)) event.preventDefault();
        });
    }

    const filter = document.getElementById("client-filter");
    if (!filter) return;
    const entries = [...document.querySelectorAll("[data-client-name]")];
    const count = document.getElementById("client-count");
    const empty = document.getElementById("client-empty");
    const fold = value => value.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase().trim();
    filter.addEventListener("input", () => {
        const query = fold(filter.value);
        let visible = 0;
        for (const entry of entries) {
            entry.hidden = !fold(entry.dataset.clientName).includes(query);
            if (!entry.hidden) visible++;
        }
        count.textContent = `${visible} ${visible === 1 ? "fiche" : "fiches"}`;
        empty.hidden = visible > 0;
    });
})();
