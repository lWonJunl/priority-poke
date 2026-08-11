document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("[data-auto-submit]").forEach((field) => {
        field.addEventListener("change", () => field.form?.requestSubmit());
    });

    document.querySelectorAll("form[data-confirm]").forEach((form) => {
        form.addEventListener("submit", (event) => {
            if (!window.confirm(form.dataset.confirm)) event.preventDefault();
        });
    });

    document.querySelectorAll("button[data-confirm]").forEach((button) => {
        button.addEventListener("click", (event) => {
            if (!window.confirm(button.dataset.confirm)) event.preventDefault();
        });
    });
});
