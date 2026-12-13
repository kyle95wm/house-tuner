// Favourites editor: browse a provider's categories and channels on the left, the group's
// channels on the right. Every click saves straight away (no page reloads).
(function () {
  const root = document.getElementById("fav-editor");
  if (!root) return;
  const gid = root.dataset.gid;
  const csrf = root.dataset.csrf;
  const $ = (id) => document.getElementById(id);
  const sourceSel = $("fe-source"), search = $("fe-search"), cats = $("fe-cats"),
    list = $("fe-channels"), title = $("fe-list-title"), addAll = $("fe-add-all"),
    members = $("fe-members"), count = $("fe-count");
  let current = { category: null, q: "" };
  let shown = [];       // channels in the browse list
  let inGroup = new Set();

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const logo = (url) => url ? `<img class="fe-logo" src="${esc(url)}" loading="lazy" referrerpolicy="no-referrer" alt="" onerror="this.style.visibility='hidden'">` : `<span class="fe-logo"></span>`;

  async function api(path, body) {
    const opts = body === undefined ? {} : {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF": csrf },
      body: JSON.stringify(body),
    };
    const res = await fetch(`/admin/favourites/${gid}/${path}`, { credentials: "same-origin", ...opts });
    if (res.redirected) { location.reload(); throw new Error("signed out"); }
    if (!res.ok) {
      let msg = `Error ${res.status}`;
      try { const j = await res.json(); msg = j.detail || msg; } catch (e) {}
      alert(msg);
      throw new Error(msg);
    }
    return res.json();
  }

  function renderMembers(rows) {
    inGroup = new Set(rows.map((r) => r.id));
    count.textContent = `(${rows.length})`;
    members.innerHTML = rows.length ? rows.map((r, i) => `
      <li class="${r.hidden ? "dim" : ""}" data-id="${r.id}">
        <span class="fe-num">${r.number}</span>${logo(r.logo)}
        <span class="fe-name">${esc(r.name)}<small>${esc(r.source)}${r.category ? " · " + esc(r.category) : ""}${r.hidden ? " · hidden on TVs" : ""}</small></span>
        <span class="fe-actions">
          <button class="icon" data-move="-1" ${i === 0 ? "disabled" : ""} title="Move up">↑</button>
          <button class="icon" data-move="1" ${i === rows.length - 1 ? "disabled" : ""} title="Move down">↓</button>
          <button class="icon danger" data-remove title="Remove">✕</button>
        </span>
      </li>`).join("") : `<li class="muted fe-empty">No channels yet. Add some from the left.</li>`;
    renderChannels();
  }

  function renderChannels() {
    const missing = shown.filter((c) => !inGroup.has(c.id));
    addAll.hidden = !(current.category !== null && !current.q && missing.length);
    addAll.textContent = `Add all ${missing.length}`;
    list.innerHTML = shown.length ? shown.map((c) => `
      <li data-id="${c.id}" class="${inGroup.has(c.id) ? "added" : ""}">
        <span class="fe-num">${c.number}</span>${logo(c.logo)}
        <span class="fe-name">${esc(c.name)}${current.q ? `<small>${esc(c.source)}${c.category ? " · " + esc(c.category) : ""}</small>` : ""}</span>
        <button class="${inGroup.has(c.id) ? "secondary" : ""} small-button" data-toggle>${inGroup.has(c.id) ? "✓ Added" : "+ Add"}</button>
      </li>`).join("") : (current.q || current.category !== null ? `<li class="muted fe-empty">No channels.</li>` : "");
  }

  async function loadCategories() {
    const rows = await api(`categories?source_id=${sourceSel.value}`);
    cats.innerHTML = rows.map((c) => `<li><button data-cat="${c.id}">${esc(c.name)} <span class="muted">${c.count}</span></button></li>`).join("");
  }

  async function loadChannels() {
    const params = new URLSearchParams({ source_id: sourceSel.value });
    if (current.q) params.set("q", current.q);
    else if (current.category !== null) params.set("category_id", current.category);
    shown = (current.q || current.category !== null) ? await api(`channels?${params}`) : [];
    renderChannels();
  }

  async function change(ids, on) {
    const r = await api("members", { channel_ids: ids, on });
    renderMembers(r.members);
  }

  // ---- events
  cats.addEventListener("click", (e) => {
    const b = e.target.closest("[data-cat]");
    if (!b) return;
    cats.querySelectorAll("button").forEach((x) => x.classList.toggle("active", x === b));
    current = { category: Number(b.dataset.cat), q: "" };
    search.value = "";
    title.textContent = b.firstChild.textContent.trim();
    loadChannels();
  });
  let timer;
  search.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      current.q = search.value.trim();
      if (current.q) {
        cats.querySelectorAll("button").forEach((x) => x.classList.remove("active"));
        title.textContent = `Matching “${current.q}”`;
      } else if (current.category === null) {
        title.textContent = "Pick a category, or search.";
      }
      loadChannels();
    }, 200);
  });
  sourceSel.addEventListener("change", () => {
    current = { category: null, q: search.value.trim() };
    title.textContent = current.q ? `Matching “${current.q}”` : "Pick a category, or search.";
    loadCategories();
    loadChannels();
  });
  list.addEventListener("click", (e) => {
    const b = e.target.closest("[data-toggle]");
    if (!b) return;
    const id = Number(b.closest("li").dataset.id);
    change([id], !inGroup.has(id));
  });
  addAll.addEventListener("click", () => {
    const ids = shown.filter((c) => !inGroup.has(c.id)).map((c) => c.id);
    if (ids.length > 50 && !confirm(`Add ${ids.length} channels to this group?`)) return;
    change(ids, true);
  });
  members.addEventListener("click", async (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    const id = Number(b.closest("li").dataset.id);
    if (b.dataset.remove !== undefined) change([id], false);
    else if (b.dataset.move) renderMembers((await api(`members/${id}/move`, { delta: Number(b.dataset.move) })).members);
  });

  // ---- start
  (async function () {
    const d = await api("data");
    sourceSel.innerHTML = d.sources.map((x) => `<option value="${x.id}">${esc(x.name)}</option>`).join("");
    sourceSel.hidden = d.sources.length < 2;
    renderMembers(d.members);
    if (d.sources.length) await loadCategories();
  })();
})();
