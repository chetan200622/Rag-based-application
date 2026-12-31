// Knowledge Base: HR policy management with document IDs, version, effective date,
// chunk counts, upload/replace, and confirmation-gated deletion.
import { api } from "./api.js";
import { app } from "./state.js";
import { fmtDate, h, icon, timeAgo, toast } from "./ui.js";

export async function mount(root) {
  const isHrAdmin = app.user.role === "hr_admin";
  let docs = [];
  let filter = "";

  const fileInput = h("input", {
    type: "file", accept: ".pdf,.txt,.md", multiple: true, hidden: true,
    onchange: (e) => upload([...e.target.files]).finally(() => { e.target.value = ""; }),
  });
  const uploadBtn = h("button", {
    class: "btn btn-primary btn-sm", type: "button",
    onclick: () => fileInput.click(),
    html: icon("upload") + " Upload Policy",
  });
  const dropzone = isHrAdmin
    ? h("div", {
        class: "dropzone",
        ondragover: (e) => { e.preventDefault(); dropzone.classList.add("over"); },
        ondragleave: () => dropzone.classList.remove("over"),
        ondrop: (e) => { e.preventDefault(); dropzone.classList.remove("over"); upload([...e.dataTransfer.files]); },
      },
        h("div", null,
          h("b", null, "Upload or replace company policy documents"),
          h("p", { class: "muted", style: "font-size:13px" }, "Supports PDF, TXT, MD (up to 15 MB). Uploading the same filename replaces older chunks."),
        ),
        h("div", null, uploadBtn, fileInput),
      )
    : null;

  const statsRow = h("div", { class: "kpi-grid" });
  const search = h("input", {
    class: "input", type: "search", style: "max-width:320px", placeholder: "Search policy ID, title or file…",
    "aria-label": "Search policy documents",
    oninput: (e) => { filter = e.target.value.toLowerCase(); renderTable(); },
  });
  const card = h("div", { class: "card" }, h("div", { class: "loading" }, h("div", { class: "spinner" })));

  root.replaceChildren(
    statsRow,
    dropzone,
    h("div", { class: "page-toolbar" }, search),
    card,
  );

  function renderStats() {
    const chunks = docs.reduce((s, d) => s + (d.chunks || 0), 0);
    const latest = docs.map((d) => d.added).filter(Boolean).sort().pop();
    statsRow.replaceChildren(
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Policy Documents"), h("span", { html: icon("file") })),
        h("div", { class: "kpi-val" }, String(docs.length)),
        h("div", { class: "kpi-sub" }, "Shared HR vector store"),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Indexed Chunks"), h("span", { html: icon("book") })),
        h("div", { class: "kpi-val" }, chunks.toLocaleString()),
        h("div", { class: "kpi-sub" }, "Section & page aware"),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Last Updated"), h("span", { html: icon("clock") })),
        h("div", { class: "kpi-val", style: "font-size:18px" }, latest ? timeAgo(latest) : "—"),
        h("div", { class: "kpi-sub" }, "FastEmbed pgvector index"),
      ),
    );
  }

  function renderTable() {
    const shown = docs.filter((d) => {
      if (!filter) return true;
      return `${d.document_id} ${d.title} ${d.source}`.toLowerCase().includes(filter);
    });
    if (!shown.length) {
      card.replaceChildren(h("div", { class: "empty-state" },
        h("span", { html: icon("book") }),
        h("p", null, docs.length ? "No policy documents match your search." : "No documents ingested yet."),
      ));
      return;
    }
    card.replaceChildren(h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null, ["Policy ID", "Title", "Source File", "Version", "Effective Date", "Chunks", "Updated", "Actions"].map((c) => h("th", null, c)))),
      h("tbody", null, shown.map((d) => h("tr", null,
        h("td", null, d.document_id ? h("span", { class: "badge badge-role hr" }, d.document_id) : h("span", { class: "muted" }, "—")),
        h("td", null, h("b", null, d.title || d.source)),
        h("td", { class: "muted" }, d.source),
        h("td", null, d.version || "—"),
        h("td", null, d.effective_date ? fmtDate(d.effective_date) : "—"),
        h("td", null, String(d.chunks || 0)),
        h("td", null, d.added ? timeAgo(d.added) : "—", d.uploaded_by ? h("div", { class: "muted", style: "font-size:11.5px" }, d.uploaded_by) : null),
        h("td", null, h("div", { style: "display:flex;gap:6px;flex-wrap:wrap" },
          d.file_available !== false
            ? h("button", {
                class: "btn btn-soft btn-sm", type: "button",
                onclick: async () => {
                  try {
                    const blob = await api.fetchDocumentBlob(d.source || d.document_id);
                    const url = URL.createObjectURL(blob);
                    window.open(url, "_blank", "noopener");
                    setTimeout(() => URL.revokeObjectURL(url), 60000);
                  } catch (ex) {
                    toast("Unable to open document", ex.message, "error");
                  }
                },
                html: icon("file") + " View",
              })
            : null,
          h("button", {
            class: "btn btn-ghost btn-sm", type: "button",
            onclick: () => app.navigate(`#/chat?ask=${encodeURIComponent(`Summarize ${d.document_id || d.title || d.source} key rules.`)}`),
            html: icon("chat") + " Ask",
          }),
          isHrAdmin
            ? h("button", {
                class: "btn btn-danger btn-sm", type: "button",
                onclick: async () => {
                  if (!confirm(`Delete "${d.title || d.source}" (${d.source}) from the HR Knowledge Base?`)) return;
                  try {
                    await api.deleteDocument(d.source);
                    toast("Document deleted", d.source, "ok");
                    await load();
                  } catch (ex) { toast("Delete failed", ex.message, "error"); }
                },
              }, "Delete")
            : null,
        )),
      ))),
    )));
  }

  async function upload(files) {
    if (!files.length) return;
    uploadBtn.disabled = true;
    uploadBtn.replaceChildren(h("span", { class: "spinner", style: "width:15px;height:15px;border-width:2px" }), " Ingesting…");
    try {
      const res = await api.ingest(files);
      res.forEach((r) => toast(r.filename, `${r.replaced ? "Replaced" : "Ingested"} · ${r.chunks_ingested} chunks`, "ok"));
      await load();
    } catch (ex) {
      toast("Upload failed", ex.message, "error");
    } finally {
      uploadBtn.disabled = false;
      uploadBtn.innerHTML = icon("upload") + " Upload Policy";
    }
  }

  async function load() {
    try {
      docs = (await api.documents()).documents || [];
      renderStats();
      renderTable();
    } catch (ex) {
      card.replaceChildren(h("div", { class: "empty-state" }, h("div", { class: "form-error" }, ex.message)));
    }
  }

  await load();
  return () => {};
}
