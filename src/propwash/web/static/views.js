/**
 * Views: DOM for turns, tool chips, findings cards, attachment chips and the
 * conversation list. They render from plain display-state objects (the same ones
 * store.js saves), so a conversation re-renders identically after a reload.
 *
 * Handlers come in from app.js; views never touch the network or storage themselves.
 */

import { h, icon, replace, spinner } from "./dom.js";
import { renderInto, streamRenderer, safeHref } from "./markdown.js";
import * as fmt from "./format.js";

// ---------------------------------------------------------------------------- plots

/**
 * A plain <img>: plot URLs are exempt from the access token (an <img> can't send one; the
 * 128-bit file id in the URL is the capability). Uploads expire, so old conversations'
 * plots turn into a short note instead of a broken image.
 */
export function plotFigure(url) {
  const name = url.split(/[/#]/).pop().replace(/\.png$/, "").replace(/[_-]+/g, " ");
  const img = h("img", { src: url, alt: `Plot: ${name}`, loading: "lazy", decoding: "async" });
  const link = h("a", { href: url, target: "_blank", rel: "noopener noreferrer", class: "plot-link", title: "Open full size" }, img);
  const fig = h("figure", { class: "plot" }, link, h("figcaption", { text: name }));
  img.addEventListener("error", () => {
    fig.replaceChildren(h("div", { class: "plot-missing", text: `Plot unavailable: ${name}. Uploaded files and their plots expire after a while.` }));
  }, { once: true });
  return fig;
}

function plotsStrip(urls) {
  if (!urls?.length) return null;
  return h("div", { class: "plots" }, urls.map((u) => plotFigure(u)));
}

// ---------------------------------------------------------------------------- user turn

export function userTurnView(turn) {
  const ctx = turn.context?.firmware ? [fmt.firmwareLabel(turn.context.firmware), turn.context.version].filter(Boolean).join(" ") : "";
  return h("article", { class: "turn turn-user", dataset: { turnId: turn.id }, "aria-label": "Your message" },
    h("div", { class: "turn-label" }, h("span", { class: "label", text: "You" }), ctx ? h("span", { class: "label dim", text: ctx }) : null),
    turn.text ? h("div", { class: "user-text", text: turn.text }) : null,
    turn.attachments?.length
      ? h("ul", { class: "turn-attachments", "aria-label": "Attachments" }, turn.attachments.map((a) =>
        h("li", { class: "att-mini" }, icon(a.source === "usb" ? "usb" : a.source === "paste" ? "paste" : "file"),
          h("span", { class: "att-mini-name", text: a.name }),
          h("span", { class: "dim", text: [fmt.kindLabel(a.kind), a.log_index ? `log ${a.log_index}` : "", fmt.formatBytes(a.size)].filter(Boolean).join(" · ") }))))
      : null);
}

// ---------------------------------------------------------------------------- assistant turn

function prettyJson(v) {
  try {
    const s = JSON.stringify(v, null, 2);
    return s.length > 20000 ? `${s.slice(0, 20000)}\n…` : s;
  } catch {
    return String(v);
  }
}

export class AssistantView {
  /**
   * handlers: {onRetry(turn), onSettings(errorBlock), fileNames() -> {file_id: name}, onScroll()}
   */
  constructor(turn, handlers) {
    this.turn = turn;
    this.handlers = handlers;
    this.blockEls = [];
    this.renderers = new Map();  // text block index -> streamRenderer
    this.thoughts = new Map();   // thinking block index -> streamRenderer (used while expanded)
    this.blocksEl = h("div", { class: "blocks" });
    this.liveEl = h("div", { class: "live-edge", hidden: true }, spinner(), h("span", { class: "label", text: "Working" }));
    this.sourcesEl = h("section", { class: "sources", hidden: true, "aria-label": "Sources" });
    this.footEl = h("footer", { class: "turn-foot" });
    this.statusEl = h("div", { class: "turn-status" });
    this.modelEl = h("span", { class: "label dim" });
    this.el = h("article", { class: "turn turn-assistant", dataset: { turnId: turn.id }, "aria-label": "propwash answer" },
      h("div", { class: "turn-label" }, h("span", { class: "label accent", text: "propwash" }), this.modelEl),
      this.blocksEl, this.liveEl, this.statusEl, this.sourcesEl, this.footEl);
    this.render();
  }

  /**
   * Bring the DOM in line with the turn. `index` limits block work to one block (the one
   * a delta touched); -1 skips blocks and only refreshes the header, sources and footer.
   */
  render(index = null) {
    const t = this.turn;
    this.modelEl.textContent = t.model ? fmt.modelLabel(t.model) : "";
    const blocks = t.blocks || [];
    if (index === null) {
      for (let i = 0; i < blocks.length; i++) this.#renderBlock(i);
    } else if (index >= 0 && index < blocks.length) {
      this.#renderBlock(index);
    }
    // blocks never shrink during a turn, but keep this robust for re-renders
    while (this.blockEls.length > blocks.length) this.blockEls.pop()?.remove();
    this.#renderLive();
    this.#renderStatus();
    this.#renderSources();
    this.#renderFoot();
    this.el.setAttribute("aria-busy", t.status === "streaming" ? "true" : "false");
  }

  /** Render any throttled text immediately (end of stream, or before a tool chip). */
  flush() {
    for (const r of this.renderers.values()) r.flush();
  }

  #renderBlock(i) {
    const b = this.turn.blocks[i];
    let el = this.blockEls[i];
    const fresh = !el || el.dataset.type !== b.type;
    if (fresh) {
      const next = this.#createBlock(b, i);
      if (el) el.replaceWith(next);
      else this.blocksEl.append(next);
      this.blockEls[i] = next;
      el = next;
    }
    this.#updateBlock(el, b, i, fresh);
  }

  #createBlock(b, i) {
    switch (b.type) {
      case "text": {
        const md = h("div", { class: "md" });
        const el = h("div", { class: "block block-text", dataset: { type: "text" } }, md);
        this.renderers.set(i, streamRenderer(md, { onRender: () => this.handlers.onScroll?.() }));
        return el;
      }
      case "thinking": {
        const line = h("span", { class: "thinking-line" });
        const body = h("div", { class: "md thinking-body" });
        const d = h("details", { class: "thinking" },
          h("summary", null, h("span", { class: "thinking-mark", "aria-hidden": "true" }), h("span", { class: "label", text: "Thinking" }), line),
          body);
        // Rendered only while open: most people never expand it.
        const r = streamRenderer(body);
        this.thoughts.set(i, r);
        d.addEventListener("toggle", () => {
          if (!d.open) return;
          r.set(this.turn.blocks[i]?.text ?? "");
          r.flush();
        });
        return h("div", { class: "block block-thinking", dataset: { type: "thinking" } }, d);
      }
      case "tool": {
        const status = h("span", { class: "chip-status", "aria-hidden": "true" });
        const verb = h("span", { class: "chip-verb" });
        const detail = h("span", { class: "chip-detail" });
        const tag = b.server ? h("span", { class: "chip-tag", text: "web" }) : null;
        const body = h("div", { class: "chip-body" });
        const d = h("details", { class: "chip" }, h("summary", null, status, verb, detail, tag), body);
        return h("div", { class: "block block-tool", dataset: { type: "tool" } }, d);
      }
      case "notice":
        return h("div", { class: "block block-notice", role: "note", dataset: { type: "notice" } },
          h("span", { class: "label", text: "Note" }), h("span", { class: "notice-text" }));
      case "error":
        return h("div", { class: "block block-error", role: "alert", dataset: { type: "error" } },
          h("span", { class: "label", text: "Error" }), h("span", { class: "error-text" }), h("span", { class: "error-actions" }));
      default:
        return h("div", { class: "block", dataset: { type: b.type } });
    }
  }

  #updateBlock(el, b, i, fresh) {
    const t = this.turn;
    const last = i === t.blocks.length - 1;
    if (b.type === "text") {
      const r = this.renderers.get(i);
      if (fresh || r.text !== b.text) r.set(b.text);
      // Settled blocks render now; the live one waits for the next frame.
      if (r.pending && (fresh || t.status !== "streaming" || !last)) r.flush();
    } else if (b.type === "thinking") {
      const active = t.status === "streaming" && last;
      const d = el.firstChild;
      d.classList.toggle("active", active);
      d.querySelector(".label").textContent = active ? "Thinking" : "Thought";
      d.querySelector(".thinking-line").textContent = fmt.latestLine(b.text);
      if (d.open) this.thoughts.get(i)?.set(b.text);
    } else if (b.type === "tool") {
      this.#updateTool(el, b);
    } else if (b.type === "notice") {
      el.querySelector(".notice-text").textContent = b.message;
    } else if (b.type === "error") {
      el.querySelector(".error-text").textContent = b.message;
      const actions = el.querySelector(".error-actions");
      actions.replaceChildren();
      if (b.settings) actions.append(h("button", { type: "button", class: "btn small", text: "Open settings", onclick: () => this.handlers.onSettings?.(b) }));
      if (b.retryAfter) actions.append(h("span", { class: "dim", text: `Retry in ${fmt.formatWait(b.retryAfter)}.` }));
    }
  }

  #updateTool(el, b) {
    const d = el.firstChild;
    const running = b.status === "running";
    d.classList.toggle("running", running);
    d.classList.toggle("failed", b.status === "failed");
    d.classList.toggle("ok", b.status === "ok");
    const status = d.querySelector(".chip-status");
    status.replaceChildren(running ? spinner() : icon(b.status === "failed" ? "x" : "check", "icon tiny"));
    d.querySelector(".chip-verb").textContent = fmt.toolVerb(b.name, running) + (b.status === "failed" ? " (failed)" : "");
    const detail = b.summary || fmt.toolInputSummary(b.name, b.input, this.handlers.fileNames?.() ?? {});
    d.querySelector(".chip-detail").textContent = detail;
    d.querySelector("summary").setAttribute("aria-label",
      `${fmt.toolVerb(b.name, running)}${b.status === "failed" ? ", failed" : ""}${detail ? `: ${detail}` : ""}`);
    const body = d.querySelector(".chip-body");
    const stamp = `${b.status}|${b.summary ?? ""}`;
    if (body.dataset.stamp !== stamp) {
      body.dataset.stamp = stamp;
      replace(body,
        h("div", { class: "label", text: `Input · ${b.name}` }),
        h("pre", { class: "json", text: prettyJson(b.input ?? {}) }),
        b.summary ? h("div", { class: "label", text: b.status === "failed" ? "Error" : "Result" }) : null,
        b.summary ? h("p", { class: "chip-summary", text: b.summary }) : null);
    }
    const plotsWanted = (b.plots || []).join("|");
    const existing = el.querySelector(":scope > .plots");
    if ((existing?.dataset.urls ?? "") !== plotsWanted) {
      existing?.remove();
      const strip = plotsStrip(b.plots);
      if (strip) {
        strip.dataset.urls = plotsWanted;
        el.append(strip);
      }
    }
  }

  #renderLive() {
    const t = this.turn;
    const lastBlock = t.blocks?.at(-1);
    // Show "Working" while streaming and nothing else signals activity at the live edge.
    const busy = t.status === "streaming" && (!lastBlock || (lastBlock.type === "tool" && lastBlock.status !== "running"));
    this.liveEl.hidden = !busy;
  }

  #renderStatus() {
    const t = this.turn;
    this.statusEl.replaceChildren();
    if (t.status === "stopped" || t.status === "error" || t.status === "interrupted") {
      const msg = t.status === "stopped"
        ? (t.historyAppended ? "Stopped." : "Stopped. This exchange isn't part of what the model sees next turn.")
        : t.status === "interrupted" ? "The answer didn't finish." : "";
      if (msg) this.statusEl.append(h("span", { class: "dim", text: msg }));
      if (t.retryable && this.handlers.onRetry) {
        this.statusEl.append(h("button", { type: "button", class: "btn small", onclick: () => this.handlers.onRetry(t) }, icon("retry"), "Retry"));
      }
    }
    this.statusEl.hidden = !this.statusEl.childElementCount;
  }

  #renderSources() {
    const sources = (this.turn.sources || []).filter((s) => safeHref(s.url));
    const stamp = sources.map((s) => s.url).join("\n");
    if (this.sourcesEl.dataset.stamp === stamp) return;
    this.sourcesEl.dataset.stamp = stamp;
    this.sourcesEl.hidden = !sources.length;
    if (!sources.length) return;
    replace(this.sourcesEl,
      h("h3", { class: "label", text: "Sources" }),
      h("ol", { class: "source-list" }, sources.map((s) => {
        const href = safeHref(s.url);
        let host = "";
        try { host = new URL(href).host.replace(/^www\./, ""); } catch { /* keep empty */ }
        return h("li", null,
          h("a", { href, target: "_blank", rel: "noopener noreferrer", text: s.title || href }),
          s.kind ? h("span", { class: "source-kind", text: String(s.kind).replace(/_/g, " ") }) : null,
          host ? h("span", { class: "source-host", text: host }) : null);
      })));
  }

  #renderFoot() {
    const t = this.turn;
    const u = fmt.usageSummary(t.usage);
    const stamp = `${t.status}|${u?.text ?? ""}`;
    if (this.footEl.dataset.stamp === stamp) return;
    this.footEl.dataset.stamp = stamp;
    this.footEl.replaceChildren();
    if (t.status === "streaming") return;
    if (u) this.footEl.append(h("span", { class: "usage", title: u.title, text: u.text }));
    const text = (t.blocks || []).filter((b) => b.type === "text").map((b) => b.text).join("\n\n").trim();
    if (text) {
      this.footEl.append(h("button", {
        type: "button", class: "btn ghost small", dataset: { action: "copy-answer" }, "aria-label": "Copy answer as Markdown",
      }, icon("copy"), "Copy"));
    }
  }
}

// ---------------------------------------------------------------------------- blackbox doctor

const VERDICT_ICON = { critical: "alert", problems: "alert", minor: "check", healthy: "check", no_flight: "info", error: "alert" };
const SEV_WORD = { critical: "Critical", problem: "Problem", minor: "Minor" };

function cliBlock(lines, label = "cli") {
  return h("div", { class: "codeblock" },
    h("div", { class: "codeblock-bar" }, h("span", { class: "codeblock-lang", text: label }),
      h("button", { type: "button", class: "copy-btn", dataset: { action: "copy-code" }, text: "Copy" })),
    h("pre", null, h("code", { text: lines.join("\n") })));
}

function plotFor(urls, kind) {
  return kind ? (urls || []).find((u) => u.endsWith(`_${kind}.png`)) : undefined;
}

function issueView(issue, plots, open) {
  const plot = plotFor(plots, issue.plot);
  const body = h("div", { class: "issue-body" },
    issue.what ? h("p", { class: "issue-what" }, h("span", { class: "label", text: "What the log shows" }), h("span", { text: issue.what })) : null,
    issue.why ? h("p", { class: "issue-why" }, h("span", { class: "label", text: "What it means" }), h("span", { text: issue.why })) : null,
    issue.causes.length ? h("div", { class: "issue-causes" }, h("span", { class: "label", text: "Likely causes" }),
      h("ul", null, issue.causes.map((c) => h("li", { text: c })))) : null,
    issue.fixes.length ? h("div", { class: "issue-fixes" }, h("span", { class: "label", text: "What to do" }),
      h("ol", null, issue.fixes.map((f) => h("li", { class: f.alt ? "fix alt" : "fix" },
        h("p", { text: f.text }),
        f.cli.length ? cliBlock(f.cli) : null,
        f.note ? h("p", { class: "fix-note", text: f.note }) : null)))) : null,
    plot ? plotFigure(plot) : null);
  return h("li", { class: `issue sev-${issue.severity}` },
    h("details", { open: open || null },
      h("summary", { class: "issue-head" },
        h("span", { class: "sev", text: SEV_WORD[issue.severity] || issue.severity }),
        h("span", { class: "issue-title", text: issue.title }),
        issue.times.length && !issue.title.includes(issue.times[0])
          ? h("span", { class: "issue-time", text: `at ${issue.times.slice(0, 3).join(", ")}` }) : null,
        issue.lowConfidence ? h("span", { class: "issue-conf", title: "Few usable stretches of flight for this measurement", text: "low confidence" }) : null),
      body));
}

function doctorBody(c, turn, handlers) {
  const d = c.diagnosis;
  const out = [];
  out.push(h("div", { class: `verdict verdict-${d.level}`, role: "status" },
    icon(VERDICT_ICON[d.level] || "info", "icon verdict-icon"),
    h("div", null, h("p", { class: "verdict-title", text: d.title }), d.summary ? h("p", { class: "verdict-summary", text: d.summary }) : null)));
  if (c.stats?.length) {
    out.push(h("dl", { class: "stats" }, c.stats.map((s) => h("div", { class: "stat" }, h("dt", { text: s.label }), h("dd", { text: s.value })))));
  }
  if (c.logs?.length > 1 && handlers.onPickLog) {
    // one log per arm: let the pilot open another one (a fresh report below)
    const current = turn.attachment?.log_index ?? c.logIndex;
    const label = `${c.logs.length} logs in this file (one per arm)`;
    out.push(c.logs.length <= 8
      ? h("div", { class: "log-picker", role: "group", "aria-label": label }, h("span", { class: "label", text: label }),
        c.logs.map((l) => h("button", {
          type: "button", class: `log-chip${l.index === current ? " active" : ""}`, "aria-pressed": l.index === current ? "true" : "false",
          title: logLabel(l), text: `Log ${l.index}`, onclick: () => handlers.onPickLog(turn, l.index),
        })))
      : h("label", { class: "log-picker" }, h("span", { class: "label", text: label }),
        h("span", { class: "select" }, h("select", {
          "aria-label": "Diagnose another log",
          onchange: (e) => { const i = Number(e.target.value); if (i && i !== current) handlers.onPickLog(turn, i); },
        }, c.logs.map((l) => h("option", { value: String(l.index), selected: l.index === current, text: logLabel(l) }))))));
  }
  if (d.issues.length) {
    out.push(h("ol", { class: "issues", "aria-label": "Problems found, most important first" },
      d.issues.map((i, k) => issueView(i, c.plots, k < 2 || i.severity === "critical"))));
  }
  if (d.plan) {
    out.push(h("section", { class: "plan" },
      h("h4", { class: "plan-title", text: "Suggested CLI changes" }),
      h("p", { class: "dim", text: d.plan.note }),
      cliBlock(d.plan.cli, d.firmware || "cli")));
  }
  if (d.healthy.length) {
    out.push(h("section", { class: "healthy" }, h("h4", { text: "Looks good" }),
      h("ul", null, d.healthy.map((x) => h("li", null, icon("check"), h("span", { text: x }))))));
  }
  if (d.nextLog.length) {
    out.push(h("details", { class: "card-details next-log" }, h("summary", { text: "For a better diagnosis next time" }),
      h("ul", null, d.nextLog.map((t) => h("li", null, h("p", { text: t.text }), t.cli.length ? cliBlock(t.cli) : null)))));
  }
  return out;
}

// ---------------------------------------------------------------------------- findings card

function evidenceText(e) {
  if (e === null || e === undefined) return "";
  return typeof e === "string" ? e : prettyJson(e);
}

/**
 * handlers: {onAsk(turn), onCancel(turn)}
 * turn: {role:"analysis", status:"running"|"done"|"error", card, attachment, started, raw?}
 */
export function analysisTurnView(turn, handlers) {
  const a = turn.attachment || {};
  const el = h("article", { class: "turn turn-analysis", dataset: { turnId: turn.id }, "aria-label": `Analysis of ${a.name || "attachment"}` });
  const card = h("section", { class: "card findings-card" });
  el.append(card);

  if (turn.status === "running") {
    const elapsed = h("span", { class: "dim elapsed" });
    const tick = () => { elapsed.textContent = fmt.formatDuration((Date.now() - (turn.started || Date.now())) / 1000); };
    tick();
    const timer = setInterval(() => (turn.status === "running" && el.isConnected ? tick() : clearInterval(timer)), 1000);
    card.append(
      h("header", { class: "card-head" },
        h("div", null, h("span", { class: "label", text: a.kind === "blackbox" ? "Blackbox doctor" : "Analyzing without AI" }), h("h3", { class: "card-title", text: a.name || "attachment" })),
        h("span", { class: "badge", text: fmt.kindLabel(a.kind) })),
      h("div", { class: "card-running", role: "status" }, spinner(),
        h("span", { class: "run-status", text: turn.progress || (a.kind === "blackbox" ? "Decoding the log and checking tune, noise, motors and battery" : "Running the analyzer") }), elapsed,
        h("button", { type: "button", class: "btn small ghost", text: "Cancel", onclick: () => handlers.onCancel?.(turn) })));
    return el;
  }

  const c = turn.card || {};
  const counts = { err: 0, warn: 0, info: 0, ok: 0 };
  for (const f of c.findings || []) counts[f.severity] = (counts[f.severity] ?? 0) + 1;

  card.append(h("header", { class: "card-head" },
    h("div", null,
      h("span", { class: "label", text: c.title || "Analysis" }),
      h("h3", { class: "card-title", text: c.name || a.name || "" }),
      c.headline ? h("p", { class: "card-headline", text: c.headline }) : null),
    h("span", { class: "badge", title: "Computed by propwash's analyzers; no model involved", text: "No AI" })));

  if (turn.status === "error" || c.error) {
    card.append(h("div", { class: "card-error", role: "alert" },
      h("span", { class: "label", text: "Couldn't analyze" }), h("p", { text: c.error || turn.error || "Unknown error" })));
    if (c.logs?.length > 1 && handlers.onPickLog && a.file_id) {
      card.append(h("p", { class: "dim", text: "This file holds several logs (one per arm). Pick another:" }),
        h("ul", { class: "log-list" }, c.logs.slice(0, 50).map((l) => h("li", null,
          h("button", { type: "button", class: "link-btn", text: logLabel(l), onclick: () => handlers.onPickLog(turn, l.index) })))));
    } else if (c.logs?.length > 1) {
      card.append(h("p", { class: "dim", text: "Logs in this file (pick one on the attachment and analyze again):" }),
        h("ul", { class: "log-list" }, c.logs.map((l) => h("li", { text: logLabel(l) }))));
    }
  }

  const doctor = c.diagnosis && !c.error && turn.status !== "error";
  if (doctor) {
    card.append(...doctorBody(c, turn, handlers));
  } else if (c.stats?.length) {
    card.append(h("dl", { class: "stats" }, c.stats.map((s) => h("div", { class: "stat" }, h("dt", { text: s.label }), h("dd", { text: s.value })))));
  }

  const findingsHost = doctor && c.findings?.length
    ? h("details", { class: "card-details measurements" }, h("summary", { text: `All measurements (${c.findings.length})` }))
    : card;
  if (findingsHost !== card) card.append(findingsHost);
  if (c.findings?.length) {
    const parts = [["err", "error"], ["warn", "warning"], ["info", "info"], ["ok", "ok"]]
      .filter(([k]) => counts[k])
      .map(([k, word]) => h("span", {
        class: `sev-count sev-${k}`, text: `${counts[k]} ${word}${counts[k] > 1 && k !== "info" && k !== "ok" ? "s" : ""}`,
      }));
    findingsHost.append(h("div", { class: "sev-summary" }, parts));
    findingsHost.append(h("ol", { class: "findings" }, c.findings.map((f) => {
      const ev = evidenceText(f.evidence);
      return h("li", { class: `finding sev-${f.severity}` },
        h("div", { class: "finding-head" },
          h("span", { class: "sev", text: fmt.severityLabel(f.severity) }),
          f.area ? h("span", { class: "area", text: f.area.replace(/_/g, " ") }) : null),
        h("p", { class: "finding-msg", text: f.message }),
        f.interpretation ? h("p", { class: "finding-why", text: f.interpretation }) : null,
        ev || f.ref ? h("div", { class: "finding-more" },
          ev ? h("details", null, h("summary", { text: "Evidence" }), h("pre", { class: "json", text: ev })) : null,
          f.ref ? h("a", { href: f.ref, target: "_blank", rel: "noopener noreferrer", class: "ref-link", text: "Reference" }) : null) : null);
    })));
  } else if (!c.error && turn.status !== "error") {
    card.append(h("p", { class: "dim", text: "No findings." }));
  }

  for (const d of c.details || []) {
    card.append(h("details", { class: "card-details" }, h("summary", { text: d.label }),
      h("div", { class: "table-scroll" }, h("table", { class: "kv" },
        h("tbody", null, d.rows.map(([k, v]) => h("tr", null, h("th", { text: k }), h("td", { text: v }))))))));
  }
  // the log picker says it in the doctor view; the analyzer's note is worded for the model
  for (const n of c.notes || []) if (!(doctor && /^file has \d+ logs/.test(n))) card.append(h("p", { class: "card-note", text: n }));
  const strip = plotsStrip(c.plots);
  if (strip) card.append(doctor ? h("details", { class: "card-details" }, h("summary", { text: `Plots (${c.plots.length})` }), strip) : strip);

  const foot = h("footer", { class: "card-foot" });
  if (handlers.onAsk && !c.error && turn.status !== "error") {
    foot.append(h("button", { type: "button", class: "btn small", onclick: () => handlers.onAsk(turn) }, icon("spark"),
      doctor ? "Ask Claude about this flight" : "Ask about these findings"));
  }
  if (turn._raw) {  // kept in memory only; not persisted
    foot.append(h("details", { class: "raw" }, h("summary", { text: "Raw JSON" }), h("pre", { class: "json", text: prettyJson(turn._raw) })));
  }
  if (foot.childElementCount) card.append(foot);
  return el;
}

export function logLabel(l) {
  const bits = [`Log ${l.index}`];
  if (Number.isFinite(l.duration_s)) bits.push(fmt.formatDuration(l.duration_s));
  if (Number.isFinite(l.size_bytes)) bits.push(fmt.formatBytes(l.size_bytes));
  if (l.craft) bits.push(l.craft);
  return bits.join(" · ");
}

// ---------------------------------------------------------------------------- composer attachments

/**
 * att: {localId, status:"uploading"|"ready"|"error", progress, name, size, kind, file_id?,
 *       logs?, log_index?, text?, source?:"usb"|"paste"|"file", error?}
 * handlers: {onRemove, onAnalyze, onAsk, onLogChange}
 */
export function attachmentChip(att, handlers) {
  const kind = att.status === "uploading" ? "Uploading" : att.status === "error" ? "Failed" : fmt.kindLabel(att.kind);
  const chip = h("div", { class: `att att-${att.status}${att.kind === "unknown" ? " att-unknown" : ""}`, role: "listitem", dataset: { id: att.localId } },
    h("span", { class: "att-icon" }, icon(att.source === "usb" ? "usb" : att.source === "paste" ? "paste" : "file")),
    h("span", { class: "att-text" },
      h("span", { class: "att-name", title: att.name, text: att.name }),
      h("span", { class: "att-meta" }, h("span", { class: "label", text: kind }), att.size ? ` ${fmt.formatBytes(att.size)}` : "")));
  if (att.status === "uploading") {
    chip.append(h("progress", { class: "att-progress", max: "1", value: String(att.progress ?? 0), "aria-label": `Uploading ${att.name}` }));
  }
  if (att.status === "error") {
    chip.append(h("span", { class: "att-errmsg", role: "alert", text: att.error || "Upload failed" }));
  }
  if (att.status === "ready" && att.kind === "blackbox" && att.logs?.length > 1) {
    const sel = h("select", { class: "att-log", "aria-label": `Log to use from ${att.name}` },
      h("option", { value: "", text: `Largest of ${att.logs.length} logs` }),
      att.logs.map((l) => h("option", { value: String(l.index), text: logLabel(l) })));
    sel.value = att.log_index ? String(att.log_index) : "";
    sel.addEventListener("change", () => handlers.onLogChange?.(att, sel.value ? Number(sel.value) : null));
    chip.append(h("span", { class: "chev" }, sel));
  }
  if (att.status === "ready") {
    const canAnalyze = ["blackbox", "ardupilot", "cli", "cli_text"].includes(att.kind);
    chip.append(h("button", {
      type: "button", class: "btn small", disabled: !canAnalyze, "aria-label": `Analyze ${att.name} without AI`,
      title: canAnalyze ? "Run propwash's analyzer directly; no API key needed" : "Not recognized as a blackbox log, ArduPilot log or CLI dump",
      onclick: () => handlers.onAnalyze?.(att),
    }, "Analyze"));
    if (att.source === "usb" || att.source === "paste") {
      chip.append(h("button", { type: "button", class: "btn small", "aria-label": `Ask about ${att.name}`, onclick: () => handlers.onAsk?.(att) }, "Ask"));
    }
  }
  chip.append(h("button", { type: "button", class: "icon-btn att-remove", "aria-label": `Remove ${att.name}`, onclick: () => handlers.onRemove?.(att) }, icon("x")));
  return chip;
}

// ---------------------------------------------------------------------------- conversation list

/** handlers: {onOpen(id), onRename(id, title), onDelete(meta)} */
export function conversationItem(meta, active, handlers) {
  const open = h("button", { type: "button", class: "conv-open", title: meta.title, "aria-current": active ? "page" : null, onclick: () => handlers.onOpen(meta.id) },
    h("span", { class: "conv-title", text: meta.title || "New chat" }));
  const li = h("li", { class: `conv${active ? " active" : ""}`, dataset: { id: meta.id } }, open);

  const startRename = () => {
    const input = h("input", { class: "conv-rename", type: "text", value: meta.title, maxlength: "120", "aria-label": "Conversation name" });
    let done = false;
    const finish = (save) => {
      if (done) return;
      done = true;
      const v = input.value.trim();
      if (save && v && v !== meta.title) handlers.onRename(meta.id, v);
      else handlers.onRename(meta.id, null);  // re-render without change
    };
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); finish(true); }
      else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); finish(false); }
    });
    input.addEventListener("blur", () => finish(true));
    li.replaceChildren(input);
    input.focus();
    input.select();
  };

  li.append(h("div", { class: "conv-actions" },
    h("button", { type: "button", class: "icon-btn", "aria-label": `Rename “${meta.title}”`, title: "Rename", onclick: startRename }, icon("pencil")),
    h("button", { type: "button", class: "icon-btn", "aria-label": `Delete “${meta.title}”`, title: "Delete", onclick: () => handlers.onDelete(meta) }, icon("trash"))));
  return li;
}
