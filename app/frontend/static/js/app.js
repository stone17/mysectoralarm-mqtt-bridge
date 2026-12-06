(function () {
    "use strict";

    const DISMISSED_ERROR_KEY = "sector_bridge_dismissed_error_id";
    let sensorCache = Array.isArray(window.__INITIAL_SENSORS__) ? window.__INITIAL_SENSORS__ : [];
    let knownLimitHour = (typeof window.__INITIAL_KNOWN_LIMIT_HOUR__ === "number" && window.__INITIAL_KNOWN_LIMIT_HOUR__ > 0)
        ? window.__INITIAL_KNOWN_LIMIT_HOUR__
        : null;
    let logsTimer = null;
    let lastLogText = null;

    function formatTime(ts) {
        if (!ts) return "—";
        const parsed = new Date(Number(ts));
        if (Number.isNaN(parsed.getTime())) return String(ts);
        return parsed.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    }

    function formatChangedBy(changedBy, channel, eventTime) {
        const who = (changedBy || "").trim();
        const via = (channel || "").trim();
        const when = (eventTime || "").trim();
        if (!who && !via && !when) return "";

        let text = "👤 " + (who || "System");
        if (via) text += " via " + via;
        if (when) text += " • " + when;
        return text;
    }

    function updateApiBudgetEstimate() {
        const alarmInput = document.getElementById("input-poll-interval");
        const sensorInput = document.getElementById("input-sensor-interval");
        const estimateBox = document.getElementById("api-budget-estimate");
        if (!alarmInput || !sensorInput || !estimateBox) return;

        const alarmSec = Math.max(10, Number(alarmInput.value) || 60);
        const rawSensorSec = Number(sensorInput.value);
        const sensorSec = Number.isNaN(rawSensorSec) ? 600 : (rawSensorSec <= 0 ? 0 : Math.max(10, rawSensorSec));

        const alarmCalls = Math.round(3600 / alarmSec);
        const sensorCalls = sensorSec > 0 ? Math.max(1, Math.round((3600 / sensorSec) * 2)) : 0;
        const totalCalls = alarmCalls + sensorCalls;

        const overLimit = knownLimitHour !== null && totalCalls > knownLimitHour;
        estimateBox.classList.toggle("budget-pill-warn", overLimit);

        let text =
            "Estimated API usage: ~" + totalCalls + " calls/hour (" +
            alarmCalls + " alarm checks" +
            (sensorSec > 0 ? " + ~" + sensorCalls + " sensor calls" : ", sensors disabled") +
            ")";
        if (overLimit) {
            text += " — exceeds observed limit (" + knownLimitHour + ")";
        }
        estimateBox.textContent = text;
    }

    function syncRateLimitDisplay(payload) {
        if (!payload) return;
        if (payload.known_limit_hour !== undefined) {
            knownLimitHour = (typeof payload.known_limit_hour === "number" && payload.known_limit_hour > 0)
                ? payload.known_limit_hour
                : null;
        }

        if (payload.polls_hour !== undefined) {
            const pollsHourEl = document.getElementById("polls-hour");
            if (pollsHourEl) pollsHourEl.textContent = String(payload.polls_hour ?? 0);
        }
        if (payload.polls_day !== undefined) {
            const pollsDayEl = document.getElementById("polls-day");
            if (pollsDayEl) pollsDayEl.textContent = String(payload.polls_day ?? 0);
        }

        if (payload.rate_limit_hour !== undefined) {
            const rlHour = String(payload.rate_limit_hour || "?");
            const topHourEl = document.getElementById("rate-limit-hour");
            const setHourEl = document.getElementById("settings-rate-limit-hour");
            if (topHourEl) topHourEl.textContent = rlHour;
            if (setHourEl) setHourEl.textContent = rlHour;
        }
        if (payload.rate_limit_day !== undefined) {
            const rlDay = String(payload.rate_limit_day || "?");
            const topDayEl = document.getElementById("rate-limit-day");
            const setDayEl = document.getElementById("settings-rate-limit-day");
            if (topDayEl) topDayEl.textContent = rlDay;
            if (setDayEl) setDayEl.textContent = rlDay;
        }

        updateApiBudgetEstimate();
    }

    /* --- Persistent Toast Notifications (Errors never auto-close; always have close X) --- */
    function showToast(message, kind, errorId) {
        if (!message) return;
        const container = document.getElementById("toast-container");
        if (!container) return;

        if (errorId) {
            const existing = container.querySelector('[data-error-id="' + String(errorId) + '"]');
            if (existing) return;
        }

        const toast = document.createElement("div");
        toast.className = "toast-item" + (kind === "success" ? " toast-success" : "");
        if (errorId) {
            toast.dataset.errorId = String(errorId);
        }

        const body = document.createElement("div");
        const prefix = document.createElement("strong");
        prefix.textContent = kind === "success" ? "Saved: " : "Error: ";
        body.appendChild(prefix);
        body.appendChild(document.createTextNode(message));

        const closeBtn = document.createElement("button");
        closeBtn.type = "button";
        closeBtn.className = "toast-close";
        closeBtn.setAttribute("aria-label", "Close notification");
        closeBtn.textContent = "×";
        closeBtn.addEventListener("click", function () {
            if (errorId) {
                try {
                    sessionStorage.setItem(DISMISSED_ERROR_KEY, String(errorId));
                } catch (err) {
                    console.warn("Could not persist dismissed error state:", err);
                }
            }
            toast.remove();
        });

        toast.appendChild(body);
        toast.appendChild(closeBtn);
        container.appendChild(toast);

        if (kind === "success") {
            setTimeout(function () {
                if (toast.parentNode) toast.remove();
            }, 4000);
        }
    }

    function checkServerError(lastError) {
        if (!lastError || !lastError.message) return;
        const errId = lastError.id || lastError.message;
        try {
            if (sessionStorage.getItem(DISMISSED_ERROR_KEY) === String(errId)) {
                return;
            }
        } catch (err) {
            console.warn("sessionStorage read warning:", err);
        }
        showToast(lastError.message, "error", errId);
    }

    /* --- Sidebar & Navigation --- */
    function switchView(targetView) {
        document.querySelectorAll(".view-section").forEach(function (sec) {
            sec.classList.toggle("active", sec.id === "view-" + targetView);
        });
        document.querySelectorAll(".nav-btn").forEach(function (btn) {
            btn.classList.toggle("active", btn.dataset.view === targetView);
        });

        closeMobileSidebar();

        if (logsTimer) {
            clearInterval(logsTimer);
            logsTimer = null;
        }
        if (targetView === "logs") {
            fetchLogs(lastLogText === null);
            logsTimer = setInterval(function () { fetchLogs(false); }, 3000);
        } else if (targetView === "raw") {
            fetchRawApi(false);
        }
    }

    function closeMobileSidebar() {
        const sidebar = document.getElementById("sidebar");
        const backdrop = document.getElementById("sidebar-backdrop");
        if (sidebar) sidebar.classList.remove("mobile-open");
        if (backdrop) backdrop.classList.remove("open");
    }

    function setupNavigation() {
        const sidebar = document.getElementById("sidebar");
        const backdrop = document.getElementById("sidebar-backdrop");
        const desktopToggle = document.getElementById("sidebar-collapse-btn");
        const mobileToggle = document.getElementById("mobile-menu-btn");

        if (desktopToggle && sidebar) {
            desktopToggle.addEventListener("click", function () {
                sidebar.classList.toggle("collapsed");
            });
        }

        if (mobileToggle && sidebar && backdrop) {
            mobileToggle.addEventListener("click", function () {
                const isOpen = sidebar.classList.toggle("mobile-open");
                backdrop.classList.toggle("open", isOpen);
            });
            backdrop.addEventListener("click", closeMobileSidebar);
        }

        document.querySelectorAll(".nav-btn").forEach(function (btn) {
            btn.addEventListener("click", function () {
                switchView(btn.dataset.view);
            });
        });
    }

    /* --- Sensor Grid & Raw Modal --- */
    function openSensorModal(sensor) {
        const viewer = document.getElementById("sensor-raw-viewer");
        const overlay = document.getElementById("sensor-modal");
        if (!viewer || !overlay) return;
        viewer.textContent = JSON.stringify(sensor.raw || sensor, null, 2);
        overlay.classList.add("open");
    }

    function renderSensors(sensors) {
        sensorCache = Array.isArray(sensors) ? sensors : [];
        const grid = document.getElementById("sensor-grid");
        if (!grid) return;

        grid.replaceChildren();
        sensorCache.forEach(function (sensor) {
            const raw = sensor.raw || {};
            const lowBattery = Boolean(sensor.low_battery !== undefined ? sensor.low_battery : raw.LowBattery);

            const card = document.createElement("div");
            card.className = "panel sensor-card " + (lowBattery ? "panel-low-battery" : "panel-accent-warn");

            const inspectBtn = document.createElement("button");
            inspectBtn.type = "button";
            inspectBtn.className = "btn btn-outline sensor-raw-btn";
            inspectBtn.title = "View device raw data";
            inspectBtn.textContent = "!";
            inspectBtn.addEventListener("click", function () {
                openSensorModal(sensor);
            });
            card.appendChild(inspectBtn);

            const title = document.createElement("div");
            title.className = "sensor-name";
            title.textContent = (sensor.name || "Unknown") + " ";
            const batSpan = document.createElement("span");
            batSpan.title = lowBattery ? "Low Battery" : "Battery OK";
            batSpan.textContent = lowBattery ? "🔴🔋" : "🟢🔋";
            title.appendChild(batSpan);
            card.appendChild(title);

            const metrics = document.createElement("div");
            metrics.className = "sensor-metrics";

            if (sensor.temperature !== undefined && sensor.temperature !== null) {
                const tempWrap = document.createElement("div");
                const tempVal = document.createElement("span");
                tempVal.className = "metric-value";
                tempVal.textContent = String(sensor.temperature) + "°C";
                const tempLbl = document.createElement("span");
                tempLbl.className = "metric-label";
                tempLbl.textContent = "Temp";
                tempWrap.appendChild(tempVal);
                tempWrap.appendChild(tempLbl);
                metrics.appendChild(tempWrap);
            }

            if (sensor.humidity !== undefined && sensor.humidity !== null) {
                const humWrap = document.createElement("div");
                const humVal = document.createElement("span");
                humVal.className = "metric-value metric-hum";
                humVal.textContent = String(sensor.humidity) + "%";
                const humLbl = document.createElement("span");
                humLbl.className = "metric-label";
                humLbl.textContent = "Humidity";
                humWrap.appendChild(humVal);
                humWrap.appendChild(humLbl);
                metrics.appendChild(humWrap);
            }

            card.appendChild(metrics);
            grid.appendChild(card);
        });
    }

    /* --- Live Status Polling (Updates DOM in place; NEVER reloads page over user inputs) --- */
    function badgeClassForState(state) {
        if (state === "CONNECTED") return "badge badge-success";
        if (state === "WAITING_2FA" || state === "RATE_LIMITED" || state === "STARTING") return "badge badge-warning";
        return "badge badge-danger";
    }

    function applyStatusPayload(payload) {
        if (!payload || !payload.state) return;

        const stateBadge = document.getElementById("state-badge");
        if (stateBadge) {
            stateBadge.textContent = payload.state;
            stateBadge.className = badgeClassForState(payload.state);
        }

        const mqttBadge = document.getElementById("mqtt-badge");
        if (mqttBadge) {
            mqttBadge.textContent = payload.mqtt_connected ? "MQTT Online" : "MQTT Disconnected";
            mqttBadge.className = payload.mqtt_connected ? "badge badge-success" : "badge badge-neutral";
        }

        syncRateLimitDisplay(payload);

        const banner2fa = document.getElementById("banner-2fa");
        if (banner2fa) banner2fa.classList.toggle("hidden", payload.state !== "WAITING_2FA");

        const bannerConfig = document.getElementById("banner-config");
        if (bannerConfig) bannerConfig.classList.toggle("hidden", payload.state !== "CONFIG_REQUIRED");

        const bannerError = document.getElementById("banner-error");
        if (bannerError) bannerError.classList.toggle("hidden", payload.state !== "ERROR");

        const bannerDisconnected = document.getElementById("banner-disconnected");
        if (bannerDisconnected) bannerDisconnected.classList.toggle("hidden", payload.state === "CONNECTED");

        const disconnectedStateText = document.getElementById("disconnected-state-label");
        if (disconnectedStateText) disconnectedStateText.textContent = payload.state;

        const resetWaitForm = document.getElementById("reset-wait-form");
        if (resetWaitForm) resetWaitForm.classList.toggle("hidden", payload.state !== "RATE_LIMITED");

        const alarmCard = document.getElementById("alarm-card");
        const alarmStatusEl = document.getElementById("alarm-status-text");
        if (alarmStatusEl && payload.alarm_status) {
            alarmStatusEl.textContent = payload.alarm_status;
        }
        if (alarmCard) {
            alarmCard.className = "panel " + (payload.alarm_status === "armed" ? "panel-accent-err" : "panel-accent-ok");
        }

        const changedByEl = document.getElementById("alarm-changed-by");
        if (changedByEl) {
            const actorText = formatChangedBy(payload.changed_by, payload.changed_channel, payload.changed_time);
            changedByEl.textContent = actorText;
            changedByEl.classList.toggle("hidden", !actorText);
        }

        const lastUpdateEl = document.getElementById("last-update-time");
        if (lastUpdateEl) lastUpdateEl.textContent = formatTime(payload.last_update);

        const lastSensorEl = document.getElementById("last-sensor-time");
        if (lastSensorEl) lastSensorEl.textContent = formatTime(payload.last_sensor_update);

        document.querySelectorAll(".next-retry-time").forEach(function (el) {
            el.textContent = formatTime(payload.next_retry);
        });

        if (Array.isArray(payload.sensors)) {
            renderSensors(payload.sensors);
        }

        checkServerError(payload.last_error);
    }

    async function pollStatus() {
        try {
            const res = await fetch("/api/status?t=" + Date.now(), {
                headers: { "Accept": "application/json" }
            });
            if (!res.ok) return;
            const data = await res.json();
            applyStatusPayload(data);
        } catch (err) {
            console.warn("Status poll failed:", err);
        }
    }

    /* --- Logs & Raw API Viewers --- */
    async function fetchLogs(forceScrollBottom) {
        const viewer = document.getElementById("log-viewer");
        if (!viewer) return;
        const forceBottom = forceScrollBottom === true;
        try {
            const res = await fetch("/api/logs?t=" + Date.now(), {
                headers: { "Accept": "application/json" }
            });
            if (!res.ok) {
                showToast("Failed to fetch logs (HTTP " + res.status + ").", "error");
                return;
            }
            const data = await res.json();
            if (Array.isArray(data.logs)) {
                const nextText = data.logs.length ? data.logs.join("\n") : "No logs recorded yet.";
                const isInitialLoad = lastLogText === null;
                if (nextText === lastLogText) {
                    if (forceBottom) {
                        viewer.scrollTop = viewer.scrollHeight;
                    }
                    return;
                }

                const prevScrollTop = viewer.scrollTop;
                const wasNearBottom = (viewer.scrollHeight - viewer.scrollTop - viewer.clientHeight) <= 24;

                lastLogText = nextText;
                viewer.textContent = nextText;

                if (forceBottom || isInitialLoad || wasNearBottom) {
                    viewer.scrollTop = viewer.scrollHeight;
                } else {
                    viewer.scrollTop = prevScrollTop;
                }
            }
        } catch (err) {
            showToast("Could not load logs: " + err.message, "error");
        }
    }

    async function fetchRawApi(live) {
        const viewer = document.getElementById("raw-api-viewer");
        if (!viewer) return;
        try {
            const url = "/api/debug_raw?live=" + (live ? "true" : "false") + "&t=" + Date.now();
            const res = await fetch(url, { headers: { "Accept": "application/json" } });
            const data = await res.json();
            if (!res.ok || data.error) {
                showToast(data.error || ("Failed to fetch raw API data (HTTP " + res.status + ")."), "error");
                return;
            }
            viewer.textContent = JSON.stringify(data, null, 2);
            if (live) {
                showToast("Fetched live API response.", "success");
                pollStatus();
            }
        } catch (err) {
            showToast("Raw API fetch error: " + err.message, "error");
        }
    }

    /* --- AJAX Form Enhancement --- */
    function updateSecretIndicators(cfg) {
        if (!cfg) return;
        const mappings = [
            { flag: "has_password", badgeId: "saved-sector-pwd", inputId: "input-sector-pwd", requiredWhenUnset: true },
            { flag: "has_mqtt_password", badgeId: "saved-mqtt-pwd", inputId: "input-mqtt-pwd", requiredWhenUnset: false },
            { flag: "has_panel_code", badgeId: "saved-panel-code", inputId: "input-panel-code", requiredWhenUnset: false }
        ];
        mappings.forEach(function (item) {
            const isSet = Boolean(cfg[item.flag]);
            const badge = document.getElementById(item.badgeId);
            const input = document.getElementById(item.inputId);
            if (badge) badge.classList.toggle("hidden", !isSet);
            if (input) {
                input.value = "";
                input.placeholder = isSet ? "•••••••• (saved — leave blank to keep)" : "";
                if (item.requiredWhenUnset) {
                    input.required = !isSet;
                }
            }
        });
    }

    function bindAjaxForms() {
        document.querySelectorAll("form[data-ajax='true']").forEach(function (form) {
            form.addEventListener("submit", async function (ev) {
                ev.preventDefault();
                const submitter = ev.submitter;
                const formData = new FormData(form);
                if (submitter && submitter.name) {
                    formData.set(submitter.name, submitter.value);
                }

                if (submitter) submitter.disabled = true;
                try {
                    const res = await fetch(form.action, {
                        method: "POST",
                        headers: {
                            "Accept": "application/json",
                            "X-Requested-With": "fetch"
                        },
                        body: formData
                    });
                    const payload = await res.json();
                    if (!res.ok || !payload.ok) {
                        showToast(payload.error || "Request failed.", "error");
                    } else {
                        if (payload.message) {
                            showToast(payload.message, "success");
                        }
                        if (payload.config) {
                            updateSecretIndicators(payload.config);
                        }
                        if (payload.rate_limit_hour !== undefined) {
                            syncRateLimitDisplay(payload);
                        }
                        const codeInput = form.querySelector("input[name='code']");
                        if (codeInput) codeInput.value = "";
                    }
                    await pollStatus();
                } catch (err) {
                    showToast("Network error submitting action: " + err.message, "error");
                } finally {
                    if (submitter) submitter.disabled = false;
                }
            });
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        setupNavigation();
        bindAjaxForms();
        renderSensors(sensorCache);

        const lastUpdateEl = document.getElementById("last-update-time");
        if (lastUpdateEl && lastUpdateEl.dataset.ts) {
            lastUpdateEl.textContent = formatTime(lastUpdateEl.dataset.ts);
        }
        const lastSensorEl = document.getElementById("last-sensor-time");
        if (lastSensorEl && lastSensorEl.dataset.ts) {
            lastSensorEl.textContent = formatTime(lastSensorEl.dataset.ts);
        }
        document.querySelectorAll(".next-retry-time").forEach(function (el) {
            el.textContent = formatTime(el.dataset.ts);
        });

        const alarmIntervalInput = document.getElementById("input-poll-interval");
        const sensorIntervalInput = document.getElementById("input-sensor-interval");
        if (alarmIntervalInput && sensorIntervalInput) {
            alarmIntervalInput.addEventListener("input", updateApiBudgetEstimate);
            sensorIntervalInput.addEventListener("input", updateApiBudgetEstimate);
            updateApiBudgetEstimate();
        }

        const refreshLogsBtn = document.getElementById("refresh-logs-btn");
        if (refreshLogsBtn) {
            refreshLogsBtn.addEventListener("click", function () { return fetchLogs(false); });
        }

        const refreshRawCachedBtn = document.getElementById("refresh-raw-cached-btn");
        if (refreshRawCachedBtn) {
            refreshRawCachedBtn.addEventListener("click", function () { fetchRawApi(false); });
        }

        const fetchRawLiveBtn = document.getElementById("fetch-raw-live-btn");
        if (fetchRawLiveBtn) {
            fetchRawLiveBtn.addEventListener("click", function () { fetchRawApi(true); });
        }

        const goSettingsBtn = document.getElementById("goto-settings-btn");
        if (goSettingsBtn) {
            goSettingsBtn.addEventListener("click", function () { switchView("settings"); });
        }

        const closeModalBtn = document.getElementById("close-sensor-modal");
        const modalOverlay = document.getElementById("sensor-modal");
        if (closeModalBtn && modalOverlay) {
            closeModalBtn.addEventListener("click", function () {
                modalOverlay.classList.remove("open");
            });
            modalOverlay.addEventListener("click", function (ev) {
                if (ev.target === modalOverlay) modalOverlay.classList.remove("open");
            });
        }

        if (window.__INITIAL_ERROR__) {
            checkServerError(window.__INITIAL_ERROR__);
        }

        setInterval(pollStatus, 3000);
    });
})();
