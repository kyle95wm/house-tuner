// House Tuner in a browser: pick a channel, play it, keep the stream's lease alive.
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const video = $("video"), overlay = $("overlay"), listSel = $("list"), search = $("search"), providerSel = $("provider");
  const chanlist = $("chanlist"), ccBtn = $("cc"), audioSel = $("audio"), statusEl = $("status"), sendBtn = $("send");
  const store = window.localStorage;

  // Safari (iPhone, iPad, Mac) plays HLS itself, Dolby sound included; elsewhere hls.js.
  const isSafari = /^((?!chrome|chromium|android|crios|fxios|edg).)*safari/i.test(navigator.userAgent);
  const nativeHls = !!video.canPlayType("application/vnd.apple.mpegurl") && (isSafari || !(window.Hls && Hls.isSupported()));
  // Not on iPhones and iPads: they play stereo anyway, and switching the phone's sound
  // into Dolby took 3-6 s whenever the channel before had plain stereo sound.
  const isIos = /iPhone|iPad|iPod/.test(navigator.userAgent) || (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
  const dolby = nativeHls && !isIos && (!!video.canPlayType('audio/mp4; codecs="ac-3"') || !!video.canPlayType('audio/mp4; codecs="ec-3"'));

  let lists = null, channels = [], guide = {}, current = null, lease = null, hls = null;
  let recPlaying = null;  // the recording playing (no channel, and no stream of a provider's), or null
  let catchup = null;  // the past programme playing ({title, start, end}), or null for live
  let watching = [], watchingSeen = "[]";  // "On other TVs": live channels others are watching
  // Phones: the list picker and search stay just under the picture while the list scrolls.
  const playerEl = document.querySelector(".player");
  if (window.ResizeObserver && playerEl) {
    new ResizeObserver(() => document.documentElement.style.setProperty("--player-h", `${playerEl.offsetHeight}px`)).observe(playerEl);
  }

  let playerTracks = false, prefApplied = null;  // a relayed channel: the menu lists the player's tracks
  let tunedAt = 0, reported = null;  // when the channel was picked; the lease whose start time was sent
  let stalls = null;  // the first minute's stalls: {lease, since, count, ms, longest, at (stalled since)}
  let beatTimer = null, guideTimer = null, captionsOn = store.getItem("housetuner.cc") === "1";

  async function api(path, opts = {}) {
    const r = await fetch(path, {
      credentials: "same-origin",
      ...opts,
      headers: { "X-CSRF": HouseTuner.csrf, ...(opts.body ? { "Content-Type": "application/json" } : {}), ...(opts.headers || {}) },
    });
    if (r.status === 401) { location.href = "/admin/login"; throw new Error("signed out"); }
    let data = null;
    try { data = await r.json(); } catch (_) { data = {}; }
    if (data && data.detail && typeof data.detail === "object") data = data.detail;
    return { status: r.status, data };
  }

  // ---- overlay and status -------------------------------------------------------
  function show(html) { overlay.innerHTML = html; overlay.hidden = false; }
  function hide() { overlay.hidden = true; overlay.innerHTML = ""; }
  function loading(text) { show(`<div><div class="spinner"></div>${esc(text)}</div>`); }
  function esc(s) { return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]); }
  function status(text) { statusEl.textContent = text || ""; }

  // ---- lists ----------------------------------------------------------------------
  async function loadLists() {
    const { data } = await api("/watch/api/lists");
    lists = data;
    // The provider picker narrows the categories to one provider's; it only shows when
    // there's more than one provider. Favourites stay whichever provider is picked.
    providerSel.innerHTML = "";
    providerSel.append(new Option("All providers", ""));
    for (const p of data.providers) providerSel.append(new Option(p.name, String(p.id)));
    providerSel.hidden = data.providers.length < 2;
    const savedProvider = store.getItem("housetuner.provider") || "";
    providerSel.value = [...providerSel.options].some((o) => o.value === savedProvider) ? savedProvider : "";
    buildLists();
    await fetchWatching(false);
    const saved = store.getItem("housetuner.list");
    if (saved && [...listSel.options].some((o) => o.value === saved)) listSel.value = saved;
    await loadChannels();
  }

  function buildLists() {
    listSel.innerHTML = "";
    if (lists.favourites.length) {
      const g = document.createElement("optgroup"); g.label = "Favourites";
      for (const f of lists.favourites) g.append(new Option(`${f.label} (${f.count})`, `fav:${f.id}`));
      listSel.append(g);
    }
    const only = providerSel.value;
    for (const p of lists.providers) {
      if (only && String(p.id) !== only) continue;
      const g = document.createElement("optgroup"); g.label = p.name;
      for (const c of p.categories) g.append(new Option(`${c.name} (${c.count})`, `cat:${c.id}`));
      listSel.append(g);
    }
    watchingSeen = "";  // put "On other TVs" back at the top on the next look
  }

  providerSel.addEventListener("change", async () => {
    store.setItem("housetuner.provider", providerSel.value);
    const was = listSel.value;
    buildLists();
    await fetchWatching(false);
    // Stay on the same category if it's still there; otherwise the picked provider's first.
    const keep = was.startsWith("cat:") && [...listSel.options].some((o) => o.value === was);
    if (keep) listSel.value = was;
    else {
      const first = [...listSel.options].find((o) => o.value.startsWith("cat:"));
      if (first) listSel.value = first.value;
    }
    search.value = "";
    await loadChannels();
  });

  async function loadChannels() {
    const v = listSel.value;
    if (!v) { renderList([], "No channels yet."); return; }
    store.setItem("housetuner.list", v);
    if (v === "watching") {
      channels = watching;
      renderList(channels, "Nobody else is watching anything.");
      if (guideOpen) renderGuide();
      return;
    }
    const [kind, id] = v.split(":");
    renderList(null);
    const { data } = await api(`/watch/api/channels?${kind === "fav" ? "favourites" : "category"}=${id}`);
    channels = data.channels || [];
    // A favourites list with more than one provider's channels says whose each one is.
    if (kind === "fav" && lists.providers.length > 1) {
      channels = channels.map((c) => (c.provider ? { ...c, where: c.provider } : c));
    }
    renderList(channels, "No channels in this list.");
    if (guideOpen) renderGuide();
  }

  // "On other TVs" sits at the very top of the list picker, only while someone else is
  // watching something live, so it's easy to watch the same.
  async function fetchWatching(refresh = true) {
    let data;
    try { ({ data } = await api("/watch/api/watching")); } catch (_) { return; }
    const next = data.channels || [];
    const seen = JSON.stringify(next);
    if (refresh && seen === watchingSeen) return;
    watching = next; watchingSeen = seen;
    let opt = listSel.querySelector('option[value="watching"]');
    if (!watching.length) {
      if (!opt) return;
      const was = listSel.value === "watching";
      opt.remove();
      if (was && refresh) { listSel.selectedIndex = 0; search.value = ""; loadChannels(); }
      return;
    }
    if (!opt) { opt = new Option("", "watching"); listSel.prepend(opt); }
    opt.textContent = `On other TVs (${watching.length})`;
    if (refresh && listSel.value === "watching") {
      channels = watching;
      if (!search.value.trim()) renderList(channels, "Nobody else is watching anything.");
    }
  }
  setInterval(() => fetchWatching(), 15000);

  let findTimer = null;
  search.addEventListener("input", () => {
    clearTimeout(findTimer);
    const q = search.value.trim();
    if (!q) { renderList(channels, "No channels in this list."); return; }
    findTimer = setTimeout(async () => {
      const only = providerSel.value;  // the provider filter covers searches too
      const { data } = await api(`/watch/api/find?q=${encodeURIComponent(q)}${only ? `&source=${only}` : ""}`);
      if (search.value.trim() !== q) return;
      // Which category and provider each one is in (the provider only when not picked already).
      const found = (data.channels || []).map((c) => ({ ...c, where: [c.category, only ? "" : c.provider].filter(Boolean).join(" · ") }));
      renderList(found, "No channels found.");
    }, 250);
  });
  listSel.addEventListener("change", () => { search.value = ""; loadChannels(); });

  function renderList(chans, emptyText) {
    chanlist.innerHTML = "";
    if (chans === null) { chanlist.innerHTML = '<li class="empty">Loading…</li>'; return; }
    if (!chans.length) { chanlist.innerHTML = `<li class="empty">${esc(emptyText)}</li>`; return; }
    const frag = document.createDocumentFragment();
    for (const c of chans) {
      const li = document.createElement("li");
      li.tabIndex = 0;
      li.dataset.id = c.id;
      li.innerHTML =
        (c.logo ? `<img class="logo" loading="lazy" referrerpolicy="no-referrer" alt="" src="${esc(c.logo)}">` : `<span></span>`) +
        `<span><div class="name">${esc(c.name)}</div>` +
        (c.where ? `<div class="where">${esc(c.where)}</div>` : "") +
        (c.devices ? `<div class="who">${esc(c.devices.join(", "))}</div>` : "") +
        `<div class="prog"></div></span>`;
      const img = li.querySelector("img");
      if (img) img.onerror = () => { img.style.visibility = "hidden"; };
      li.addEventListener("click", () => pick(c));
      li.addEventListener("keydown", (e) => { if (e.key === "Enter") pick(c); });
      if (current && current.id === c.id) li.classList.add("playing");
      frag.append(li);
    }
    chanlist.append(frag);
    fetchGuide(chans.map((c) => c.id));
  }

  // ---- what's on ------------------------------------------------------------------
  async function fetchGuide(ids) {
    for (let i = 0; i < ids.length; i += 400) {
      const part = ids.slice(i, i + 400);
      const { data } = await api(`/watch/api/now-next?channels=${part.join(",")}`);
      Object.assign(guide, data.channels || {});
      for (const id of part) {
        const li = chanlist.querySelector(`li[data-id="${id}"] .prog`);
        const on = nowOf(id);
        if (li) li.textContent = on ? on.title : "";
      }
    }
    showNow();
  }

  function nowOf(id) {
    const t = Date.now() / 1000;
    return (guide[id] || []).find((p) => p.start <= t && p.stop > t) || null;
  }
  function nextOf(id) {
    const t = Date.now() / 1000;
    return (guide[id] || []).find((p) => p.start > t) || null;
  }
  const hm = (s) => new Date(s * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  // A programme that has started, on a channel that keeps past programmes long enough.
  function canCatchUp(ch, p) {
    const now = Date.now() / 1000;
    return !!ch && ch.catchup_days > 0 && p.start <= now && p.start >= now - ch.catchup_days * 86400;
  }

  function showNow() {
    if (recPlaying) { showRecNow(); return; }
    if (!current) return;
    $("info").hidden = false;
    if (catchup) {
      $("now-prog").innerHTML = `<b>${esc(catchup.title)}</b> <span>${dayWord(catchup.start)}: ${hm(catchup.start)} – ${hm(catchup.end)} · catch-up</span>`;
      return;
    }
    const on = nowOf(current.id), next = nextOf(current.id);
    const el = $("now-prog");
    if (!on) { el.textContent = next ? `Next ${hm(next.start)} · ${next.title}` : ""; return; }
    const pct = Math.max(0, Math.min(100, ((Date.now() / 1000 - on.start) / (on.stop - on.start)) * 100));
    el.innerHTML = `<b>${esc(on.title)}</b>${on.subtitle ? " · " + esc(on.subtitle) : ""} <span>${hm(on.start)} – ${hm(on.stop)}</span>` +
      `<div class="bar"><span style="width:${pct}%"></span></div>` +
      (next ? `Next ${hm(next.start)} · ${esc(next.title)}` : "");
  }

  // ---- the guide --------------------------------------------------------------------
  // A grid of the picked list's programmes, where the channel list was: three hours at a
  // time (two on a phone), from three days back to three days ahead. A programme on now
  // plays at once; anything else shows its details first.
  const guideEl = $("guide"), gridEl = $("g-grid"), guideBtn = $("guide-btn"), pickersEl = document.querySelector(".pickers");
  const HALF_H = 1800;
  let recsOpen = false;  // the recordings list, in the guide's place
  let guideOpen = false, gStart = 0, gData = {}, gToken = 0;
  const gSpan = () => (window.matchMedia("(max-width: 860px)").matches ? 2 : 3) * 3600;
  const floorHalf = (t) => t - (t % HALF_H);

  function openGuide(open) {
    if (open && sportsOpen) openSports(false);
    if (open && recsOpen) openRecs(false);
    guideOpen = open;
    document.body.classList.toggle("guide-open", open);
    guideBtn.classList.toggle("on", open);
    guideEl.hidden = !open;
    if (open) {
      $("guide-pickers").append(pickersEl);  // the same list pickers, moved over
      search.value = "";
      gStart = floorHalf(Date.now() / 1000);
      window.scrollTo(0, 0);
      renderGuide("current");
    } else {
      document.querySelector(".channels").prepend(pickersEl);
      renderList(channels, "No channels in this list.");
    }
  }
  // ---- last channel ---------------------------------------------------------------
  const lastBtn = $("last");
  let previous = JSON.parse(store.getItem("housetuner.previous") || "null");
  function showLast() {
    lastBtn.hidden = !previous || (!recPlaying && (!current || previous.id === current.id));
    if (!lastBtn.hidden) lastBtn.title = `Back to ${previous.name} (L)`;
  }
  function goLast() { if (previous && (recPlaying || (current && previous.id !== current.id))) tune(previous); }
  lastBtn.addEventListener("click", goLast);

  guideBtn.addEventListener("click", () => openGuide(!guideOpen));
  document.addEventListener("keydown", (e) => {
    if (e.target.matches("input, select, textarea")) return;
    if (e.key === "g" || e.key === "G") openGuide(!guideOpen);
    else if ((e.key === "s" || e.key === "S") && sheetEl.hidden) openSports(!sportsOpen);
    else if ((e.key === "r" || e.key === "R") && HouseTuner.recordings && !e.metaKey && !e.ctrlKey && sheetEl.hidden) openRecs(!recsOpen);
    else if (e.key === "Escape" && !recAsk.hidden) closeRecAsk();
    else if ((e.key === "i" || e.key === "I") && sheetEl.hidden) showInfo();
    else if ((e.key === "l" || e.key === "L") && sheetEl.hidden) goLast();
    else if (e.key === "Escape" && !sheetEl.hidden) closeSheet();
    else if (e.key === "Escape" && guideOpen) openGuide(false);
    else if (e.key === "Escape" && sportsOpen) openSports(false);
    else if (e.key === "Escape" && recsOpen) openRecs(false);
  });
  $("g-earlier").addEventListener("click", () => moveGuide(-3600));
  $("g-later").addEventListener("click", () => moveGuide(3600));
  $("g-now").addEventListener("click", () => { gStart = floorHalf(Date.now() / 1000); renderGuide("keep"); });

  function moveGuide(by) {
    const now = floorHalf(Date.now() / 1000);
    gStart = Math.max(now - 3 * 86400, Math.min(now + 3 * 86400 - gSpan(), gStart + by));
    renderGuide("keep");
  }

  // [scroll]: "current" puts the channel being watched in view (else the top); "keep" stays put.
  function renderGuide(scroll = "current") {
    const start = gStart, end = start + gSpan(), token = ++gToken;
    gData = {};
    const day = new Date(start * 1000);
    $("g-day").textContent = day.toDateString() === new Date().toDateString() ? "Today"
      : day.toLocaleDateString([], { weekday: "long", day: "numeric", month: "short" });
    let html = '<div class="g-times"><div></div><div class="g-line">';
    for (let t = start; t < end; t += HALF_H) html += `<span style="left:${((t - start) / (end - start)) * 100}%">${hm(t)}</span>`;
    html += "</div></div>";
    if (!channels.length) html += '<div class="g-none" style="position:static;padding:16px">No channels in this list.</div>';
    for (const c of channels) {
      // Just the logo; the name when there's none (or it doesn't load).
      html += `<div class="g-row" data-id="${c.id}" style="${colourStyle(c)}"><div class="g-ch${current && current.id === c.id ? " playing" : ""}" tabindex="0" title="${esc(c.name)}" aria-label="Watch ${esc(c.name)}"><div class="g-tile">` +
        (c.logo ? `<img loading="lazy" referrerpolicy="no-referrer" alt="${esc(c.name)}" src="${esc(c.logo)}">`
          : `<span class="name">${esc(c.name)}</span>`) +
        `</div></div><div class="g-line"></div></div>`;
    }
    html += '<div class="g-nowline" hidden></div>';
    const keepTop = gridEl.scrollTop;
    gridEl.innerHTML = html;
    if (scroll === "keep") gridEl.scrollTop = keepTop;
    else {
      const row = current && gridEl.querySelector(`.g-row[data-id="${current.id}"]`);
      const head = gridEl.querySelector(".g-times").offsetHeight;
      // The watched channel a row below the top, so the one before it shows too.
      gridEl.scrollTop = row ? Math.max(0, row.offsetTop - head - row.offsetHeight) : 0;
    }
    for (const row of gridEl.querySelectorAll(".g-row")) {
      const ch = channels.find((c) => String(c.id) === row.dataset.id);
      const cell = row.querySelector(".g-ch");
      const img = cell.querySelector("img");
      if (ch.logo && !(ch.logo in logoColours)) learnColour(ch.logo).then(() => row.setAttribute("style", colourStyle(ch)));
      if (img) img.onerror = () => {
        const name = document.createElement("span");
        name.className = "name";
        name.textContent = ch.name;
        img.replaceWith(name);
      };
      cell.addEventListener("click", () => watchFromGuide(ch));
      cell.addEventListener("keydown", (e) => { if (e.key === "Enter") watchFromGuide(ch); });
    }
    placeNowLine();
    // Programmes, 150 channels at a time (the server's limit), the first screenful first.
    (async () => {
      // The rows in view first (from the watched channel), then the rest.
      const all = channels.map((c) => c.id);
      const at = Math.max(0, all.findIndex((id) => current && id === current.id) - 1);
      const ids = all.slice(at).concat(all.slice(0, at));
      for (let i = 0; i < ids.length; i += 150) {
        let data;
        try { ({ data } = await api(`/watch/api/grid?channels=${ids.slice(i, i + 150).join(",")}&start=${start}&end=${end}`)); } catch (_) { return; }
        if (token !== gToken) return;  // moved on meanwhile
        Object.assign(gData, data.channels || {});
        for (const id of ids.slice(i, i + 150)) fillRow(id, start, end);
      }
    })();
  }

  // ---- channel colours: from the logo where its host allows reading it, else from the name.
  const logoColours = JSON.parse(store.getItem("housetuner.logoColours") || "{}");
  function hashHue(s) {
    let h = 0;
    for (const ch of s) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
    return h % 360;
  }
  function colourStyle(c) {
    const k = c.logo && logoColours[c.logo];
    if (!k) return `--hue:${hashHue(c.name)};--sat:30%`;
    return `--hue:${k.h};--sat:${k.s}%` + (k.bg ? `;--tile:${k.bg}` : "");
  }
  function learnColour(url) {
    return new Promise((done) => {
      const save = (v) => {
        logoColours[url] = v;
        try { store.setItem("housetuner.logoColours", JSON.stringify(logoColours)); } catch (_) { /* full: keep in memory */ }
        done();
      };
      const img = new Image();
      img.crossOrigin = "anonymous";
      img.referrerPolicy = "no-referrer";
      img.onerror = () => save(null);
      img.onload = () => {
        let px;
        try {
          const cv = document.createElement("canvas");
          cv.width = cv.height = 32;
          const cx = cv.getContext("2d", { willReadFrequently: true });
          cx.drawImage(img, 0, 0, 32, 32);
          px = cx.getImageData(0, 0, 32, 32).data;
        } catch (_) { save(null); return; }  // the host doesn't allow it
        save(logoColour(px));
      };
      img.src = url;
    });
  }
  // The logo's own background (opaque corners alike) becomes the tile; the hue is its most
  // common clearly coloured one (or the background's).
  function logoColour(px) {
    const at = (x, y) => { const i = (y * 32 + x) * 4; return [px[i], px[i + 1], px[i + 2], px[i + 3]]; };
    const corners = [at(1, 1), at(30, 1), at(1, 30), at(30, 30)];
    let bg = null;
    if (corners.every((c) => c[3] > 230)) {
      const near = corners.every((c) => Math.abs(c[0] - corners[0][0]) + Math.abs(c[1] - corners[0][1]) + Math.abs(c[2] - corners[0][2]) < 60);
      if (near) bg = corners[0];
    }
    const buckets = new Array(24).fill(0), sums = new Array(24).fill(0), sats = new Array(24).fill(0);
    for (let i = 0; i < px.length; i += 4) {
      if (px[i + 3] < 128) continue;
      const [h, s, l] = hsl(px[i], px[i + 1], px[i + 2]);
      if (s < 0.25 || l < 0.12 || l > 0.9) continue;
      const k = Math.floor(h / 15) % 24;
      buckets[k] += s; sums[k] += h * s; sats[k] += s * s;
    }
    const best = buckets.indexOf(Math.max(...buckets));
    let h, s;
    if (buckets[best] > 3) { h = Math.round(sums[best] / buckets[best]); s = sats[best] / buckets[best]; }
    else if (bg) { [h, s] = hsl(bg[0], bg[1], bg[2]); }
    else return { h: 220, s: 12 };  // a plain white or grey logo: a quiet slate
    return { h, s: Math.round(Math.min(45, 15 + s * 40)), bg: bg ? `rgb(${bg[0]},${bg[1]},${bg[2]})` : null };
  }
  function hsl(r, g, b) {
    r /= 255; g /= 255; b /= 255;
    const mx = Math.max(r, g, b), mn = Math.min(r, g, b), l = (mx + mn) / 2, d = mx - mn;
    if (!d) return [0, 0, l];
    const s = d / (1 - Math.abs(2 * l - 1));
    const h = mx === r ? ((g - b) / d) % 6 : mx === g ? (b - r) / d + 2 : (r - g) / d + 4;
    return [(h * 60 + 360) % 360, s, l];
  }

  function fillRow(id, start, end) {
    const line = gridEl.querySelector(`.g-row[data-id="${id}"] .g-line`);
    if (!line) return;
    const progs = gData[id] || [];
    const now = Date.now() / 1000, span = end - start;
    if (!progs.length) { line.innerHTML = '<span class="g-none">No guide for this channel</span>'; return; }
    line.innerHTML = "";
    for (const p of progs) {
      const a = Math.max(start, p.start), b = Math.min(end, p.stop);
      if (b <= a) continue;
      const btn = document.createElement("button");
      btn.className = "g-prog" + (p.start <= now && p.stop > now ? " now" : p.stop <= now ? " past" : "");
      btn.style.left = `${((a - start) / span) * 100}%`;
      btn.style.width = `calc(${((b - a) / span) * 100}% - 2px)`;
      btn.title = `${p.title} · ${hm(p.start)} – ${hm(p.stop)}`;
      const back = p.stop <= now && canCatchUp(channels.find((c) => c.id === id), p) ? "⟲ " : "";
      const dot = recFor(id, p) ? '<span class="rec-dot" title="Recording">●</span> ' : "";
      btn.innerHTML = `<small>${dot}${back}${hm(p.start)}</small><b>${esc(p.title)}</b>`;  // the full times are in the tooltip and details
      if (p.start <= now && p.stop > now) btn.style.setProperty("--done", `${((now - a) / (b - a)) * 100}%`);
      btn.addEventListener("click", () => pickProgramme(id, p));
      line.append(btn);
    }
  }

  // ---- a channel's programmes, from the one picked on (twelve hours of them) -------------
  const sheetEl = $("g-sheet"), sheetList = $("g-sheet-list");
  let sheetToken = 0;
  function closeSheet() {
    sheetEl.hidden = true;
    sheetList.innerHTML = "";
    if (sportsOpen && sData) renderSports();  // a team followed there moves to the top
  }
  $("g-sheet-close").addEventListener("click", closeSheet);
  sheetEl.addEventListener("click", (e) => { if (e.target === sheetEl) closeSheet(); });

  function dayWord(t) {
    const d = new Date(t * 1000), today = new Date();
    const near = (days) => new Date(today.getFullYear(), today.getMonth(), today.getDate() + days).toDateString();
    if (d.toDateString() === near(0)) return "Today";
    if (d.toDateString() === near(1)) return "Tomorrow";
    if (d.toDateString() === near(-1)) return "Yesterday";
    return d.toLocaleDateString([], { weekday: "long", day: "numeric", month: "short" });
  }

  // Info under the picture: the playing channel's sheet, from the programme on now.
  async function showInfo() {
    if (!current) return;
    if (!guide[current.id]) { try { await fetchGuide([current.id]); } catch (_) { /* none, then */ } }
    const p = nowOf(current.id) || nextOf(current.id);
    if (p) { pickProgramme(current.id, p, current); return; }
    sheetToken++;
    $("g-sheet-title").textContent = current.name;
    sheetList.innerHTML = '<div class="sheet-empty">No programme information for this channel.</div>';
    sheetEl.hidden = false;
  }
  $("info").addEventListener("click", showInfo);

  async function pickProgramme(id, p, playing = null) {
    // [playing]: opened from Info, for the channel already playing (no Watch button).
    const ch = playing || channels.find((c) => c.id === id);
    if (!ch) return;
    $("g-sheet-title").textContent = ch.name;
    sheetList.innerHTML = '<div class="sheet-empty">Loading…</div>';
    sheetEl.hidden = false;
    const token = ++sheetToken;
    let progs = [];
    try {
      // From what's on now when a later programme was picked (so it's there to scroll back
      // to), else from the one picked; on to twelve hours after it (the server allows 26).
      const t0 = Date.now() / 1000;
      const from = p.start > t0 ? Math.max(Math.floor(t0), p.start - 14 * 3600) : p.start;
      const { data } = await api(`/watch/api/grid?channels=${id}&start=${from}&end=${p.start + 12 * 3600}`);
      progs = (data.channels || {})[id] || [];
    } catch (_) { /* just the one picked, then */ }
    if (token !== sheetToken || sheetEl.hidden) return;
    progs = progs.filter((x) => x.stop > Math.min(p.start, Date.now() / 1000));
    if (!progs.length) progs = [p];
    sheetList.innerHTML = "";
    const now = Date.now() / 1000;
    for (const x of progs) {
      const on = x.start <= now && x.stop > now, past = x.stop <= now;
      const pct = on ? Math.round(((now - x.start) / (x.stop - x.start)) * 100) : 0;
      const card = document.createElement("div");
      card.className = "p-card" + (past ? " past" : "");
      const ep = [x.episode, x.subtitle].filter(Boolean).join(" ");
      card.innerHTML =
        (x.icon ? `<div class="p-art"><img loading="lazy" referrerpolicy="no-referrer" alt="" src="${esc(x.icon)}">` +
          (on ? `<div class="p-bar"><span style="width:${pct}%"></span></div>` : "") + "</div>" : "") +
        `<h3>${esc(x.title)}</h3>` +
        `<div class="p-when">${dayWord(x.start)}: ${hm(x.start)} – ${hm(x.stop)}${past ? " · already shown" : ""}</div>` +
        (!x.icon && on ? `<div class="p-bar alone"><span style="width:${pct}%"></span></div>` : "") +
        (ep ? `<div class="p-ep">${esc(ep)}</div>` : "") +
        (x.description ? `<div class="p-desc">${esc(x.description)}</div>` : "") +
        (on && !playing ? `<button class="primary" data-do="live">▶ Watch</button> ` : "") +
        (canCatchUp(ch, x) ? `<button class="${past ? "primary" : ""}" data-do="past">⟲ Watch from the start</button> ` : "") +
        (HouseTuner.recordings && !past ? '<span class="rec-slot"></span>' : "");
      const slot = card.querySelector(".rec-slot");
      if (slot) recButton(slot, ch, x);
      const img = card.querySelector(".p-art img");
      if (img) img.onerror = () => {  // no picture after all: the progress bar on its own
        img.parentElement.remove();
        if (on) card.querySelector(".p-when").insertAdjacentHTML("afterend", `<div class="p-bar alone"><span style="width:${pct}%"></span></div>`);
      };
      card.querySelector('[data-do="live"]')?.addEventListener("click", () => { closeSheet(); watchFromGuide(ch); });
      card.querySelector('[data-do="past"]')?.addEventListener("click", () => {
        closeSheet();
        openGuide(false);
        tune(ch, null, false, { title: x.title, start: x.start, end: x.stop });
      });
      if (x.start === p.start) card.dataset.picked = "1";
      sheetList.append(card);
    }
    // The picked programme at the top; what's on before it is a scroll up.
    const picked = sheetList.querySelector('[data-picked="1"]');
    sheetList.scrollTop = 0;
    if (picked) sheetList.scrollTop = picked.getBoundingClientRect().top - sheetList.getBoundingClientRect().top - 12;
  }

  function watchFromGuide(ch) {
    if (!ch) return;
    openGuide(false);
    pick(ch);
  }

  function placeNowLine() {
    const el = gridEl.querySelector(".g-nowline");
    if (!el) return;
    const now = Date.now() / 1000, span = gSpan();
    if (now < gStart || now >= gStart + span) { el.hidden = true; return; }
    el.hidden = false;
    el.style.left = `calc(var(--chw) + (100% - var(--chw)) * ${(now - gStart) / span})`;
    el.style.height = `${gridEl.scrollHeight}px`;  // down every row, not just the first screenful
  }
  setInterval(() => { if (guideOpen) placeNowLine(); }, 30000);

  // ---- sports ---------------------------------------------------------------------
  // Games on now and over the next two days, in the guide's place: the teams followed
  // first, then by league: on now, starting soon, later today, tomorrow. A game on one
  // channel plays at once; one on several lists them (favourite channels first), with a
  // button to follow each team.
  const sportsEl = $("sports"), sportsBtn = $("sports-btn"), sList = $("s-list"), sLeagues = $("s-leagues");
  const sFind = $("s-find");
  let sportsOpen = false, sData = null, sAt = 0, sLeague = store.getItem("housetuner.sportsLeague") || "";
  // Live scores: off unless turned on in this browser, and only offered when the server has them.
  const sScoresBtn = $("s-scores");
  let scoresOn = store.getItem("housetuner.scores") === "1", sScores = {}, sScoresAt = 0, sScoresTimer = null;

  function openSports(open) {
    if (open && recsOpen) openRecs(false);
    if (open && guideOpen) openGuide(false);
    sportsOpen = open;
    document.body.classList.toggle("guide-open", open);  // the guide's layout
    sportsBtn.classList.toggle("on", open);
    sportsEl.hidden = !open;
    if (open) { window.scrollTo(0, 0); loadSports().then(loadScores); }
    else clearTimeout(sScoresTimer);
  }
  sScoresBtn.addEventListener("click", () => {
    scoresOn = !scoresOn;
    store.setItem("housetuner.scores", scoresOn ? "1" : "0");
    sScores = {};
    if (sData) renderSports();
    loadScores();
  });

  // Every minute while Sports is open with scores on; sooner when the first are on their way.
  async function loadScores() {
    clearTimeout(sScoresTimer);
    if (!sportsOpen || !scoresOn || !sData || !sData.scores) return;
    let wait = 60000;
    try {
      const { status: code, data } = await api("/watch/api/sports/scores");
      if (code === 200) {
        sScores = data.scores; sScoresAt = Date.now();
        if (data.waiting) wait = 6000;
        for (const card of sList.querySelectorAll(".s-card")) card.paintScore?.();
      }
    } catch (_) { /* the page works without them */ }
    clearTimeout(sScoresTimer);
    sScoresTimer = setTimeout(loadScores, wait);
  }
  sportsBtn.addEventListener("click", () => openSports(!sportsOpen));
  sFind.addEventListener("input", () => { renderSports(); sList.scrollTop = 0; });

  async function loadSports(force = false) {
    if (!force && sData && Date.now() - sAt < 5 * 60000) { renderSports(); return; }
    if (!sData) sList.innerHTML = '<div class="sheet-empty">Finding games…</div>';
    try {
      const { status: code, data } = await api("/watch/api/sports");
      if (code !== 200) throw new Error(code);
      sData = data; sAt = Date.now();
    } catch (_) {
      if (!sData) { sList.innerHTML = '<div class="sheet-empty">Couldn\'t load the games. Try again in a moment.</div>'; return; }
    }
    if (sportsOpen) renderSports();
  }
  // The rows move on as time passes; the list itself comes again every five minutes.
  setInterval(() => { if (sportsOpen) loadSports(); }, 60000);

  const onNow = (a, now) => a.start <= now && a.stop > now;
  const fold = (t) => String(t || "").normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
  const nextAiring = (g, now) => g.airings.find((a) => onNow(a, now)) || g.airings.find((a) => a.start > now);
  // On now: live first, then the most recent start. Coming up: soonest first.
  const byTime = (now) => ([gx, x], [gy, y]) => {
    const on = onNow(y, now) - onNow(x, now) || (onNow(x, now) && (y.live - x.live));
    if (on) return on;
    const ax = x.start <= now ? now - x.start : x.start - now, ay = y.start <= now ? now - y.start : y.start - now;
    return ax - ay || gy.airings.length - gx.airings.length;
  };

  function renderSports() {
    const now = Date.now() / 1000;
    const games = sData.games.filter((g) => g.airings.some((a) => a.stop > now));
    sScoresBtn.hidden = !sData.scores;
    sScoresBtn.textContent = `Scores: ${scoresOn ? "on" : "off"}`;
    sScoresBtn.classList.toggle("on", scoresOn);
    sScoresBtn.setAttribute("aria-pressed", scoresOn);
    const known = new Set(sData.leagues.map((l) => l.id));
    if (sLeague && !known.has(sLeague)) sLeague = "";
    sLeagues.innerHTML = "";
    for (const l of [{ id: "", name: "All" }, ...sData.leagues]) {
      const b = document.createElement("button");
      b.className = "chip" + (l.id === sLeague ? " on" : "");
      b.textContent = l.name;
      b.setAttribute("aria-pressed", l.id === sLeague);
      b.addEventListener("click", () => {
        sLeague = l.id;
        store.setItem("housetuner.sportsLeague", sLeague);
        renderSports();
        sList.scrollTop = 0;
      });
      sLeagues.append(b);
    }
    const words = fold(sFind.value).split(/\s+/).filter(Boolean);
    const shown = games.filter((g) => (!sLeague || g.league === sLeague) &&
      words.every((w) => fold(`${g.title} ${g.heading} ${g.league_name} ${(g.sides || []).map((x) => x.name).join(" ")}`).includes(w)));
    const today = new Date().toDateString();
    const tomorrow = new Date(Date.now() + 86400000).toDateString();
    const mine = [];
    const rows = [["On now", []], ["Starting soon", []], ["Later today", []], ["Tomorrow", []], ["Later", []]];
    for (const g of shown) {
      const next = nextAiring(g, now);
      if (!next) continue;
      if (g.mine && g.mine.length) { mine.push([g, next]); continue; }
      const day = new Date(next.start * 1000).toDateString();
      const row = onNow(next, now) ? 0 : next.start - now < 2 * 3600 ? 1 : day === today ? 2 : day === tomorrow ? 3 : 4;
      rows[row][1].push([g, next]);
    }
    sList.innerHTML = "";
    // Your teams: always there (when nothing's searched), so it can be edited.
    if (!words.length || mine.length) {
      const sec = section("Your teams", mine, now);
      const edit = document.createElement("button");
      edit.className = "s-edit secondary";
      edit.textContent = "Edit";
      edit.hidden = !sData.teams.length;
      edit.addEventListener("click", teamsSheet);
      sec.querySelector("h2").append(edit);
      if (!mine.length) {
        sec.querySelector(".s-cards").outerHTML = `<p class="s-hint">${sData.teams.length
          ? `No games for ${esc(teamList())} in the next two days${sLeague ? " in this league" : ""}.`
          : "Open a game and follow a team: its games then show here first, wherever they're on."}</p>`;
      }
      sList.append(sec);
    }
    for (const [name, items] of rows) if (items.length) sList.append(section(name, items, now));
    if (!shown.length && !mine.length) {
      sList.insertAdjacentHTML("beforeend", `<div class="sheet-empty">${words.length
        ? "No games match that." : "No games found in the guide for the next two days."}</div>`);
    }
  }

  function teamList() {
    const names = sData.teams.map((t) => t.name);
    return names.length > 3 ? `${names.slice(0, 3).join(", ")} and ${names.length - 3} more` : names.join(" or ");
  }

  function section(name, items, now) {
    items.sort(byTime(now));
    const sec = document.createElement("section");
    sec.className = "s-group";
    sec.innerHTML = `<h2>${esc(name)}</h2><div class="s-cards"></div>`;
    const cards = sec.querySelector(".s-cards");
    for (const [g, next] of items) cards.append(gameCard(g, next, now));
    return sec;
  }

  function gameCard(g, next, now) {
    const card = document.createElement("div");
    card.className = "s-card" + (g.mine && g.mine.length ? " mine" : "");
    card.tabIndex = 0;
    const live = onNow(next, now);
    const when = live ? (next.live ? '<span class="s-live">Live</span>' : "On now")
      : (new Date(next.start * 1000).toDateString() === new Date().toDateString() ? "" : dayWord(next.start) + " ") + hm(next.start);
    const n = g.airings.length + g.more;
    const where = (next.fav ? "★ " : "") + esc(next.name) + (n > 1 ? ` and ${n - 1} more` : "");
    card.innerHTML =
      `<div class="s-top"><span>${esc(g.league_name)}</span><span>${when}</span></div>` +
      (g.sides ? `<div class="s-sides">${g.sides.map((x) => sideRow(x, g.sides.some((y) => y.badge))).join("")}</div>` : `<h3>${esc(g.title)}</h3>`) +
      '<div class="s-state" hidden></div>' +
      (g.heading ? `<div class="s-head">${esc(g.heading)}</div>` : "") +
      `<div class="s-where">${where}</div>`;
    for (const img of card.querySelectorAll(".s-badge img")) img.addEventListener("error", () => img.remove());
    card.paintScore = () => paintScore(card, next);
    card.paintScore();
    const pick = () => {
      // One channel, on now, and no teams to follow: straight to it.
      if (g.airings.length === 1 && onNow(g.airings[0], now) && !g.teams.length) watchGame(g.airings[0], g);
      else gameSheet(g);
    };
    card.addEventListener("click", pick);
    card.addEventListener("keydown", (e) => { if (e.key === "Enter") pick(); });
    return card;
  }

  // A team in the calendar: its badge (or the space for one when only the other team has it,
  // so the names line up), name and score.
  function sideRow(side, badges) {
    const img = side.badge ? `<img src="/watch/api/sports/badges/${encodeURIComponent(side.badge)}" alt="">` : "";
    return `<div class="s-side">${badges ? `<span class="s-badge">${img}</span>` : ""}<span class="s-name">${esc(side.name)}</span><span class="s-pts"></span></div>`;
  }

  // The score, only on a live showing that's on now (never a repeat), and not once the
  // server hasn't been heard from for a while.
  function paintScore(card, next) {
    const cells = card.querySelectorAll(".s-pts");
    if (cells.length !== 2) return;
    const fresh = scoresOn && next.event && onNow(next, Date.now() / 1000) && Date.now() - sScoresAt < 5 * 60000;
    const x = fresh ? sScores[next.event] : null;
    const pts = x ? (next.away_first ? [x.away, x.home] : [x.home, x.away]) : ["", ""];
    cells.forEach((el, i) => { el.textContent = pts[i]; });
    const state = card.querySelector(".s-state");
    state.textContent = x ? x.label : "";
    state.hidden = !state.textContent;
  }

  function followed(team, sport) {
    const f = fold(team);
    return sData.teams.find((t) => fold(t.name) === f && (!t.sport || !sport || t.sport === sport));
  }

  async function setFollow(team, sport, on) {
    const t = followed(team, sport);
    try {
      if (on && !t) await api("/watch/api/sports/teams", { method: "POST", body: JSON.stringify({ name: team, sport }) });
      if (!on && t) await api(`/watch/api/sports/teams/${t.id}`, { method: "DELETE" });
    } catch (_) { return; }
    await loadSports(true);
  }

  function gameSheet(g) {
    sheetToken++;
    $("g-sheet-title").textContent = g.sides ? g.sides.map((x) => x.name).join(" v ") : g.title;
    sheetList.innerHTML = "";
    const now = Date.now() / 1000;
    if (g.teams.length) {
      const bar = document.createElement("div");
      bar.className = "s-follow";
      for (const team of g.teams) {
        const b = document.createElement("button");
        const paint = () => {
          const on = !!followed(team, g.sport);
          b.className = "chip" + (on ? " on" : "");
          b.textContent = `${on ? "★ Following" : "☆ Follow"} ${team}`;
          b.setAttribute("aria-pressed", on);
        };
        paint();
        b.addEventListener("click", async () => {
          b.disabled = true;
          await setFollow(team, g.sport, !followed(team, g.sport));
          b.disabled = false;
          paint();
        });
        bar.append(b);
      }
      sheetList.append(bar);
    }
    // Other countries' channels after a button, unless there's nothing else.
    const left = g.airings.filter((x) => x.stop > now);
    const others = left.filter((x) => x.other);
    const hideOthers = others.length && others.length < left.length;
    let othersBox = null;
    for (const a of hideOthers ? [...left.filter((x) => !x.other), ...others] : left) {
      if (hideOthers && a.other && !othersBox) {
        const more = document.createElement("button");
        more.className = "secondary s-more";
        more.textContent = `Show ${others.length + (g.more || 0)} channel${others.length + (g.more || 0) === 1 ? "" : "s"} from other countries`;
        othersBox = document.createElement("div");
        othersBox.className = "s-others";
        othersBox.hidden = true;
        more.addEventListener("click", () => { more.remove(); othersBox.hidden = false; });
        sheetList.append(more, othersBox);
      }
      const on = onNow(a, now);
      const card = document.createElement("div");
      card.className = "p-card";
      card.innerHTML =
        `<h3>${a.fav ? '<span class="s-fav" title="In your favourites">★</span> ' : ""}${esc(a.name)}</h3>` +
        `<div class="p-when">${dayWord(a.start)}: ${hm(a.start)} – ${hm(a.stop)}${a.live ? ' · <span class="s-live">Live</span>' : ""}` +
        `${a.guide ? "" : " · time from the channel's name"}${a.down ? " · not working lately" : ""}</div>` +
        `<div class="p-ep">${esc(a.provider)}${a.title !== g.title ? " · " + esc(a.title) : ""}</div>` +
        (on ? '<button class="primary">▶ Watch</button>' : "");
      card.querySelector("button")?.addEventListener("click", () => { closeSheet(); watchGame(a, g); });
      (a.other && othersBox ? othersBox : sheetList).append(card);
    }
    if (g.more) sheetList.insertAdjacentHTML("beforeend", `<div class="sheet-empty">And ${g.more} more channels.</div>`);
    sheetEl.hidden = false;
  }

  function teamsSheet() {
    sheetToken++;
    $("g-sheet-title").textContent = "Your teams";
    sheetList.innerHTML = "";
    if (!sData.teams.length) sheetList.innerHTML = '<div class="sheet-empty">No teams followed.</div>';
    for (const t of sData.teams) {
      const row = document.createElement("div");
      row.className = "p-card s-team";
      row.innerHTML = `<div><h3>${esc(t.name)}</h3>${t.sport ? `<div class="p-ep">${esc(t.sport)}</div>` : ""}</div>` +
        '<button class="secondary">Unfollow</button>';
      row.querySelector("button").addEventListener("click", async () => {
        await setFollow(t.name, t.sport, false);
        row.remove();
        if (!sData.teams.length) closeSheet();
      });
      sheetList.append(row);
    }
    sheetEl.hidden = false;
  }

  // A game started here: if its channel doesn't play, the next one showing it now is tried,
  // and the server told, so it puts that channel last for everyone for a while.
  let gameTry = null; // { g, tried, timer, note }
  const GAME_START_S = 15;

  function watchGame(a, g) {
    endGameTry();
    gameTry = { g, tried: new Set(), timer: null, note: "" };
    tuneGame(a);
  }

  function tuneGame(a) {
    const t = gameTry;
    t.tried.add(a.channel_id);
    openSports(false);
    const ch = { id: a.channel_id, name: a.name, logo: a.logo };
    tune(ch, null, true);
    clearTimeout(t.timer);
    t.timer = setTimeout(() => {
      // Still not playing (playing ends the try), and not waiting for a tap: the next one.
      if (gameTry === t && current === ch && lease && !overlay.querySelector("#tap-play")) nextGameChannel();
    }, GAME_START_S * 1000);
  }

  function endGameTry() {
    if (gameTry) clearTimeout(gameTry.timer);
    gameTry = null;
  }

  function reportChannel(id, working) {
    // The list changes with it: fetch it again next time.
    api(`/watch/api/sports/channels/${id}`, { method: "POST", body: JSON.stringify({ working }) })
      .then(() => { sAt = 0; }, () => {});
  }

  // This game's channel didn't start: the next one on now, if there's one left. False when
  // there isn't one (the caller says what went wrong).
  function nextGameChannel() {
    const t = gameTry, failed = current;
    if (!t || !failed) return false;
    clearTimeout(t.timer);
    reportChannel(failed.id, false);
    const now = Date.now() / 1000;
    const next = t.g.airings.find((a) => onNow(a, now) && !t.tried.has(a.channel_id));
    if (!next) {
      const many = t.tried.size > 1;
      endGameTry();
      if (!many) return false;
      stopPlayer();
      show(`<div>None of the channels showing this game are working right now.<br><button class="primary" id="retry">Try again</button></div>`);
      $("retry").onclick = () => watchGame(t.g.airings.find((a) => onNow(a, Date.now() / 1000)) || { channel_id: failed.id, name: failed.name, logo: failed.logo }, t.g);
      return true;
    }
    t.note = `${failed.name} isn't working: trying ${next.name}. `;
    tuneGame(next);
    return true;
  }

  // ---- playing --------------------------------------------------------------------
  async function tune(ch, takeover = null, forGame = false, past = null) {
    // [past]: a programme to play from the start ({title, start, end}); null for live.
    if (!forGame) endGameTry(); // picked something else
    stopPlayer();
    recPlaying = null;
    catchup = past;
    // Another channel (not a retry or a takeover of this one): the one before is "last".
    if (current && current.id !== ch.id) {
      previous = current;
      store.setItem("housetuner.previous", JSON.stringify(previous));
    }
    current = ch;
    pic2Btn.hidden = !!p2.ch;
    if (p2.ch) setSound(p2.sound);
    paintRecord();
    document.body.classList.add("tuned");  // a phone turned sideways fills the screen (watch.css)
    showLast();
    tunedAt = performance.now();
    store.setItem("housetuner.channel", JSON.stringify(ch));
    $("now-channel").textContent = ch.name;
    document.title = `${past ? past.title + " · " : ""}${ch.name} · House Tuner`;
    for (const li of chanlist.querySelectorAll("li.playing")) li.classList.remove("playing");
    chanlist.querySelector(`li[data-id="${ch.id}"]`)?.classList.add("playing");
    showNow();
    refreshStar(ch);
    if (!guide[ch.id]) fetchGuide([ch.id]);
    loading("Tuning…");
    let code, data;
    try {
      ({ status: code, data } = await api("/watch/api/tune", {
        method: "POST",
        body: JSON.stringify({ channel_id: ch.id, takeover_lease_id: takeover, dolby, native: nativeHls,
                               ...(past ? { catchup_start: past.start, catchup_end: past.end, catchup_title: past.title } : {}) }),
      }));
    } catch (_) {
      show("The server isn't answering.");
      checkFailover();
      return;
    }
    if (current !== ch || catchup !== past) return;
    if (code === 400 && data.reason === "catchup") { show(esc(data.message)); return; }
    if (code === 503 && data.reason === "standby" && HouseTuner.other) { moveTo("back"); return; }
    if (code === 409) { endGameTry(); hide(); busy(ch, data); return; }
    if (code === 403 && data.reason === "lower_priority") { show(`${esc(data.device)} has a higher priority, so its stream can't be taken over.`); return; }
    if (code === 403 && data.reason === "revoked") { show("This browser was removed on the Devices page, so it can't play."); return; }
    if (code === 503 && data.reason === "provider_down" && nextGameChannel()) return;
    if (code === 503 && data.reason === "provider_down") { show(`${esc(data.message)}. Try again later, or pick a channel from another provider.`); return; }
    if (code === 503) { show("This is the backup server, and the main server is up. Use the main server's address."); return; }
    if (code !== 200 && code !== 503 && nextGameChannel()) return;
    if (code !== 200) { show(esc(data.message || "This channel couldn't be played.")); return; }
    lease = data.lease_id;
    sendBtn.hidden = !!past;  // a past programme can't be sent to a TV yet
    let note = forGame && gameTry ? gameTry.note : "";
    if (data.fallback) note = `${data.fallback.from_source} ${data.fallback.why === "down" ? "isn't working" : "was full"}: playing from ${data.fallback.source}. `;
    if (data.took_over) note += `Took over ${data.took_over}'s stream.`;
    if (past) note = `Catch-up: ${past.title}, from the start. ` + note;
    status(note);
    loading(past ? "Fetching the programme…" : "Starting…");
    play(data.playlist);
    beatTimer = setInterval(beat, (data.heartbeat_s || HouseTuner.heartbeatS) * 1000);
    loadInfo(lease);
  }

  function play(url, from = null) {  // [from]: seconds into a recording
    if (nativeHls) {
      video.src = url;
    } else if (window.Hls && Hls.isSupported()) {
      hls = new Hls({ liveSyncDurationCount: 2, manifestLoadingMaxRetry: 2, manifestLoadingTimeOut: 30000,
                      levelLoadingTimeOut: 30000, fragLoadingMaxRetry: 6, backBufferLength: 30,
                      ...(from !== null ? { startPosition: from, maxBufferLength: 40 } : {}) });
      hls.on(Hls.Events.ERROR, (_e, d) => {
        if (!d.fatal) return;
        if (d.type === Hls.ErrorTypes.MEDIA_ERROR) { hls.recoverMediaError(); return; }
        if (d.type === Hls.ErrorTypes.NETWORK_ERROR) checkFailover();
        if (d.type === Hls.ErrorTypes.NETWORK_ERROR && d.details !== "manifestLoadError") { hls.startLoad(); return; }
        explainFailure();
      });
      hls.on(Hls.Events.AUDIO_TRACKS_UPDATED, showPlayerTracks);
      hls.on(Hls.Events.AUDIO_TRACK_SWITCHED, showPlayerTracks);
      hls.loadSource(url);
      hls.attachMedia(video);
    } else {
      show("This browser can't play live TV. Try Safari, Chrome, Edge or Firefox.");
      return;
    }
    video.play().catch(() => {
      // Autoplay with sound needs a tap on some phones.
      show('<div>Ready to play<br><button class="primary" id="tap-play">▶ Play</button></div>');
      $("tap-play").onclick = () => { hide(); video.play(); };
    });
  }

  video.addEventListener("playing", () => {
    playedLease = lease;
    if (!overlay.querySelector("#tap-play")) hide();
    if (gameTry && current) {
      // The game's channel plays: if it had been marked as not working, it is again.
      const a = gameTry.g.airings.find((x) => x.channel_id === current.id);
      if (a?.down) reportChannel(current.id, true);
      endGameTry();
    }
    applyCaptions();
    // Tell the server how long the start took, so its log shows where slow starts go.
    if (lease && reported !== lease) {
      reported = lease;
      api(`/watch/api/streams/${lease}/started`, { method: "POST", body: JSON.stringify({ ms: Math.round(performance.now() - tunedAt) }) }).catch(() => {});
      sendStalls();
      stalls = { lease, since: performance.now(), count: 0, ms: 0, longest: 0, at: null, timer: setTimeout(sendStalls, 60000) };
    } else if (stalls && stalls.at !== null) {
      const d = performance.now() - stalls.at;
      stalls.ms += d; stalls.longest = Math.max(stalls.longest, d); stalls.at = null;
    }
  });
  // Stalls in the first minute after the picture, for the server's log.
  function sendStalls() {
    const s = stalls;
    stalls = null;
    if (!s) return;
    clearTimeout(s.timer);
    if (s.at !== null) { const d = performance.now() - s.at; s.ms += d; s.longest = Math.max(s.longest, d); }
    const body = { seconds: Math.round((performance.now() - s.since) / 1000), count: s.count,
                   ms: Math.round(s.ms), longest_ms: Math.round(s.longest) };
    api(`/watch/api/streams/${s.lease}/stalls`, { method: "POST", body: JSON.stringify(body) }).catch(() => {});
  }
  // Safari plays the stream itself: say so when it gives up, instead of spinning forever.
  video.addEventListener("error", () => { if (nativeHls && (lease || recPlaying) && video.getAttribute("src")) explainFailure(); });

  let playedLease = null, askedAgain = { id: null, at: 0 };
  async function explainFailure() {
    if (recPlaying) { recFailed(); return; }
    const mine = lease, ch = current, past = catchup;
    let message = "";
    try {
      const { status: code, data } = await api(`/watch/api/streams/${mine}/index.m3u8`);
      if (code !== 200) message = data.message || "";
    } catch (_) { checkFailover(); return; }
    if (lease !== mine) return;
    if (nextGameChannel()) return;
    // It never played: ask once more. The server then plays the same channel from another
    // provider, if it has it (it notes channels that don't play).
    if (playedLease !== mine && !(askedAgain.id === ch.id && performance.now() - askedAgain.at < 60000)) {
      askedAgain = { id: ch.id, at: performance.now() };
      tune(ch, null, false, past);
      return;
    }
    clearInterval(beatTimer); beatTimer = null; // let the provider slot go
    show(`<div>${esc(message || "The channel stopped.")}<br><button class="primary" id="retry">Try again</button></div>`);
    $("retry").onclick = () => tune(ch, null, false, past);
  }
  let stallTimer = null, coverTimer = null;
  video.addEventListener("waiting", () => {
    if (!lease && !recPlaying) return;
    if (stalls && stalls.lease === lease && stalls.at === null && !video.seeking) { stalls.at = performance.now(); stalls.count++; }
    // Most hiccups are over in a moment: no cover for those.
    clearTimeout(coverTimer);
    coverTimer = setTimeout(() => { if ((lease || recPlaying) && !video.paused && video.readyState < 3) loading("Loading…"); }, 500);
    clearTimeout(stallTimer);
    stallTimer = setTimeout(checkFailover, 6000); // stuck: is the server still there?
  });
  video.addEventListener("playing", () => { clearTimeout(stallTimer); clearTimeout(coverTimer); });
  video.addEventListener("loadedmetadata", applyCaptions);
  video.textTracks.addEventListener("addtrack", applyCaptions);

  function stopPlayer() {
    sendStalls();
    clearInterval(beatTimer);
    beatTimer = null;
    if (hls) { hls.destroy(); hls = null; }
    video.removeAttribute("src");
    video.load();
    audioSel.hidden = true;
    playerTracks = false;
    sendBtn.hidden = true;
    endSending();
    lease = null;
  }

  async function beat() {
    if (!lease) return;
    const mine = lease;
    let code, data;
    try {
      ({ status: code, data } = await api(`/watch/api/streams/${mine}/heartbeat`, { method: "POST" }));
    } catch (_) {
      checkFailover(); // this server isn't answering
      return;
    }
    if (mine !== lease) return;
    if (code === 410) {
      stopPlayer();
      status("");
      if (data.reason === "handed_off") show(`Playing on ${esc(data.by || "the TV")}.<br><button id="again">Watch here again</button>`);
      else if (data.reason === "taken_over") show(`${esc(data.by || "Another TV")} took over this stream.<br><button id="again">Watch again</button>`);
      else if (data.reason === "stopped") show(`The stream was stopped${data.message ? ": " + esc(data.message) : "."}<br><button id="again">Watch again</button>`);
      else show('Stopped.<br><button id="again">Watch again</button>');
      $("again").onclick = () => tune(current, null, false, catchup);
    } else if (code === 404) {
      tune(current, null, false, catchup); // the server restarted
    } else if (data.error) {
      stopPlayer();
      show(`${esc(data.error)}<br><button id="again">Try again</button>`);
      $("again").onclick = () => tune(current, null, false, catchup);
    }
  }

  async function loadInfo(forLease) {
    const { status: code, data } = await api(`/watch/api/streams/${forLease}/info`);
    if (code !== 200 || forLease !== lease) return;
    if (data.error) { show(esc(data.error)); return; }
    if (data.relayed) { playerTracks = true; showPlayerTracks(); return; }
    audioSel.innerHTML = "";
    for (const a of data.audio) {
      const o = new Option(a.label, a.pid);
      o.selected = a.selected;
      audioSel.append(o);
    }
    audioSel.hidden = data.audio.length < 2;
  }

  // ---- a relayed channel's own sound tracks (Pluto TV's audio description, say) --------
  // The provider's playlist goes to the player as it is, so the menu lists the tracks the
  // player found (hls.js, or Safari's own), and switching is the player's job.
  const langName = (code) => { try { return new Intl.DisplayNames([], { type: "language" }).of(code); } catch (_) { return ""; } };

  function playerTrackList() {
    if (hls) {
      return hls.audioTracks.map((t, i) => ({
        i, name: t.name, lang: t.lang, selected: i === hls.audioTrack,
        channels: parseInt(t.channels || (t.attrs && t.attrs.CHANNELS) || "", 10) || 0,
        described: /describes-video/.test(t.characteristics || (t.attrs && t.attrs.CHARACTERISTICS) || ""),
      }));
    }
    // Safari marks a track that describes the video with a kind of "description" or "main-desc".
    return Array.from(video.audioTracks || [], (t, i) => ({
      i, name: t.label, lang: t.language, selected: t.enabled, described: /desc/.test(t.kind), channels: 0,
    }));
  }

  // Named as on the TVs: "Original · stereo", "Audio description (English) · stereo".
  const AUDIO_DESCRIPTION = "Audio description";
  function trackLabel(t) {
    const lang = t.lang && t.lang !== "und" ? langName(t.lang) : "";
    const base = t.described ? AUDIO_DESCRIPTION + (lang ? ` (${lang})` : "") : t.name || lang || `Track ${t.i + 1}`;
    const ch = { 1: " · mono", 2: " · stereo", 6: " · 5.1", 8: " · 7.1" }[t.channels] || "";
    return base + ch;
  }

  function pickPlayerTrack(i) {
    if (hls) { hls.audioTrack = i; return; }
    const list = Array.from(video.audioTracks || []);
    list.forEach((t, n) => { if (n !== i) t.enabled = false; });
    if (list[i]) list[i].enabled = true;
  }

  function showPlayerTracks() {
    if (!playerTracks) return;
    const tracks = playerTrackList();
    // The sound picked last time (by its name), once per channel, when this one has it.
    const wanted = store.getItem("housetuner.audio");
    if (prefApplied !== lease && tracks.length > 1) {
      prefApplied = lease;
      // As on the TVs: audio description only when that's what was picked, and then any.
      const wantsDescription = (wanted || "").startsWith(AUDIO_DESCRIPTION);
      const t = tracks.find((x) => x.described === wantsDescription && (wantsDescription || trackLabel(x) === wanted));
      if (t && !t.selected) { pickPlayerTrack(t.i); return; }  // the switch event redraws the menu
    }
    audioSel.innerHTML = "";
    for (const t of tracks) {
      const o = new Option(trackLabel(t), `p${t.i}`);
      o.selected = t.selected;
      audioSel.append(o);
    }
    audioSel.hidden = tracks.length < 2;
  }
  for (const ev of ["addtrack", "removetrack", "change"]) video.audioTracks?.addEventListener(ev, showPlayerTracks);

  audioSel.addEventListener("change", async () => {
    if (!lease) return;
    store.setItem("housetuner.audio", audioSel.selectedOptions[0]?.textContent || "");
    if (audioSel.value.startsWith("p")) { pickPlayerTrack(parseInt(audioSel.value.slice(1), 10)); return; }
    const pid = parseInt(audioSel.value, 10);
    loading("Changing the sound…");
    const keep = lease;
    if (hls) { hls.destroy(); hls = null; }
    await api(`/watch/api/streams/${keep}/audio`, { method: "POST", body: JSON.stringify({ pid, dolby, native: nativeHls }) });
    if (keep === lease) play(`/watch/api/streams/${keep}/index.m3u8?t=${Date.now()}`);
  });

  // ---- recordings -----------------------------------------------------------------
  // Made by the server (app/recordings.py). The list takes the guide's place; Record is on
  // the programmes in the guide and under the picture. Playing one uses no provider's stream.
  const recBtn = $("rec-btn"), recordBtn = $("record"), recsEl = $("recs"), recsList = $("recs-list");
  const recAsk = $("rec-ask");
  let recs = null;  // {recording, scheduled, done, failed}, as the server lists them

  const recUrl = (r, what) => `/watch/api/recordings/${r.id}/${what}`;
  const mins = (s) => (s < 90 ? `${Math.round(s)} s` : s < 3600 ? `${Math.floor(s / 60)} min` : `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`);
  const at = (s) => `${dayWord(s)}, ${hm(s)}`;

  async function loadRecs() {
    if (!HouseTuner.recordings) return;
    try {
      const { status: code, data } = await api("/watch/api/recordings");
      if (code !== 200 || !data.on) return;
      const seen = JSON.stringify(recs);
      recs = data;
      if (JSON.stringify(recs) === seen) return;
    } catch (_) { return; }
    if (recPlaying) {  // the one playing may have finished recording since
      const r = [...recs.recording, ...recs.done].find((x) => x.id === recPlaying.id);
      if (r) { recPlaying = r; showRecNow(); }
    }
    paintRecord();
    if (recsOpen) renderRecs();
    if (guideOpen) for (const id of Object.keys(gData)) fillRow(Number(id), gStart, gStart + gSpan());
  }
  const recsActive = () => (recs ? [...recs.recording, ...recs.scheduled] : []);
  // The booking for a programme in the guide, if there is one.
  function recFor(id, p) {
    return recsActive().find((r) => r.channel_id === id && r.programme_start === p.start) || null;
  }

  function openRecs(open) {
    if (open && sportsOpen) openSports(false);
    if (open && guideOpen) openGuide(false);
    recsOpen = open;
    document.body.classList.toggle("guide-open", open);
    recBtn.classList.toggle("on", open);
    recsEl.hidden = !open;
    if (!open) return;
    window.scrollTo(0, 0);
    if (recs) renderRecs(); else recsList.innerHTML = '<div class="sheet-empty">Loading…</div>';
    loadRecs();
  }

  function recCard(r) {
    const card = document.createElement("div");
    card.className = "s-card r-card" + (recPlaying && recPlaying.id === r.id ? " mine" : "");
    const from = r.programme_start || r.start, to = r.programme_stop || r.end;
    const notes = [];
    if (r.state === "recording") {
      notes.push(`<span class="s-live">● Recording</span> until ${hm(r.end)}`);
      if (r.problem) notes.push(`<span class="r-warn">${esc(r.problem)}. Still trying.</span>`);
    } else notes.push(`${at(from)}${r.state === "done" ? ` · ${mins(r.seconds)}` : ` – ${hm(to)}`}`);
    if (r.state === "scheduled" && r.programme_start) notes.push(`Records ${hm(r.start)} – ${hm(r.end)}`);
    if (r.late_s >= 60 && r.state !== "failed") notes.push(`Begins ${mins(r.late_s)} into the programme`);
    if (r.start_to_come_s) notes.push(`The first ${mins(r.start_to_come_s)} comes from catch-up ${r.state === "recording" ? "once it ends" : "soon"}`);
    if (r.state === "failed") notes.push(`<span class="r-warn">${esc(r.message)}</span>`);
    if (r.cut_short && r.state === "done") notes.push(`<span class="r-warn">Cut short: ${esc(r.message)}</span>`);
    if (r.missing_s) notes.push(`<span class="r-warn" title="${esc(r.missing.map(([a, b]) => `${mins(b - a)} at ${hm(a)}`).join(", "))}">${mins(r.missing_s)} missing${r.missing.length === 1 ? ` at ${hm(r.missing[0][0])}` : ` in ${r.missing.length} places`}</span>`);
    const kept = place(r);
    card.innerHTML = `<h3>${esc(r.title)}</h3>` + (r.subtitle ? `<div class="s-head">${esc(r.subtitle)}</div>` : "") +
      `<div class="s-head">${esc(r.channel)}</div>` + notes.map((n) => `<div class="r-note">${n}</div>`).join("") +
      '<div class="r-buttons">' +
      (r.playable ? `<button class="primary" data-do="play">▶ ${kept ? `Continue from ${clock(kept)}` : "Watch"}</button>` : "") +
      (r.playable && kept ? '<button data-do="start">From the start</button>' : "") +
      (r.can_change ? '<button data-do="times">Change times</button>' : "") +
      (r.can_stop ? `<button data-do="stop">${r.state === "recording" ? "Stop" : "Cancel"}</button>` : "") +
      (r.can_delete ? `<button data-do="delete">${r.state === "failed" ? "Remove" : "Delete"}</button>` : "") + "</div>";
    const on = (what, f) => card.querySelector(`[data-do="${what}"]`)?.addEventListener("click", f);
    on("play", () => { openRecs(false); playRec(r); });
    on("start", () => { openRecs(false); keepPlace(r, 0); playRec(r); });
    on("times", () => askChange(r));
    on("stop", () => askStop(r));
    on("delete", () => (r.state === "failed" ? change(r, "delete") : ask("Delete this recording?", `${r.title}, ${at(from)}. It goes for everyone, and can't be brought back.`,
      [["Delete", () => change(r, "delete")]], "Keep it")));
    return card;
  }

  function renderRecs() {
    recsList.innerHTML = "";
    const part = (name, items) => {
      if (!items.length) return;
      const g = document.createElement("div");
      g.className = "s-group";
      g.innerHTML = `<h2>${name}</h2><div class="s-cards"></div>`;
      for (const r of items) g.lastChild.append(recCard(r));
      recsList.append(g);
    };
    part("Recording now", recs.recording);
    part("Coming up", recs.scheduled);
    part("Recorded", recs.done);
    part("Didn't record", recs.failed);
    if (!recsList.children.length) {
      recsList.innerHTML = '<div class="sheet-empty">Nothing recorded yet. Tap a programme in the Guide and choose Record, or press Record under the picture while you watch.</div>';
    }
  }

  // A question with a few answers: [[label, what to do], ...], and [no] to leave things be.
  function ask(title, text, answers, no = "Cancel") {
    $("rec-ask-title").textContent = title;
    $("rec-ask-text").textContent = text;
    $("rec-ask-text").hidden = !text;
    $("rec-times").hidden = true;
    const box = $("rec-ask-choices");
    box.innerHTML = "";
    for (const [label, f] of answers) {
      const b = document.createElement("button");
      b.className = box.children.length ? "" : "primary"; b.textContent = label;
      b.addEventListener("click", () => { closeRecAsk(); f(); });
      box.append(b);
    }
    $("rec-ask-close").textContent = no;
    recAsk.hidden = false;
    $("rec-ask-close").focus();
  }
  function closeRecAsk() { recAsk.hidden = true; }
  $("rec-ask-close").addEventListener("click", closeRecAsk);
  recAsk.addEventListener("click", (e) => { if (e.target === recAsk) closeRecAsk(); });

  // How early a recording starts and how late it ends, in minutes: the usual, and the choices.
  const BEFORE = 0, AFTER = 2;
  const BEFORES = [0, 2, 5, 10, 15, 30, 60], AFTERS = [0, 2, 5, 10, 15, 30, 60, 90, 120, 180, 240];
  const span = (m) => (m < 60 ? `${m} minutes` : m === 60 ? "1 hour" : `${m / 60} hours`);
  // Ask for both, then [f] with {before_min, after_min}. [begun]: too late to start earlier.
  // [yes]: the button, or several, each with what it adds: [[label, {...}], ...].
  function askTimes(title, text, begun, before, after, yes, f, no = "Cancel") {
    ask(title, text, (Array.isArray(yes) ? yes : [[yes, {}]]).map(([label, more]) =>
      [label, () => f({ before_min: +$("rec-before").value, after_min: +$("rec-after").value, ...more })]), no);
    const fill = (id, list, value, word) => {
      $(id).innerHTML = [...new Set([...list, value])].sort((a, b) => a - b)
        .map((m) => `<option value="${m}"${m === value ? " selected" : ""}>${m ? `${span(m)} ${word}` : "on time"}</option>`).join("");
    };
    fill("rec-before", BEFORES, before, "early");
    fill("rec-after", AFTERS, after, "late");
    $("rec-before-row").hidden = begun;
    $("rec-times").hidden = false;
  }
  const askProgramme = (ch, p, done = null) => {
    const begun = p.start <= Date.now() / 1000;
    // Its start is in catch-up: the server adds it once the recording is over.
    const whole = begun && canCatchUp(ch, p);
    askTimes(`Record ${p.title}?`, `${begun ? `On now, until ${hm(p.stop)}` : `${at(p.start)} – ${hm(p.stop)}`}. Programmes don't always keep to the guide's times.${whole ? " From the start: what you've missed is added from catch-up after it ends." : ""}`,
      begun, BEFORE, AFTER, whole ? [["● Record from the start", { from_start: true }], ["● Record from now", {}]] : "● Record", (times) => book(ch, { programme_start: p.start, ...times }, done));
  };
  function askChange(r, done = null) {
    askTimes("Change times", `${r.title}, ${at(r.programme_start)} – ${hm(r.programme_stop)}.`, r.state === "recording",
      r.before_min, r.after_min, "Save", (times) => retime(r, times, done));
  }
  async function retime(r, times, done, anyway = false) {
    let code = 0, data = {};
    try {
      ({ status: code, data } = await api(recUrl(r, "times"), { method: "POST", body: JSON.stringify({ ...times, anyway }) }));
    } catch (_) { /* said below */ }
    if (code === 409 && data.reason === "clash") {
      ask("Record for longer?", data.message, [["Change it anyway", () => retime(r, times, done, true)]]);
      return;
    }
    if (code !== 200) { ask("That didn't work", data.message || "The server isn't answering.", [], "OK"); return; }
    status(`${r.title} records from ${hm(data.recording.start)} until ${hm(data.recording.end)}.`);
    await loadRecs();
    if (done) done();
  }

  async function change(r, what, done = null) {
    let code = 0, data = {};
    try { ({ status: code, data } = await api(recUrl(r, what), { method: "POST" })); } catch (_) { /* said below */ }
    if (code !== 200) { ask("That didn't work", data.message || "The server isn't answering.", [], "OK"); return; }
    if (what === "delete") {
      keepPlace(r, 0);
      if (recPlaying && recPlaying.id === r.id) { stopRec(); show("That recording was deleted."); }
    }
    if (what === "stop") status(r.state === "recording" ? `Stopped recording ${r.title}. What it has is kept.` : `${r.title} won't be recorded.`);
    await loadRecs();
    if (done) done();
  }
  function askStop(r, done = null) {
    if (r.state === "recording") ask("Stop recording?", `${r.title}. What it has so far is kept.`, [["Stop recording", () => change(r, "stop", done)]], "Keep recording");
    else ask("Cancel this recording?", `${r.title}, ${at(r.programme_start || r.start)}.`, [["Cancel recording", () => change(r, "stop", done)]], "Keep it");
  }

  async function book(ch, what, done = null, anyway = false) {
    let code = 0, data = {};
    try {
      ({ status: code, data } = await api("/watch/api/recordings", { method: "POST", body: JSON.stringify({ channel_id: ch.id, ...what, anyway }) }));
    } catch (_) { /* said below */ }
    if (code === 409 && data.reason === "clash") {
      ask("Record this too?", data.message, [["Record anyway", () => book(ch, what, done, true)]]);
      return;
    }
    if (code !== 200) { ask("It can't be recorded", data.message || "The server isn't answering.", [], "OK"); return; }
    const r = data.recording;
    status(r.start <= Date.now() / 1000 + 5 ? `Recording ${r.title} until ${hm(r.end)}${what.from_start ? ", and its start is added after that" : ""}.` : `${r.title} will be recorded.`);
    await loadRecs();
    if (done) done();
  }

  // Record, on a programme in the guide's details: or, once it's booked, a way out of that.
  function recButton(slot, ch, p) {
    const again = () => { if (slot.isConnected) recButton(slot, ch, p); };
    const r = recFor(ch.id, p);
    slot.innerHTML = !r ? '<button data-do="go">● Record</button>'
      : `<span class="r-booked"><span class="rec-dot">●</span> ${r.state === "recording" ? "Recording" : "Will be recorded"}</span>` +
        (r.can_change ? ' <button data-do="times">Change times</button>' : "") +
        (r.can_stop ? ` <button data-do="go">${r.state === "recording" ? "Stop recording" : "Cancel recording"}</button>` : "");
    slot.querySelector('[data-do="go"]')?.addEventListener("click", () => (r ? askStop(r, again) : askProgramme(ch, p, again)));
    slot.querySelector('[data-do="times"]')?.addEventListener("click", () => askChange(r, again));
  }

  // ...and under the picture, for the channel being watched.
  function recNow() {
    const now = Date.now() / 1000;
    return current ? recsActive().find((r) => r.channel_id === current.id && r.start <= now && r.end > now) || null : null;
  }
  function paintRecord() {
    if (!recordBtn) return;
    const r = recNow();
    // In catch-up, only while that programme is still on: a finished one can't be recorded.
    recordBtn.hidden = !current || (!!catchup && catchup.end <= Date.now() / 1000) || !!recPlaying || !recs;
    recordBtn.classList.toggle("recording", !!r);
    recordBtn.innerHTML = r ? '<span class="rec-dot">●</span> Recording' : "● Record";
    recordBtn.title = r ? `${r.title}, until ${hm(r.end)}` : "Record this channel";
  }
  async function pressRecord() {
    const ch = current, r = recNow();
    if (!ch) return;
    if (r) {
      if (r.can_stop) askStop(r);
      else ask("Being recorded", `${r.title}, until ${hm(r.end)}. ${r.asked_by || "Someone else"} asked for it.`, [], "OK");
      return;
    }
    if (!guide[ch.id]) { try { await fetchGuide([ch.id]); } catch (_) { /* no guide, then */ } }
    if (current !== ch) return;
    const p = nowOf(ch.id);
    if (catchup) {  // the programme being watched, not whatever else is on
      if (p && p.start === catchup.start) askProgramme(ch, p);
      else ask("It can't be recorded", `${catchup.title} ${catchup.end <= Date.now() / 1000 ? "has finished" : "isn't in the guide any more"}.`, [], "OK");
      return;
    }
    const now = Date.now() / 1000;
    const answers = p ? [[`${p.title} (until ${hm(p.stop)}, and a little more)`, () => askProgramme(ch, p)]] : [];
    for (const h of [0.5, 1, 2, 3]) {
      answers.push([`${h < 1 ? "30 minutes" : h === 1 ? "1 hour" : `${h} hours`} (until ${hm(now + h * 3600)})`, () => book(ch, { minutes: h * 60 })]);
    }
    ask(`Record ${ch.name}`, "It's recorded from now on. You can change channel, or turn everything off.", answers);
  }

  // -- playing one
  // How far each was watched, in this browser: {id: seconds}. Counted from when it should
  // begin, so a place stays right when its start is added from catch-up (r.lead_s: what isn't there).
  const PLACES = "housetuner.places";
  const places = () => { try { return JSON.parse(store.getItem(PLACES) || "{}"); } catch (_) { return {}; } };
  const place = (r) => Math.max(0, (places()[r.id] || 0) - (r.lead_s || 0));
  function keepPlace(r, seconds) {
    const all = places();
    // Barely begun, or as good as over: next time from the start.
    if (seconds < 30 || (r.state === "done" && seconds > r.seconds - 60)) delete all[r.id];
    else all[r.id] = Math.floor(seconds) + (r.lead_s || 0);
    store.setItem(PLACES, JSON.stringify(all));
  }
  const clock = (s) => `${s >= 3600 ? `${Math.floor(s / 3600)}:` : ""}${String(Math.floor((s % 3600) / 60)).padStart(s >= 3600 ? 2 : 1, "0")}:${String(Math.floor(s % 60)).padStart(2, "0")}`;

  function showRecNow() {
    const r = recPlaying, from = r.programme_start || r.start;
    $("now-prog").innerHTML = `<b>${esc(r.channel)}</b>${r.subtitle ? " · " + esc(r.subtitle) : ""} <span>${at(from)} · ${r.state === "recording" ? "still recording" : "recorded"}</span>`;
  }

  function playRec(r) {
    endGameTry();
    stopPlayer();
    if (current) { previous = current; store.setItem("housetuner.previous", JSON.stringify(previous)); }
    current = null; catchup = null; recPlaying = r;
    document.body.classList.add("tuned");
    $("now-channel").textContent = r.title;
    document.title = `${r.title} · House Tuner`;
    for (const li of chanlist.querySelectorAll("li.playing")) li.classList.remove("playing");
    for (const b of ["info", "star", "pic2"]) $(b).hidden = true;
    showLast();
    paintRecord();
    showRecNow();
    status("");
    loading("Starting…");
    const from = place(r);
    recFrom = nativeHls ? from : null;
    play(`${recUrl(r, "index.m3u8")}?dolby=${dolby}&native=${nativeHls}`, from);
  }
  // Safari's own player opens a recording that's still being made near its end, whatever its
  // playlist says: it's moved to where it should start (the beginning, or where we were).
  let recFrom = null;
  video.addEventListener("loadedmetadata", () => {
    if (!recPlaying || recFrom === null) return;
    if (recFrom > 0 || recPlaying.state === "recording") video.currentTime = recFrom;
    recFrom = null;
  });
  let recKept = 0;
  video.addEventListener("timeupdate", () => {
    if (!recPlaying || video.seeking || recFrom !== null || performance.now() - recKept < 5000 || !video.currentTime) return;
    recKept = performance.now();
    keepPlace(recPlaying, video.currentTime);
  });
  video.addEventListener("ended", () => {
    if (!recPlaying) return;
    keepPlace(recPlaying, 0);
    show('<div>That\'s the end of the recording.<br><button class="primary" id="rec-list">Recordings</button></div>');
    $("rec-list").onclick = () => openRecs(true);
  });
  function stopRec() {
    stopPlayer();
    recPlaying = null;
    $("now-channel").textContent = "Pick a channel";
    $("now-prog").textContent = "";
    document.title = "House Tuner";
  }
  async function recFailed() {
    const r = recPlaying;
    let message = "";
    try {
      const { status: code, data } = await api(`${recUrl(r, "index.m3u8")}?dolby=${dolby}&native=${nativeHls}`);
      if (code !== 200) message = data.message || "";
    } catch (_) { message = "The server isn't answering."; }
    if (recPlaying !== r) return;
    if (hls) { hls.destroy(); hls = null; }
    show(`<div>${esc(message || "The recording stopped playing.")}<br><button class="primary" id="retry">Try again</button></div>`);
    $("retry").onclick = () => playRec(r);
  }

  if (HouseTuner.recordings) {
    recBtn.addEventListener("click", () => openRecs(!recsOpen));
    recordBtn.addEventListener("click", pressRecord);
    setInterval(() => { if (!document.hidden) loadRecs(); }, 20000);
    setInterval(paintRecord, 5000);
  }

  // ---- captions -------------------------------------------------------------------
  function applyCaptions() {
    ccBtn.classList.toggle("on", captionsOn);
    ccBtn.title = captionsOn ? "Captions on" : "Captions off";
    let first = true;
    for (const t of video.textTracks) {
      if (t.kind !== "captions" && t.kind !== "subtitles") continue;
      t.mode = captionsOn && first ? "showing" : "disabled";
      first = false;
    }
    if (hls) hls.subtitleDisplay = captionsOn;
  }
  ccBtn.addEventListener("click", () => {
    captionsOn = !captionsOn;
    store.setItem("housetuner.cc", captionsOn ? "1" : "0");
    applyCaptions();
    status(captionsOn ? "Captions on (when the channel has them)" : "Captions off");
  });

  // ---- all streams in use ----------------------------------------------------------
  function busy(ch, data) {
    $("busy-text").textContent = `${data.source} allows ${data.max_streams} stream${data.max_streams === 1 ? "" : "s"} at once, and they're all in use.`;
    const ul = $("busy-list");
    ul.innerHTML = "";
    for (const x of data.in_use || []) {
      const li = document.createElement("li");
      li.innerHTML = `<span>${esc(x.device)}<br><span class="muted">${esc(x.channel)}</span></span><span class="choices"></span>`;
      const choices = li.lastElementChild;
      if (x.can_take_over) {
        const b = document.createElement("button");
        b.className = "primary";
        b.textContent = "Take over";
        b.onclick = () => { $("busy").hidden = true; tune(ch, x.lease_id, false, catchup); };
        choices.append(b);
      } else {
        choices.innerHTML = '<span class="muted">(higher priority)</span>';
      }
      if (x.send_to) {
        const b = document.createElement("button");
        b.textContent = "Send to this TV";
        b.onclick = () => { $("busy").hidden = true; playOn({ id: x.send_to, name: x.device }, ch); };
        choices.append(b);
      }
      ul.append(li);
    }
    const canSend = (data.in_use || []).some((x) => x.send_to);
    $("busy-send").textContent = canSend ? `Take over plays ${ch.name} here. Send to this TV plays it on that TV instead of what's on there.` : "";
    $("busy").hidden = false;
    show(`All of ${esc(data.source)}'s streams are in use.`);
  }
  $("busy-close").onclick = () => { $("busy").hidden = true; };

  // ---- favourites (the star) -----------------------------------------------------------
  // The star by the channel's name opens its lists, ticked where the channel is already;
  // a tick saves straight away. Filled when the channel is in any of them. Hidden for
  // people who may not change the lists they see.
  const starBtn = $("star"), favsEl = $("favs");
  let starFor = null, favsChanged = false;

  function paintStar(lists) {
    const on = lists.some((l) => l.on);
    starBtn.classList.toggle("on", on);
    starBtn.setAttribute("aria-pressed", String(on));
    starBtn.title = on ? "In your favourites" : "Add to favourites";
  }

  async function refreshStar(ch) {
    starFor = ch;
    starBtn.hidden = true;
    let code, data;
    try { ({ status: code, data } = await api(`/watch/api/favourites/${ch.id}`)); } catch (_) { return null; }
    if (starFor !== ch || code !== 200 || !data.editable || !data.lists.length) return null;
    paintStar(data.lists);
    starBtn.hidden = false;
    return data;
  }

  function renderFavs(ch, data) {
    const ul = $("favs-list");
    ul.innerHTML = "";
    for (const l of data.lists) {
      const li = document.createElement("li");
      const label = document.createElement("label");
      const box = document.createElement("input");
      box.type = "checkbox";
      box.checked = l.on;
      box.onchange = async () => {
        const want = box.checked;
        box.disabled = true;
        let code, got;
        try {
          ({ status: code, data: got } = await api(`/watch/api/favourites/${l.id}/channels/${ch.id}`, {
            method: "POST", body: JSON.stringify({ on: want }),
          }));
        } catch (_) { code = 0; }
        box.disabled = false;
        if (code !== 200) {
          box.checked = !want;
          $("favs-text").textContent = (got && got.message) || "That didn't save. Try again.";
          return;
        }
        favsChanged = true;
        $("favs-text").textContent = "Tick the lists to keep it in.";
        if (starFor === ch) paintStar(got.lists);
      };
      const name = document.createElement("span");
      name.textContent = l.label;
      label.append(box, name);
      li.append(label);
      ul.append(li);
    }
  }

  async function openFavs() {
    const ch = starFor;
    if (!ch) return;
    favsChanged = false;
    $("favs-title").textContent = ch.name;
    $("favs-text").textContent = "";
    $("favs-list").innerHTML = '<li class="muted">Loading…</li>';
    favsEl.hidden = false;
    const data = await refreshStar(ch);
    if (!data) { $("favs-list").innerHTML = '<li class="muted">Your favourites can\'t be changed here.</li>'; return; }
    $("favs-text").textContent = "Tick the lists to keep it in.";
    renderFavs(ch, data);
    favsEl.querySelector("input")?.focus({ preventScroll: true });
  }

  async function closeFavs() {
    favsEl.hidden = true;
    if (!starBtn.hidden) starBtn.focus();
    if (!favsChanged) return;
    favsChanged = false;
    // The list picker's counts, and the channels if a favourites list is showing.
    const was = listSel.value;
    const { status: code, data } = await api("/watch/api/lists");
    if (code !== 200) return;
    lists = data;
    buildLists();
    await fetchWatching(false);
    if ([...listSel.options].some((o) => o.value === was)) listSel.value = was;
    if (was.startsWith("fav:") || listSel.value !== was) { search.value = ""; await loadChannels(); }
  }

  starBtn.onclick = openFavs;
  $("favs-close").onclick = closeFavs;
  favsEl.addEventListener("click", (e) => { if (e.target === favsEl) closeFavs(); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !favsEl.hidden) { e.stopPropagation(); closeFavs(); }
  }, true);

  // ---- Send to TV -----------------------------------------------------------------------
  // TVs with House Tuner open are listed; the one picked tunes this channel and takes this
  // stream, and the next heartbeat here says "handed_off". Heartbeats go every second while
  // waiting, so the phone stops as soon as the TV has it.
  let sending = null;

  function endSending() {
    if (!sending) return;
    clearTimeout(sending.giveUp);
    clearInterval(sending.fast);
    sending = null;
  }

  async function openTvs() {
    const ul = $("tvs-list");
    ul.innerHTML = '<li class="muted">Looking for TVs…</li>';
    $("tvs").hidden = false;
    const { status: code, data } = await api("/watch/api/tvs");
    ul.innerHTML = "";
    if (code !== 200 || !data.tvs.length) {
      ul.innerHTML = '<li class="muted">No TV has House Tuner open right now. Open it on the TV, then try again.</li>';
      const li = document.createElement("li");
      const again = document.createElement("button");
      again.textContent = "Look again";
      again.onclick = openTvs;
      li.append(again);
      ul.append(li);
      return;
    }
    for (const tv of data.tvs) {
      const li = document.createElement("li");
      li.innerHTML = `<span>${esc(tv.name)}<br><span class="muted">${tv.playing ? "Playing " + esc(tv.playing) : "Not playing"}</span></span>`;
      const b = document.createElement("button");
      b.textContent = "Send";
      b.onclick = () => { $("tvs").hidden = true; sendTo(tv); };
      li.append(b);
      ul.append(li);
    }
  }

  async function sendTo(tv) {
    if (!lease) return;
    const mine = lease;
    endSending();
    const { status: code, data } = await api(`/watch/api/streams/${mine}/send`, {
      method: "POST", body: JSON.stringify({ device_id: tv.id }),
    });
    if (mine !== lease) return;
    if (code !== 200) { status(data.message || `Couldn't send to ${tv.name}.`); return; }
    status(`Sending to ${tv.name}…`);
    sending = {
      fast: setInterval(beat, 1000),
      giveUp: setTimeout(async () => {
        endSending();
        if (mine !== lease) return;
        await api(`/watch/api/streams/${mine}/unsend`, { method: "POST" });
        status(`${tv.name} didn't pick it up. Still playing here.`);
      }, 15000),
    };
  }

  // All streams in use: the TV changes to [ch] on the stream it already has. Nothing plays
  // here, so there's no heartbeat to say it worked: ask what the TV is playing.
  async function playOn(tv, ch) {
    endSending();
    const mine = sending = {};
    const again = (text, label) => {
      endSending();
      show(`${text}<br><button id="again">${label}</button>`);
      $("again").onclick = () => tune(ch);
    };
    loading(`Sending to ${tv.name}…`);
    let code, data;
    try {
      ({ status: code, data } = await api(`/watch/api/tvs/${encodeURIComponent(tv.id)}/play`, {
        method: "POST", body: JSON.stringify({ channel_id: ch.id }),
      }));
    } catch (_) { code = 0; data = {}; }
    if (sending !== mine) return; // picked something else meanwhile
    if (code !== 200) { again(esc(data.message || `Couldn't send to ${tv.name}.`), "Try again"); return; }
    mine.fast = setInterval(async () => {
      let r;
      try { r = await api("/watch/api/tvs"); } catch (_) { return; }
      if (sending !== mine || r.status !== 200) return;
      if (r.data.tvs.some((t) => t.id === tv.id && t.channel_id === ch.id)) again(`Playing on ${esc(tv.name)}.`, "Watch here");
    }, 1000);
    mine.giveUp = setTimeout(() => again(`${esc(tv.name)} didn't switch to ${esc(ch.name)}.`, "Try again"), data.wait_s * 1000);
  }

  sendBtn.onclick = openTvs;
  $("tvs-close").onclick = () => { $("tvs").hidden = true; };

  // ---- a second picture (multi view) ------------------------------------------------------
  // "+ 2nd picture", then a channel from the list or the guide: it plays beside the main
  // picture, on a stream of its own (only a free one: it never takes over anyone's). One
  // picture has the sound at a time. The rest of the page (info, captions, audio tracks,
  // Send to TV) is about the main picture.
  const video2 = $("video2"), overlay2 = $("overlay2"), screen2 = $("screen2"), pic2Btn = $("pic2");
  const p2 = { ch: null, lease: null, hls: null, beat: null, picking: false, sound: 1 };

  function show2(html) { overlay2.innerHTML = html; overlay2.hidden = false; }
  function hide2() { overlay2.hidden = true; overlay2.innerHTML = ""; }

  // A channel picked in the list or the guide: for the second picture when it's waiting for one.
  function pick(ch) {
    if (p2.picking) { picking2(false); tune2(ch); return; }
    tune(ch);
  }

  function picking2(on) {
    p2.picking = on;
    pic2Btn.textContent = on ? "Cancel" : "+ 2nd picture";
    $("pic2-change").textContent = on ? "Cancel" : "Change";
    pic2Btn.classList.toggle("on", on);
    screen2.classList.toggle("picking", on && !!p2.ch);
    status(on ? `Pick a channel for the ${p2.ch ? "right" : "second"} picture.` : "");
  }

  function setSound(which) {
    p2.sound = p2.ch ? which : 1;
    video.muted = p2.sound !== 1;
    video2.muted = p2.sound !== 2;
    const multi = !!p2.ch;
    $("screen1").classList.toggle("has-sound", multi && p2.sound === 1);
    screen2.classList.toggle("has-sound", multi && p2.sound === 2);
    for (const [n, ch] of [[1, current], [2, p2.ch]]) {
      const b = $(`sound${n}`);
      b.textContent = ch ? ch.name : "";
      b.classList.toggle("on", p2.sound === n);
      b.setAttribute("aria-pressed", String(p2.sound === n));
    }
  }
  $("sound1").addEventListener("click", () => setSound(1));
  $("sound2").addEventListener("click", () => setSound(2));
  // Unmuting one picture with its own controls moves the sound to it.
  video.addEventListener("volumechange", () => { if (p2.ch && !video.muted && p2.sound !== 1) setSound(1); });
  video2.addEventListener("volumechange", () => { if (p2.ch && !video2.muted && p2.sound !== 2) setSound(2); });

  function open2(on) {
    screen2.hidden = !on;
    $("multi-bar").hidden = !on;
    document.body.classList.toggle("multi", on);
    pic2Btn.hidden = on || !current;
    if (!on) p2.ch = null;
  }

  function stop2() {
    clearInterval(p2.beat);
    p2.beat = null;
    if (p2.hls) { p2.hls.destroy(); p2.hls = null; }
    video2.removeAttribute("src");
    video2.load();
    p2.lease = null;
  }

  function close2() {
    if (p2.lease) api(`/watch/api/streams/${p2.lease}/stop?csrf=${encodeURIComponent(HouseTuner.csrf)}`, { method: "POST" }).catch(() => {});
    stop2();
    hide2();
    open2(false);
    picking2(false);
    setSound(1);
  }

  async function tune2(ch) {
    stop2();
    const first = !p2.ch;
    p2.ch = ch;
    open2(true);
    if (first) setSound(1);  // the main picture keeps the sound
    else setSound(p2.sound);
    show2(`<div><div class="spinner"></div>Tuning…</div>`);
    let code, data;
    try {
      ({ status: code, data } = await api("/watch/api/tune", {
        method: "POST", body: JSON.stringify({ channel_id: ch.id, dolby, native: nativeHls, second: true }),
      }));
    } catch (_) {
      show2("The server isn't answering.");
      return;
    }
    if (p2.ch !== ch) return;
    if (code === 409) {
      show2(`<div>All of ${esc(data.source)}'s streams are in use, so there isn't one for a second picture.` +
            `<br><button id="p2-other">Pick another channel</button></div>`);
      $("p2-other").onclick = () => picking2(true);
      return;
    }
    if (code === 403 && data.reason === "revoked") { show2("This browser was removed on the Devices page, so it can't play."); return; }
    if (code === 503 && data.reason === "provider_down") { show2(`${esc(data.message)}. Try another channel.`); return; }
    if (code !== 200) { show2(esc(data.message || "This channel couldn't be played.")); return; }
    p2.lease = data.lease_id;
    show2(`<div><div class="spinner"></div>Starting…</div>`);
    play2(data.playlist);
    p2.beat = setInterval(beat2, (data.heartbeat_s || HouseTuner.heartbeatS) * 1000);
  }

  function play2(url) {
    if (nativeHls) video2.src = url;
    else if (window.Hls && Hls.isSupported()) {
      const h = p2.hls = new Hls({ liveSyncDurationCount: 2, manifestLoadingMaxRetry: 2, manifestLoadingTimeOut: 30000,
                                   levelLoadingTimeOut: 30000, fragLoadingMaxRetry: 6, backBufferLength: 30 });
      h.subtitleDisplay = false;
      h.on(Hls.Events.ERROR, (_e, d) => {
        if (!d.fatal || h !== p2.hls) return;
        if (d.type === Hls.ErrorTypes.MEDIA_ERROR) { h.recoverMediaError(); return; }
        if (d.type === Hls.ErrorTypes.NETWORK_ERROR && d.details !== "manifestLoadError") { h.startLoad(); return; }
        failed2();
      });
      h.loadSource(url);
      h.attachMedia(video2);
    } else return;
    const mine = p2.lease;
    video2.play().catch((e) => {
      // Stopped meanwhile (another channel, or it failed): not a tap needed.
      if (p2.lease !== mine || e.name === "AbortError") return;
      show2('<div>Ready to play<br><button class="primary" id="tap-play2">▶ Play</button></div>');
      $("tap-play2").onclick = () => { hide2(); video2.play(); };
    });
  }
  let coverTimer2 = null;
  video2.addEventListener("playing", () => { clearTimeout(coverTimer2); if (!overlay2.querySelector("#tap-play2")) hide2(); });
  video2.addEventListener("waiting", () => {
    clearTimeout(coverTimer2);
    coverTimer2 = setTimeout(() => {
      if (p2.lease && !video2.paused && video2.readyState < 3) show2(`<div><div class="spinner"></div>Loading…</div>`);
    }, 500);
  });
  video2.addEventListener("error", () => { if (nativeHls && p2.lease && video2.getAttribute("src")) failed2(); });

  function again2(text) {
    const ch = p2.ch;
    stop2();
    show2(`<div>${text}<br><button id="p2-again">Try again</button></div>`);
    $("p2-again").onclick = () => tune2(ch);
  }

  async function failed2() {
    const mine = p2.lease;
    let message = "";
    try {
      const { status: code, data } = await api(`/watch/api/streams/${mine}/index.m3u8`);
      if (code !== 200) message = data.message || "";
    } catch (_) { /* say it stopped */ }
    if (p2.lease === mine) again2(esc(message || "The channel stopped."));
  }

  async function beat2() {
    const mine = p2.lease;
    if (!mine) return;
    let code, data;
    try { ({ status: code, data } = await api(`/watch/api/streams/${mine}/heartbeat`, { method: "POST" })); } catch (_) { return; }
    if (mine !== p2.lease) return;
    if (code === 410) {
      if (data.reason === "taken_over") again2(`${esc(data.by || "Another TV")} took over this stream.`);
      else if (data.reason === "stopped") again2(`The stream was stopped${data.message ? ": " + esc(data.message) : "."}`);
      else again2("Stopped.");
    } else if (code === 404) {
      tune2(p2.ch);  // the server restarted
    } else if (data.error) {
      again2(esc(data.error));
    }
  }

  pic2Btn.addEventListener("click", () => picking2(!p2.picking));
  $("pic2-change").addEventListener("click", () => picking2(!p2.picking));
  $("pic2-close").addEventListener("click", close2);
  $("pic2-big").addEventListener("click", () => {
    const ch = p2.ch;
    close2();
    tune(ch);
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && p2.picking) picking2(false); });

  // ---- main server <-> backup -------------------------------------------------------
  // The main page moves to the backup when the main server stops answering, and the backup
  // page moves back once the main server answers again. A signed handoff (refreshed every
  // few hours) signs in on the other server as the same person and browser.
  let handoffToken = HouseTuner.handoff, switching = false, checking = false, mainSeen = 0;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  async function reachable(url, sameOrigin = false) {
    const ctrl = new AbortController();
    const t = setTimeout(() => ctrl.abort(), 3000);
    try {
      const r = await fetch(url, { cache: "no-store", signal: ctrl.signal, ...(sameOrigin ? {} : { mode: "no-cors" }) });
      return sameOrigin ? r.ok : true; // another server's answer is opaque: that it answered is enough
    } catch (_) {
      return false;
    } finally {
      clearTimeout(t);
    }
  }

  function moveTo(why) {
    if (switching || !HouseTuner.other || !handoffToken) return;
    switching = true;
    if (lease) navigator.sendBeacon(`/watch/api/streams/${lease}/stop?csrf=${encodeURIComponent(HouseTuner.csrf)}`);
    if (p2.lease) navigator.sendBeacon(`/watch/api/streams/${p2.lease}/stop?csrf=${encodeURIComponent(HouseTuner.csrf)}`);
    stopPlayer();
    stop2();
    loading(why === "failover" ? "The main server isn't answering: moving to the backup…" : "The main server is back: moving to it…");
    const f = document.createElement("form");
    f.method = "POST";
    f.action = `${HouseTuner.other}/watch/handoff`;
    const add = (k, v) => { const i = document.createElement("input"); i.type = "hidden"; i.name = k; i.value = v; f.append(i); };
    add("token", handoffToken);
    add("why", why);
    if (current) add("play", String(current.id));
    document.body.append(f);
    f.submit();
  }

  async function checkFailover() {
    if (HouseTuner.isStandby || !HouseTuner.other || !handoffToken || switching || checking) return;
    if (recPlaying) return;  // the backup has no recordings: wait for the main server
    checking = true;
    try {
      for (let i = 0; i < 2; i++) {
        if (await reachable("/healthz", true)) return; // still here: just a hiccup
        await sleep(1500);
      }
      if (await reachable(`${HouseTuner.other}/healthz`)) moveTo("failover");
      else status("The server isn't answering, and neither is the backup.");
    } finally {
      checking = false;
    }
  }

  if (HouseTuner.isStandby && HouseTuner.other) {
    setInterval(async () => {
      mainSeen = (await reachable(`${HouseTuner.other}/healthz`)) ? mainSeen + 1 : 0;
      if (mainSeen >= 2) moveTo("back");
    }, 15000);
  }
  setInterval(async () => {
    try {
      const { status: code, data } = await api("/watch/api/handoff");
      if (code === 200 && data.token) handoffToken = data.token;
    } catch (_) { /* keep the one we have */ }
  }, 6 * 3600 * 1000);

  // ---- leaving ------------------------------------------------------------------------
  window.addEventListener("pagehide", () => {
    for (const l of [lease, p2.lease]) if (l) navigator.sendBeacon(`/watch/api/streams/${l}/stop?csrf=${encodeURIComponent(HouseTuner.csrf)}`);
  });

  guideTimer = setInterval(() => {
    showNow();
    if (current && !nextOf(current.id)) fetchGuide([current.id]);
  }, 30000);

  applyCaptions();
  const arrived = new URLSearchParams(location.search);
  if (arrived.has("play") || arrived.has("why") || arrived.has("recording")) history.replaceState(null, "", "/watch");
  const recsLoaded = loadRecs();
  loadLists().then(async () => {
    const why = arrived.get("why"), play = parseInt(arrived.get("play") || "", 10);
    if (why === "failover") status("The main server isn't answering: playing from the backup.");
    if (why === "back") status("Back on the main server.");
    if (arrived.get("recording")) {  // from the admin page's Recordings
      await recsLoaded;
      const r = recs && [...recs.recording, ...recs.done].find((x) => String(x.id) === arrived.get("recording"));
      if (r && r.playable) { playRec(r); return; }
      status("That recording isn't there any more.");
    }
    if (play) {
      const { status: code, data } = await api(`/watch/api/channel/${play}`);
      if (code === 200) { tune(data); return; }
    }
    try {
      const last = JSON.parse(store.getItem("housetuner.channel") || "null");
      if (last && last.id) {
        current = last;
        pic2Btn.hidden = false;
        $("now-channel").textContent = last.name;
        show(`<div>${esc(last.name)}<br><button class="primary" id="resume">▶ Watch</button></div>`);
        $("resume").onclick = () => tune(last);
        fetchGuide([last.id]);
        refreshStar(last);
      }
    } catch (_) { /* nothing saved */ }
  });
})();
