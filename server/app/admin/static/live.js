// Live sections: elements with data-live and an id are refreshed from the server every
// few seconds (Now playing, TVs, source status), without reloading the page.
// A section is left alone while you're typing in it or have unsaved changes in it.
(function () {
  const EVERY_MS = 5000;
  if (!document.querySelector("[data-live][id]")) return;

  // Fields you've changed stay as you left them until you save (which reloads the page).
  document.addEventListener("input", (e) => {
    const section = e.target.closest("[data-live]");
    if (section) section.dataset.dirty = "1";
  });

  function busy(section) {
    if (section.dataset.dirty) return true;
    const a = document.activeElement;
    return a && section.contains(a) && a.matches("input, textarea, select");
  }

  let running = false;
  // [opened]: someone just came back to the page (the server may check the providers then,
  // not every few seconds while the page is left open).
  async function refresh(opened) {
    if (running || document.hidden) return;
    running = true;
    try {
      const res = await fetch(location.href, { credentials: "same-origin", cache: "no-store", headers: opened ? {} : { "X-Live-Refresh": "1" } });
      // Signed out meanwhile (redirect to the login page): leave the page as it is.
      if (!res.ok || res.redirected) return;
      const doc = new DOMParser().parseFromString(await res.text(), "text/html");
      for (const section of document.querySelectorAll("[data-live][id]")) {
        if (busy(section)) continue;
        const fresh = doc.getElementById(section.id);
        // Dress the fresh copy as the page dressed its own (phone labels, local times), so an
        // unchanged section compares equal and isn't rebuilt under your finger.
        if (fresh) { window.housetunerLabelTables?.(fresh); window.housetunerLocalTimes?.(fresh); }
        if (fresh && fresh.innerHTML !== section.innerHTML) {
          // Keep expanded parts (a TV's event list) expanded.
          const open = [...section.querySelectorAll("details[open][id]")].map((d) => d.id);
          section.innerHTML = fresh.innerHTML;
          for (const id of open) document.getElementById(id)?.setAttribute("open", "");
        }
      }
    } catch (e) {
      // Server restarting or offline: try again next time.
    } finally {
      running = false;
    }
  }

  setInterval(() => refresh(false), EVERY_MS);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(true); });
})();
