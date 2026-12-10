document.addEventListener("DOMContentLoaded", () => {
  // DOM Elements
  const recordBtn = document.getElementById("record-btn");
  const recordLabel = document.getElementById("record-label");
  const langButtons = document.querySelectorAll(".lang-btn");
  const transcriptBox = document.getElementById("transcript-box");
  const clarificationBanner = document.getElementById("clarification-banner");
  const clearTranscriptBtn = document.getElementById("clear-transcript-btn");
  const reminderForm = document.getElementById("reminder-form");
  const reminderTitle = document.getElementById("reminder-title");
  const reminderCategory = document.getElementById("reminder-category");
  const reminderDate = document.getElementById("reminder-date");
  const reminderTime = document.getElementById("reminder-time");
  const reminderRepeat = document.getElementById("reminder-repeat");
  const reminderAlert = document.getElementById("reminder-alert");
  const remindersList = document.getElementById("reminders-list");
  const remindersCount = document.getElementById("reminders-count");

  // State
  let selectedLang = "en";
  let isRecording = false;
  let socket = null;
  let mediaStream = null;
  let mediaRecorder = null;
  let sessionTranscript = "";
  let finalFallbackTimer = null;
  let manualParseTimer = null;
  let manualParseAbortController = null;

  // Language Selector
  langButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      if (isRecording) return;
      langButtons.forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      selectedLang = btn.dataset.lang || "en";
    });
  });

  function updateTranscriptView(text, isInterim = false) {
    const clean = (text || "").trim();
    if (!clean) {
      transcriptBox.textContent = "";
      return;
    }
    if (isInterim) {
      transcriptBox.innerHTML = `<span class="transcript-interim">${escapeHtml(clean)}</span>`;
    } else {
      transcriptBox.textContent = clean;
    }
  }

  function showClarification(question) {
    if (question && question.trim()) {
      clarificationBanner.textContent = question.trim();
      clarificationBanner.hidden = false;
    } else {
      clarificationBanner.textContent = "";
      clarificationBanner.hidden = true;
    }
  }

  async function parseManualTranscript(text) {
    const clean = (text || "").trim();
    if (!clean || clean.split(/\s+/).length < 2) return;

    if (manualParseAbortController) {
      manualParseAbortController.abort();
    }
    manualParseAbortController = new AbortController();

    try {
      const res = await fetch("/api/parse", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ transcript: clean, lang: selectedLang }),
        signal: manualParseAbortController.signal,
      });
      if (res.ok) {
        const parsed = await res.json();
        if (parsed.action === "ignore") {
          showClarification("");
          return;
        }
        if (parsed.intent && parsed.intent.needs_clarification) {
          showClarification(parsed.intent.clarification_question);
        } else {
          showClarification("");
        }
        if (parsed.title || parsed.date) {
          populateReminderCard(parsed);
        }
      }
    } catch (err) {
      if (err.name !== "AbortError") {
        console.error("Manual transcript parse error:", err);
      }
    }
  }

  // Handle direct manual typing into contenteditable transcript box (700ms debounce)
  transcriptBox.addEventListener("input", () => {
    sessionTranscript = transcriptBox.innerText;
    if (manualParseTimer) clearTimeout(manualParseTimer);
    manualParseTimer = setTimeout(() => {
      parseManualTranscript(sessionTranscript);
    }, 700);
  });

  // Trigger immediate parse on Enter (without Shift)
  transcriptBox.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (manualParseTimer) clearTimeout(manualParseTimer);
      parseManualTranscript(transcriptBox.innerText);
    }
  });

  // Set default form values
  function resetFormDefaults() {
    const today = new Date().toISOString().split("T")[0];
    reminderDate.value = today;
    reminderTime.value = "09:00";
    reminderCategory.value = "General";
    reminderRepeat.value = "None";
    reminderAlert.value = "Morning of event";
    reminderTitle.value = "";
  }
  resetFormDefaults();

  // Load existing reminders
  loadReminders();

  // Record / Stop Button Toggle
  recordBtn.addEventListener("click", () => {
    if (isRecording) {
      stopRecording();
    } else {
      startRecording();
    }
  });

  // Clear transcript
  clearTranscriptBtn.addEventListener("click", () => {
    sessionTranscript = "";
    updateTranscriptView("");
    showClarification("");
  });

  // Start Audio Recording & WebSocket using MediaRecorder (250ms timeslices)
  async function startRecording() {
    try {
      resetFormDefaults();
      showClarification("");
      mediaStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });

      const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
      const wsUrl = `${protocol}//${window.location.host}/ws/voice?lang=${encodeURIComponent(selectedLang)}`;
      socket = new WebSocket(wsUrl);
      socket.binaryType = "arraybuffer";

      socket.onopen = () => {
        mediaRecorder = new MediaRecorder(mediaStream);
        mediaRecorder.ondataavailable = async (event) => {
          if (event.data && event.data.size > 0 && socket && socket.readyState === WebSocket.OPEN) {
            const buffer = await event.data.arrayBuffer();
            socket.send(buffer);
          }
        };
        mediaRecorder.start(250);
        isRecording = true;
        recordBtn.classList.add("recording");
        recordLabel.textContent = "Stop Recording";
      };

      socket.onmessage = (event) => {
        console.log("[WS RECV]", event.data);
        try {
          const msg = JSON.parse(event.data);
          if (msg.type === "interim") {
            updateTranscriptView(msg.text, !msg.is_final);
            if (msg.is_final) {
              reminderTitle.placeholder = "Extracting reminder details...";
              reminderForm.style.opacity = "0.7";
            }
          } else if (msg.type === "final") {
            reminderTitle.placeholder = "e.g., Sarah's Birthday";
            reminderForm.style.opacity = "1";
            console.log("[WS Final]", msg);
            sessionTranscript = msg.transcript || "";
            updateTranscriptView(sessionTranscript, false);

            if (msg.intent) {
              if (msg.intent.needs_clarification) {
                showClarification(msg.intent.clarification_question);
              } else {
                showClarification("");
              }

              if (msg.title) {
                populateReminderCard({
                  title: msg.title,
                  category: msg.category,
                  date: msg.date,
                  time: msg.time,
                  repeat: msg.repeat,
                });
              } else if (msg.intent.action === "create" || msg.intent.action === "update") {
                if (msg.record) {
                  populateReminderCard(msg.record);
                } else {
                  populateFromIntent(msg.intent);
                }
              }
            }

            if (Array.isArray(msg.reminders)) {
              renderReminders(msg.reminders);
            }
            if (!isRecording && socket && socket.readyState === WebSocket.OPEN) {
              socket.close();
            }
          } else if (msg.type === "ignored") {
            reminderTitle.placeholder = "e.g., Sarah's Birthday";
            reminderForm.style.opacity = "1";
            showClarification("");
            if (!sessionTranscript || transcriptBox.textContent.trim() === "Listening...") {
              updateTranscriptView("");
            }
            if (!isRecording && socket && socket.readyState === WebSocket.OPEN) {
              socket.close();
            }
          } else if (msg.type === "error") {
            reminderTitle.placeholder = "e.g., Sarah's Birthday";
            reminderForm.style.opacity = "1";
            showClarification(msg.message || "An error occurred.");
            if (!isRecording && socket && socket.readyState === WebSocket.OPEN) {
              socket.close();
            }
          }
        } catch (e) {
          console.error("Error handling message:", e);
        }
      };

      socket.onerror = (err) => {
        console.error("WebSocket error:", err);
        stopRecording();
      };

      socket.onclose = () => {
        if (isRecording) {
          stopRecording();
        }
      };
    } catch (err) {
      console.error("Microphone access error:", err);
      alert("Unable to access microphone. Please grant audio permissions.");
    }
  }

  function stopRecording() {
    if (!isRecording) return;
    isRecording = false;
    recordBtn.classList.remove("recording");
    recordLabel.textContent = "Record Reminder";

    const sendStopControl = () => {
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "stop" }));
      }
    };

    if (mediaRecorder && mediaRecorder.state !== "inactive") {
      mediaRecorder.onstop = () => {
        sendStopControl();
        if (mediaStream) {
          mediaStream.getTracks().forEach((track) => track.stop());
          mediaStream = null;
        }
      };
      mediaRecorder.stop();
      mediaRecorder = null;
    } else {
      sendStopControl();
      if (mediaStream) {
        mediaStream.getTracks().forEach((track) => track.stop());
        mediaStream = null;
      }
    }
  }

  function normalizeRepeatValue(val) {
    if (!val) return "None";
    const upper = String(val).trim().toUpperCase();
    if (upper.includes("DAILY")) return "Daily";
    if (upper.includes("WEEKLY")) return "Weekly";
    if (upper.includes("MONTHLY")) return "Monthly";
    if (upper.includes("YEARLY")) return "Yearly";
    return "None";
  }

  function populateReminderCard(data) {
    if (!data || typeof data !== "object") return;
    if (data.title) reminderTitle.value = data.title;
    const validCategories = Array.from(reminderCategory.options).map((o) => o.value);
    reminderCategory.value = validCategories.includes(data.category) ? data.category : "General";
    if (data.date) reminderDate.value = data.date;
    if (data.time) reminderTime.value = data.time;
    const normalizedRepeat = normalizeRepeatValue(data.repeat);
    const validRepeats = Array.from(reminderRepeat.options).map((o) => o.value);
    reminderRepeat.value = validRepeats.includes(normalizedRepeat) ? normalizedRepeat : "None";
    if (data.advance_alert) reminderAlert.value = data.advance_alert;
  }

  function mapRruleToRepeat(rrule) {
    if (!rrule) return "None";
    const upper = rrule.toUpperCase();
    if (upper.includes("FREQ=YEARLY")) return "Yearly";
    if (upper.includes("FREQ=MONTHLY")) return "Monthly";
    if (upper.includes("FREQ=WEEKLY")) return "Weekly";
    if (upper.includes("FREQ=DAILY")) return "Daily";
    return "None";
  }

  function populateFromIntent(intent) {
    if (intent.title) reminderTitle.value = intent.title;
    const validCategories = Array.from(reminderCategory.options).map((o) => o.value);
    reminderCategory.value = validCategories.includes(intent.category) ? intent.category : "General";
    if (intent.due_datetime_ist) {
      const parts = intent.due_datetime_ist.split("T");
      if (parts.length === 2) {
        reminderDate.value = parts[0];
        reminderTime.value = parts[1].slice(0, 5);
      }
    }
    const repeatVal = mapRruleToRepeat(intent.recurrence_rrule);
    const validRepeats = Array.from(reminderRepeat.options).map((o) => o.value);
    reminderRepeat.value = validRepeats.includes(repeatVal) ? repeatVal : "None";

    if (intent.wish_text) {
      const customMsgEl = document.getElementById("reminder-custom-message");
      if (customMsgEl) customMsgEl.value = intent.wish_text;
    }
  }

  function formatApiError(data, fallback = "Request failed.") {
    if (!data) return fallback;
    const detail = data.detail;
    if (Array.isArray(detail)) {
      return detail
        .map((item) => {
          if (typeof item === "string") return item;
          const field = Array.isArray(item.loc) ? item.loc[item.loc.length - 1] : "field";
          return `${field}: ${item.msg || "invalid value"}`;
        })
        .join("; ");
    }
    if (typeof detail === "object" && detail !== null) {
      return detail.message || detail.msg || JSON.stringify(detail);
    }
    return detail ? String(detail) : fallback;
  }

  function showBirthdayCallStatus(message, isError = false) {
    const statusEl = document.getElementById("bday-call-status");
    if (!statusEl) return;
    if (!message) {
      statusEl.style.display = "none";
      statusEl.textContent = "";
      statusEl.className = "bday-call-status";
      return;
    }
    statusEl.style.display = "block";
    statusEl.textContent = message;
    statusEl.className = isError ? "bday-call-status error" : "bday-call-status success";
  }

  const isBdayCallToggle = document.getElementById("is-birthday-call");
  const bdayFieldsContainer = document.getElementById("birthday-call-fields");
  const testCallBtnEl = document.getElementById("test-call-btn");
  const trialModeNoteEl = document.getElementById("trial-mode-note");

  let pipecatAvailable = false;
  let publicBaseUrlConfigured = false;

  (async function checkTrialMode() {
    try {
      const res = await fetch("/api/config");
      if (res.ok) {
        const cfg = await res.json();
        pipecatAvailable = Boolean(cfg.pipecat_available);
        publicBaseUrlConfigured = Boolean(cfg.public_base_url_configured);
        const senderEl = document.getElementById("reminder-sender-name");
        if (senderEl && cfg.default_sender_name && !senderEl.value) senderEl.value = cfg.default_sender_name;
        const emailWrap = document.getElementById("notify-email-wrap");
        const tgWrap = document.getElementById("notify-telegram-wrap");
        if (emailWrap && cfg.email_configured) emailWrap.style.display = "inline-flex";
        if (tgWrap && cfg.telegram_configured) tgWrap.style.display = "inline-flex";
      }
    } catch (_) {
      // Ignore config fetch failure
    }
  })();
  if (isBdayCallToggle) {
    isBdayCallToggle.addEventListener("change", () => {
      const checked = isBdayCallToggle.checked;
      if (bdayFieldsContainer) bdayFieldsContainer.style.display = checked ? "block" : "none";
      if (testCallBtnEl) testCallBtnEl.style.display = checked ? "inline-flex" : "none";
      if (!checked) showBirthdayCallStatus("");
    });
  }

  if (testCallBtnEl) {
    testCallBtnEl.addEventListener("click", async () => {
      showBirthdayCallStatus("");
      const payload = {
        recipient_name: (document.getElementById("bday-recipient-name")?.value || "").trim() || "Friend",
        recipient_phone: (document.getElementById("bday-recipient-phone")?.value || "").trim(),
        sender_name: (document.getElementById("bday-sender-name")?.value || "").trim() || "a friend",
        custom_message: (document.getElementById("bday-custom-message")?.value || "").trim() || null,
        event_title: reminderTitle.value.trim() || null,
        call_consent: Boolean(document.getElementById("bday-call-consent")?.checked),
      };
      try {
        const res = await fetch("/api/birthday-calls/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const data = await res.json();
        if (!res.ok) {
          showBirthdayCallStatus(formatApiError(data, "Failed to place test call."), true);
        } else {
          showBirthdayCallStatus(data.message || "Test call initiated.", false);
        }
      } catch (err) {
        showBirthdayCallStatus("Network error while placing test call.", true);
      }
    });
  }

  // Save Reminder Form Submit
  reminderForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    showBirthdayCallStatus("");
    const isBdayCall = Boolean(document.getElementById("is-birthday-call")?.checked);
    const recipientNameVal = (document.getElementById("bday-recipient-name")?.value || "").trim();
    let titleVal = reminderTitle.value.trim();
    if (!titleVal && isBdayCall) {
      titleVal = `Birthday Call for ${recipientNameVal || "Friend"}`;
    }
    const payload = {
      title: titleVal,
      category: reminderCategory.value,
      date: reminderDate.value,
      time: reminderTime.value,
      repeat: reminderRepeat.value,
      advance_alert: reminderAlert.value,
      phone_number: (document.getElementById("reminder-phone")?.value || "").trim() || null,
      call_type: document.getElementById("reminder-call-type")?.value || "voice_text_to_speech",
      custom_message: (document.getElementById("reminder-custom-message")?.value || "").trim() || null,
      sender_name: (document.getElementById("reminder-sender-name")?.value || "").trim() || "Sree",
      notify_email: Boolean(document.getElementById("notify-email-cb")?.checked),
      notify_telegram: Boolean(document.getElementById("notify-telegram-cb")?.checked),
      is_birthday_call: isBdayCall,
      recipient_name: isBdayCall ? recipientNameVal || null : null,
      recipient_phone: isBdayCall ? (document.getElementById("bday-recipient-phone")?.value || "").trim() || null : null,
      sender_name: isBdayCall ? (document.getElementById("bday-sender-name")?.value || "").trim() || null : null,
      custom_message: isBdayCall ? (document.getElementById("bday-custom-message")?.value || "").trim() || null : null,
      call_consent: isBdayCall ? Boolean(document.getElementById("bday-call-consent")?.checked) : false,
    };

    try {
      const res = await fetch("/api/reminders", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      const data = await res.json();
      if (res.ok) {
        if (data.call_status && data.call_status.status === "failed") {
          showBirthdayCallStatus(data.call_status.message, true);
        } else if (data.call_status && data.call_status.message) {
          showBirthdayCallStatus(data.call_status.message, false);
        }
        resetFormDefaults();
        if (isBdayCallToggle) {
          isBdayCallToggle.checked = false;
          if (bdayFieldsContainer) bdayFieldsContainer.style.display = "none";
          if (testCallBtnEl) testCallBtnEl.style.display = "none";
        }
        sessionTranscript = "";
        updateTranscriptView("");
        showClarification("");
        await loadReminders();
      } else {
        showBirthdayCallStatus(formatApiError(data, "Failed to save reminder."), true);
      }
    } catch (err) {
      console.error("Failed to save reminder:", err);
      showBirthdayCallStatus("Network error while saving reminder.", true);
    }
  });

  const searchInputEl = document.getElementById("reminder-search");
  const filterCatEl = document.getElementById("reminder-filter-category");
  if (searchInputEl) searchInputEl.addEventListener("input", () => loadReminders());
  if (filterCatEl) filterCatEl.addEventListener("change", () => loadReminders());

  // Load Reminders from SQLite API
  async function loadReminders() {
    try {
      const res = await fetch("/api/reminders");
      if (res.ok) {
        const reminders = await res.json();
        renderReminders(reminders);
      }
    } catch (err) {
      console.error("Failed to load reminders:", err);
    }
  }

  function renderReminders(reminders) {
    remindersList.innerHTML = "";
    const count = reminders.length;
    remindersCount.textContent = `${count} ${count === 1 ? "reminder" : "reminders"}`;

    if (count === 0) {
      remindersList.innerHTML = `<div class="empty-state">No saved reminders yet.</div>`;
      return;
    }

    reminders.forEach((r) => {
      const item = document.createElement("div");
      item.className = "reminder-item";

      const repeatText = r.repeat && r.repeat !== "None" ? `Repeat: ${r.repeat}` : "";
      const alertText = r.advance_alert && r.advance_alert !== "None" ? `Alert: ${r.advance_alert}` : "";

      let phoneCallText = null;
      if (r.call_status) {
        if (r.call_status === "failed") {
          phoneCallText = `Phone call: Failed (${escapeHtml(r.error_message || "Unknown error")})`;
        } else if (r.call_status === "initiated" || r.call_status === "completed") {
          phoneCallText = "Phone call: Called";
        } else {
          phoneCallText = `Phone call: ${escapeHtml(r.call_status)}`;
        }
      }
      const wishStatusText = r.wish_played ? "Wish: Played" : "Wish: Not played yet";
      const targetLabel = r.phone_number ? escapeHtml(r.phone_number) : "My Number";
      const statusLabel = r.call_status ? escapeHtml(r.call_status.charAt(0).toUpperCase() + r.call_status.slice(1)) : "Scheduled";
      const metaItems = [
        escapeHtml(r.category),
        formatDisplayDate(r.date),
        formatDisplayTime(r.time),
        `Target: ${targetLabel}`,
        `Status: ${statusLabel}${r.call_status === "failed" && r.error_message ? ` (${escapeHtml(r.error_message)})` : ""}`,
        repeatText,
        alertText,
        wishStatusText,
      ].filter(Boolean);

      const pipecatBtnHtml = pipecatAvailable
        ? `<button class="play-ai-wish-btn secondary-button" data-id="${r.id}" type="button">AI wish (Pipecat)</button>`
        : "";

      let wishText = (r.custom_message || "").trim() || (r.generated_wish || "").trim() || buildDefaultWishText(r.title, r.category, r.sender_name);
      wishText = ensureSenderAttribution(wishText, r.category, r.title, r.sender_name);
      item.innerHTML = `
        <div class="reminder-content">
          <div class="reminder-item-title">${escapeHtml(r.title)}</div>
          <div class="reminder-meta-row">
            ${metaItems.join('<span class="meta-dot">&bull;</span>')}
          </div>
          <div class="trial-mode-note" style="margin-top: 4px;">
            Wish that will be spoken: ${escapeHtml(wishText)}
            <a href="#" class="regen-wish-link" data-id="${r.id}" style="margin-left: 6px; color: #2563eb; text-decoration: underline;">Regenerate</a>
          </div>
        </div>
        <div class="reminder-actions">
          <button class="call-now-btn secondary-button" data-id="${r.id}" type="button">Call Now</button>
          <button class="delete-btn" data-id="${r.id}" type="button">Delete</button>
        </div>
      `;

      item.querySelector(".call-now-btn")?.addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        btn.textContent = "Calling...";
        try {
          await fetch(`/api/reminders/${r.id}/call-now`, { method: "POST" });
          await loadReminders();
        } finally {
          btn.disabled = false;
          btn.textContent = "Call Now";
        }
      });

      item.querySelector(".regen-wish-link")?.addEventListener("click", async (e) => {
        e.preventDefault();
        const voices = await getVoicesAsync();
        const hasTa = voices.some((v) => v.lang.toLowerCase() === "ta-in");
        const override = document.getElementById("wish-lang-override")?.value || "auto";
        let langPrompt = hasTa ? "Tamil in Tamil script" : "English with a warm Indian tone";
        if (override === "ta-IN") langPrompt = "Tamil in Tamil script";
        else if (override === "hi-IN") langPrompt = "Hindi in Devanagari script";
        else if (override === "en-IN") langPrompt = "English with a warm Indian tone";

        await fetch("/api/generate-wish", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            reminder_id: r.id,
            title: r.title,
            category: r.category,
            date: r.date,
            time: r.time,
            repeat: r.repeat,
            language: langPrompt,
          }),
        });
        await loadReminders();
      });

      item.querySelector(".delete-btn").addEventListener("click", async () => {
        await deleteReminder(r.id);
      });

      remindersList.appendChild(item);
    });
  }

  let hasUserInteracted = false;
  document.addEventListener("click", () => {
    hasUserInteracted = true;
  }, { once: true });

  const wishRateEl = document.getElementById("wish-rate");
  const wishRateValEl = document.getElementById("wish-rate-val");
  const wishPitchEl = document.getElementById("wish-pitch");
  const wishPitchValEl = document.getElementById("wish-pitch-val");
  const wishLangEl = document.getElementById("wish-lang");
  const wishVoiceEl = document.getElementById("wish-voice");
  const voiceInstallNoteEl = document.getElementById("voice-install-note");

  if (wishRateEl && wishRateValEl) {
    wishRateEl.addEventListener("input", () => {
      wishRateValEl.textContent = wishRateEl.value;
    });
  }
  if (wishPitchEl && wishPitchValEl) {
    wishPitchEl.addEventListener("input", () => {
      wishPitchValEl.textContent = wishPitchEl.value;
    });
  }

  async function populateVoiceDropdown() {
    if (!wishVoiceEl || !("speechSynthesis" in window)) return;
    const voices = await getVoicesAsync();
    const chosenLang = wishLangEl ? wishLangEl.value : "en-IN";
    wishVoiceEl.innerHTML = `<option value="">Auto-select matching voice</option>`;
    const matching = voices.filter((v) => v.lang.toLowerCase().startsWith(chosenLang.split("-")[0].toLowerCase()));
    const list = matching.length > 0 ? matching : voices;
    list.forEach((v) => {
      const opt = document.createElement("option");
      opt.value = v.name;
      opt.textContent = `${v.name} (${v.lang})`;
      wishVoiceEl.appendChild(opt);
    });

    if (voiceInstallNoteEl) {
      const exactMatch = voices.some((v) => v.lang.toLowerCase() === chosenLang.toLowerCase());
      if (!exactMatch && chosenLang === "ta-IN") {
        voiceInstallNoteEl.textContent = "No ta-IN voice found. To install a Tamil voice: Windows Settings > Time & language > Language & region > add Tamil with speech pack, then restart the browser.";
        voiceInstallNoteEl.style.display = "block";
      } else {
        voiceInstallNoteEl.style.display = "none";
      }
    }
  }

  if (wishLangEl) {
    wishLangEl.addEventListener("change", populateVoiceDropdown);
  }
  if ("speechSynthesis" in window) {
    window.speechSynthesis.addEventListener("voiceschanged", populateVoiceDropdown);
    populateVoiceDropdown();
  }

  const previewWishBtn = document.getElementById("preview-wish-btn");
  if (previewWishBtn) {
    previewWishBtn.addEventListener("click", () => {
      const titleVal = (reminderTitle.value || "").trim() || "Sree's Birthday";
      const customVal = (document.getElementById("reminder-custom-message")?.value || "").trim();
      const previewText = customVal || `Happy birthday ${titleVal.replace(/['’,]s\s+birthday/i, "").trim()}! Wishing you a wonderful year ahead!`;
      playBrowserSpeechWish(null, previewText, null);
    });
  }

  function playShortBeep() {
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = 880;
      gain.gain.value = 0.08;
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.18);
    } catch (_) {}
  }

  let notifiedReminderIds = new Set();

  function getVoicesAsync() {
    return new Promise((resolve) => {
      const voices = window.speechSynthesis ? window.speechSynthesis.getVoices() : [];
      if (voices.length > 0 || !window.speechSynthesis) {
        resolve(voices);
        return;
      }
      const handler = () => {
        window.speechSynthesis.removeEventListener("voiceschanged", handler);
        resolve(window.speechSynthesis.getVoices());
      };
      window.speechSynthesis.addEventListener("voiceschanged", handler);
      setTimeout(() => resolve(window.speechSynthesis.getVoices()), 500);
    });
  }

  function ensureSenderAttribution(text, category, title, senderName = "Sree") {
    let cleaned = (text || "").trim();
    const sender = (senderName || "Sree").trim() || "Sree";
    const lowerAll = `${(category || "").toLowerCase()} ${(title || "").toLowerCase()}`;
    const isCelebration = /\b(birthday|bday|anniversary|festival|occasion|congratulations|wish)\b/.test(lowerAll);
    if (cleaned && isCelebration && !cleaned.toLowerCase().includes(sender.toLowerCase())) {
      if (!/[.!?]$/.test(cleaned)) cleaned += ".";
      cleaned = `${cleaned} Best wishes from ${sender}.`;
    }
    return cleaned;
  }

  function buildDefaultWishText(title, category, senderName = "Sree") {
    const cleanTitle = (title || "Untitled Reminder").trim();
    const sender = (senderName || "Sree").trim() || "Sree";
    const lowerAll = `${(category || "").toLowerCase()} ${cleanTitle.toLowerCase()}`;
    const name = cleanTitle
      .replace(/['’,]s\s+(birthday|bday|anniversary|graduation|promotion)/gi, "")
      .replace(/\b(birthday|bday|anniversary|congratulations|wish)\b/gi, "")
      .trim() || cleanTitle;

    if (/\b(birthday|bday)\b/.test(lowerAll)) {
      return `Hi ${name}, happy birthday! Best wishes from ${sender}. Wishing you a wonderful year ahead!`;
    }
    if (/anniversary/.test(lowerAll)) {
      return `Hi ${name}, happy anniversary from ${sender}! Wishing you both many more years of happiness together!`;
    }
    if (/(festival|occasion|pongal|diwali|onam|christmas|new year|eid)/.test(lowerAll)) {
      return `Warm wishes on ${cleanTitle} from ${sender}! Wishing you joy, peace, and prosperity!`;
    }
    if (/(congratulations|wish|graduation|promotion)/.test(lowerAll)) {
      return `Hearty congratulations ${name} from ${sender}! Wishing you all the very best!`;
    }
    if (/(todo|to-do|work|task|deploy|submit|finish)/.test(lowerAll)) {
      return `Hi ${sender}, today we have a work to do: ${cleanTitle}.`;
    }
    if (/(meeting|appointment|sync|interview|doctor)/.test(lowerAll)) {
      return `Hi ${sender}, reminder for your upcoming schedule: ${cleanTitle}.`;
    }
    if (/(bill|payment|recharge|rent|emi)/.test(lowerAll)) {
      return `Hi ${sender}, friendly reminder to complete your payment for ${cleanTitle}.`;
    }
    if (/(medicine|health|tablet|pill|workout|gym)/.test(lowerAll)) {
      return `Hi ${sender}, it is time for ${cleanTitle}. Take care!`;
    }
    return `Hi, this is your reminder for ${cleanTitle}.`;
  }

  function detectWishLang(text) {
    const override = document.getElementById("wish-lang-override")?.value || "auto";
    if (override !== "auto") return override;
    if (/[\u0B80-\u0BFF]/.test(text)) return "ta-IN";
    if (/[\u0900-\u097F]/.test(text)) return "hi-IN";
    return "en-IN";
  }

  function cleanTextForSpeech(text) {
    return (text || "")
      .replace(/[\u{1F300}-\u{1FAFF}]/gu, "")
      .replace(/[*_`#]/g, "")
      .replace(/\s+/g, " ")
      .trim();
  }

  function pickBestVoice(voices, targetLang) {
    const langLower = targetLang.toLowerCase();
    const exact = voices.filter((v) => v.lang.toLowerCase() === langLower);
    const naturalExact = exact.find((v) => /natural|neural/i.test(v.name));
    if (naturalExact) return naturalExact;
    if (exact.length > 0) return exact[0];
    if (langLower !== "en-in") {
      const enIn = voices.filter((v) => v.lang.toLowerCase() === "en-in" || v.lang.toLowerCase().startsWith("en"));
      return enIn.find((v) => /natural|neural/i.test(v.name)) || enIn[0] || null;
    }
    return null;
  }

  async function playBrowserSpeechWish(reminderId, rawWishText, containerEl) {
    if (!("speechSynthesis" in window)) {
      alert("Browser speechSynthesis is not supported in this browser.");
      return;
    }
    const wishText = cleanTextForSpeech(rawWishText);
    const chosenLang = detectWishLang(wishText);
    const voices = await getVoicesAsync();
    const voice = pickBestVoice(voices, chosenLang);

    window.speechSynthesis.cancel();
    const utterance = new SpeechSynthesisUtterance(wishText);
    utterance.lang = voice ? voice.lang : chosenLang;
    if (voice) utterance.voice = voice;
    utterance.rate = 0.95;
    utterance.pitch = 1.0;

    utterance.onend = async () => {
      if (reminderId) {
        try {
          await fetch(`/api/reminders/${reminderId}/wish-played`, { method: "POST" });
          await loadReminders();
        } catch (_) {}
      }
    };

    window.speechSynthesis.speak(utterance);
  }

  async function pollDueReminders() {
    const banner = document.getElementById("due-wish-banner");
    if (!banner) return;
    try {
      const res = await fetch("/reminders/due");
      if (!res.ok) return;
      const dueList = await res.json();
      if (!dueList.length) {
        banner.style.display = "none";
        banner.innerHTML = "";
        return;
      }
      const r = dueList[0];
      const wishText = r.custom_message || `Reminder: ${r.title}`;
      if (!notifiedReminderIds.has(r.id)) {
        notifiedReminderIds.add(r.id);
        playShortBeep();
        if ("Notification" in window) {
          if (Notification.permission === "granted") {
            new Notification("Reminder Due", { body: r.title });
          } else if (Notification.permission !== "denied") {
            Notification.requestPermission().then((perm) => {
              if (perm === "granted") new Notification("Reminder Due", { body: r.title });
            });
          }
        }
        if (hasUserInteracted) {
          playBrowserSpeechWish(r.id, wishText, banner);
        }
      }
      const pipecatBtn = pipecatAvailable
        ? `<button type="button" id="due-pipecat-btn" class="secondary-button">AI wish (Pipecat)</button>`
        : "";
      banner.style.display = "block";
      banner.innerHTML = `
        <div class="due-wish-content">
          <strong>Due now:</strong> ${escapeHtml(r.title)}
          <div class="due-wish-text">${escapeHtml(wishText)}</div>
        </div>
        <div class="due-wish-actions">
          <button type="button" id="due-play-wish-btn" class="primary-button">Play wish</button>
          <button type="button" id="due-replay-wish-btn" class="secondary-button">Replay</button>
          ${pipecatBtn}
        </div>
      `;
      document.getElementById("due-play-wish-btn")?.addEventListener("click", () => {
        playBrowserSpeechWish(r.id, wishText, banner);
      });
      document.getElementById("due-replay-wish-btn")?.addEventListener("click", () => {
        playBrowserSpeechWish(null, wishText, banner);
      });
      document.getElementById("due-pipecat-btn")?.addEventListener("click", (e) => {
        startBrowserAiWish(r.id, banner, e.currentTarget);
      });
    } catch (_) {}
  }

  setInterval(pollDueReminders, 15000);
  pollDueReminders();

  const speakCreateBtn = document.getElementById("speak-create-btn");
  const speakCreateLang = document.getElementById("speak-create-lang");
  const SpeechRecognitionAPI = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (speakCreateBtn) {
    if (!SpeechRecognitionAPI) {
      speakCreateBtn.style.display = "none";
      if (speakCreateLang) speakCreateLang.style.display = "none";
    } else {
      speakCreateBtn.addEventListener("click", () => {
        const rec = new SpeechRecognitionAPI();
        rec.lang = speakCreateLang ? speakCreateLang.value : "en-IN";
        rec.interimResults = false;
        speakCreateBtn.disabled = true;
        speakCreateBtn.textContent = "Listening...";
        rec.onresult = async (event) => {
          const text = event.results[0][0].transcript;
          try {
            const res = await fetch("/api/parse", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ transcript: text, lang: rec.lang.split("-")[0] }),
            });
            if (res.ok) {
              const parsed = await res.json();
              if (parsed.intent) populateFormFromIntent(parsed.intent);
            }
          } finally {
            speakCreateBtn.disabled = false;
            speakCreateBtn.textContent = "Speak to create";
          }
        };
        rec.onerror = () => {
          speakCreateBtn.disabled = false;
          speakCreateBtn.textContent = "Speak to create";
        };
        rec.start();
      });
    }
  }

  let activePipecatPc = null;

  async function startBrowserAiWish(reminderId, cardEl, btnEl, fallbackWishText = null) {
    if (activePipecatPc) {
      try { activePipecatPc.close(); } catch (_) {}
      activePipecatPc = null;
    }

    let errEl = cardEl.querySelector(".ai-wish-error");
    if (!errEl) {
      errEl = document.createElement("div");
      errEl.className = "bday-call-status error ai-wish-error";
      errEl.style.display = "none";
      cardEl.querySelector(".reminder-content")?.appendChild(errEl);
    }
    errEl.style.display = "none";
    errEl.textContent = "";

    const origText = btnEl.textContent;
    btnEl.disabled = true;
    btnEl.textContent = "Connecting...";

    try {
      const pc = new RTCPeerConnection();
      activePipecatPc = pc;
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      stream.getTracks().forEach((track) => pc.addTrack(track, stream));

      pc.ontrack = (event) => {
        const audio = new Audio();
        audio.srcObject = event.streams[0];
        audio.autoplay = true;
        audio.play().catch(() => {});
      };

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);

      const res = await fetch("/ai-wish/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          reminder_id: reminderId,
          sdp: offer.sdp,
          type: offer.type,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        stream.getTracks().forEach((t) => t.stop());
        pc.close();
        activePipecatPc = null;
        const msg = formatApiError(data, "Unable to start AI wish.");
        errEl.textContent = `${msg} Falling back to browser speech.`;
        errEl.style.display = "block";
        btnEl.disabled = false;
        btnEl.textContent = origText;
        if (fallbackWishText) playBrowserSpeechWish(reminderId, fallbackWishText, cardEl);
        return;
      }

      await pc.setRemoteDescription({ type: data.type, sdp: data.sdp });
      btnEl.textContent = "Live (mic active)";

      setTimeout(() => {
        if (activePipecatPc === pc) {
          stream.getTracks().forEach((t) => t.stop());
          pc.close();
          activePipecatPc = null;
          btnEl.disabled = false;
          btnEl.textContent = "Session ended";
        }
      }, 120000);
    } catch (err) {
      activePipecatPc = null;
      errEl.textContent = `${err.message || "Microphone or WebRTC connection failed."} Falling back to browser speech.`;
      errEl.style.display = "block";
      btnEl.disabled = false;
      btnEl.textContent = origText;
      if (fallbackWishText) playBrowserSpeechWish(reminderId, fallbackWishText, cardEl);
    }
  }

  async function deleteReminder(id) {
    try {
      const res = await fetch(`/api/reminders/${id}`, { method: "DELETE" });
      if (res.ok) {
        await loadReminders();
      }
    } catch (err) {
      console.error("Delete error:", err);
    }
  }

  function formatDisplayDate(dateStr) {
    if (!dateStr) return "";
    try {
      const parts = dateStr.split("-");
      if (parts.length === 3) {
        const d = new Date(parts[0], parts[1] - 1, parts[2]);
        return d.toLocaleDateString("en-US", {
          month: "short",
          day: "numeric",
          year: "numeric",
        });
      }
    } catch (e) {}
    return dateStr;
  }

  function formatDisplayTime(timeStr) {
    if (!timeStr) return "";
    try {
      const [h, m] = timeStr.split(":");
      const hour = parseInt(h, 10);
      const ampm = hour >= 12 ? "PM" : "AM";
      const displayHour = hour % 12 || 12;
      return `${displayHour}:${m} ${ampm}`;
    } catch (e) {}
    return timeStr;
  }

  function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = text;
    return div.innerHTML;
  }
});
