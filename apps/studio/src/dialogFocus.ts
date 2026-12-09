const controls = [
  "button:not(:disabled)", "input:not(:disabled)", "select:not(:disabled)",
  "textarea:not(:disabled)", "a[href]", "summary", "[tabindex]",
].join(",");

export function keepModalFocus(event: Pick<KeyboardEvent, "key" | "shiftKey" | "preventDefault" | "currentTarget">,
  scope = event.currentTarget) {
  if (event.key !== "Tab" || !(scope instanceof HTMLElement)) return;
  const items = Array.from(scope.querySelectorAll<HTMLElement>(controls)).filter(
    element => element.tabIndex >= 0 && element.getClientRects().length > 0,
  );
  const first = items[0];
  const last = items.at(-1);
  const focused = document.activeElement;
  if (!items.length || (event.shiftKey ? first === focused || !items.includes(focused as HTMLElement) : last === focused)) {
    event.preventDefault();
    (event.shiftKey ? last : first)?.focus();
  }
}
