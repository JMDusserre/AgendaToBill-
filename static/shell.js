(() => {
    const root = document.documentElement;
    const store = (key, value) => {
        try {
            localStorage.setItem(key, value);
        } catch {
            // Keep the current preference for this page.
        }
    };

    for (const select of document.querySelectorAll("[data-theme-select]")) {
        select.value = root.dataset.theme || "system";
        select.addEventListener("change", () => {
            if (select.value === "system") delete root.dataset.theme;
            else root.dataset.theme = select.value;
            store("agenda.theme", select.value);
        });
    }

    const sidebarToggle = document.querySelector("[data-sidebar-toggle]");
    if (sidebarToggle) {
        const updateSidebarButton = () => {
            const collapsed = root.dataset.sidebar === "collapsed";
            const label = collapsed ? "Développer le menu" : "Réduire le menu";
            sidebarToggle.setAttribute("aria-pressed", String(collapsed));
            sidebarToggle.setAttribute("aria-label", label);
            sidebarToggle.title = label;
        };
        sidebarToggle.hidden = false;
        updateSidebarButton();
        sidebarToggle.addEventListener("click", () => {
            root.dataset.sidebar = root.dataset.sidebar === "collapsed" ? "expanded" : "collapsed";
            store("agenda.sidebar", root.dataset.sidebar);
            updateSidebarButton();
        });
    }

    for (const button of document.querySelectorAll("[data-dismiss-notice]")) {
        button.hidden = false;
        button.addEventListener("click", () => {
            button.closest(".notice").remove();
            document.querySelector("main h1")?.focus();
        });
    }

    for (const link of document.querySelectorAll("[data-sync-link]")) {
        const label = link.querySelector("span");
        link.addEventListener("click", event => {
            if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            if (link.getAttribute("aria-busy") === "true") {
                event.preventDefault();
                return;
            }
            link.setAttribute("aria-busy", "true");
            label.textContent = "Synchronisation…";
            if (link.href === window.location.href) {
                event.preventDefault();
                window.location.reload();
            }
        });
        window.addEventListener("pageshow", () => {
            link.removeAttribute("aria-busy");
            label.textContent = "Synchroniser";
        });
    }

    const command = document.getElementById("command-menu");
    if (!command || typeof command.showModal !== "function") return;
    const opener = document.querySelector("[data-open-command]");
    const query = document.getElementById("command-query");
    const links = [...command.querySelectorAll("[data-command-link]")];
    const search = command.querySelector("[data-command-search]");
    const searchBase = new URL(search.href);
    const normalize = value => value.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();
    let returnFocus;

    function updateResults() {
        const term = query.value.trim();
        for (const link of links) link.hidden = !normalize(link.textContent).includes(normalize(term));
        search.hidden = !term;
        const destination = new URL(searchBase);
        destination.searchParams.set("search", term);
        search.href = destination.href;
    }

    function openCommand() {
        if (command.open) return;
        returnFocus = document.activeElement;
        query.value = "";
        updateResults();
        command.showModal();
        query.focus();
    }

    opener.hidden = false;
    opener.addEventListener("click", openCommand);
    command.querySelector("[data-close-command]").addEventListener("click", () => command.close());
    command.addEventListener("close", () => returnFocus?.focus());
    command.addEventListener("click", event => {
        if (event.target === command) command.close();
    });
    query.addEventListener("input", updateResults);
    command.addEventListener("keydown", event => {
        const visible = [...links, search].filter(link => !link.hidden);
        if (!visible.length) return;
        if (event.key === "Enter" && event.target === query) {
            event.preventDefault();
            (visible.find(link => link !== search && normalize(link.textContent.trim()) === normalize(query.value.trim())) ||
                (!search.hidden ? search : visible[0])).click();
        } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            const index = visible.indexOf(document.activeElement);
            if (event.key === "ArrowDown") (visible[index + 1] || query).focus();
            else (index < 0 ? visible.at(-1) : visible[index - 1] || query).focus();
        }
    });
    const shortcut = opener.querySelector("[data-command-shortcut]");
    shortcut.textContent = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘ K" : "Ctrl K";
    document.addEventListener("keydown", event => {
        if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
            const activeDialog = document.querySelector("dialog[open]");
            if (activeDialog && activeDialog !== command) return;
            event.preventDefault();
            if (command.open) command.close();
            else openCommand();
        }
    });
})();
