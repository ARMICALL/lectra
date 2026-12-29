/* Safe DOM renderers for the 5 Lectra Study Hub tabs (zero innerHTML). */
(function () {
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function makeList(title, items) {
    const card = el("div", "card");
    card.appendChild(el("h3", "", title));
    const ul = el("ul", "list-clean");
    items.forEach((item) => ul.appendChild(el("li", "", item)));
    card.appendChild(ul);
    return card;
  }

  function renderGeneratePrompt(container, label, btnText, onGenerate) {
    const card = el("div", "card center-empty");
    card.appendChild(el("p", "muted", label));
    const btn = el("button", "btn", btnText);
    btn.type = "button";
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      btn.textContent = "در حال تولید…";
      await onGenerate();
    });
    card.appendChild(btn);
    container.appendChild(card);
  }

  function renderSummaryTab(container, lecture) {
    if (lecture.executive_summary_fa) {
      const sumCard = el("div", "card");
      sumCard.appendChild(el("h3", "", "خلاصه اجرایی"));
      sumCard.appendChild(el("p", "", lecture.executive_summary_fa));
      container.appendChild(sumCard);
    }
    (lecture.sections || []).forEach((sec) => {
      const heading = sec.timestamp ? `${sec.heading || ""} (${sec.timestamp})` : (sec.heading || "بخش");
      if (sec.bullets && sec.bullets.length) {
        container.appendChild(makeList(heading, sec.bullets));
      }
    });
    if (lecture.technical_terms && lecture.technical_terms.length) {
      const items = lecture.technical_terms.map((t) => {
        const base = t.term ? `${t.fa || ""} (${t.term})` : (t.fa || "");
        return t.note ? `${base}: ${t.note}` : base;
      });
      container.appendChild(makeList("واژه‌نامه اصطلاحات تخصصی", items));
    }
    if (!lecture.executive_summary_fa && !(lecture.sections || []).length) {
      const rawCard = el("div", "card");
      rawCard.appendChild(el("h3", "", "متن جلسه"));
      rawCard.appendChild(el("p", "", lecture.plain_text || "خلاصه‌ای برای این جلسه ثبت نشده است."));
      container.appendChild(rawCard);
    }
  }

  function renderCheatSheetTab(container, lecture, ctx) {
    const data = lecture.artifacts.cheat_sheet;
    if (!data) {
      renderGeneratePrompt(
        container,
        "تقلب‌نامه شب امتحان هنوز ساخته نشده است.",
        "⚡ ساخت تقلب‌نامه",
        () => ctx.generateArtifact("cheat_sheet")
      );
      return;
    }
    if ((data.key_definitions || []).length) container.appendChild(makeList("📌 تعاریف کلیدی", data.key_definitions));
    if ((data.formulas || []).length) container.appendChild(makeList("📐 فرمول‌ها و قواعد", data.formulas));
    if ((data.exam_traps || []).length) container.appendChild(makeList("⚠️ دام‌های امتحانی", data.exam_traps));
    if ((data.comparisons || []).length) {
      const card = el("div", "card");
      card.appendChild(el("h3", "", "⚖️ مقایسه‌های مهم"));
      data.comparisons.forEach((c) => {
        card.appendChild(el("strong", "", c.topic || ""));
        const ul = el("ul", "list-clean");
        (c.points || []).forEach((p) => ul.appendChild(el("li", "", p)));
        card.appendChild(ul);
      });
      container.appendChild(card);
    }
  }

  function renderQuizTab(container, lecture, ctx) {
    const data = lecture.artifacts.quiz;
    if (!data || !(data.questions || []).length) {
      renderGeneratePrompt(
        container,
        "آزمون تعاملی ۵ سوالی هنوز ساخته نشده است.",
        "📝 ساخت کوییز",
        () => ctx.generateArtifact("quiz")
      );
      return;
    }
    const questions = data.questions;
    const answers = ctx.quizAnswers;
    const scoreBox = el("div", "card");
    const answeredCount = Object.keys(answers).length;
    const score = questions.reduce((acc, q, idx) => acc + (answers[idx] === q.correct_option_id ? 1 : 0), 0);
    scoreBox.appendChild(el("strong", "", `امتیاز: ${score} از ${questions.length} (${answeredCount} پاسخ داده‌شده)`));
    if (answeredCount > 0) {
      const retry = el("button", "btn secondary", "تلاش مجدد");
      retry.type = "button";
      retry.style.marginTop = "8px";
      retry.style.display = "block";
      retry.addEventListener("click", () => {
        ctx.haptic("light");
        ctx.resetQuiz();
      });
      scoreBox.appendChild(retry);
    }
    container.appendChild(scoreBox);

    questions.forEach((q, idx) => {
      const card = el("div", "card");
      card.appendChild(el("h3", "", `${idx + 1}. ${q.question}`));
      const picked = answers[idx];
      (q.options || []).forEach((optText, optIdx) => {
        const btn = el("button", "quiz-opt", optText);
        btn.type = "button";
        if (picked !== undefined) {
          btn.disabled = true;
          if (optIdx === q.correct_option_id) btn.classList.add("correct");
          else if (optIdx === picked) btn.classList.add("wrong");
        }
        btn.addEventListener("click", () => ctx.pickQuizAnswer(idx, optIdx, optIdx === q.correct_option_id));
        card.appendChild(btn);
      });
      if (picked !== undefined && q.explanation) {
        card.appendChild(el("div", "quiz-exp", q.explanation));
      }
      container.appendChild(card);
    });
  }

  function renderFlashcardsTab(container, lecture, ctx) {
    const data = lecture.artifacts.anki;
    if (!data || !(data.cards || []).length) {
      renderGeneratePrompt(
        container,
        "فلش‌کارت‌های این جلسه هنوز ساخته نشده‌اند.",
        "🃏 ساخت فلش‌کارت",
        () => ctx.generateArtifact("anki")
      );
      return;
    }
    const cards = data.cards;
    const idx = Math.max(0, Math.min(cards.length - 1, ctx.cardIndex));
    const cardData = cards[idx];
    const scene = el("div", "flashcard-scene");
    const card = el("div", ctx.cardFlipped ? "flashcard flipped" : "flashcard");
    const front = el("div", "flashcard-face", cardData.front);
    const back = el("div", "flashcard-face flashcard-back", cardData.back);
    card.appendChild(front);
    card.appendChild(back);
    card.addEventListener("click", () => ctx.flipCard());
    scene.appendChild(card);
    container.appendChild(scene);
    container.appendChild(el("p", "muted small center-empty", "برای چرخاندن کارت روی آن ضربه بزنید"));

    const controls = el("div", "fc-controls");
    const prev = el("button", "btn secondary", "قبلی");
    prev.type = "button";
    prev.disabled = idx === 0;
    prev.addEventListener("click", () => ctx.moveCard(-1));
    const counter = el("strong", "", `${idx + 1} / ${cards.length}`);
    const next = el("button", "btn secondary", "بعدی");
    next.type = "button";
    next.disabled = idx >= cards.length - 1;
    next.addEventListener("click", () => ctx.moveCard(1));
    controls.append(prev, counter, next);
    container.appendChild(controls);
  }

  function renderChatTab(container, lecture, ctx) {
    const log = el("div", "chat-log");
    if (!ctx.chatLog.length) {
      log.appendChild(el("div", "bubble bot", "سوال خود را درباره همین جلسه بپرسید تا فقط بر اساس متن جزوه پاسخ دهم."));
    } else {
      ctx.chatLog.forEach((m) => log.appendChild(el("div", `bubble ${m.role}`, m.text)));
    }
    container.appendChild(log);

    const form = el("form", "chat-form");
    const input = el("input");
    input.type = "text";
    input.placeholder = "سوال خود را بنویسید…";
    input.maxLength = 1000;
    const sendBtn = el("button", "btn", "ارسال");
    sendBtn.type = "submit";
    form.append(input, sendBtn);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const q = input.value.trim();
      if (!q) return;
      input.value = "";
      sendBtn.disabled = true;
      await ctx.sendChat(q);
      sendBtn.disabled = false;
    });
    container.appendChild(form);
  }

  window.LectraViews = {
    el,
    renderSummaryTab,
    renderCheatSheetTab,
    renderQuizTab,
    renderFlashcardsTab,
    renderChatTab,
  };
})();
