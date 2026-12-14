// On phones, tables are shown as stacked cards (style.css): label each cell with its
// column heading. Called again when live sections refresh (live.js).
(function () {
  function label(root) {
    for (const table of (root || document).querySelectorAll("table")) {
      const head = table.querySelector("tr:has(> th)");
      if (!head) continue;
      const names = [...head.children].map((th) => th.textContent.trim());
      for (const tr of table.querySelectorAll("tr")) {
        if (tr === head) continue;
        [...tr.children].forEach((td, i) => {
          if (td.tagName === "TD" && !td.dataset.label && names[i]) td.dataset.label = names[i];
        });
      }
    }
  }
  window.housetunerLabelTables = label;
  label(document);
  // The menu starts open on wide screens (shown as a row) and closed on phones.
  const menu = document.querySelector("details.menu");
  const phone = window.matchMedia("(max-width: 760px)");
  function fit() { if (menu) menu.open = !phone.matches; }
  fit();
  phone.addEventListener("change", fit);
})();
// <time data-ts="epoch seconds">: show in this phone's or computer's own time zone.
(function () {
  const fmt = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
  window.housetunerLocalTimes = function (root) {
    for (const t of (root || document).querySelectorAll("time[data-ts]")) {
      t.textContent = fmt.format(new Date(Number(t.dataset.ts) * 1000));
    }
  };
  window.housetunerLocalTimes();
})();
