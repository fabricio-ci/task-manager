// Fila reordenavel + selecao para agrupar + log ao vivo do agente.
(function () {
  let dragging = false;
  const selected = new Set();   // sobrevive ao refresh do quadro (htmx)

  function syncSelection() {
    document.querySelectorAll(".card .sel").forEach((cb) => { cb.checked = selected.has(cb.value); });
    const form = document.getElementById("grupo-form");
    if (!form) return;
    form.ids.value = [...selected].join(",");
    form.querySelector("span").textContent = selected.size;
    form.querySelector("button").disabled = selected.size < 2;
  }

  document.body.addEventListener("change", (ev) => {
    if (!ev.target.classList.contains("sel")) return;
    if (ev.target.checked) selected.add(ev.target.value); else selected.delete(ev.target.value);
    syncSelection();
  });

  function initSortable() {
    const list = document.getElementById("fila-list");
    if (!list || list.dataset.sortable) return;
    list.dataset.sortable = "1";
    Sortable.create(list, {
      animation: 150,
      filter: ".empty, .sel",
      preventOnFilter: false,
      onStart: () => { dragging = true; },
      onEnd: () => {
        dragging = false;
        const ids = [...list.querySelectorAll(".card")].map((el) => el.dataset.id);
        fetch("/fila/ordem", {
          method: "POST",
          headers: { "Content-Type": "application/x-www-form-urlencoded" },
          body: "ids=" + encodeURIComponent(ids.join(",")),
        }).then(() => htmx.ajax("GET", "/partials/board", "#board"));
      },
    });
  }

  // Nao recarregar o quadro no meio de um arraste.
  document.body.addEventListener("htmx:beforeRequest", (ev) => {
    if (dragging && ev.detail.elt.id === "board") ev.preventDefault();
  });
  // Filtro do quadro (sem acento/caixa). Virgula separa alternativas: o card aparece
  // se bater com qualquer uma. Dentro de uma alternativa as palavras valem juntas;
  // numero e id exato, e uma alternativa so de numeros e lista de ids ("350 213 214").
  const filtro = document.getElementById("filtro");
  const filtroProj = document.getElementById("filtro-projeto");
  const filtroDev = document.getElementById("filtro-dev");
  const norm = (s) => s.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
  const isId = (w) => /^#?\d+$/.test(w);

  function parseFilter(value) {
    return norm(value).split(/[,;|]/)
      .map((alt) => alt.split(/\s+/).filter(Boolean))
      .filter((words) => words.length)
      .flatMap((words) => (words.every(isId) ? words.map((w) => [w]) : [words]));
  }

  function matches(card, words) {
    const text = norm(card.dataset.busca || "");
    const ids = (card.dataset.ids || "").split(" ");
    return words.every((w) => (isId(w) ? ids.includes(w.replace("#", "")) : text.includes(w)));
  }

  // Filtro por dev: "" todos | "eu" minhas e sem responsavel | "sem" sem responsavel | id.
  // data-devs do card = responsaveis no OP e quem disparou (lider e membros do grupo).
  function devMatches(card, dev) {
    if (!dev) return true;
    const sem = card.dataset.sem === "1";
    if (dev === "sem") return sem;
    const devs = (card.dataset.devs || "").split(" ");
    if (dev === "eu") return sem || devs.includes(filtroDev.dataset.me);
    return devs.includes(dev);
  }

  function applyFilter() {
    if (!filtro && !filtroProj && !filtroDev) return;
    const alts = filtro ? parseFilter(filtro.value) : [];
    const terms = alts.length ? alts : null;
    const proj = filtroProj ? filtroProj.value : "";
    const dev = filtroDev ? filtroDev.value : "";
    const active = terms || proj || dev;
    document.querySelectorAll(".col").forEach((col) => {
      let shown = 0;
      col.querySelectorAll(".card").forEach((card) => {
        const ok = (!proj || card.dataset.projeto === proj) && devMatches(card, dev)
          && (!terms || terms.some((words) => matches(card, words)));
        card.hidden = !ok;
        if (ok) shown += 1;
      });
      const count = col.querySelector(".count");
      if (count) count.textContent = active ? `${shown}/${count.dataset.total}` : count.dataset.total;
    });
  }

  if (filtro) {
    try { filtro.value = sessionStorage.getItem("tm-filtro") || ""; } catch (e) { /* sem storage */ }
    filtro.addEventListener("input", () => {
      try { sessionStorage.setItem("tm-filtro", filtro.value); } catch (e) { /* sem storage */ }
      applyFilter();
    });
    filtro.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") { filtro.value = ""; filtro.dispatchEvent(new Event("input")); filtro.blur(); }
    });
    // "/" foca o filtro (fora de campos de texto)
    document.addEventListener("keydown", (ev) => {
      const tag = (ev.target.tagName || "").toLowerCase();
      if (ev.key !== "/" || ev.ctrlKey || ev.metaKey || ["input", "textarea", "select"].includes(tag)) return;
      ev.preventDefault();
      filtro.focus();
      filtro.select();
    });
  }

  if (filtroProj) {
    try {
      const salvo = sessionStorage.getItem("tm-filtro-projeto") || "";
      // projeto que saiu da configuracao nao fica preso no filtro
      if ([...filtroProj.options].some((o) => o.value === salvo)) filtroProj.value = salvo;
    } catch (e) { /* sem storage */ }
    filtroProj.addEventListener("change", () => {
      try { sessionStorage.setItem("tm-filtro-projeto", filtroProj.value); } catch (e) { /* sem storage */ }
      applyFilter();
    });
  }

  if (filtroDev) {
    try {
      const salvo = sessionStorage.getItem("tm-filtro-dev") || "";
      // dev que sumiu do quadro nao fica preso no filtro
      if ([...filtroDev.options].some((o) => o.value === salvo)) filtroDev.value = salvo;
    } catch (e) { /* sem storage */ }
    filtroDev.addEventListener("change", () => {
      try { sessionStorage.setItem("tm-filtro-dev", filtroDev.value); } catch (e) { /* sem storage */ }
      applyFilter();
    });
  }

  document.body.addEventListener("htmx:afterSwap", () => { initSortable(); syncSelection(); applyFilter(); });
  initSortable();
  syncSelection();
  applyFilter();

  const log = document.getElementById("log");
  if (log && log.dataset.src) {
    const es = new EventSource(log.dataset.src);
    const stick = () => log.scrollTop + log.clientHeight >= log.scrollHeight - 40;
    es.onmessage = (ev) => {
      const atBottom = stick();
      log.textContent += ev.data + "\n";
      if (atBottom) log.scrollTop = log.scrollHeight;
    };
    es.addEventListener("fim", () => {
      es.close();
      if (!log.textContent) log.textContent = "(sem saída)";
    });
  }

  // Console: progresso do turno ao vivo, Enter envia, sugestoes preenchem a caixa.
  const msgs = document.getElementById("msgs");
  if (msgs) msgs.scrollTop = msgs.scrollHeight;
  const pending = document.getElementById("pending");
  if (pending && pending.dataset.src) {
    const progress = document.getElementById("progress");
    const fase = pending.querySelector(".fase");
    const elapsed = pending.querySelector(".elapsed");
    const steps = pending.querySelector(".steps");
    const t0 = Date.parse(pending.dataset.started) || Date.now();
    let nSteps = 0;
    const tick = () => {
      const s = Math.max(0, Math.round((Date.now() - t0) / 1000));
      elapsed.textContent = s < 60 ? `${s}s` : `${Math.floor(s / 60)}min ${s % 60}s`;
    };
    tick();
    const timer = setInterval(tick, 1000);
    const es = new EventSource(pending.dataset.src);
    es.addEventListener("fase", (ev) => { fase.textContent = ev.data; });
    es.onmessage = (ev) => {
      if (ev.data.startsWith("›")) steps.textContent = ++nSteps;
      progress.textContent += ev.data + "\n";
      progress.scrollTop = progress.scrollHeight;
      if (msgs) msgs.scrollTop = msgs.scrollHeight;
    };
    es.addEventListener("fim", () => {
      es.close();
      clearInterval(timer);
      fase.textContent = "carregando a resposta";
      window.location.reload();
    });
    // conexao caiu (servidor reiniciado etc.): recarrega para ver o estado real
    es.onerror = () => { if (es.readyState === EventSource.CLOSED) window.location.reload(); };
  }
  const composer = document.getElementById("composer");
  if (composer) {
    const box = composer.querySelector("textarea");
    box.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
        ev.preventDefault();
        if (box.value.trim()) composer.requestSubmit();
      }
    });
    composer.addEventListener("submit", () => {
      setTimeout(() => { box.disabled = true; composer.querySelector("button").disabled = true; });
    });
    document.querySelectorAll(".hint").forEach((b) => b.addEventListener("click", () => {
      box.value = b.dataset.hint;
      box.focus();
    }));
  }
})();
