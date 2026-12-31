// IntelliHR AI Assistant: threads, SSE streaming, structured citations, task cards,
// and interactive server-bound Confirm / Cancel cards for leave actions.
import { api, streamChat } from "./api.js";
import { app } from "./state.js";
import { avatar, firstName, fmtDue, h, icon, renderMarkdown, statusLabel, toast } from "./ui.js";

const SUGGESTIONS = {
  employee: [
    ["book", "Earned leave policy", "What is the company's earned leave policy?"],
    ["calendar", "My leave balances", "How many leaves do I have remaining?"],
    ["shield", "Check eligibility", "Can I take 3 days of earned leave from 2027-01-25 to 2027-01-27?"],
    ["send", "Apply for leave", "Apply for earned leave from January 25 to January 27."],
  ],
  manager: [
    ["users", "Team pending requests", "Show pending leave requests from my team"],
    ["check", "Approve a leave request", "Approve leave request LV-27001."],
    ["book", "Approval policy", "Explain the company leave approval workflow"],
    ["calendar", "My own balances", "Am I on probation, and how many earned leaves do I have?"],
  ],
  hr: [
    ["users", "Company leave requests", "Show pending team leave requests"],
    ["book", "WFH guidelines", "What are the work from home eligibility rules?"],
    ["shield", "Check employee profile", "Show Ananya Rao's employee profile"],
    ["list", "Pending tasks", "Show my pending tasks"],
  ],
};

const RETRY_LABELS = {
  rewriting_query: "Refining policy search query…",
  revising_answer: "Verifying answer grounding…",
};

function argsPreview(args = {}) {
  return Object.entries(args)
    .filter(([, v]) => v != null && v !== "")
    .slice(0, 4)
    .map(([k, v]) => `${k}=${typeof v === "string" ? v.slice(0, 24) : JSON.stringify(v).slice(0, 24)}`)
    .join(", ");
}

function taskCard(tool, result) {
  if (!result || !["assign_task", "update_task", "query_tasks"].includes(tool)) return null;
  if (result.error) {
    return h("div", { class: "tcard" },
      h("div", { class: "tcard-head" }, h("span", { html: icon("alert") }), "Task tool error"),
      h("div", { class: "trow" }, result.error),
    );
  }
  const goTasks = h("a", { style: "color:var(--accent);font-weight:500", href: "#/tasks" }, "Open Tasks →");
  const rows = (list) => list.slice(0, 6).map((t) => h("div", { class: "trow" },
    h("b", null, `#${t.id}`),
    h("span", { style: "flex:1" }, t.title),
    h("small", { class: "muted" }, fmtDue(t.due_date)),
    h("span", { class: "stage-chip" }, statusLabel[t.status] || t.status),
    t.assigned_to ? h("span", { style: "display:inline-flex;align-items:center;gap:5px" }, avatar(t.assigned_to.name, 22), t.assigned_to.name) : null,
  ));
  if (tool === "assign_task") {
    return h("div", { class: "tcard" },
      h("div", { class: "tcard-head" }, h("span", { html: icon("check") }), `${result.count || 0} task(s) assigned`),
      rows(result.tasks || []),
      h("div", { class: "tcard-foot" }, h("span", { class: "muted" }, "In-app notifications sent"), goTasks),
    );
  }
  if (tool === "update_task" && result.task) {
    return h("div", { class: "tcard" },
      h("div", { class: "tcard-head" }, h("span", { html: icon("check") }), `Task #${result.task.id} updated`),
      rows([result.task]),
      h("div", { class: "tcard-foot" }, h("span", { class: "muted" }, (result.changes || []).join(" · ")), goTasks),
    );
  }
  if (tool === "query_tasks") {
    const list = result.tasks || [];
    return h("div", { class: "tcard" },
      h("div", { class: "tcard-head" }, h("span", { html: icon("list") }), `${result.count ?? list.length} task(s)`),
      list.length ? rows(list) : h("div", { class: "trow muted" }, "No matching tasks found."),
      h("div", { class: "tcard-foot" }, h("span", null, ""), goTasks),
    );
  }
  return null;
}

export async function mount(root, params) {
  const user = app.user;
  let threads = [];
  let activeId = null;
  let filter = "";
  let abort = null;
  let streaming = false;
  let activeConfirmCard = null;

  const threadList = h("div", { class: "chat-threads", role: "list" });
  const search = h("input", {
    class: "input", type: "search", placeholder: "Search conversations…", "aria-label": "Search conversations",
    oninput: (e) => { filter = e.target.value.toLowerCase(); renderThreads(); },
  });
  const side = h("aside", { class: "chat-side", "aria-label": "Conversations" },
    h("div", { class: "chat-side-top" },
      h("button", { class: "btn btn-primary btn-sm", type: "button", onclick: () => { newChat(); closeSide(); }, html: icon("plus") + " New chat" }),
      search,
    ),
    threadList,
  );

  const titleEl = h("h2", null, "New conversation");
  const scroller = h("div", { class: "chat-scroll", role: "log", "aria-live": "polite" });
  const input = h("textarea", {
    rows: 1, placeholder: "Ask HR policy questions, check balances, verify eligibility, or request/approve leave…",
    "aria-label": "Chat message",
    onkeydown: (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); } },
    oninput: () => { autosize(); syncSend(); },
  });
  const sendBtn = h("button", {
    class: "btn btn-primary btn-sm", type: "button", "aria-label": "Send",
    onclick: () => (streaming ? abort?.abort() : submit()),
    html: icon("send"),
  });
  const shell = h("section", { class: "chat-shell" },
    side,
    h("div", { class: "chat-main" },
      h("div", { class: "chat-bar" },
        h("div", { style: "display:flex;align-items:center;gap:8px;min-width:0" },
          h("button", { class: "btn btn-ghost btn-sm chat-side-btn", type: "button", onclick: () => shell.classList.toggle("side-open"), html: icon("menu") + " Chats" }),
          titleEl,
        ),
        h("span", { class: "badge badge-approved" }, "Connected"),
      ),
      scroller,
      h("div", { class: "composer-wrap" },
        h("div", { class: "composer" }, input, sendBtn),
        h("p", { class: "composer-hint" }, "Policy answers cite ingested PDFs; write operations require explicit confirmation."),
      ),
    ),
  );
  root.replaceChildren(shell);

  function closeSide() { shell.classList.remove("side-open"); }
  function autosize() { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 150) + "px"; }
  function syncSend() { sendBtn.disabled = !streaming && !input.value.trim(); }
  function nearBottom() { return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 140; }
  function toBottom(force = false) { if (force || nearBottom()) scroller.scrollTop = scroller.scrollHeight; }
  function setStreaming(on) {
    streaming = on;
    sendBtn.innerHTML = on ? "Stop" : icon("send");
    syncSend();
  }

  function renderThreads() {
    threadList.replaceChildren();
    const shown = threads.filter((t) => t.title.toLowerCase().includes(filter));
    if (!shown.length) {
      threadList.append(h("div", { class: "empty-state", style: "padding:18px" }, filter ? "No matching chats." : "No conversations yet."));
      return;
    }
    for (const t of shown) {
      threadList.append(h("div", {
        class: `thread${t.id === activeId ? " active" : ""}`,
        role: "listitem", tabindex: 0,
        onclick: () => { openThread(t.id); closeSide(); },
        onkeydown: (e) => { if (e.key === "Enter") openThread(t.id); },
        ondblclick: async () => {
          const name = prompt("Rename conversation", t.title);
          if (name && name.trim()) {
            await api.renameThread(t.id, name.trim());
            t.title = name.trim();
            renderThreads();
            if (t.id === activeId) titleEl.textContent = t.title;
          }
        },
      },
        h("span", { class: "t", title: t.title }, t.title),
        h("button", {
          class: "del", type: "button", "aria-label": `Delete ${t.title}`, html: icon("trash"),
          onclick: async (e) => {
            e.stopPropagation();
            if (!confirm("Delete this conversation?")) return;
            try { await api.deleteThread(t.id); } catch (ex) { toast("Couldn’t delete", ex.message, "error"); return; }
            threads = threads.filter((x) => x.id !== t.id);
            if (t.id === activeId) newChat();
            else renderThreads();
          },
        }),
      ));
    }
  }

  async function loadThreads() {
    try { threads = await api.threads(); } catch (ex) { toast("History unavailable", ex.message, "error"); }
    renderThreads();
  }

  function parsePolicySources(srcs) {
    const byId = new Map();
    for (const raw of srcs) {
      const s = String(raw || "").trim();
      const m = s.match(/^(HR-\d{2})\b/i);
      if (!m) continue;
      const id = m[1].toUpperCase();
      if (!byId.has(id)) {
        const titleM = s.match(/^HR-\d{2}\s*[—–-]\s*([^,]+)/i);
        byId.set(id, {
          id,
          title: titleM ? titleM[1].trim() : id,
          sections: [],
          page: null,
          raw: s,
        });
      }
      const entry = byId.get(id);
      const secM = s.match(/Section\s+([\d.]+)/i);
      if (secM && !entry.sections.includes(secM[1])) entry.sections.push(secM[1]);
      const pgM = s.match(/Page\s+(\d+)/i);
      if (pgM && entry.page == null) entry.page = Number(pgM[1]);
    }
    return [...byId.values()];
  }

  function buildMetaRow(m) {
    const chips = [];
    const srcs = (m.sources || []).filter((s) => s && !String(s).startsWith("external_tools"));
    const policyCards = parsePolicySources(srcs);
    const hasPolicy = policyCards.length > 0 || srcs.some((s) => String(s).includes("Policy") || String(s).includes("Section"));
    const hasMcp = Boolean(m.tool_used) || srcs.some((s) => String(s).includes("PostgreSQL"));

    if (hasPolicy && hasMcp) chips.push(h("span", { class: "chip policy", html: icon("shield") + " Combined Analysis" }));
    else if (hasPolicy) chips.push(h("span", { class: "chip policy", html: icon("book") + " Company Policy" }));
    else if (hasMcp) chips.push(h("span", { class: "chip mcp", html: icon("wrench") + " Employee Records" }));

    if (m.tool_used) chips.push(h("span", { class: "chip mcp", html: icon("wrench") + ` ${m.tool_used}` }));
    for (const s of srcs) {
      if (/^HR-\d{2}\b/i.test(String(s).trim())) continue;
      const cls = String(s).includes("PostgreSQL") ? "chip mcp" : "chip policy";
      chips.push(h("span", { class: cls, html: icon(String(s).includes("PostgreSQL") ? "wrench" : "book") + ` ${s}` }));
    }
    if (String(m.verification || "").toUpperCase() === "YES" || m.verification === "ELIGIBILITY_GROUNDED" || m.verification === "TOOL_GROUNDED" || m.verification === "ACTION_GROUNDED") {
      chips.push(h("span", { class: "chip ok", html: icon("check") + " Grounded" }));
    }
    chips.push(h("button", {
      class: "chip chip-btn", type: "button", html: icon("copy") + " Copy",
      onclick: async (e) => {
        try { await navigator.clipboard.writeText(m.content || ""); e.currentTarget.innerHTML = icon("check") + " Copied"; }
        catch { toast("Copy failed", "", "error"); }
      },
    }));

    const out = h("div", { class: "meta-block" }, h("div", { class: "meta-row" }, chips));
    if (policyCards.length) {
      const cardsEl = h("div", { class: "cite-cards" }, ...policyCards.map((pc) => {
        const metaParts = [pc.id];
        if (pc.sections.length) metaParts.push(`Sec. ${pc.sections.join(", ")}`);
        if (pc.page != null) metaParts.push(`p.${pc.page}`);
        const btn = h("button", {
          class: "btn btn-soft btn-sm cite-view-btn",
          type: "button",
          onclick: async () => {
            btn.disabled = true;
            try {
              const blob = await api.fetchDocumentBlob(pc.id);
              const url = URL.createObjectURL(blob) + (pc.page ? `#page=${pc.page}` : "");
              window.open(url, "_blank", "noopener");
              setTimeout(() => URL.revokeObjectURL(url.split("#")[0]), 60000);
            } catch (ex) {
              toast("Unable to open PDF", ex.message || "Document not available.", "error");
            } finally {
              btn.disabled = false;
            }
          },
          html: icon("file") + " View PDF",
        });
        return h("div", { class: "cite-card" },
          h("div", { class: "cite-info" },
            h("b", null, pc.title),
            h("span", { class: "muted" }, metaParts.join(" · ")),
          ),
          btn,
        );
      }));
      out.append(cardsEl);
    }
    return out;
  }

  function disablePreviousConfirmCards() {
    if (activeConfirmCard) {
      activeConfirmCard.querySelectorAll("button").forEach((b) => { b.disabled = true; });
      activeConfirmCard = null;
    }
  }

  function renderConfirmationCard(conf) {
    if (!conf || !conf.confirmation_id) return null;
    disablePreviousConfirmCards();
    const p = conf.preview || {};
    const act = conf.action_type || "leave_action";
    const fields = [];
    if (p.request_id) fields.push(["Request ID", p.request_id]);
    if (p.leave_type) fields.push(["Leave Type", p.leave_type]);
    if (p.start_date && p.end_date) fields.push(["Dates", `${p.start_date} to ${p.end_date}`]);
    if (p.working_days != null) fields.push(["Working Days", String(p.working_days)]);
    if (p.available_balance_before != null) fields.push(["Available Before", `${p.available_balance_before}d`]);
    if (p.projected_available_balance != null) fields.push(["Projected After", `${p.projected_available_balance}d`]);
    if (p.required_approvers?.length) fields.push(["Approvals Required", p.required_approvers.join(" + ").toUpperCase()]);
    if (p.expected_stage) fields.push(["Stage", p.expected_stage]);
    if (p.remarks) fields.push(["Remarks", p.remarks]);

    const cBtn = h("button", {
      class: "btn btn-primary btn-sm", type: "button",
      onclick: () => submitText("Confirm"),
      html: icon("check") + " Confirm",
    });
    const xBtn = h("button", {
      class: "btn btn-ghost btn-sm", type: "button",
      onclick: () => submitText("Cancel"),
      html: icon("x") + " Cancel",
    });

    const card = h("div", { class: "confirm-card", dataset: { confirmationId: conf.confirmation_id } },
      h("div", { class: "confirm-card-head" },
        h("b", null, `Confirm ${act.replace(/_/g, " ")}`),
        h("span", { class: "badge badge-pending" }, "Confirmation Required"),
      ),
      fields.length
        ? h("div", { class: "confirm-grid" }, fields.map(([k, v]) => h("div", null, h("span", null, k), h("b", null, v))))
        : null,
      h("div", { class: "confirm-actions" }, cBtn, xBtn),
    );
    activeConfirmCard = card;
    return card;
  }

  function userMsg(text) {
    return h("div", { class: "msg user" }, h("div", { class: "bubble-user" }, text));
  }

  function botMsg(m, conf = null) {
    const body = h("div", { class: "bot-body" }, h("div", { class: "md", html: renderMarkdown(m.content) }));
    const items = [body, taskCard(m.tool_used, m.tool_result), renderConfirmationCard(conf), buildMetaRow(m)].filter(Boolean);
    return h("div", { class: "msg" }, avatar("AI", 32), h("div", { class: "bubble-bot" }, items));
  }

  function showEmpty() {
    const items = SUGGESTIONS[user.role] || SUGGESTIONS.employee;
    const hr = new Date().getHours();
    const greet = hr < 12 ? "Good morning" : hr < 18 ? "Good afternoon" : "Good evening";
    scroller.replaceChildren(h("div", { class: "chat-empty" },
      h("h2", null, `${greet}, ${firstName(user.name)}`),
      h("p", null, "Ask HR policy questions, check live records, run eligibility verification, or execute leave actions."),
      h("div", { class: "suggest-grid" }, items.map(([ic, t, q]) =>
        h("button", {
          class: "suggest-btn", type: "button",
          onclick: () => { input.value = q; autosize(); syncSend(); input.focus(); },
        },
          h("b", null, t),
          h("small", null, q),
        ),
      )),
    ));
  }

  function newChat() {
    if (streaming) abort?.abort();
    activeId = null;
    activeConfirmCard = null;
    titleEl.textContent = "New conversation";
    renderThreads();
    showEmpty();
    input.focus();
  }

  async function openThread(id) {
    if (streaming) abort?.abort();
    activeId = id;
    activeConfirmCard = null;
    const t = threads.find((x) => x.id === id);
    titleEl.textContent = t?.title || "Conversation";
    renderThreads();
    scroller.replaceChildren(h("div", { class: "loading" }, h("div", { class: "spinner" })));
    try {
      const [msgs, confState] = await Promise.all([
        api.messages(id),
        api.pendingConfirmation(id).catch(() => ({ pending: null })),
      ]);
      const pending = confState?.pending || null;
      const lastIdx = msgs.length - 1;
      scroller.replaceChildren(...msgs.map((m, i) => {
        if (m.role === "user") return userMsg(m.content);
        const attachConf = i === lastIdx && pending ? pending : null;
        return botMsg(m, attachConf);
      }));
      toBottom(true);
    } catch (ex) {
      toast("Couldn’t open chat", ex.message, "error");
      newChat();
    }
  }

  async function submitText(text) {
    if (!text || streaming) return;
    disablePreviousConfirmCards();
    if (!scroller.querySelector(".msg")) scroller.replaceChildren();
    scroller.append(userMsg(text));

    const status = h("div", { class: "status-line" }, h("span", { class: "spinner", style: "width:14px;height:14px;border-width:2px" }), h("span", { class: "st" }, "Thinking…"));
    const md = h("div", { class: "md" });
    const body = h("div", { class: "bot-body", hidden: true }, md);
    const extra = h("div");
    scroller.append(h("div", { class: "msg" }, avatar("AI", 32), h("div", { class: "bubble-bot" }, status, body, extra)));
    toBottom(true);

    abort = new AbortController();
    setStreaming(true);
    let answer = "", toolUsed = null, toolResult = null, pendingConf = null, sources = [], verification = "", gotThread = activeId, failed = false;
    let raf = 0;
    const paint = () => { raf = 0; md.innerHTML = renderMarkdown(answer); toBottom(); };
    const setSt = (msg) => { status.querySelector(".st").textContent = msg; };

    try {
      for await (const { event, data } of streamChat(text, activeId, abort.signal)) {
        if (event === "thread") { gotThread = data.thread_id; }
        else if (event === "routing") {
          setSt(data.query_type === "eligibility_needed"
            ? "Evaluating policy rules + employee records…"
            : data.need_tools && data.need_retrieval
            ? "Checking HR policies & employee records…"
            : data.need_tools
            ? "Querying employee tools…"
            : data.need_retrieval
            ? "Searching HR policies…"
            : "Preparing response…");
        } else if (event === "tool_call") {
          toolUsed = data.tool_used;
          if (data.result !== undefined) toolResult = data.result;
          setSt(`Running ${toolUsed}${argsPreview(data.arguments) ? ` (${argsPreview(data.arguments)})` : ""}…`);
        } else if (event === "retry") {
          setSt(RETRY_LABELS[data.stage] || "Refining…");
        } else if (event === "token") {
          if (!answer) { status.hidden = true; body.hidden = false; }
          answer += data.text || "";
          if (!raf) raf = requestAnimationFrame(paint);
        } else if (event === "done") {
          sources = data.sources || [];
          toolUsed = data.tool_used || toolUsed;
          toolResult = data.tool_result ?? toolResult;
          pendingConf = data.pending_confirmation || null;
          verification = data.verification || "";
          gotThread = data.thread_id || gotThread;
        } else if (event === "error") {
          failed = true;
          const d = String(data.detail || "Unknown server error");
          answer = answer || (d.toLowerCase().includes("rate limit") || d.includes("429")
            ? "Groq rate limit reached — please wait a moment and try again."
            : `Unable to process request: ${d}`);
        }
      }
    } catch (ex) {
      if (ex.name === "AbortError") { answer = answer || "Stopped."; }
      else { failed = true; answer = answer || `Request failed: ${ex.message}`; }
    } finally {
      if (raf) cancelAnimationFrame(raf);
      status.hidden = true;
      body.hidden = false;
      md.innerHTML = renderMarkdown(answer || "…");
      if (failed) body.style.borderColor = "#fecdd3";
      const m = { content: answer, tool_used: toolUsed, tool_result: toolResult, sources, verification };
      extra.replaceChildren(...[taskCard(toolUsed, toolResult), renderConfirmationCard(pendingConf), failed ? null : buildMetaRow(m)].filter(Boolean));
      setStreaming(false);
      abort = null;
      toBottom(true);
      if (gotThread && gotThread !== activeId) activeId = gotThread;
      await loadThreads();
      const t = threads.find((x) => x.id === activeId);
      if (t) titleEl.textContent = t.title;
      if (verification === "ACTION_GROUNDED") app.refreshNotifications();
      input.focus();
    }
  }

  function submit() {
    const text = input.value.trim();
    if (!text || streaming) return;
    input.value = "";
    autosize();
    syncSend();
    submitText(text);
  }

  syncSend();
  showEmpty();
  const ask = params?.get("ask");
  if (ask) { input.value = ask; autosize(); syncSend(); }
  await loadThreads();
  input.focus();
  return () => { abort?.abort(); };
}
