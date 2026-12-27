(() => {
  // The invoice tab may be inserted by HTMX after the document has loaded.
  document.addEventListener("click", (event) => {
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
