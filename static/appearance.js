// Set preferences before the first paint. The system theme remains the default.
try {
    const theme = localStorage.getItem("agenda.theme");
    if (theme === "light" || theme === "dark") {
        document.documentElement.dataset.theme = theme;
    }
    if (localStorage.getItem("agenda.sidebar") === "collapsed") {
        document.documentElement.dataset.sidebar = "collapsed";
    }
} catch {
    // The app also works when storage is unavailable.
}
