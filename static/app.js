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

    const isBdayCallEl = document.getElementById("is-birthday-call");
    const bdayFieldsEl = document.getElementById("birthday-call-fields");
    const testCallBtn = document.getElementById("test-call-btn");
    if (isBdayCallEl && intent.is_birthday_call) {
      isBdayCallEl.checked = true;
      if (bdayFieldsEl) bdayFieldsEl.style.display = "block";
      if (testCallBtn) testCallBtn.style.display = "inline-flex";
      const rName = document.getElementById("bday-recipient-name");
      const rPhone = document.getElementById("bday-recipient-phone");
      const sName = document.getElementById("bday-sender-name");
      const cMsg = document.getElementById("bday-custom-message");
      if (rName && intent.recipient_name) rName.value = intent.recipient_name;
      if (rPhone && intent.recipient_phone) rPhone.value = intent.recipient_phone;
      if (sName && intent.sender_name) sName.value = intent.sender_name;
      if (cMsg && intent.custom_message) cMsg.value = intent.custom_message;
    }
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
          showBirthdayCallStatus(data.detail || "Failed to place test call.", true);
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
    const payload = {
      title: reminderTitle.value.trim(),
      category: reminderCategory.value,
      date: reminderDate.value,
      time: reminderTime.value,
      repeat: reminderRepeat.value,
      advance_alert: reminderAlert.value,
      is_birthday_call: isBdayCall,
      recipient_name: isBdayCall ? (document.getElementById("bday-recipient-name")?.value || "").trim() || null : null,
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
        showBirthdayCallStatus(data.detail || "Failed to save reminder.", true);
      }
    } catch (err) {
      console.error("Failed to save reminder:", err);
      showBirthdayCallStatus("Network error while saving reminder.", true);
    }
  });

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

      const metaItems = [
        r.category,
        formatDisplayDate(r.date),
        formatDisplayTime(r.time),
        repeatText,
        alertText,
      ].filter(Boolean);

      item.innerHTML = `
        <div class="reminder-content">
          <div class="reminder-item-title">${escapeHtml(r.title)}</div>
          <div class="reminder-meta-row">
            ${metaItems.join('<span class="meta-dot">&bull;</span>')}
          </div>
        </div>
        <button class="delete-btn" data-id="${r.id}" type="button">Delete</button>
      `;

      item.querySelector(".delete-btn").addEventListener("click", async () => {
        await deleteReminder(r.id);
      });

      remindersList.appendChild(item);
    });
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
