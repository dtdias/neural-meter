// Local SVG charts for the NeuralMeter dashboard. No external libraries or network access.
// Missing values are drawn as "indisponível" and never coerced to zero.

const SVG_NS = "http://www.w3.org/2000/svg";
export const TOKEN_FIELDS = ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"];
export const FIELD_LABELS = {
  input_tokens: "Entrada sem cache",
  output_tokens: "Saída",
  cache_read_tokens: "Cache leitura",
  cache_write_tokens: "Cache gravação",
};
const COUNT = new Intl.NumberFormat("pt-BR");
const COMPACT = new Intl.NumberFormat("pt-BR", { notation: "compact", maximumFractionDigits: 1 });

export function formatCount(value) {
  return Number.isSafeInteger(value) ? COUNT.format(value) : "indisponível";
}

export function formatCompact(value) {
  return Number.isSafeInteger(value) ? COMPACT.format(value) : "—";
}

// Sum of known counters; null when no row contributes evidence (absence is not zero).
export function sumKnown(values) {
  let total = null;
  for (const value of values) {
    if (Number.isSafeInteger(value)) total = (total ?? 0) + value;
  }
  return total;
}

export function totalTokens(metrics) {
  return sumKnown(TOKEN_FIELDS.map((field) => metrics?.[field]));
}

export function cacheHitRatio(metrics) {
  const cacheRead = metrics?.cache_read_tokens;
  const input = metrics?.input_tokens;
  const cacheWrite = metrics?.cache_write_tokens;
  if (!Number.isSafeInteger(cacheRead) || !Number.isSafeInteger(input)) return null;
  const denominator = input + cacheRead + (Number.isSafeInteger(cacheWrite) ? cacheWrite : 0);
  return denominator > 0 ? cacheRead / denominator : null;
}

export function quotaLevel(percent) {
  if (!Number.isFinite(percent)) return "unknown";
  if (percent >= 90) return "critico";
  if (percent >= 70) return "alerta";
  return "ok";
}

function el(name, attributes = {}, children = []) {
  const node = document.createElementNS(SVG_NS, name);
  for (const [key, value] of Object.entries(attributes)) {
    if (value === undefined || value === null) continue;
    // CSS custom properties are not reliable inside presentation attributes; use style.
    if (typeof value === "string" && value.startsWith("var(")) node.style.setProperty(key, value);
    else node.setAttribute(key, String(value));
  }
  for (const child of children) node.append(child);
  return node;
}

function title(text) {
  return el("title", {}, [document.createTextNode(text)]);
}

function tooltip(host) {
  let tip = host.querySelector(".chart-tip");
  if (!tip) {
    tip = document.createElement("div");
    tip.className = "chart-tip";
    tip.setAttribute("role", "tooltip");
    tip.hidden = true;
    host.append(tip);
  }
  const show = (event) => {
    const target = event.target.closest?.("[data-tip]");
    if (!target || !host.contains(target)) return;
    tip.textContent = target.dataset.tip;
    tip.hidden = false;
    const box = host.getBoundingClientRect();
    const rect = target.getBoundingClientRect();
    tip.style.left = `${Math.max(0, rect.left - box.left + rect.width / 2)}px`;
    tip.style.top = `${Math.max(0, rect.top - box.top - 8)}px`;
  };
  const hide = () => {
    tip.hidden = true;
  };
  host.addEventListener("pointerover", show);
  host.addEventListener("pointerout", hide);
  host.addEventListener("focusin", show);
  host.addEventListener("focusout", hide);
  return tip;
}

function clear(host) {
  host.replaceChildren();
}

function summary(host, label, figure = true) {
  // Drawing is decorative for assistive tech and never focusable (data is in the sr-only table,
  // and values are shown on pointer hover). The host is a figure only when it has data to name.
  if (figure) {
    host.setAttribute("role", "figure");
    host.setAttribute("aria-label", label);
  } else {
    host.removeAttribute("role");
    host.removeAttribute("aria-label");
  }
  for (const svg of host.querySelectorAll("svg")) svg.setAttribute("aria-hidden", "true");
}

function appendTable(host, caption, header, rows) {
  // The table lives inside a 1px clipped wrapper: a bare absolutely positioned table keeps its
  // min-content width (nowrap cells), which widens the page and scrolls it horizontally.
  const wrapper = document.createElement("div");
  wrapper.className = "sr-only";
  const table = document.createElement("table");
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  for (const cell of header) {
    const th = document.createElement("th");
    th.scope = "col";
    th.textContent = cell;
    headRow.append(th);
  }
  thead.append(headRow);
  table.append(thead);
  const body = document.createElement("tbody");
  for (const row of rows) {
    const tr = document.createElement("tr");
    for (const cell of row) {
      const td = document.createElement("td");
      td.textContent = cell;
      tr.append(td);
    }
    body.append(tr);
  }
  table.append(body);
  table.setAttribute("aria-label", caption);
  wrapper.append(table);
  host.append(wrapper);
}

// Stacked bars per day. segments: [{ key, label, color, value(day) -> number|null }]
export function stackedBars(host, days, segments, { label, width = 720, height = 240 } = {}) {
  clear(host);
  tooltip(host);
  if (!days.length) {
    const empty = document.createElement("p");
    empty.className = "chart-empty";
    empty.textContent = "Sem série diária";
    host.append(empty);
    return;
  }
  const pad = { top: 14, right: 12, bottom: 30, left: 56 };
  const innerW = width - pad.left - pad.right;
  const innerH = height - pad.top - pad.bottom;
  const totals = days.map((day) => sumKnown(segments.map((segment) => segment.value(day))));
  const max = Math.max(1, ...totals.filter((value) => value !== null));
  const svg = el("svg", { viewBox: `0 0 ${width} ${height}`, class: "chart", preserveAspectRatio: "none" });
  const ticks = 4;
  for (let index = 0; index <= ticks; index += 1) {
    const value = (max * index) / ticks;
    const y = pad.top + innerH - (innerH * index) / ticks;
    svg.append(el("line", { x1: pad.left, x2: width - pad.right, y1: y, y2: y, class: "grid" }));
    svg.append(el("text", { x: pad.left - 8, y: y + 4, "text-anchor": "end", class: "axis" }, [document.createTextNode(formatCompact(Math.round(value)))]));
  }
  const slot = innerW / days.length;
  const barW = Math.max(3, slot * 0.66);
  days.forEach((day, index) => {
    const x = pad.left + index * slot + (slot - barW) / 2;
    const dayTotal = totals[index];
    if (dayTotal === null) {
      const tip = `${day.date}: indisponível (sem contagens)`;
      svg.append(el("rect", { x, y: pad.top + innerH - 2, width: barW, height: 2, class: "unavailable", "data-tip": tip }, [title(tip)]));
    }
    let cursor = pad.top + innerH;
    for (const segment of segments) {
      const value = segment.value(day);
      if (!Number.isSafeInteger(value) || value === 0) continue;
      const h = (value / max) * innerH;
      cursor -= h;
      const tip = `${day.date} · ${segment.label}: ${formatCount(value)}`;
      svg.append(
        el("rect", { x, y: cursor, width: barW, height: Math.max(h, 0.5), fill: segment.color, class: "seg", "data-tip": tip, rx: 2 }, [title(tip)]),
      );
    }
    if (index % Math.ceil(days.length / 6) === 0 || index === days.length - 1) {
      svg.append(el("text", { x: x + barW / 2, y: height - 8, "text-anchor": "middle", class: "axis" }, [document.createTextNode(day.date.slice(5))]));
    }
  });
  host.append(svg);
  summary(host, label);
  appendTable(
    host,
    `${label} · dados tabulares`,
    ["Dia", ...segments.map((segment) => segment.label)],
    days.map((day) => [day.date, ...segments.map((segment) => formatCount(segment.value(day)))]),
  );
}

// Donut of share per item: items [{ label, value }]; null values are excluded and reported.
export function donut(host, items, { label, center = "Total" } = {}) {
  clear(host);
  tooltip(host);
  const known = items.filter((item) => Number.isSafeInteger(item.value) && item.value > 0);
  const total = sumKnown(known.map((item) => item.value));
  const size = 180;
  const radius = 66;
  const circumference = 2 * Math.PI * radius;
  const svg = el("svg", { viewBox: `0 0 ${size} ${size}`, class: "chart donut" });
  svg.append(el("circle", { cx: size / 2, cy: size / 2, r: radius, class: "donut-track" }));
  let offset = 0;
  known.forEach((item, index) => {
    const share = total ? item.value / total : 0;
    const length = share * circumference;
    const tip = `${item.label}: ${formatCount(item.value)} (${Math.round(share * 100)}%)`;
    svg.append(
      el("circle", {
        cx: size / 2,
        cy: size / 2,
        r: radius,
        class: "donut-seg",
        stroke: `var(--chart-${(index % 8) + 1})`,
        "stroke-dasharray": `${length} ${circumference - length}`,
        "stroke-dashoffset": -offset,
        "data-tip": tip,
      }, [title(tip)]),
    );
    offset += length;
  });
  svg.append(el("text", { x: size / 2, y: size / 2 - 2, "text-anchor": "middle", class: "donut-center" }, [document.createTextNode(formatCompact(total))]));
  svg.append(el("text", { x: size / 2, y: size / 2 + 18, "text-anchor": "middle", class: "axis" }, [document.createTextNode(center)]));
  const wrap = document.createElement("div");
  wrap.className = "donut-wrap";
  wrap.append(svg);
  const legend = document.createElement("ul");
  legend.className = "legend";
  // Legend repeats the sr-only table, so it stays out of the accessibility tree.
  legend.setAttribute("aria-hidden", "true");
  for (const [index, item] of items.entries()) {
    const li = document.createElement("li");
    const swatch = document.createElement("span");
    swatch.className = "swatch";
    swatch.style.background = `var(--chart-${(index % 8) + 1})`;
    li.append(swatch, document.createTextNode(`${item.label} · ${formatCount(item.value)}`));
    legend.append(li);
  }
  wrap.append(legend);
  host.append(wrap);
  summary(host, label, known.length > 0);
  appendTable(host, `${label} · dados tabulares`, ["Modelo", "Tokens"], items.map((item) => [item.label, formatCount(item.value)]));
}

export function hourlyBars(host, hours, { label } = {}) {
  clear(host);
  tooltip(host);
  const width = 720;
  const height = 160;
  const pad = { top: 10, right: 8, bottom: 24, left: 8 };
  const innerW = width - pad.left - pad.right;
  const innerH = height - pad.top - pad.bottom;
  const values = hours.map((hour) => totalTokens(hour));
  const max = Math.max(1, ...values.filter((value) => value !== null));
  const svg = el("svg", { viewBox: `0 0 ${width} ${height}`, class: "chart", preserveAspectRatio: "none" });
  const slot = innerW / 24;
  hours.forEach((hour, index) => {
    const value = values[index];
    const x = pad.left + index * slot + slot * 0.15;
    const w = slot * 0.7;
    const tip = `${String(hour.hour).padStart(2, "0")}h · ${value === null ? "indisponível" : formatCount(value)} tokens`;
    if (value === null) {
      svg.append(el("rect", { x, y: pad.top + innerH - 2, width: w, height: 2, class: "unavailable", "data-tip": tip }, [title(tip)]));
      return;
    }
    const h = Math.max((value / max) * innerH, value > 0 ? 1 : 0);
    svg.append(el("rect", { x, y: pad.top + innerH - h, width: w, height: h, class: "seg", fill: "var(--chart-1)", rx: 2, "data-tip": tip }, [title(tip)]));
    if (index % 3 === 0) {
      svg.append(el("text", { x: x + w / 2, y: height - 6, "text-anchor": "middle", class: "axis" }, [document.createTextNode(String(index).padStart(2, "0"))]));
    }
  });
  host.append(svg);
  summary(host, label);
  appendTable(host, `${label} · dados tabulares`, ["Hora", "Tokens"], hours.map((hour, index) => [String(index).padStart(2, "0"), values[index] === null ? "indisponível" : formatCount(values[index])]));
}

// Circular quota gauge with level colour; percent null renders "—" (unknown).
export function ring(percent, { label, reset } = {}) {
  const level = quotaLevel(percent);
  const size = 84;
  const radius = 34;
  const circumference = 2 * Math.PI * radius;
  const svg = el("svg", { viewBox: `0 0 ${size} ${size}`, class: `ring ring-${level}`, role: "img", "aria-label": `${label}: ${percent === null || !Number.isFinite(percent) ? "desconhecido" : `${percent}% utilizado`}` });
  svg.append(el("circle", { cx: size / 2, cy: size / 2, r: radius, class: "ring-track" }));
  if (Number.isFinite(percent)) {
    const clamped = Math.max(0, Math.min(100, percent));
    svg.append(el("circle", { cx: size / 2, cy: size / 2, r: radius, class: "ring-value", "stroke-dasharray": `${(clamped / 100) * circumference} ${circumference}`, transform: `rotate(-90 ${size / 2} ${size / 2})` }));
  }
  // Percentage is printed once in the card text; the ring is a graphic summary only.
  return svg;
}
