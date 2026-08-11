(() => {
    const buttons = [...document.querySelectorAll("[data-poke-available-at]")];
    const broadcastActions = [
        ...document.querySelectorAll("[data-broadcast-due-at]"),
    ];
    const overdueBroadcasts = [
        ...document.querySelectorAll("[data-overdue-broadcast-id]"),
    ];
    const assignmentList = document.querySelector("[data-live-state-url]");
    const riskLevels = ["overdue", "danger", "warning", "safe"];

    const createBroadcastNotice = (notice, assignmentTitle) => {
        const element = document.createElement("aside");
        element.className = `assignment-broadcast${notice.source === "automatic" ? " automatic" : ""}`;
        element.setAttribute("aria-label", "전체 공지");
        element.dataset.assignmentBroadcastId = notice.id;
        element.dataset.assignmentBroadcastSource = notice.source;
        if (notice.source === "automatic") {
            element.dataset.overdueBroadcastId = notice.id;
            element.dataset.overdueAssignmentTitle = assignmentTitle;
            element.dataset.overdueMessage = notice.message;
        }

        const heading = document.createElement("div");
        heading.className = "broadcast-heading";
        const headingText = document.createElement("strong");
        headingText.textContent = "📢 전체 공지";
        const time = document.createElement("time");
        time.dateTime = notice.created_at;
        time.textContent = notice.created_at_label;
        heading.append(headingText, time);

        const body = document.createElement("p");
        body.className = "broadcast-incomplete";
        const bodyText = document.createElement("strong");
        bodyText.textContent = notice.message;
        body.appendChild(bodyText);
        element.append(heading, body);
        return element;
    };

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

    if (buttons.length || broadcastActions.length) {
        updateCountdowns();
        updateBroadcastActions();
        const timer = window.setInterval(() => {
            const hasCooldown = updateCountdowns();
            const hasBroadcastAction = updateBroadcastActions();
            if (!hasCooldown && !hasBroadcastAction) window.clearInterval(timer);
        }, 1000);
    }

    const applyLiveState = (state) => {
        const card = document.querySelector(
            `[data-assignment-id="${state.id}"]`,
        );
        if (!card) return;

        riskLevels.forEach((level) => card.classList.remove(`risk-${level}`));
        card.classList.add(`risk-${state.risk.level}`);

        const riskBadge = card.querySelector("[data-assignment-risk]");
        if (riskBadge) {
            riskLevels.forEach((level) => riskBadge.classList.remove(level));
            riskBadge.classList.add(state.risk.level);
            riskBadge.textContent = state.risk.label;
        }

        const remaining = card.querySelector("[data-assignment-remaining]");
        if (remaining) remaining.textContent = state.remaining;

        const ownStatus = card.querySelector("[data-assignment-progress-select]");
        if (ownStatus && ownStatus.value !== state.own_status) {
            ownStatus.value = state.own_status;
        }

        state.members.forEach((member) => {
            const memberRow = card.querySelector(
                `[data-member-progress-user-id="${member.user_id}"]`,
            );
            const statusBadge = memberRow?.querySelector(
                "[data-member-progress-status]",
            );
            if (!statusBadge) return;
            ["todo", "doing", "done"].forEach((status) => {
                statusBadge.classList.remove(`status-${status}`);
            });
            statusBadge.classList.add(`status-${member.status}`);
            statusBadge.textContent = member.status_label;
            const pokeAction = memberRow.querySelector("[data-member-poke-action]");
            if (pokeAction) {
                pokeAction.hidden = member.status === "done" || !state.poke_allowed;
            }
        });

        const incompleteCount = card.querySelector("[data-incomplete-count-label]");
        if (incompleteCount) {
            incompleteCount.textContent = `미완료 ${state.incomplete_count}명 · 상태를 확인한 뒤 전체 알림을 보낼 수 있습니다.`;
        }
        const broadcastAction = card.querySelector("[data-broadcast-due-at]");
        if (broadcastAction) broadcastAction.hidden = state.incomplete_count === 0;

        const noticeSlot = card.querySelector("[data-broadcast-slot]");
        const currentNotice = noticeSlot?.querySelector(
            "[data-assignment-broadcast-id]",
        );
        const nextNotice = state.notices[0];
        if (noticeSlot && !nextNotice) {
            noticeSlot.replaceChildren();
        } else if (
            noticeSlot
            && nextNotice
            && currentNotice?.dataset.assignmentBroadcastId !== String(nextNotice.id)
        ) {
            noticeSlot.replaceChildren(
                createBroadcastNotice(nextNotice, state.title),
            );
        } else if (currentNotice && nextNotice) {
            const noticeMessage = currentNotice.querySelector(
                ".broadcast-incomplete strong",
            );
            if (noticeMessage) noticeMessage.textContent = nextNotice.message;
        }
    };

    let liveStateRequestPending = false;
    const refreshLiveState = async () => {
        if (!assignmentList || document.hidden || liveStateRequestPending) return;
        liveStateRequestPending = true;
        try {
            const response = await fetch(assignmentList.dataset.liveStateUrl, {
                credentials: "same-origin",
                headers: { Accept: "application/json" },
                cache: "no-store",
            });
            if (!response.ok) return;
            const payload = await response.json();
            payload.assignments.forEach(applyLiveState);
        } catch (_error) {
            // 일시적인 네트워크 오류는 다음 갱신 주기에 다시 시도합니다.
        } finally {
            liveStateRequestPending = false;
        }
    };

    if (assignmentList) {
        window.setInterval(refreshLiveState, 10000);
        document.addEventListener("visibilitychange", () => {
            if (!document.hidden) refreshLiveState();
        });
    }

    const popup = document.querySelector("#overdue-celebration");
    if (!popup) return;

    const storageKey = (id) => `priority-poke:overdue-popup:${id}`;
    const hasSeen = (id) => {
        try {
            return window.localStorage.getItem(storageKey(id)) === "seen";
        } catch (_error) {
            return false;
        }
    };
    const markSeen = (id) => {
        try {
            window.localStorage.setItem(storageKey(id), "seen");
        } catch (_error) {
            // 저장소 사용이 제한된 브라우저에서도 팝업 자체는 정상 동작합니다.
        }
    };

    const confettiLayer = popup.querySelector(".confetti-layer");
    const closeButton = popup.querySelector(".overdue-popup-close");
    const title = popup.querySelector("#overdue-popup-title");
    const message = popup.querySelector("#overdue-popup-message");
    let closeTimer;

    const closePopup = () => {
        window.clearTimeout(closeTimer);
        popup.classList.remove("is-visible");
        window.setTimeout(() => {
            popup.hidden = true;
            confettiLayer.replaceChildren();
        }, 220);
    };

    const showPopup = ({ id, assignmentTitle, overdueMessage }) => {
        if (!id || hasSeen(id)) return;

        confettiLayer.replaceChildren();
        const colors = ["#e0443e", "#f5b82e", "#15815a", "#4b74d1", "#ec7c38"];
        for (let index = 0; index < 90; index += 1) {
            const confetti = document.createElement("i");
            confetti.style.setProperty("--left", `${2 + Math.random() * 96}%`);
            confetti.style.setProperty("--drift", `${-110 + Math.random() * 220}px`);
            confetti.style.setProperty("--delay", `${Math.random() * 2.4}s`);
            confetti.style.setProperty("--duration", `${2.2 + Math.random() * 1.1}s`);
            confetti.style.setProperty("--rotate", `${360 + Math.random() * 720}deg`);
            confetti.style.setProperty("--color", colors[index % colors.length]);
            confetti.style.setProperty("--width", `${6 + Math.random() * 6}px`);
            confetti.style.setProperty("--height", `${10 + Math.random() * 10}px`);
            confettiLayer.appendChild(confetti);
        }

        title.textContent = `${assignmentTitle} 마감!`;
        message.textContent = overdueMessage;
        markSeen(id);
        popup.hidden = false;
        window.requestAnimationFrame(() => popup.classList.add("is-visible"));
        closeTimer = window.setTimeout(closePopup, 5000);
    };

    closeButton.addEventListener("click", closePopup);

    const unseenBroadcast = overdueBroadcasts.find(
        (notice) => !hasSeen(notice.dataset.overdueBroadcastId),
    );
    if (unseenBroadcast) {
        showPopup({
            id: unseenBroadcast.dataset.overdueBroadcastId,
            assignmentTitle: unseenBroadcast.dataset.overdueAssignmentTitle,
            overdueMessage: unseenBroadcast.dataset.overdueMessage,
        });
    }

    if ("serviceWorker" in navigator) {
        navigator.serviceWorker.addEventListener("message", (event) => {
            const data = event.data || {};
            if (data.event !== "overdue-broadcast") return;
            if (new URL(data.url, window.location.origin).pathname !== window.location.pathname) return;
            showPopup({
                id: data.broadcastId,
                assignmentTitle: data.assignmentTitle,
                overdueMessage: data.body,
            });
        });
    }
})();
