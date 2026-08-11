(() => {
    const toggle = document.querySelector("#mobile-menu-toggle");
    const navigation = document.querySelector("#site-navigation");
    if (!toggle || !navigation) return;

    const closeMenu = () => {
        navigation.classList.remove("is-open");
        toggle.setAttribute("aria-expanded", "false");
        toggle.setAttribute("aria-label", "메뉴 열기");
    };

    toggle.addEventListener("click", () => {
        const willOpen = !navigation.classList.contains("is-open");
        navigation.classList.toggle("is-open", willOpen);
        toggle.setAttribute("aria-expanded", String(willOpen));
        toggle.setAttribute("aria-label", willOpen ? "메뉴 닫기" : "메뉴 열기");
    });

    document.addEventListener("click", (event) => {
        if (!navigation.contains(event.target) && !toggle.contains(event.target)) {
            closeMenu();
        }
    });

    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && navigation.classList.contains("is-open")) {
            closeMenu();
            toggle.focus();
        }
    });

    navigation.addEventListener("click", (event) => {
        if (event.target.closest("a")) closeMenu();
    });

    window.addEventListener("resize", () => {
        if (window.innerWidth > 560) closeMenu();
    });
})();
