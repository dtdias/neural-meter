import {
  FIELD_LABELS,
  TOKEN_FIELDS,
  cacheHitRatio,
  donut,
  formatCompact,
  hourlyBars,
  ring,
  stackedBars,
  sumKnown,
  totalTokens,
} from "/charts.js";

const CARD_SOURCES = {
  claude: "Claude Code",
  codex: "Codex CLI",
  antigravity: "Antigravity",
};
const CONSENT_SOURCES = {
  claude: { name: "Claude Code", action: "consulta de quota oficial" },
  codex: { name: "Codex CLI", action: "consulta de quota oficial" },
  antigravity_auto: { name: "Antigravity", action: "consulta de quota local" },
  antigravity_cli: { name: "Antigravity", action: "leitura opcional de histórico local" },
  claude_history: { name: "Claude Code", action: "leitura de histórico local" },
  codex_history: { name: "Codex CLI", action: "leitura de histórico local" },
};
// Visual display preference per provider; hiding never changes consent or reads.
const DISPLAY_PROVIDERS = ["claude", "codex", "antigravity"];
const HISTORY_PROVIDER = { claude_history: "claude", codex_history: "codex", antigravity_cli: "antigravity" };
const CONSENT_PROVIDER = { claude: "claude", codex: "codex", antigravity_auto: "antigravity" };
let displayed = { claude: true, codex: true, antigravity: true };
const root = document.documentElement;
const cards = document.querySelector("#source-cards");
const rows = document.querySelector("#model-rows");
const period = document.querySelector("#period");
const historySource = document.querySelector("#history-source");
const controls = document.querySelector("#consent-controls");
const theme = document.querySelector("#theme");
const refresh = document.querySelector("#refresh");
const shutdown = document.querySelector("#shutdown");
const notice = document.querySelector("#notice");
let csrf = "";
let snapshot = null;

function node(tag, className, text) {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (text !== undefined) item.textContent = text;
  return item;
}

function number(value, approximate = false) {
  if (value === null || value === undefined || !Number.isSafeInteger(value)) return "—";
  const formatted = new Intl.NumberFormat("pt-BR").format(value);
  return approximate ? `~${formatted}` : formatted;
}

function renderQuota(card, label, quota) {
  const percent = quota && Number.isFinite(quota.percent) ? quota.percent : null;
  const reset = quota?.reset_at ? new Date(quota.reset_at) : null;
  const resetText =
    reset && Number.isFinite(reset.getTime()) && reset.getTime() > Date.now() && percent !== null
      ? `Renova em ${reset.toLocaleString("pt-BR")}`
      : quota?.expired
        ? "Janela expirada · verificar novamente"
        : "Renovação desconhecida";
  const row = node("div", "quota-row");
  const text = node("div", "quota-text");
  const line = node("div", "quota-line");
  line.append(node("span", "", label), node("strong", "", percent === null ? "—" : `${percent}%`));
  const resetLine = node("div", "quota-reset", resetText);
  if (reset && Number.isFinite(reset.getTime())) resetLine.title = reset.toISOString();
  text.append(line, resetLine);
  row.append(text, ring(percent, { label, reset: resetText }));
  card.append(row);
}

function selectedModels(source) {
  return source.periods?.[period.value]?.models || [];
}

function reportedTotal(models, field) {
  if (!models.length || models.some((model) => model[field] === null)) return null;
  return models.reduce((total, model) => total + model[field], 0);
}

function calculatedTotal(models, field) {
  return models.reduce((total, model) => total + (model[field] || 0), 0);
}

function renderCards(data) {
  cards.replaceChildren();
  if (!anyDisplayed()) {
    const empty = node("article", "source-card");
    empty.append(node("p", "metric-label", "Nenhuma fonte exibida. Ocultar não desconecta; nenhuma leitura muda."));
    const choose = node("button", "button secondary", "Escolher fontes exibidas");
    choose.type = "button";
    choose.addEventListener("click", () => document.querySelector("[data-display]")?.focus());
    empty.append(choose);
    cards.append(empty);
    return;
  }
  for (const [id, name] of Object.entries(CARD_SOURCES)) {
    if (!isDisplayed(id)) continue;
    const source = data.sources[id] || {};
    const card = node("article", "source-card");
    card.setAttribute("data-source", id);
    card.setAttribute("aria-label", name);
    const heading = node("div", "card-top");
    // Only fresh data is "ok" (green); expired, unknown or unavailable states are muted.
    const okState = source.status === "available";
    heading.append(
      node("h3", "", name),
      node("span", okState ? "status" : "status stale", source.status_label || "Desconhecido"),
    );
    card.append(heading);

    {
      const label = id === "claude"
        ? "Quota Claude · janelas oficiais"
        : id === "codex"
          ? "Quota Codex · janelas oficiais"
          : "Quota Antigravity · janela informada pelo serviço";
      card.append(node("div", "metric-label", label));
      const stack = node("div", "quota-stack");
      for (const quota of source.quotas || []) renderQuota(stack, quota.label, quota);
      if (!source.quotas?.length) stack.append(node("div", "metric", "—"));
      card.append(stack);
    }

    if (id === "antigravity" && source.consent) {
      // Explicit agy quota is never polled: always show its age; offer renewal when it is gone.
      const renewable = source.refresh_available !== false;
      const last = source.cli_quota_last_observed_at ? new Date(source.cli_quota_last_observed_at) : null;
      const minutes =
        last && Number.isFinite(last.getTime())
          ? Math.max(0, Math.round((Date.now() - last.getTime()) / 60000))
          : null;
      if (minutes !== null) {
        card.append(
          node(
            "div",
            "agy-age",
            renewable
              ? `Atualizado há ${minutes} min · Atualize para renovar`
              : `Atualizado há ${minutes} min`,
          ),
        );
      }
    }
    if (id === "antigravity" && source.consent && source.refresh_available !== false) {
      const renew = node("button", "button secondary", "Atualizar quota do agy");
      renew.type = "button";
      renew.addEventListener("click", async () => {
        renew.disabled = true;
        try {
          await mutate("/api/refresh", { source: "antigravity" });
          await load();
        } catch {
          notify("Atualização da quota do agy indisponível ou temporariamente limitada.");
        } finally {
          renew.disabled = false;
        }
      });
      card.append(renew);
    }

    const footer = node("div", "card-foot");
    if (id === "claude" || id === "codex") {
      const history = data.sources[`${id}_history`] || {};
      const historyState = history.consent
        ? (history.status_label || "Histórico local aguardando leitura")
        : "Histórico local desativado";
      const type = id === "claude" ? "Claude Code" : "Codex CLI";
      footer.textContent = `${source.consent ? "Quota autorizada" : "Quota desativada"} · ${historyState} · ${type}`;
    } else {
      // A quota observed from the local CLI proves the source is installed, even after it expired.
      const observedBefore = source.refresh_available === true && Boolean(source.cli_quota_last_observed_at);
      const installation = observedBefore
        ? "Fonte local detectada"
        : source.status === "unknown"
          ? "Instalação desconhecida"
          : source.installed === false
          ? "Fonte local não detectada"
          : "Fonte local detectada";
      const authentication = "Identidade de autenticação não exposta pelo serviço";
      const consentState = source.consent ? "Opt-in salvo" : "Opt-in desativado";
      footer.textContent = `${installation} · ${authentication} · ${consentState} · ${source.status_label || "Quota desconhecida"}`;
    }
    card.append(footer);
    cards.append(card);
  }
  cards.setAttribute("aria-busy", "false");
}

function renderModels(data) {
  rows.replaceChildren();
  const sourceId = historySource.value;
  const source = data.sources[sourceId] || {};
  const sourceNames = {
    claude_history: "CLAUDE CODE",
    codex_history: "CODEX CLI",
    antigravity_cli: "ANTIGRAVITY",
  };
  document.querySelector("#history-source-label").textContent = `${sourceNames[sourceId] || "FONTE"} · HISTÓRICO LOCAL`;
  document.querySelector("#input-heading").textContent = sourceId === "claude_history"
    ? "Entrada sem cache"
    : sourceId === "codex_history"
      ? "Entrada total"
      : "Entrada medida";
  document.querySelector("#output-heading").textContent = sourceId === "codex_history"
    ? "Saída total"
    : "Saída medida";
  const selected = source.periods?.[period.value];
  const models = selected?.models || [];
  const start = selected?.boundary_start_local || selected?.observed_start || "intervalo desconhecido";
  const end = selected?.boundary_end_local || selected?.observed_end || "agora";
  const semantics = {
    claude_history: "Contadores de uso Claude por request; entrada reportada exclui cache. Conteúdo textual não é lido.",
    codex_history: "Snapshots cumulativos Codex convertidos em deltas; cache é subconjunto da entrada e raciocínio é subconjunto da saída.",
    antigravity_cli: "Histórico local Antigravity; valores derivados de caracteres são aproximações (~), não tokenizer exato.",
  };
  const state = !source.consent
    ? "Consentimento de histórico local desativado."
    : source.status === "no_local_data"
      ? "Nenhum registro compatível encontrado nos layouts conhecidos."
      : source.status === "unavailable" || source.status === "request_failed"
        ? "Leitura local indisponível; contagens permanecem desconhecidas."
        : "";
  document.querySelector("#history-note").textContent =
    `${semantics[sourceId] || "Contagens locais."} · ${start} até ${end}. ${state} ${selected?.coverage_partial || source.coverage_partial ? "Cobertura parcial; alguns dados ou horários não podem ser confirmados." : ""}`;

  if (!models.length) {
    const row = node("tr");
    const message = !source.consent
      ? `Autorize ${sourceNames[sourceId] || "a fonte"} para ler histórico local.`
      : source.status === "no_local_data"
        ? "Nenhum registro compatível encontrado neste período."
        : source.status === "unavailable" || source.status === "request_failed"
          ? "Leitura local indisponível; nenhum total foi presumido."
          : "Nenhuma contagem com horário conhecido neste período.";
    const cell = node("td", "empty", message);
    cell.colSpan = 8;
    row.append(cell);
    rows.append(row);
    return;
  }

  for (const model of models.slice(0, 256)) {
    const row = node("tr");
    row.append(node("td", "", model.model));
    for (const field of ["input_tokens", "calculated_input_tokens", "output_tokens", "calculated_output_tokens", "cache_read_tokens", "cache_write_tokens"]) {
      const cell = node("td");
      const calculated = field.startsWith("calculated_");
      const rowsWithCalculation = field === "calculated_input_tokens" ? model.calculated_input_rows : field === "calculated_output_tokens" ? model.calculated_output_rows : 1;
      if (calculated && rowsWithCalculation > 0) {
        cell.className = "approx";
        cell.textContent = number(model[field], true);
      } else if (calculated) {
        cell.textContent = "—";
      } else {
        cell.textContent = number(model[field]);
      }
      row.append(cell);
    }
    row.append(node("td", "", model.coverage_partial ? "Parcial" : "Observada"));
    rows.append(row);
  }
}

const CHART_SOURCE_NAMES = { claude_history: "Claude Code", codex_history: "Codex CLI" };

function renderKpis(data, sourceId) {
  const kpis = document.querySelector("#kpis");
  kpis.replaceChildren();
  const source = data.sources[sourceId] || {};
  const periods = source.periods || {};
  const series = source.series;
  const sevenDays = periods.last_7_days ? totalTokens(sumModels(periods.last_7_days.models)) : null;
  const today = periods.today ? totalTokens(sumModels(periods.today.models)) : null;
  const windowMetrics = series?.days ? sumModels(series.days.flatMap((day) => day.models)) : null;
  const thirtyDays = windowMetrics ? totalTokens(windowMetrics) : null;
  const top = series?.days ? topModel(series.days) : null;
  const items = [
    ["Tokens hoje", today === null ? "indisponível" : formatCompact(today), "Contagens locais do dia"],
    ["Tokens 7 dias", sevenDays === null ? "indisponível" : formatCompact(sevenDays), "Janela local de 7 dias"],
    ["Tokens 30 dias", thirtyDays === null ? "indisponível" : formatCompact(thirtyDays), "Série diária local"],
    ["Cache hit", cacheHitRatio(windowMetrics) === null ? "indisponível" : `${Math.round(cacheHitRatio(windowMetrics) * 100)}%`, "Estimativa: leitura de cache ÷ (entrada + leitura + gravação)"],
    ["Modelo principal", top ?? "indisponível", "Maior soma de tokens em 30 dias"],
  ];
  for (const [label, value, hint] of items) {
    const card = node("div", "kpi");
    card.append(node("div", "kpi-label", label), node("div", "kpi-value", value), node("div", "kpi-hint", hint));
    kpis.append(card);
  }
}

function sumModels(models) {
  const metrics = Object.fromEntries(TOKEN_FIELDS.map((field) => [field, sumKnown((models || []).map((model) => model[field]))]));
  return metrics;
}

function topModel(days) {
  const totals = new Map();
  for (const day of days) {
    for (const model of day.models) {
      const value = totalTokens(model);
      if (value === null) continue;
      totals.set(model.model, (totals.get(model.model) || 0) + value);
    }
  }
  let best = null;
  for (const [name, value] of totals) if (!best || value > best[1]) best = [name, value];
  return best ? best[0] : null;
}

let lastChartSignature = "";

function renderCharts(data) {
  const sourceId = historySource.value;
  const source = data.sources[sourceId] || {};
  const series = source.series;
  // Re-render only when the sanitized data changes: keeps tooltips stable between 3 s polls.
  const signature = `${sourceId}|${JSON.stringify([source.series ?? null, source.periods ?? null, source.consent, source.status])}`;
  if (signature === lastChartSignature) return;
  lastChartSignature = signature;
  const hasSeries = Boolean(series && Array.isArray(series.days) && series.days.length);
  document.querySelector("#charts-source").textContent = `${(CHART_SOURCE_NAMES[sourceId] || "Fonte").toUpperCase()} · SÉRIE LOCAL`;
  const hosts = ["#chart-daily", "#chart-donut", "#chart-hourly", "#chart-mix"].map((id) => document.querySelector(id));
  renderKpis(data, sourceId);
  const note = document.querySelector("#chart-note");
  if (!hasSeries) {
    note.textContent = sourceId === "antigravity_cli"
      ? "Séries diárias não são geradas para Antigravity; use a tabela de consumo abaixo."
      : !source.consent
        ? "Autorize o histórico local para ver séries. Ausência de dado é mostrada como indisponível."
        : "Série indisponível nesta leitura; nenhum valor foi presumido.";
    for (const host of hosts) host.replaceChildren(node("p", "chart-empty", "indisponível"));
    return;
  }
  const days = series.days.map((day) => ({ date: day.date, models: day.models }));
  const segments = TOKEN_FIELDS.map((field, index) => ({
    key: field,
    label: FIELD_LABELS[field],
    color: `var(--chart-${index + 1})`,
    value: (day) => sumModels(day.models)[field],
  }));
  stackedBars(hosts[0], days, segments, { label: `Tokens por dia · ${CHART_SOURCE_NAMES[sourceId]}` });

  const totals = series.top_models.map((model) => ({
    label: model,
    value: totalTokens(sumModels(days.flatMap((day) => day.models.filter((item) => item.model === model)))),
  }));
  const other = days.flatMap((day) => day.models.filter((item) => item.model === "Outros"));
  if (other.length) totals.push({ label: "Outros", value: totalTokens(sumModels(other)) });
  donut(hosts[1], totals.filter((item) => item.value !== null), { label: "Participação por modelo · 30 dias", center: "30 dias" });

  hourlyBars(hosts[2], series.hourly_today || [], { label: "Tokens por hora · hoje" });

  const mixSegments = [...series.top_models, ...(other.length ? ["Outros"] : [])].map((model, index) => ({
    key: model,
    label: model,
    color: `var(--chart-${(index % 8) + 1})`,
    value: (day) => {
      const match = day.models.filter((item) => item.model === model);
      return match.length ? totalTokens(sumModels(match)) : null;
    },
  }));
  stackedBars(hosts[3], days, mixSegments, { label: "Mix de modelos por dia" });
  note.textContent = `Janela de ${series.window_days} dias locais. Estimativa rotulada a partir de contadores; sem preço em dólar. Cobertura parcial quando o histórico for truncado.`;
}

function renderConsent(data) {
  for (const [id, capability] of Object.entries(CONSENT_SOURCES)) {
    let checkbox = controls.querySelector(`[data-source="${id}"]`);
    if (!checkbox) {
      const row = node("div", "consent-row");
      const label = node("label");
      checkbox = node("input");
      checkbox.type = "checkbox";
      checkbox.dataset.source = id;
      checkbox.setAttribute("aria-label", `Permitir ${capability.action}: ${capability.name}`);
      checkbox.addEventListener("change", async () => {
        checkbox.disabled = true;
        try {
          await mutate("/api/consent", { source: id, enabled: checkbox.checked });
          await load();
        } catch {
          const snapshotId = id === "antigravity_auto" ? "antigravity" : id;
          checkbox.checked = Boolean(snapshot?.sources[snapshotId]?.consent);
          notify("Não foi possível salvar autorização.");
        } finally {
          checkbox.disabled = false;
        }
      });
      label.append(checkbox, node("span", "", `Permitir ${capability.action} · ${capability.name}`));
      row.append(label);
      const provider = CONSENT_PROVIDER[id];
      if (provider) {
        // Display is a separate, visual toggle: it never grants or revokes the consent above.
        const display = node("label", "consent-display");
        const displayBox = node("input");
        displayBox.type = "checkbox";
        displayBox.dataset.display = provider;
        displayBox.setAttribute("aria-label", `Exibir no painel: ${capability.name}`);
        displayBox.addEventListener("change", () => setDisplayed(provider, displayBox.checked, displayBox));
        display.append(displayBox, node("span", "", "Exibir no painel · ocultar não desconecta"));
        row.append(display);
      }
      controls.append(row);
    }
    const snapshotId = id === "antigravity_auto" ? "antigravity" : id;
    checkbox.checked = Boolean(data.sources[snapshotId]?.consent);
  }
}

function notify(message) {
  notice.textContent = message;
}

function isDisplayed(provider) {
  return displayed[provider] !== false;
}

function anyDisplayed() {
  return DISPLAY_PROVIDERS.some(isDisplayed);
}

function applyDisplayed(data) {
  const shown = data?.displayed_sources || {};
  displayed = {
    claude: shown.claude !== false,
    codex: shown.codex !== false,
    antigravity: shown.antigravity !== false,
  };
  for (const box of document.querySelectorAll("[data-display]")) {
    box.checked = isDisplayed(box.dataset.display);
  }
  for (const option of historySource.options) {
    option.disabled = !isDisplayed(HISTORY_PROVIDER[option.value]);
  }
  if (historySource.selectedOptions[0]?.disabled) {
    const first = [...historySource.options].find((option) => !option.disabled);
    if (first) historySource.value = first.value;
  }
  const shownAny = anyDisplayed();
  document.querySelector("#charts").hidden = !shownAny;
  document.querySelector("#models").hidden = !shownAny;
}

async function setDisplayed(provider, shown, box) {
  box.disabled = true;
  try {
    const saved = await mutate("/api/preferences", { displayed_sources: { [provider]: shown } });
    // Apply the saved server value, not the pre-POST snapshot (which would revert this change).
    const current = saved?.displayed_sources ?? { ...displayed, [provider]: shown };
    displayed = { ...current };
    if (snapshot) {
      snapshot.displayed_sources = { ...current };
      applyDisplayed(snapshot);
      renderCards(snapshot);
      renderModels(snapshot);
      renderCharts(snapshot);
    }
    await load();
  } catch {
    box.checked = isDisplayed(provider);
    notify("Não foi possível salvar a preferência de exibição.");
  } finally {
    box.disabled = false;
  }
}

async function mutate(path, payload = {}) {
  if (!csrf) throw new Error("session");
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-NeuralMeter-CSRF": csrf },
    body: JSON.stringify(payload),
    credentials: "same-origin",
  });
  if (!response.ok) {
    await response.text();
    throw new Error("request");
  }
  return response.json();
}

// One snapshot read at a time. A request made while one is running is queued and runs once
// after it, so the UI never publishes an older snapshot over a newer one and no poll is left
// half-finished. Each read has its own AbortController and timeout; aborts are handled here.
const SNAPSHOT_TIMEOUT_MS = 8000;
let loadRunning = false;
let loadQueued = false;

async function readSnapshotOnce() {
  // Phase 1 (network): only aborts and transport loss are silent; the next poll retries.
  // Silence here keeps transient states from overwriting notices such as the shutdown message.
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), SNAPSHOT_TIMEOUT_MS);
  let data;
  try {
    const response = await fetch("/api/snapshot", {
      headers: { Accept: "application/json" },
      credentials: "same-origin",
      signal: controller.signal,
    });
    if (!response.ok) return;
    data = await response.json();
  } catch (error) {
    if (error?.name === "AbortError" || error instanceof TypeError) return;
    throw error;
  } finally {
    clearTimeout(timer);
  }
  // Phase 2 (render): a rendering failure is a real defect and must be visible.
  snapshot = data;
  try {
    applyDisplayed(snapshot);
    renderCards(snapshot);
    renderModels(snapshot);
    renderCharts(snapshot);
    renderConsent(snapshot);
  } catch (error) {
    console.error("NeuralMeter: falha ao renderizar dados locais", error);
    notify("Erro ao exibir dados locais; recarregue o dashboard.");
  }
}

async function load() {
  if (loadRunning) {
    loadQueued = true;
    return;
  }
  loadRunning = true;
  try {
    do {
      loadQueued = false;
      try {
        await readSnapshotOnce();
      } catch (error) {
        console.error("NeuralMeter: leitura de snapshot inválida", error);
        notify("Resposta local inválida; tentando novamente.");
      }
    } while (loadQueued);
  } finally {
    loadRunning = false;
  }
}

theme.value = ["graphite", "light", "aurora"].includes(localStorage.getItem("nm-theme")) ? localStorage.getItem("nm-theme") : "graphite";
root.dataset.theme = theme.value;
theme.addEventListener("change", () => {
  if (!["graphite", "light", "aurora"].includes(theme.value)) theme.value = "graphite";
  root.dataset.theme = theme.value;
  localStorage.setItem("nm-theme", theme.value);
});
period.value = ["today", "last_7_days", "history"].includes(localStorage.getItem("nm-period"))
  ? localStorage.getItem("nm-period")
  : "today";
period.addEventListener("change", () => {
  localStorage.setItem("nm-period", period.value);
  if (snapshot) renderCards(snapshot), renderModels(snapshot);
});
historySource.value = ["claude_history", "codex_history", "antigravity_cli"].includes(localStorage.getItem("nm-history-source"))
  ? localStorage.getItem("nm-history-source")
  : "antigravity_cli";
historySource.addEventListener("change", () => {
  localStorage.setItem("nm-history-source", historySource.value);
  if (snapshot) renderModels(snapshot), renderCharts(snapshot);
});
for (const box of document.querySelectorAll("[data-display]")) {
  box.addEventListener("change", () => setDisplayed(box.dataset.display, box.checked, box));
}
refresh.addEventListener("click", async () => {
  refresh.disabled = true;
  try {
    const result = await mutate("/api/refresh", { source: "all" });
    notify(result.accepted
      ? "Atualização solicitada às fontes autorizadas."
      : result.reason === "cooldown"
        ? "Aguarde o intervalo mínimo antes de atualizar novamente."
        : "Nenhuma fonte autorizada para atualizar.");
    await load();
  } catch {
    notify("Atualização indisponível ou temporariamente limitada.");
  } finally {
    refresh.disabled = false;
  }
});
shutdown.addEventListener("click", async () => {
  shutdown.disabled = true;
  try {
    await mutate("/api/shutdown", {});
    notify("NeuralMeter será encerrado. Pode fechar esta aba.");
  } catch {
    shutdown.disabled = false;
    notify("Não foi possível encerrar servidor local.");
  }
});
fetch("/api/bootstrap", { credentials: "same-origin" })
  .then((response) => response.ok ? response.json() : Promise.reject())
  .then((bootstrap) => { csrf = bootstrap.csrf; return load(); })
  .catch(() => notify("Servidor local não autenticado. Recarregue dashboard."));
setInterval(load, 3000);
