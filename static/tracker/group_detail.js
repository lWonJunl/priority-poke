(() => {
    const buttons = [...document.querySelectorAll("[data-poke-available-at]")];
    const broadcastActions = [
        ...document.querySelectorAll("[data-broadcast-due-at]"),
    ];
    if (!buttons.length && !broadcastActions.length) return;

    const updateCountdowns = () => {
        let hasActiveCooldown = false;

        buttons.forEach((button) => {
            if (!button.disabled) return;

            const availableAt = Number(button.dataset.pokeAvailableAt);
            const remainingSeconds = Math.max(
                0,
                Math.ceil((availableAt - Date.now()) / 1000),
            );
            const countdown = button.querySelector(".poke-countdown");

            if (remainingSeconds === 0) {
                button.disabled = false;
                button.classList.remove("poke-cooldown");
                button.setAttribute("aria-label", button.dataset.readyLabel);
                countdown.textContent = "찌르기";
                return;
            }

            hasActiveCooldown = true;
            const minutes = Math.floor(remainingSeconds / 60);
            const seconds = remainingSeconds % 60;
            countdown.textContent = minutes
                ? `${minutes}분 ${seconds}초 후 가능`
                : `${seconds}초 후 가능`;
        });

        return hasActiveCooldown;
    };

    const updateBroadcastActions = () => {
        let hasUpcomingDeadline = false;

        broadcastActions.forEach((action) => {
            if (!action.isConnected) return;
            const dueAt = Number(action.dataset.broadcastDueAt);
            if (Date.now() >= dueAt) {
                action.remove();
            } else {
                hasUpcomingDeadline = true;
            }
        });

        return hasUpcomingDeadline;
    };

    updateCountdowns();
    updateBroadcastActions();
    const timer = window.setInterval(() => {
        const hasCooldown = updateCountdowns();
        const hasBroadcastAction = updateBroadcastActions();
        if (!hasCooldown && !hasBroadcastAction) window.clearInterval(timer);
    }, 1000);
})();
