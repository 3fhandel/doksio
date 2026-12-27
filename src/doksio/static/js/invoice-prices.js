(() => {
  const dialog = document.getElementById("price-history");
  const content = dialog.querySelector("[data-history-content]");
  let pending;
  async function loadHistory(url) {
    pending?.abort();
    pending = new AbortController();
    const {signal} = pending;
    content.textContent = "Preise werden geladen …";
    try {
      const response = await fetch(url, {signal});
      if (!response.ok || response.redirected) throw new Error();
      const html = await response.text();
      if (!signal.aborted) content.innerHTML = html;
    } catch {
      if (!signal.aborted) content.textContent = "Preisentwicklung konnte nicht geladen werden.";
    }
  }
  dialog.addEventListener("close", () => pending?.abort());
  dialog.addEventListener("submit", (event) => {
    const form = event.target;
    if (!form.matches("[data-history-range]")) return;
    event.preventDefault();
    for (const input of form.querySelectorAll("input")) {
      if (!window.doksioSmartDates.normalizeInput(input)) return input.reportValidity();
    }
    loadHistory(form.action + "?" + new URLSearchParams(new FormData(form)));
  });
  dialog.addEventListener("input", (event) => event.target.setCustomValidity(""));
  dialog.addEventListener("reset", (event) => {
    event.preventDefault();
    loadHistory(event.target.action);
  });
  // The invoice tab may be inserted by HTMX after the document has loaded.
  document.addEventListener("click", (event) => {
    const history = event.target.closest("[data-price-history]");
    if (history) {
      event.preventDefault();
      history.closest("[popover]").hidePopover();
      dialog.showModal();
      loadHistory(history.href);
      return;
    }
    const button = event.target.closest(".invoice-price");
    if (!button) return;
    const popup = document.getElementById(button.getAttribute("aria-controls"));
    if (!popup || popup.matches(":popover-open")) return;
    const controller = new AbortController();
    const options = {signal: controller.signal};
    const close = () => popup.hidePopover();
    popup.showPopover({source: button});
    button.setAttribute("aria-expanded", "true");
    const anchor = button.getBoundingClientRect();
    const left = Math.min(anchor.right - popup.offsetWidth, innerWidth - popup.offsetWidth - 6);
    const top = anchor.bottom + popup.offsetHeight < innerHeight
      ? anchor.bottom : anchor.top - popup.offsetHeight;
    popup.style.left = Math.max(6, left) + "px";
    popup.style.top = Math.max(6, top) + "px";
    popup.addEventListener("beforetoggle", (e) => {
      if (e.newState !== "closed") return;
      button.setAttribute("aria-expanded", "false");
      controller.abort();
    }, options);
    popup.addEventListener("pointerleave", (e) => {
      if (e.pointerType === "mouse") close();
    }, options);
    window.addEventListener("resize", close, options);
    window.addEventListener("scroll", close, {...options, capture: true});
  });
})();
