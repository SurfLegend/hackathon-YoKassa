/* «Продли» — админка: метрики, журнал MCP, профили, «Продлить сейчас». */
(() => {
  "use strict";

  const tokenInput = document.getElementById("admin-token");
  const content = document.getElementById("content");
  let timer = null;

  tokenInput.value = sessionStorage.getItem("prodli_admin") || "";
  tokenInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") enter();
  });
  document.getElementById("auth-btn").addEventListener("click", enter);

  async function api(path, method = "GET") {
    const resp = await fetch("/api/admin" + path, {
      method,
      headers: { "X-Admin-Token": tokenInput.value },
    });
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      throw new Error(data.detail || resp.status);
    }
    return resp.json();
  }

  function enter() {
    sessionStorage.setItem("prodli_admin", tokenInput.value);
    load().then(() => {
      content.classList.remove("hidden");
      startTimer();
    }).catch((e) => alert("Вход не удался: " + e.message));
  }

  function startTimer() {
    if (timer) clearInterval(timer);
    timer = setInterval(() => load().catch(() => {}), 3000);
  }

  function cell(text) {
    const td = document.createElement("td");
    td.textContent = text == null ? "—" : String(text);
    return td;
  }

  async function load() {
    const [overview, tenants, metrics, auditLog, tools] = await Promise.all([
      api("/overview"), api("/tenants"), api("/metrics"),
      api("/audit?limit=80"), api("/mcp/tools"),
    ]);

    const tTable = document.getElementById("tenants");
    tTable.innerHTML = "";
    for (const t of tenants) {
      const tr = tTable.insertRow();
      tr.append(cell(t.id), cell(t.name), cell(t.shop_id),
        cell(t.active ? "активен" : ""),
        cell(t.auto_approve_renewals ? "авто" : "с подтверждением"),
        cell(t.tariffs.map((x) => x.name + " " + x.amount + " ₽/период")
             .join(", ")));
      if (!t.active) {
        const td = tTable.insertCell();
        const btn = document.createElement("button");
        btn.className = "btn gray";
        btn.textContent = "Активировать";
        btn.onclick = async () => {
          await api("/tenants/" + t.id + "/activate", "POST");
          load().catch(() => {});
        };
        td.appendChild(btn);
      }
    }

    const sTable = document.getElementById("subs");
    sTable.innerHTML = "";
    for (const s of overview.subscriptions) {
      const tr = sTable.insertRow();
      tr.append(cell(s.id), cell(s.state), cell(s.tariff_id),
        cell(s.next_charge_at), cell(s.payment_method_saved ? "да" : "нет"));
      const td = sTable.insertCell();
      const btn = document.createElement("button");
      btn.className = "btn";
      btn.textContent = "Продлить сейчас";
      btn.onclick = async () => {
        btn.disabled = true;
        const r = await api("/renew/" + s.id, "POST").catch((e) => ({ error: e.message }));
        btn.textContent = r.ok ? "Списано: " + r.payment_id : "Ошибка: " + (r.error_code || r.error);
      };
      td.appendChild(btn);
    }

    document.getElementById("metrics").textContent =
      JSON.stringify(metrics, null, 2);
    document.getElementById("audit").textContent =
      auditLog.map((r) => r.ts + " [" + r.kind + "] " + r.detail)
              .join("\n");
    document.getElementById("tools").textContent =
      tools.length
        ? tools.map((t) => t.name + " — " + (t.description || "").slice(0, 80))
              .join("\n")
        : "MCP не подключён";
  }

  if (tokenInput.value) {
    enter();
  }
})();
