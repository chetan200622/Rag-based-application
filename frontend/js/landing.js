// Public Taskora-inspired IntelliHR landing page (100% static illustrative copy — zero private data fetched).
import { h, icon } from "./ui.js";

const landingBrandIcon = (id = "lp-logo") => `
<svg viewBox="0 0 40 40" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
  <defs>
    <linearGradient id="${id}" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#F17A4A" />
      <stop offset="1" stop-color="#D94D1D" />
    </linearGradient>
  </defs>
  <rect x="2" y="2" width="36" height="36" rx="11" fill="url(#${id})" />
  <circle cx="15" cy="14" r="3.4" fill="#FFFFFF" />
  <path d="M9.5 27.5c0-3.2 2.4-5.3 5.5-5.3s5.5 2.1 5.5 5.3" fill="none" stroke="#FFFFFF" stroke-width="2.4" stroke-linecap="round" />
  <path d="M25 12v16M25 20h6M31 12v16" stroke="#FFE6D6" stroke-width="2.4" stroke-linecap="round" />
</svg>`;

const ROLE_PERSPECTIVES = {
  employee: {
    label: "Employee",
    title: "Self-service answers and leave tracking.",
    subtitle: "Check policies, view your live balances, and submit requests without waiting on email chains.",
    bullets: [
      "Ask company policy questions.",
      "Check personal leave balances.",
      "Apply for and track leave.",
      "Access employment information.",
    ],
    mockTitle: "Employee Workspace · Sample View",
    mockBadge: "Sample Employee",
    rows: [
      { title: "Available Earned Leave", sub: "12.0 days remaining · 0 reserved", tag: "EL · 2027" },
      { title: "Policy Eligibility Check", sub: "Notice & probation verified against HR-01", tag: "Eligible" },
      { title: "Recent Leave Request", sub: "3 working days · Reporting Manager", tag: "Approved" },
    ],
  },
  manager: {
    label: "Manager",
    title: "Clear visibility into direct reports and approvals.",
    subtitle: "Review incoming team requests with working-day counts and act with confirmation.",
    bullets: [
      "View assigned team members.",
      "Review team leave requests.",
      "Approve or reject eligible requests.",
      "Track team leave activity.",
    ],
    mockTitle: "Team & Approvals · Sample View",
    mockBadge: "Manager Queue",
    rows: [
      { title: "Direct Reports Directory", sub: "Scoped to assigned reporting team", tag: "4 Members" },
      { title: "Earned Leave · 3 working days", sub: "Requires Reporting Manager review", tag: "Needs Review" },
      { title: "Decision Confirmation", sub: "Stage-aware approval with remarks", tag: "Controlled" },
    ],
  },
  hr: {
    label: "Department HR & Admin",
    title: "Department-scoped onboarding, policies, and tiered approvals.",
    subtitle: "Configure departments, assign managers, maintain HR policy PDFs, and oversee escalated approvals.",
    bullets: [
      "Manage department employees & managers.",
      "Maintain company policy documents.",
      "Review escalated & manager leave requests.",
      "Assign reporting managers and initialize leave balances.",
    ],
    mockTitle: "HR Operations · Sample View",
    mockBadge: "HR Workspace",
    rows: [
      { title: "Department Setup & Onboarding", sub: "Assign manager, joining date & leave rules", tag: "Onboard" },
      { title: "Escalated Approval Queue", sub: "Extended EL (>5 days) & manager leave requests", tag: "Pending HR" },
      { title: "Policy Knowledge Base", sub: "Indexed HR policy PDFs with section citations", tag: "HR-01..HR-12" },
    ],
  },
};

export function mount(root) {
  const authCtaHref = "#/login";
  const authCtaLabel = "Access Workspace";
  const loginHref = "#/login";
  const loginLabel = "Log In";

  let mobileMenuOpen = false;
  let activeRole = "employee";

  const scrollToSection = (id) => (e) => {
    e.preventDefault();
    mobileMenuOpen = false;
    drawer.hidden = true;
    burgerBtn.setAttribute("aria-expanded", "false");
    const target = root.querySelector(`#${id}`);
    if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  // --------------------------------------------------- 1. Floating Navbar
  const navItems = [
    ["lp-home", "Home"],
    ["features", "Features"],
    ["how-it-works", "How It Works"],
    ["workspace", "Workspace"],
    ["security", "Security"],
  ];

  const burgerBtn = h("button", {
    class: "lp-burger",
    type: "button",
    "aria-label": "Toggle navigation",
    "aria-expanded": "false",
    html: icon("menu"),
    onclick: () => {
      mobileMenuOpen = !mobileMenuOpen;
      drawer.hidden = !mobileMenuOpen;
      burgerBtn.setAttribute("aria-expanded", String(mobileMenuOpen));
      burgerBtn.innerHTML = icon(mobileMenuOpen ? "x" : "menu");
    },
  });

  const drawer = h(
    "div",
    { class: "lp-mobile-drawer", hidden: true },
    ...navItems.map(([id, label]) =>
      h("a", { class: "lp-nav-link", href: `#${id}`, onclick: scrollToSection(id) }, label),
    ),
    h(
      "div",
      { class: "lp-mobile-actions" },
      h("a", { class: "lp-btn lp-btn-outline", href: loginHref }, loginLabel),
      h("a", { class: "lp-btn lp-btn-primary", href: authCtaHref }, authCtaLabel),
    ),
  );

  const navbar = h(
    "div",
    { class: "lp-nav-wrap" },
    h(
      "nav",
      { class: "lp-nav", "aria-label": "Landing navigation" },
      h(
        "a",
        { class: "lp-brand", href: "#lp-home", onclick: scrollToSection("lp-home") },
        h("span", { html: landingBrandIcon("lp-nav-ico") }),
        h("span", null, "Intelli", h("b", null, "HR")),
      ),
      h(
        "div",
        { class: "lp-nav-links" },
        ...navItems.map(([id, label]) =>
          h("a", { class: "lp-nav-link", href: `#${id}`, onclick: scrollToSection(id) }, label),
        ),
      ),
      h(
        "div",
        { class: "lp-nav-actions" },
        h("a", { class: "lp-btn lp-btn-ghost", href: loginHref }, loginLabel),
        h("a", { class: "lp-btn lp-btn-primary", href: authCtaHref }, authCtaLabel),
      ),
      burgerBtn,
    ),
    drawer,
  );

  // ------------------------------------------------------------- 2. Hero Text
  const hero = h(
    "section",
    { class: "lp-hero", id: "lp-home" },
    h(
      "div",
      { class: "lp-container lp-hero-inner" },
      h("div", { class: "lp-pill" }, h("span", { class: "lp-pill-dot" }), "A smarter approach to HR"),
      h("h1", null, "Less paperwork.", h("br"), h("span", { class: "lp-orange" }, "More intelligence.")),
      h(
        "p",
        { class: "lp-hero-sub" },
        "Get instant answers to company policies, access personalized employee insights, and manage leave requests — all in one intelligent workspace.",
      ),
      h(
        "div",
        { class: "lp-hero-ctas" },
        h("a", { class: "lp-btn lp-btn-primary lp-btn-lg", href: authCtaHref, html: `${authCtaLabel} ${icon("arrowR")}` }),
        h("a", { class: "lp-btn lp-btn-outline lp-btn-lg", href: "#features", onclick: scrollToSection("features") }, "Explore Features"),
      ),
    ),
  );

  // -------------------------------------------------- 3. Hero Product Showcase
  const showcase = h(
    "section",
    { class: "lp-showcase-section" },
    h(
      "div",
      { class: "lp-container" },
      h(
        "div",
        { class: "lp-showcase-stage lp-reveal" },
        h(
          "div",
          { class: "lp-browser", "aria-label": "Illustrative IntelliHR workspace preview" },
          h(
            "div",
            { class: "lp-browser-bar" },
            h("div", { class: "lp-dots" }, h("span"), h("span"), h("span")),
            h("div", { class: "lp-browser-url" }, "intellihr.workspace"),
            h("span", { class: "lp-demo-tag" }, "Sample Preview"),
          ),
          h(
            "div",
            { class: "lp-ws-preview" },
            h(
              "aside",
              { class: "lp-ws-sb" },
              h("div", { class: "lp-ws-sb-brand" }, h("span", { html: landingBrandIcon("lp-sb-ico") }), h("span", null, "IntelliHR")),
              h(
                "div",
                { class: "lp-ws-nav" },
                h("div", { class: "lp-ws-nav-item" }, h("span", { html: icon("dashboard") }), "Dashboard"),
                h("div", { class: "lp-ws-nav-item active" }, h("span", { html: icon("chat") }), "AI Assistant"),
                h("div", { class: "lp-ws-nav-item" }, h("span", { html: icon("calendar") }), "My Leaves"),
                h(
                  "div",
                  { class: "lp-ws-nav-item" },
                  h("span", { html: icon("bell") }),
                  "Notifications",
                  h("span", { class: "lp-ws-notif-pill" }, "2"),
                ),
                h("div", { class: "lp-ws-nav-item" }, h("span", { html: icon("user") }), "My Profile"),
              ),
              h(
                "div",
                { class: "lp-ws-sb-foot" },
                h("span", { class: "lp-ws-ava" }, "AT"),
                h("div", null, h("b", null, "Alex Turner"), h("small", null, "Sample Employee")),
              ),
            ),
            h(
              "div",
              { class: "lp-ws-body" },
              h(
                "div",
                { class: "lp-ws-head" },
                h("div", null, h("h4", null, "Good morning, Alex"), h("span", null, "Company policies & live leave records")),
                h("span", { class: "lp-ws-status-pill" }, "Recent leave: Approved"),
              ),
              h(
                "div",
                { class: "lp-ws-stats" },
                h("div", { class: "lp-ws-stat" }, h("small", null, "Earned Leave"), h("b", null, "12 days")),
                h("div", { class: "lp-ws-stat" }, h("small", null, "Casual Leave"), h("b", null, "4 days")),
                h("div", { class: "lp-ws-stat" }, h("small", null, "Sick Leave"), h("b", null, "6 days")),
              ),
              h(
                "div",
                { class: "lp-ws-chat" },
                h(
                  "div",
                  { class: "lp-ws-chat-head" },
                  h("span", null, "IntelliHR AI Assistant"),
                  h("span", { class: "lp-demo-tag" }, "RAG + MCP"),
                ),
                h("div", { class: "lp-ws-msg-user" }, "Am I eligible to take 3 days of earned leave?"),
                h(
                  "div",
                  { class: "lp-ws-msg-ai" },
                  "You have sufficient available earned leave. This request requires manager approval, subject to the applicable policy and notice-period checks.",
                  h(
                    "div",
                    { class: "lp-ws-chips" },
                    h("span", { class: "lp-ws-chip" }, h("i"), "Policy source: HR-01"),
                    h("span", { class: "lp-ws-chip" }, h("i"), "Live employee records"),
                    h("span", { class: "lp-ws-chip" }, h("i"), "Eligibility verification"),
                  ),
                ),
              ),
            ),
          ),
        ),
        h(
          "div",
          { class: "lp-float-row" },
          h(
            "div",
            { class: "lp-float-card lp-float-1" },
            h("span", { class: "lp-float-ico", html: icon("calendar") }),
            h("div", null, h("b", null, "12 days"), h("span", null, "Available earned leave")),
          ),
          h(
            "div",
            { class: "lp-float-card lp-float-2" },
            h("span", { class: "lp-float-ico ok", html: icon("check") }),
            h("div", null, h("b", null, "Leave request"), h("span", null, "Manager approved")),
          ),
          h(
            "div",
            { class: "lp-float-card lp-float-3" },
            h("span", { class: "lp-float-ico", html: icon("book") }),
            h("div", null, h("b", null, "Policy answer verified"), h("span", null, "Grounded in HR-01")),
          ),
        ),
      ),
    ),
  );

  // --------------------------------------------------------- 4. Core Features
  const features = h(
    "section",
    { class: "lp-section", id: "features" },
    h(
      "div",
      { class: "lp-container" },
      h(
        "div",
        { class: "lp-sec-head lp-reveal" },
        h("span", { class: "lp-eyebrow" }, "POWERFUL FEATURES"),
        h("h2", null, "Everything HR, without the complexity."),
        h("p", null, "From answering policy questions to managing employee requests, IntelliHR brings knowledge and everyday HR operations together."),
      ),
      h(
        "div",
        { class: "lp-bento" },
        h(
          "article",
          { class: "lp-bento-card lp-span-7 lp-reveal" },
          h(
            "div",
            null,
            h("span", { class: "lp-card-tag" }, "RAG · Document Search"),
            h("h3", null, "Instant Policy Answers"),
            h("p", null, "Find answers to company policies, leave rules, work-from-home guidelines and more — with references to the original documents."),
          ),
          h(
            "div",
            { class: "lp-mini-panel" },
            h("div", { class: "lp-mini-q" }, "\"What is the notice period for earned leave?\""),
            h("span", { class: "lp-mini-cite", html: `${icon("book")} Source: HR-01 — Leave Policy · Section 1.2 · Page 1` }),
          ),
        ),
        h(
          "article",
          { class: "lp-bento-card lp-span-5 lp-reveal" },
          h(
            "div",
            null,
            h("span", { class: "lp-card-tag" }, "MCP · Live Records"),
            h("h3", null, "Live Employee Insights"),
            h("p", null, "Access your current leave balances, employment details, reporting manager and request history through a simple conversation."),
          ),
          h(
            "div",
            { class: "lp-mini-panel lp-bal-rows" },
            h("div", { class: "lp-bal-row" }, h("span", null, "Earned Leave"), h("b", null, "12 days")),
            h("div", { class: "lp-bal-row" }, h("span", null, "Casual Leave"), h("b", null, "4 days")),
            h("div", { class: "lp-bal-row" }, h("span", null, "Sick Leave"), h("b", null, "6 days")),
          ),
        ),
        h(
          "article",
          { class: "lp-bento-card lp-span-5 lp-reveal" },
          h(
            "div",
            null,
            h("span", { class: "lp-card-tag" }, "RAG + MCP · Deterministic Rules"),
            h("h3", null, "Smart Eligibility Checking"),
            h("p", null, "Understand whether you qualify for a leave or work-from-home request using company policies and your actual employee records."),
          ),
          h(
            "div",
            { class: "lp-mini-panel lp-check-list" },
            h("div", { class: "lp-check-item" }, h("span", null, "Policy rules (HR-01)"), h("span", null, "Checked")),
            h("div", { class: "lp-check-item" }, h("span", null, "Live leave balance"), h("span", null, "Verified")),
          ),
        ),
        h(
          "article",
          { class: "lp-bento-card lp-span-7 lp-reveal" },
          h(
            "div",
            null,
            h("span", { class: "lp-card-tag" }, "Controlled Workflows"),
            h("h3", null, "Effortless Leave Management"),
            h("p", null, "Apply for leave, review request details, track approval progress and receive updates from one workspace."),
          ),
          h(
            "div",
            { class: "lp-mini-panel" },
            h(
              "div",
              { class: "lp-timeline" },
              h("div", { class: "lp-tl-step done" }, h("div", { class: "lp-tl-dot" }, "1"), "Submitted"),
              h("div", { class: "lp-tl-line" }),
              h("div", { class: "lp-tl-step done" }, h("div", { class: "lp-tl-dot" }, "2"), "Manager Review"),
              h("div", { class: "lp-tl-line" }),
              h("div", { class: "lp-tl-step" }, h("div", { class: "lp-tl-dot" }, "3"), "Approved"),
            ),
          ),
        ),
      ),
    ),
  );

  // ------------------------------------------------------- 5. How IntelliHR Works
  const stepsData = [
    ["01", "chat", "Ask", "Ask a question naturally, just like talking to your HR team."],
    ["02", "search", "Retrieve", "IntelliHR finds relevant policy information and retrieves authorized employee records."],
    ["03", "shield", "Verify", "Policy rules and live records are checked to generate a grounded, personalized response."],
    ["04", "check", "Act", "Preview and confirm supported actions, such as submitting a leave request."],
  ];

  const howItWorks = h(
    "section",
    { class: "lp-section lp-section-alt", id: "how-it-works" },
    h(
      "div",
      { class: "lp-container" },
      h(
        "div",
        { class: "lp-sec-head lp-reveal" },
        h("span", { class: "lp-eyebrow" }, "HOW IT WORKS"),
        h("h2", null, "From a simple question to a reliable answer."),
        h("p", null, "IntelliHR connects company knowledge with live employee information, helping you get answers that are relevant to you."),
      ),
      h(
        "div",
        { class: "lp-steps" },
        ...stepsData.map(([num, ic, title, desc]) =>
          h(
            "div",
            { class: "lp-step-card lp-reveal" },
            h("div", { class: "lp-step-top" }, h("span", { class: "lp-step-num" }, `Step ${num}`), h("span", { class: "lp-step-ico", html: icon(ic) })),
            h("h3", null, title),
            h("p", null, desc),
          ),
        ),
      ),
      h(
        "div",
        { class: "lp-flow-example lp-reveal" },
        h("div", { class: "lp-flow-box" }, h("small", null, "Employee Question"), h("b", null, "\"Can I take 3 days of leave next week?\"")),
        h("span", { class: "lp-flow-arrow", html: icon("arrowR") }),
        h("div", { class: "lp-flow-box" }, h("small", null, "Company Knowledge"), h("b", null, "HR leave policy retrieved through RAG")),
        h("span", { class: "lp-flow-arrow", html: icon("arrowR") }),
        h("div", { class: "lp-flow-box" }, h("small", null, "Live Employee Records"), h("b", null, "Available balance retrieved via MCP")),
        h("span", { class: "lp-flow-arrow", html: icon("arrowR") }),
        h("div", { class: "lp-flow-box result" }, h("small", null, "Personalized Result"), h("b", null, "Eligibility, notice rules & approval level")),
      ),
    ),
  );

  // --------------------------------------------------- 6. Role-Based Workspaces
  const roleTabsWrap = h("div", { class: "lp-role-tabs", role: "tablist", "aria-label": "Select workspace role" });
  const roleStage = h("div", { class: "lp-role-stage lp-reveal" });

  function renderRoleStage() {
    const data = ROLE_PERSPECTIVES[activeRole];
    roleTabsWrap.replaceChildren(
      ...Object.entries(ROLE_PERSPECTIVES).map(([key, item]) =>
        h(
          "button",
          {
            type: "button",
            role: "tab",
            "aria-selected": String(key === activeRole),
            class: `lp-role-tab${key === activeRole ? " active" : ""}`,
            onclick: () => {
              activeRole = key;
              renderRoleStage();
            },
          },
          item.label,
        ),
      ),
    );

    roleStage.replaceChildren(
      h(
        "div",
        { class: "lp-role-copy" },
        h("span", { class: "lp-card-tag" }, `${data.label} Perspective`),
        h("h3", null, data.title),
        h("p", null, data.subtitle),
        h(
          "ul",
          { class: "lp-role-list" },
          ...data.bullets.map((b) =>
            h("li", null, h("span", { class: "lp-role-check", html: icon("check") }), h("span", null, b)),
          ),
        ),
      ),
      h(
        "div",
        { class: "lp-role-mock" },
        h("div", { class: "lp-role-mock-head" }, h("span", null, data.mockTitle), h("span", { class: "lp-role-mock-badge" }, data.mockBadge)),
        ...data.rows.map((r) =>
          h(
            "div",
            { class: "lp-role-mock-row" },
            h("div", null, h("b", null, r.title), h("small", null, r.sub)),
            h("span", { class: "lp-role-mock-badge" }, r.tag),
          ),
        ),
      ),
    );
  }
  renderRoleStage();

  const workspaceSec = h(
    "section",
    { class: "lp-section", id: "workspace" },
    h(
      "div",
      { class: "lp-container", style: "text-align:center" },
      h(
        "div",
        { class: "lp-sec-head lp-reveal" },
        h("span", { class: "lp-eyebrow" }, "BUILT FOR EVERY ROLE"),
        h("h2", null, "One intelligent workspace. Three perspectives."),
        h("p", null, "IntelliHR adapts to the way employees, managers and HR teams work."),
      ),
      roleTabsWrap,
      roleStage,
    ),
  );

  // -------------------------------------------- 7. Technology and Intelligence
  const techSec = h(
    "section",
    { class: "lp-section lp-section-alt" },
    h(
      "div",
      { class: "lp-container" },
      h(
        "div",
        { class: "lp-sec-head lp-reveal" },
        h("span", { class: "lp-eyebrow" }, "UNDER THE HOOD"),
        h("h2", null, "Intelligence backed by real information."),
      ),
      h(
        "div",
        { class: "lp-tech-bridge lp-reveal" },
        h(
          "div",
          { class: "lp-tech-card" },
          h("span", { class: "lp-card-tag" }, "Unstructured Policy Knowledge"),
          h("h3", null, "RAG — Company Knowledge"),
          h("p", null, "Retrieves relevant information from company policy documents to produce grounded answers with source references."),
        ),
        h("div", { class: "lp-tech-hub" }, h("small", null, "Orchestrated by"), h("b", null, "IntelliHR Assistant")),
        h(
          "div",
          { class: "lp-tech-card" },
          h("span", { class: "lp-card-tag" }, "Structured Database Tools"),
          h("h3", null, "MCP — Live Employee Data"),
          h("p", null, "Connects the AI assistant to authorized tools that access real-time employee information and supported actions."),
        ),
      ),
      h(
        "div",
        { class: "lp-stack-row lp-reveal" },
        ...[
          "Retrieval-Augmented Generation",
          "Model Context Protocol",
          "FastAPI",
          "PostgreSQL",
          "pgvector",
        ].map((name) => h("span", { class: "lp-stack-pill" }, name)),
      ),
    ),
  );

  // ----------------------------------------------- 8. Security and Reliability
  const securityItems = [
    ["shield", "Role-Based Access", "Employee, Manager and HR permissions enforced by the backend."],
    ["user", "Authenticated Data Access", "Personalized employee records accessed through authenticated, permission-aware tools."],
    ["check", "Human Confirmation", "Sensitive AI actions require confirmation before execution."],
    ["list", "Administrative Audit Trail", "Important employee administration changes are recorded for accountability."],
  ];

  const securitySec = h(
    "section",
    { class: "lp-section lp-section-peach", id: "security" },
    h(
      "div",
      { class: "lp-container" },
      h(
        "div",
        { class: "lp-sec-head lp-reveal" },
        h("span", { class: "lp-eyebrow" }, "SECURITY & CONTROL"),
        h("h2", null, "Intelligent. Reliable. Secure by design."),
        h("p", null, "Access the information you need, with permissions and confirmations built into every sensitive workflow."),
      ),
      h(
        "div",
        { class: "lp-sec-grid" },
        ...securityItems.map(([ic, title, desc]) =>
          h(
            "article",
            { class: "lp-sec-card lp-reveal" },
            h("div", { class: "lp-sec-ico", html: icon(ic) }),
            h("h3", null, title),
            h("p", null, desc),
          ),
        ),
      ),
    ),
  );

  // ----------------------------------------------------------- 9. Final CTA
  const finalCta = h(
    "section",
    { class: "lp-cta-wrap" },
    h(
      "div",
      { class: "lp-container" },
      h(
        "div",
        { class: "lp-cta-box lp-reveal" },
        h("h2", null, "Make everyday HR work smarter."),
        h("p", null, "Your policies, employee information and leave workflows — connected in one intelligent workspace."),
        h(
          "div",
          { class: "lp-hero-ctas" },
          h(
            "a",
            {
              class: "lp-btn lp-btn-primary lp-btn-lg",
              href: authCtaHref,
              html: `Access Workspace ${icon("arrowR")}`,
            },
          ),
          h("a", { class: "lp-btn lp-btn-outline lp-btn-lg", href: "#security", onclick: scrollToSection("security") }, "Security Overview"),
        ),
      ),
    ),
  );

  // -------------------------------------------------------------- 10. Footer
  const footer = h(
    "footer",
    { class: "lp-footer" },
    h(
      "div",
      { class: "lp-container" },
      h(
        "div",
        { class: "lp-footer-top" },
        h(
          "div",
          { class: "lp-footer-brand" },
          h(
            "a",
            { class: "lp-brand", href: "#lp-home", onclick: scrollToSection("lp-home") },
            h("span", { html: landingBrandIcon("lp-ft-ico") }),
            h("span", null, "Intelli", h("b", null, "HR")),
          ),
          h("p", null, "An intelligent workspace connecting company knowledge and live employee information."),
        ),
        h(
          "div",
          { class: "lp-footer-links" },
          h("a", { href: "#features", onclick: scrollToSection("features") }, "Features"),
          h("a", { href: "#how-it-works", onclick: scrollToSection("how-it-works") }, "How It Works"),
          h("a", { href: "#workspace", onclick: scrollToSection("workspace") }, "Workspace"),
          h("a", { href: "#security", onclick: scrollToSection("security") }, "Security"),
          h("a", { href: loginHref }, loginLabel),
          h("a", { href: "https://github.com/chetan200622/Rag-based-application", target: "_blank", rel: "noopener noreferrer" }, "GitHub"),
        ),
      ),
      h("div", { class: "lp-footer-bottom" }, "© IntelliHR. Intelligence meets HR."),
    ),
  );

  const page = h(
    "div",
    { class: "lp-root" },
    navbar,
    hero,
    showcase,
    features,
    howItWorks,
    workspaceSec,
    techSec,
    securitySec,
    finalCta,
    footer,
  );
  root.replaceChildren(page);

  // Restrained viewport reveal using IntersectionObserver
  let observer = null;
  const targets = [...page.querySelectorAll(".lp-reveal")];
  if ("IntersectionObserver" in window && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            entry.target.classList.add("visible");
            observer.unobserve(entry.target);
          }
        }
      },
      { threshold: 0.12, rootMargin: "0px 0px -30px 0px" },
    );
    targets.forEach((el) => observer.observe(el));
  } else {
    targets.forEach((el) => el.classList.add("visible"));
  }

  return () => {
    if (observer) observer.disconnect();
  };
}
