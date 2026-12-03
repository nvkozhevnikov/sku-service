for (const form of document.querySelectorAll("form[data-collection-filters]")) {
  const submit = form.querySelector("[data-filter-submit]");
  if (!submit || !form.requestSubmit) continue;
  submit.hidden = true;
  form.addEventListener("change", (event) => {
    if (event.target instanceof HTMLSelectElement) form.requestSubmit();
  });
}
