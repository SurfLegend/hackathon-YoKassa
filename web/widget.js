/* «Продли» — чат-виджет: vanilla JS, без сборки. */
(() => {
  "use strict";

  const session = localStorage.getItem("prodli_session") ||
    (crypto.randomUUID ? crypto.randomUUID() :
      "s-" + Date.now() + "-" + Math.random().toString(16).slice(2));
  localStorage.setItem("prodli_session", session);

  const chat = document.getElementById("chat");
  const form = document.getElementById("form");
  const input = document.getElementById("message");
  const thinking = document.getElementById("thinking");
  let pollTimer = null;
  let lastState = null;

  // ------------------------------------------------------------- рендер
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function addMessage(role, text) {
    chat.appendChild(el("div", "msg " + role, text));
    scrollDown();
  }

  function scrollDown() { chat.scrollTop = chat.scrollHeight; }

  function fmtDate(iso) {
    return iso ? new Date(iso).toLocaleString("ru-RU") : "—";
  }

  function renderCard(card) {
    const box = el("div", "card " + card.type);
    switch (card.type) {
      case "text":
        box.appendChild(el("span", null, card.text));
        break;
      case "payment_link": {
        box.appendChild(el("div", "title", "Оплата " + card.amount + " ₽"));
        box.appendChild(el("div", null, card.description));
        const a = el("a", "pay", "Оплатить " + card.amount + " ₽");
        a.href = card.url;
        a.target = "_blank";
        a.rel = "noopener";
        box.appendChild(a);
        break;
      }
      case "status":
      case "subscription": {
        const cls = { ACTIVE: "state-active", PAST_DUE: "state-pastdue",
                      CANCELED: "state-canceled" }[card.state] || "";
        box.appendChild(el("div", "title", "Подписка" +
          (card.tariff_name ? ": " + card.tariff_name : "")));
        box.appendChild(el("div", "state " + cls, "состояние: " + card.state));
        box.appendChild(el("div", null,
          "следующее списание: " + fmtDate(card.next_charge_at)));
        box.appendChild(el("div", null,
          "способ оплаты сохранён: " +
          (card.payment_method_saved ? "да" : "нет")));
        break;
      }
      case "receipt": {
        box.appendChild(el("div", "title",
          "Чек: " + (card.kind === "refund" ? "возврат" : "оплата") +
          " " + card.amount + " ₽ (" + card.status + ")"));
        const dl = el("dl");
        const rows = [
          ["ФДН", card.fiscal_document_number],
          ["ФНС-номер", card.fiscal_storage_number],
          ["Фискальный признак", card.fiscal_attribute],
          ["Зарегистрирован", fmtDate(card.registered_at)],
        ];
        for (const [k, v] of rows) {
          if (v) {
            dl.appendChild(el("dt", null, k));
            dl.appendChild(el("dd", null, v));
          }
        }
        box.appendChild(dl);
        break;
      }
      case "approval": {
        box.appendChild(el("div", "title",
          "Требуется подтверждение: " +
          (card.kind === "refund" ? "возврат" : "продление") + " " +
          card.amount + " ₽"));
        box.appendChild(el("div", null,
          "Срок: " + fmtDate(card.expires_at)));
        const btns = el("div", "btns");
        const ok = el("button", "primary", "Подтвердить");
        const no = el("button", null, "Отменить");
        ok.onclick = () => decide(card, "approve", ok, no);
        no.onclick = () => decide(card, "reject", ok, no);
        btns.append(ok, no);
        box.appendChild(btns);
        break;
      }
      case "error":
        box.appendChild(el("div", null, "[" + card.code + "] " + card.text));
        break;
    }
    chat.appendChild(box);
    scrollDown();
  }

  async function decide(card, decision, ok, no) {
    [ok, no].forEach((b) => { b.disabled = true; });
    try {
      const resp = await fetch("/api/approve", {
        method: "POST",
        headers: { "Content-Type": "application/json",
                   "X-Session-Id": session },
        body: JSON.stringify({ approval_id: card.approval_id,
                               decision, args_hash: card.args_hash }),
      });
      const data = await resp.json();
      addMessage("agent", data.reply || (resp.ok ? "Готово." : "Ошибка."));
      (data.cards || []).forEach(renderCard);
    } catch (e) {
      addMessage("agent", "Не удалось отправить решение. Попробуйте ещё раз.");
    }
    refreshState();
  }

  // ------------------------------------------------------------- отправка
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const message = input.value.trim();
    if (!message) return;
    input.value = "";
    addMessage("user", message);
    thinking.classList.remove("hidden");
    scrollDown();
    try {
      const resp = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: session, message }),
      });
      const data = await resp.json();
      thinking.classList.add("hidden");
      if (!resp.ok) {
        addMessage("agent", "Ошибка: " + (data.detail || resp.status));
        return;
      }
      if (data.reply) addMessage("agent", data.reply);
      (data.cards || []).forEach(renderCard);
    } catch (err) {
      thinking.classList.add("hidden");
      addMessage("agent", "Сеть недоступна, попробуйте позже.");
    }
    refreshState();
  });

  // ------------------------------------------------------------ поллинг
  async function refreshState() {
    try {
      const resp = await fetch("/api/state?session_id=" + session);
      if (!resp.ok) return;
      const state = await resp.json();
      if (lastState && JSON.stringify(lastState) !== JSON.stringify(state)) {
        // новые чеки/статусы — показываем карточки
        for (const op of state.operations || []) {
          if (op.receipt_status === "succeeded" &&
              !lastState.operations?.find(
                (o) => o.id === op.id && o.receipt_status === "succeeded")) {
            renderCard({ type: "receipt", status: op.receipt_status,
                         kind: op.kind, amount: op.amount,
                         fiscal_document_number: op.fiscal_document_number,
                         fiscal_storage_number: op.fiscal_storage_number,
                         fiscal_attribute: op.fiscal_attribute,
                         registered_at: op.registered_at });
          }
        }
        for (const a of state.approvals || []) {
          if (!lastState.approvals?.some((x) => x.id === a.id)) {
            renderCard({ type: "approval", approval_id: a.id, kind: a.kind,
                         amount: a.amount, args_hash: a.args_hash,
                         expires_at: a.expires_at });
          }
        }
      }
      lastState = state;
    } catch (e) { /* тихий фолбэк: поллинг без ошибок в консоли */ }
  }

  function startPolling() {
    if (pollTimer) return;
    pollTimer = setInterval(() => {
      if (!document.hidden) refreshState();
    }, 2000);
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    } else if (!document.hidden) {
      startPolling();
    }
  });

  addMessage("agent", "Здравствуйте! Я «Продли». Напишите, что нужно: " +
    "подписка, продление или возврат — помогу.");
  startPolling();
})();
