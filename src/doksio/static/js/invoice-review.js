(() => {
  let target;

  function openMenu(button) {
    if (button.disabled) return;
    target = button;
    const menu = button.closest(".invoice-sheet").querySelector(".invoice-check-menu");
    for (const option of menu.querySelectorAll("[data-position-symbol]")) {
      const active = option.dataset.positionSymbol === button.dataset.symbol;
      option.classList.toggle("active", active);
      option.setAttribute("aria-pressed", String(active));
    }
    menu.showPopover({source: button});
    const rect = button.getBoundingClientRect();
    menu.style.left = Math.max(4, rect.right - menu.offsetWidth) + "px";
    menu.style.top = (rect.bottom + menu.offsetHeight < innerHeight
      ? rect.bottom : rect.top - menu.offsetHeight) + "px";
    menu.querySelector(".active, button").focus();
  }

  async function save(button, symbol) {
    const sheet = button.closest(".invoice-sheet");
    const error = sheet.querySelector(".invoice-check-error");
    error.textContent = "";
    button.disabled = true;
    try {
      const response = await fetch(button.dataset.positionReview, {
        method: "POST",
        headers: {"X-CSRFToken": sheet.querySelector("[name=csrfmiddlewaretoken]").value},
        body: new URLSearchParams({symbol, previous: button.dataset.symbol}),
      });
      if (!response.ok && response.status !== 409) throw new Error();
      const result = await response.json();
      button.dataset.symbol = result.symbol;
      button.setAttribute("aria-pressed", String(Boolean(result.symbol)));
      if (response.status === 409) {
        error.textContent = "Diese Position wurde inzwischen geändert. Der aktuelle Stand wird angezeigt.";
      }
    } catch {
      error.textContent = "Die Markierung konnte nicht gespeichert werden. Bitte erneut versuchen.";
    } finally {
      button.disabled = false;
    }
  }

  // The invoice may arrive after page load via HTMX.
  document.addEventListener("contextmenu", (event) => {
    const button = event.target.closest("[data-position-review]");
    if (!button) return;
    event.preventDefault();
    openMenu(button);
  });
  document.addEventListener("click", (event) => {
    const option = event.target.closest("[data-position-symbol]");
    if (option && target) {
      option.closest("[popover]").hidePopover();
      save(target, option.dataset.positionSymbol);
      return;
    }
    const button = event.target.closest("[data-position-review]");
    if (button) save(button, button.dataset.symbol ? "" : "check");
  });
})();
