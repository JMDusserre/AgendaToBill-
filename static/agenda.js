let currentDate = new Date();
// The agenda template supplies event data as a JSON script element.
const rawEvents = JSON.parse(document.getElementById('agenda-events').textContent);

function parisDay(iso) {
    const parts = new Intl.DateTimeFormat('fr-FR', {
        timeZone: 'Europe/Paris',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit'
    }).formatToParts(new Date(iso));
    const value = function(type) {
        return parts.find(function(part) { return part.type === type; }).value;
    };
    return value('year') + '-' + value('month') + '-' + value('day');
}

function renderCalendar() {
    const year = currentDate.getFullYear();
    const month = currentDate.getMonth();

    const formatter = new Intl.DateTimeFormat('fr-FR', { month: 'long', year: 'numeric' });
    document.getElementById('monthYear').textContent = formatter.format(new Date(year, month, 1));

    const firstDay = new Date(year, month, 1).getDay();
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    const grid = document.getElementById('calendarGrid');
    grid.innerHTML = '';

    let startOffset = firstDay === 0 ? 6 : firstDay - 1;
    for(let i=0; i<startOffset; i++) {
        const empty = document.createElement('div');
        empty.className = 'day-cell day-empty';
        grid.appendChild(empty);
    }

    for(let d=1; d<=daysInMonth; d++) {
        const monthStr = String(month + 1).padStart(2, '0');
        const dayStr = String(d).padStart(2, '0');
        const dateString = year + '-' + monthStr + '-' + dayStr;
        const cell = document.createElement('div');
        cell.className = 'day-cell';
        const num = document.createElement('div');
        num.className = 'day-num';
        num.textContent = String(d);
        cell.appendChild(num);

        rawEvents.forEach(ev => {
            if(parisDay(ev.iso_start) !== dateString) return;
            let cssClass = 'c-avenir';
            if(ev.status === 'terminé') cssClass = 'c-termine';
            if(ev.status === 'en cours') cssClass = 'c-encours';
            const eventDate = new Date(ev.iso_start);
            const timeStr = eventDate.toLocaleTimeString('fr-FR', {hour: '2-digit', minute:'2-digit'});
            const block = document.createElement('div');
            block.className = 'event-block ' + cssClass;
            const time = document.createElement('span');
            time.style.opacity = '0.65';
            time.style.marginRight = '3px';
            time.textContent = timeStr;
            const label = document.createElement('span');
            label.textContent = ev.summary;
            block.appendChild(time);
            block.appendChild(label);
            cell.appendChild(block);
        });
        grid.appendChild(cell);
    }
}

function changeMonth(delta) {
    currentDate.setMonth(currentDate.getMonth() + delta);
    renderCalendar();
}

renderCalendar();
