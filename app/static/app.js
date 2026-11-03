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
  document.body.addEventListener("htmx:afterSwap", () => { initSortable(); syncSelection(); });
  initSortable();
  syncSelection();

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
})();
