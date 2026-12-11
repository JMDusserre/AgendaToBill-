(() => {
    const dayFormat = new Intl.DateTimeFormat("sv-SE", { timeZone: "Europe/Paris", dateStyle: "short" });
    const timeFormat = new Intl.DateTimeFormat("fr-FR", { timeZone: "Europe/Paris", hour: "2-digit", minute: "2-digit" });
    const monthFormat = new Intl.DateTimeFormat("fr-FR", { timeZone: "UTC", month: "long", year: "numeric" });
    const dateFormat = new Intl.DateTimeFormat("fr-FR", { timeZone: "UTC", weekday: "long", day: "numeric", month: "long" });
    const monthHeading = document.getElementById("monthYear");
    const calendar = document.getElementById("calendarGrid");
    const list = document.getElementById("agenda-list");
    const empty = document.getElementById("agenda-empty");
    const [todayYear, todayMonth] = dayFormat.format(new Date()).split("-").map(Number);
    let year = todayYear;
    let month = todayMonth - 1;

    const eventsByDay = new Map();
    const events = JSON.parse(document.getElementById("agenda-events").textContent);
    for (const event of events) {
        const when = new Date(event.iso_start);
        const day = dayFormat.format(when);
        if (!eventsByDay.has(day)) eventsByDay.set(day, []);
        eventsByDay.get(day).push({ ...event, when });
    }

    function eventRow(event, showStatus) {
        const row = document.createElement("div");
        row.className = "event-block " + ({ "terminé": "c-termine", "en cours": "c-encours" }[event.status] || "c-avenir");
        const time = document.createElement("time");
        time.className = "event-time";
        time.dateTime = event.iso_start;
        time.textContent = timeFormat.format(event.when);
        const title = document.createElement("span");
        title.textContent = event.summary;
        row.append(time, title);
        if (showStatus) {
            const status = document.createElement("small");
            status.className = "event-status";
            status.textContent = event.status;
            row.append(status);
        } else {
            row.setAttribute("aria-label", `${time.textContent}, ${event.summary}, ${event.status}`);
        }
        return row;
    }

    function renderCalendar() {
        const first = new Date(Date.UTC(year, month, 1));
        const count = new Date(Date.UTC(year, month + 1, 0)).getUTCDate();
        monthHeading.textContent = monthFormat.format(first);
        const cells = document.createDocumentFragment();
        const days = document.createDocumentFragment();
        const offset = (first.getUTCDay() + 6) % 7;
        for (let index = 0; index < offset; index++) {
            const spacer = document.createElement("div");
            spacer.className = "day-cell day-empty";
            spacer.setAttribute("aria-hidden", "true");
            cells.append(spacer);
        }
        const today = dayFormat.format(new Date());
        let hasEvents = false;
        for (let day = 1; day <= count; day++) {
            const date = new Date(Date.UTC(year, month, day));
            const key = date.toISOString().slice(0, 10);
            const matches = eventsByDay.get(key) || [];
            const cell = document.createElement("div");
            cell.className = key === today ? "day-cell day-today" : "day-cell";
            const dayNumber = document.createElement("time");
            dayNumber.className = "day-num";
            dayNumber.dateTime = key;
            dayNumber.textContent = day;
            cell.append(dayNumber);
            if (matches.length) {
                hasEvents = true;
                const group = document.createElement("section");
                group.className = "agenda-day";
                const heading = document.createElement("h3");
                heading.textContent = dateFormat.format(date);
                group.append(heading);
                for (const event of [...matches].sort((a, b) => a.when - b.when)) {
                    cell.append(eventRow(event, false));
                    group.append(eventRow(event, true));
                }
                days.append(group);
            }
            cells.append(cell);
        }
        calendar.replaceChildren(cells);
        list.replaceChildren(days);
        empty.hidden = hasEvents;
    }

    for (const button of document.querySelectorAll("[data-agenda-month]")) {
        button.addEventListener("click", () => {
            const next = new Date(Date.UTC(year, month + Number(button.dataset.agendaMonth), 1));
            year = next.getUTCFullYear();
            month = next.getUTCMonth();
            renderCalendar();
        });
    }
    document.querySelector("[data-agenda-today]").addEventListener("click", () => {
        year = todayYear;
        month = todayMonth - 1;
        renderCalendar();
    });
    renderCalendar();
})();
