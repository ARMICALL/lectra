/* Lectra Study Hub Telegram Mini App controller. */
(function () {
  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  const { el } = window.LectraViews;

  const state = {
    query: "",
    page: 1,
    totalPages: 1,
    currentLecture: null,
    activeTab: "summary",
    quizAnswers: {},
    cardIndex: 0,
    cardFlipped: false,
    chatLog: [],
    chatHistory: [],
  };

  const viewLibrary = document.getElementById("view-library");
  const viewLecture = document.getElementById("view-lecture");
  const errorBanner = document.getElementById("error-banner");
  const listEl = document.getElementById("lecture-list");
  const paginationEl = document.getElementById("pagination");
  const tabContentEl = document.getElementById("tab-content");

  function haptic(kind) {
    try {
      if (!tg || !tg.HapticFeedback) return;
      if (kind === "ok") tg.HapticFeedback.notificationOccurred("success");
      else if (kind === "err") tg.HapticFeedback.notificationOccurred("error");
      else tg.HapticFeedback.impactOccurred("light");
    } catch (_) { /* ignore */ }
  }

  function showError(msg) {
    if (!msg) {
      errorBanner.classList.add("hidden");
      errorBanner.textContent = "";
      return;
    }
    errorBanner.textContent = msg;
    errorBanner.classList.remove("hidden");
  }

  function formatDuration(sec) {
    const total = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    return h > 0 ? `${h} ساعت و ${m} دقیقه` : `${Math.max(1, m)} دقیقه`;
  }

  async function apiFetch(path, options) {
    const headers = Object.assign(
      { "X-Telegram-Init-Data": tg && tg.initData ? tg.initData : "" },
      (options && options.headers) || {}
    );
    const resp = await fetch(path, Object.assign({}, options, { headers }));
    let data = {};
    try { data = await resp.json(); } catch (_) { data = {}; }
    if (!resp.ok) {
      throw new Error(data.detail || `خطا (${resp.status})`);
    }
    return data;
  }

  async function loadProfile() {
    const me = await apiFetch("/api/me");
    document.getElementById("greeting").textContent = `سلام ${me.first_name}`;
    document.getElementById("total-badge").textContent = `${me.completed_lectures} جزوه`;
    const q = me.quota;
    document.getElementById("quota-numbers").textContent = `${q.used} / ${q.limit}`;
    const pct = q.limit > 0 ? Math.min(100, Math.round((q.used / q.limit) * 100)) : 0;
    document.getElementById("quota-bar").style.width = `${pct}%`;
    document.getElementById("quota-reset").textContent = `بازنشانی سهمیه: ${q.reset_label} · باقی‌مانده: ${q.remaining}`;
  }

  function renderBadges(item) {
    const row = el("div", "badge-row");
    if (item.has_quiz) row.appendChild(el("span", "art-badge", "📝 کوییز"));
    if (item.has_cheat_sheet) row.appendChild(el("span", "art-badge", "⚡ تقلب‌نامه"));
    if (item.has_anki) row.appendChild(el("span", "art-badge", "🃏 فلش‌کارت"));
    return row;
  }

  async function loadLectures() {
    const params = new URLSearchParams({ page: String(state.page) });
    if (state.query) params.set("q", state.query);
    const data = await apiFetch(`/api/lectures?${params.toString()}`);
    state.totalPages = data.total_pages || 1;
    listEl.innerHTML = "";
    if (!(data.items || []).length) {
      const empty = el("div", "card center-empty");
      empty.appendChild(el("p", "muted", state.query ? "جزوه‌ای با این عبارت پیدا نشد." : "هنوز جزوه تکمیل‌شده‌ای ندارید."));
      listEl.appendChild(empty);
    } else {
      data.items.forEach((item) => {
        const card = el("button", "lecture-card");
        card.type = "button";
        card.appendChild(el("div", "lecture-card-title", item.title));
        card.appendChild(el("div", "lecture-card-meta", `📅 ${item.date} · ⏱ ${formatDuration(item.duration_sec)} · ${item.detected_lang}`));
        if (item.snippet) card.appendChild(el("div", "lecture-card-snippet", `… ${item.snippet} …`));
        const badges = renderBadges(item);
        if (badges.childNodes.length) card.appendChild(badges);
        card.addEventListener("click", () => {
          haptic("light");
          openLecture(item.job_id);
        });
        listEl.appendChild(card);
      });
    }
    paginationEl.innerHTML = "";
    if (!state.query && state.totalPages > 1) {
      paginationEl.classList.remove("hidden");
      const prev = el("button", "btn secondary", "قبلی");
      prev.disabled = state.page <= 1;
      prev.addEventListener("click", () => { state.page -= 1; loadLectures().catch((e) => showError(e.message)); });
      const info = el("span", "muted small", `${state.page} / ${state.totalPages}`);
      const next = el("button", "btn secondary", "بعدی");
      next.disabled = state.page >= state.totalPages;
      next.addEventListener("click", () => { state.page += 1; loadLectures().catch((e) => showError(e.message)); });
      paginationEl.append(prev, info, next);
    } else {
      paginationEl.classList.add("hidden");
    }
  }

  function showLibrary() {
    showError("");
    state.currentLecture = null;
    viewLecture.classList.add("hidden");
    viewLibrary.classList.remove("hidden");
    if (tg && tg.BackButton) tg.BackButton.hide();
    loadLectures().catch((e) => showError(e.message));
  }

  async function openLecture(jobId) {
    showError("");
    try {
      const lec = await apiFetch(`/api/lectures/${jobId}`);
      state.currentLecture = lec;
      state.activeTab = "summary";
      state.quizAnswers = {};
      state.cardIndex = 0;
      state.cardFlipped = false;
      state.chatLog = [];
      state.chatHistory = [];
      document.getElementById("lecture-title").textContent = lec.title;
      document.getElementById("lecture-meta").textContent = `📅 ${lec.date} · ⏱ ${formatDuration(lec.duration_sec)} · ${lec.word_count} کلمه`;
      viewLibrary.classList.add("hidden");
      viewLecture.classList.remove("hidden");
      if (tg && tg.BackButton) tg.BackButton.show();
      renderActiveTab();
    } catch (e) {
      showError(e.message);
    }
  }

  const tabCtx = {
    get quizAnswers() { return state.quizAnswers; },
    get cardIndex() { return state.cardIndex; },
    get cardFlipped() { return state.cardFlipped; },
    get chatLog() { return state.chatLog; },
    haptic,
    pickQuizAnswer(qIdx, optIdx, isCorrect) {
      state.quizAnswers[qIdx] = optIdx;
      haptic(isCorrect ? "ok" : "err");
      renderActiveTab();
    },
    resetQuiz() {
      state.quizAnswers = {};
      renderActiveTab();
    },
    flipCard() {
      haptic("light");
      state.cardFlipped = !state.cardFlipped;
      renderActiveTab();
    },
    moveCard(delta) {
      haptic("light");
      state.cardIndex += delta;
      state.cardFlipped = false;
      renderActiveTab();
    },
    async generateArtifact(kind) {
      showError("");
      try {
        const res = await apiFetch(`/api/lectures/${state.currentLecture.job_id}/artifacts/${kind}`, { method: "POST" });
        state.currentLecture.artifacts[kind] = res.data;
        haptic("ok");
      } catch (e) {
        haptic("err");
        showError(e.message);
      }
      renderActiveTab();
    },
    async sendChat(question) {
      showError("");
      state.chatLog.push({ role: "user", text: question });
      renderActiveTab();
      try {
        const res = await apiFetch(`/api/lectures/${state.currentLecture.job_id}/chat`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ question, history: state.chatHistory.slice(-3) }),
        });
        const prefix = res.covered_in_lecture === false ? "ℹ️ در متن جلسه پوشش داده نشده است.\n" : "";
        const ts = (res.related_timestamps || []).length ? `\n⏱ ${res.related_timestamps.slice(0, 4).join(" · ")}` : "";
        const text = `${prefix}${res.answer_fa || ""}${ts}`;
        state.chatLog.push({ role: "bot", text });
        state.chatHistory.push({ question, answer: res.answer_fa || "" });
        haptic("ok");
      } catch (e) {
        state.chatLog.push({ role: "bot", text: `⚠️ ${e.message}` });
        haptic("err");
      }
      renderActiveTab();
    },
  };

  function renderActiveTab() {
    document.querySelectorAll(".tab").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === state.activeTab);
    });
    tabContentEl.innerHTML = "";
    const lec = state.currentLecture;
    if (!lec) return;
    if (state.activeTab === "summary") window.LectraViews.renderSummaryTab(tabContentEl, lec);
    else if (state.activeTab === "cheat_sheet") window.LectraViews.renderCheatSheetTab(tabContentEl, lec, tabCtx);
    else if (state.activeTab === "quiz") window.LectraViews.renderQuizTab(tabContentEl, lec, tabCtx);
    else if (state.activeTab === "anki") window.LectraViews.renderFlashcardsTab(tabContentEl, lec, tabCtx);
    else if (state.activeTab === "chat") window.LectraViews.renderChatTab(tabContentEl, lec, tabCtx);
  }

  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      haptic("light");
      state.activeTab = btn.dataset.tab;
      renderActiveTab();
    });
  });

  document.getElementById("btn-back-inline").addEventListener("click", showLibrary);

  let searchTimer = null;
  document.getElementById("search-input").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.query = e.target.value.trim();
      state.page = 1;
      loadLectures().catch((err) => showError(err.message));
    }, 300);
  });

  async function init() {
    if (tg) {
      tg.ready();
      tg.expand();
      if (tg.BackButton) tg.BackButton.onClick(showLibrary);
    }
    try {
      await loadProfile();
      await loadLectures();
      const deepJob = new URLSearchParams(window.location.search).get("job");
      if (deepJob && /^\d+$/.test(deepJob)) {
        await openLecture(Number(deepJob));
      }
    } catch (e) {
      showError(e.message || "خطا در بارگذاری اپلیکیشن. لطفاً از داخل تلگرام باز کنید.");
    }
  }

  init();
})();
