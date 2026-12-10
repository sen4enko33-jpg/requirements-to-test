// The chat UI of the requirements assistant. Plain JS, no build, no outside scripts.
// Safety: text from the server (answers, documents, errors) is put on the page only as text (textContent), never as
// HTML, so an instruction or a <script> hidden in a document cannot run here. The key of a login lives in
// sessionStorage: this tab only, gone when the tab closes.
"use strict";

const KEY_ITEM = "ra.key";
const USER_ITEM = "ra.user";
const ROLE_ITEM = "ra.role";
// what each role sees (the limits themselves are in the server: api/roles.py)
const ROLE_TEXT = {
  product: { label: "requirements & test cases", title: "Ask about the requirements",
             placeholder: "Ask a question or ask for a test case…" },
  policies: { label: "company policies", title: "Ask about company policies", placeholder: "Ask about company policies…" },
};
const TOOL_LABELS = {
  search_corpus: "searching documents",
  get_passage: "reading a passage",
  list_documents: "listing documents",
  list_test_cases: "listing test cases",
  get_test_case: "reading a test case",
  create_test_ticket: "drafting a test case",
};

const $ = (id) => document.getElementById(id);
let controller = null;                                // AbortController of the running question

// --- storage (may throw in a private window: then the login lasts until reload)
function store(k, v) { try { v == null ? sessionStorage.removeItem(k) : sessionStorage.setItem(k, v); } catch (_) {} }
function load(k) { try { return sessionStorage.getItem(k); } catch (_) { return null; } }
let session = { key: load(KEY_ITEM), user: load(USER_ITEM), role: load(ROLE_ITEM) || "product" };

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

// --- views
function show(view) {
  $("login-view").hidden = view !== "login";
  $("chat-view").hidden = view !== "chat";
  if (view === "chat") {
    const r = ROLE_TEXT[session.role] || ROLE_TEXT.product;
    $("who-name").textContent = session.user || "";
    $("who-role").replaceChildren(document.createTextNode(session.role), el("span", "role-desc", ` · ${r.label}`));
    $("who-role").title = `Your role: ${session.role} (${r.label})`;
    $("question").placeholder = r.placeholder;
    $("empty-title").textContent = r.title;
    for (const b of document.querySelectorAll(".example")) b.hidden = !!b.dataset.role && b.dataset.role !== session.role;
    $("question").focus();
  }
  else { $("username").focus(); }
}

function endSession(message) {
  if (controller) controller.abort();
  session = { key: null, user: null, role: "product" };
  store(KEY_ITEM, null); store(USER_ITEM, null); store(ROLE_ITEM, null);
  $("password").value = "";
  setLoginError(message || "");
  show("login");
}

function setLoginError(text) {
  $("login-error").textContent = text;
  $("login-error").hidden = !text;
}

// --- login / logout
$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  setLoginError("");
  $("login-btn").disabled = true;
  try {
    const r = await fetch("/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: $("username").value.trim(), password: $("password").value }),
    });
    const body = await r.json().catch(() => ({}));
    if (r.ok) {
      session = { key: body.api_key, user: body.username, role: body.role || "product" };
      store(KEY_ITEM, session.key); store(USER_ITEM, session.user); store(ROLE_ITEM, session.role);
      $("password").value = "";
      show("chat");
    } else if (r.status === 401) {
      setLoginError("Wrong username or password.");
    } else if (r.status === 429) {
      setLoginError(`Too many failed attempts. Try again in ${minutes(body.retry_after_s)}.`);
    } else if (r.status === 422) {
      setLoginError("Enter a username and a password.");
    } else {
      setLoginError("The service is not available now. Try again later.");
    }
  } catch (_) {
    setLoginError("No connection to the server.");
  } finally {
    $("login-btn").disabled = false;
  }
});

$("logout-btn").addEventListener("click", async () => {
  const key = session.key;
  endSession("");
  if (key) {
    try { await fetch("/auth/logout", { method: "POST", headers: { "X-API-Key": key } }); } catch (_) {}
  }
});

function minutes(s) {
  const m = Math.max(1, Math.ceil((Number(s) || 60) / 60));
  return m === 1 ? "a minute" : `${m} minutes`;
}

// --- messages
function addMessage(who) {
  $("empty").hidden = true;
  const box = el("div", `msg ${who}`);
  $("messages").appendChild(box);
  return box;
}

function scrollDown() {
  const m = $("messages");
  m.scrollTop = m.scrollHeight;
}

// The answer as paragraphs, lists, bold and code (api/ui/md.js parses, this builds); every piece goes in as text.
function renderAnswer(node, text) {
  node.replaceChildren();
  const fill = (parent, parts) => {
    for (const p of parts) {
      if (p.t === "b") parent.appendChild(el("strong", null, p.v));
      else if (p.t === "code") parent.appendChild(el("code", null, p.v));
      else if (p.t === "ref") {
        const chip = el("span", "ref", p.v.split("#")[0]);
        chip.title = p.v;
        parent.appendChild(chip);
      } else parent.appendChild(document.createTextNode(p.v));
    }
    return parent;
  };
  for (const b of RA_MD.parse(text)) {
    if (b.t === "gap") node.appendChild(el("div", "gap"));
    else if (b.t === "h") node.appendChild(fill(el("div", "h"), b.parts));
    else if (b.t === "p") node.appendChild(fill(el("div", "p"), b.parts));
    else {
      const list = el(b.t);
      if (b.t === "ol" && b.start > 1) list.start = b.start;
      for (const item of b.items) list.appendChild(fill(el("li"), item));
      node.appendChild(list);
    }
  }
}

// The answer of a request with proposed changes ends with a note written by the server's code (task3-agent/agent/loop.py,
// pending_note) that lists every change id. The card below shows the same, so the note is cut here, but only when it
// is that note: it names every proposed change id. The model's own text before it is kept.
const APPROVAL_HEADS = ["Waiting for your approval", "Очікує вашого підтвердження"];
function withoutApprovalNote(text, pending) {
  if (!pending.length) return text;
  for (const head of APPROVAL_HEADS) {
    const at = text.lastIndexOf(head);
    if (at < 0) continue;
    const tail = text.slice(at);
    if (pending.every((p) => tail.includes(p.change_id))) return text.slice(0, at).trimEnd();
  }
  return text;
}

function notice(box, text, isError) {
  box.appendChild(el("div", isError ? "notice err" : "notice", text));
}

const STOP_NOTES = {
  max_steps: "The assistant reached its step limit: the answer may be partial.",
  max_tool_calls: "The assistant reached its limit of tool calls: the answer may be partial.",
  budget_tokens: "The request reached its size limit: the answer may be partial.",
  budget_cost: "The request reached its cost limit: the answer may be partial.",
  timeout: "The request took too long: the answer may be partial.",
  model_error: "The model service failed during the answer: it may be partial.",
  blocked: "The question was blocked by a safety rule.",
  cancelled: "Stopped.",
};

function metaLine(d) {
  const parts = [];
  if (d.cached) parts.push("from cache");
  else {
    const u = d.usage || {};
    if (u.elapsed_s != null) parts.push(`${u.elapsed_s.toFixed(1)} s`);
    if (u.cost_usd != null) parts.push(`$${u.cost_usd.toFixed(5)}`);
  }
  if (d.model) parts.push(d.model + (d.failed_over && d.failed_over.length ? " (fallback)" : ""));
  return parts.join(" · ");
}

// --- asking
async function ask(question) {
  const user = addMessage("user");
  user.appendChild(el("div", "bubble", question));
  const box = addMessage("bot");
  const steps = el("div", "steps");
  const bubble = el("div", "bubble thinking", "Thinking…");
  box.append(steps, bubble);
  scrollDown();

  setBusy(true);
  controller = new AbortController();
  let live = "";
  let finished = false;
  const running = {};

  const handle = (kind, data) => {
    if (kind === "step") {
      live = "";                                       // the text of a step that called a tool was a note
    } else if (kind === "token") {
      live += data.text || "";
      bubble.classList.remove("thinking");
      renderAnswer(bubble, live);
    } else if (kind === "tool_start") {
      const chip = el("span", "step run", TOOL_LABELS[data.name] || data.name);
      steps.appendChild(chip);
      running[data.name] = chip;
      if (!live) bubble.textContent = "Working…";
    } else if (kind === "tool") {
      const chip = running[data.name] || steps.appendChild(el("span", "step", TOOL_LABELS[data.name] || data.name));
      const waits = data.error_kind === "pending_confirmation";   // a proposed change: not a failure
      chip.className = "step " + (data.ok ? "ok" : waits ? "wait" : "fail");
      if (waits) chip.textContent = "test case awaits your approval";
      delete running[data.name];
    } else if (kind === "done") {
      finished = true;
      bubble.classList.remove("thinking");
      renderAnswer(bubble, withoutApprovalNote(data.answer || "", data.pending_changes || []));
      const note = STOP_NOTES[data.stop_reason];
      if (note && data.stop_reason !== "answered") notice(box, note);
      else if (data.complete === false) notice(box, "The answer may be partial.");
      for (const ch of data.pending_changes || []) box.appendChild(changeCard(ch));
      box.appendChild(el("div", "meta", metaLine(data)));
    } else if (kind === "error") {
      finished = true;
      bubble.classList.remove("thinking");
      if (!live) bubble.textContent = "";
      notice(box, "The assistant failed on this question. Try again; if it repeats, tell the administrator.", true);
    }
    scrollDown();
  };

  try {
    const r = await fetch("/v1/ask/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-API-Key": session.key },
      body: JSON.stringify({ question }),
      signal: controller.signal,
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      bubble.remove();
      if (r.status === 401) { endSession("Your session has ended. Log in again."); return; }
      notice(box, errorText(r.status, body), true);
      return;
    }
    await readEvents(r.body, handle);
    if (!finished) {
      bubble.classList.remove("thinking");
      notice(box, "The connection ended before the answer was complete.", true);
    }
  } catch (e) {
    bubble.classList.remove("thinking");
    if (e.name === "AbortError") {
      if (!live) bubble.textContent = "";
      notice(box, "Stopped. Nothing more is spent on this question.");
    } else {
      notice(box, "No connection to the server.", true);
    }
  } finally {
    controller = null;
    setBusy(false);
    scrollDown();
  }
}

// --- a change the agent proposed (a test case): nothing is written until the person approves it here. The server runs
// exactly the arguments shown on the card (api/changes.py); the id is single use, for this login only, 15 minutes.
function changeCard(ch) {
  const card = el("div", "change card");
  const isTicket = ch.tool === "create_test_ticket";
  const head = el("div", "change-head", isTicket ? "Proposed test case · not saved yet" : `Proposed change (${ch.tool}) · not done yet`);
  card.appendChild(head);
  const a = ch.args || {};
  if (isTicket) {
    const dl = el("dl", "fields");
    const row = (name, value) => { dl.append(el("dt", null, name), value); };
    const ref = el("dd");
    ref.appendChild(el("span", "ref", String(a.requirement_ref || "")));
    row("Requirement", ref);
    row("Title", el("dd", null, String(a.title || "")));
    const steps = el("ol", "steps-list");
    for (const s of Array.isArray(a.steps) ? a.steps : []) steps.appendChild(el("li", null, String(s)));
    const stepsDd = el("dd");
    stepsDd.appendChild(steps);
    row("Steps", stepsDd);
    row("Expected", el("dd", null, String(a.expected || "")));
    card.appendChild(dl);
  } else {
    card.appendChild(el("pre", "preview", ch.preview || JSON.stringify(a, null, 2)));
  }
  const until = new Date(ch.expires_at);
  if (!isNaN(until)) {
    card.appendChild(el("div", "meta", `Waits for your decision until ${until.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}.`));
  }
  const actions = el("div", "actions");
  const approve = el("button", "primary", isTicket ? "Approve and save" : "Approve");
  const reject = el("button", "ghost", "Reject");
  approve.type = reject.type = "button";
  actions.append(approve, reject);
  card.appendChild(actions);
  const status = el("div", "change-status");
  status.hidden = true;
  card.appendChild(status);

  const decide = async (verb) => {
    approve.disabled = reject.disabled = true;
    const say = (text, cls) => { status.className = "change-status " + (cls || ""); status.textContent = text; status.hidden = false; };
    say(verb === "approve" ? "Saving…" : "Rejecting…");
    try {
      // the URL is built here from the id, not taken from the server's text
      const r = await fetch(`/v1/changes/${encodeURIComponent(ch.change_id)}/${verb}`, {
        method: "POST", headers: { "X-API-Key": session.key },
      });
      const body = await r.json().catch(() => ({}));
      if (r.status === 401) { endSession("Your session has ended. Log in again."); return; }
      if (r.status === 403) { say("Your role cannot change the TMS.", "bad"); actions.hidden = true; return; }
      if (r.status === 404) { say("This proposal expired or was already used. Ask for the test case again.", "bad"); actions.hidden = true; return; }
      if (!r.ok) { say(errorText(r.status, body), "bad"); approve.disabled = reject.disabled = false; return; }
      actions.hidden = true;
      const ticket = body.result && body.result.ticket;
      const texts = {
        done: [`Saved in the TMS as ${ticket || "a new test case"}.`, "good"],
        duplicate: [`This test case is already in the TMS${ticket ? " as " + ticket : ""}; nothing new was written.`, ""],
        rejected: ["Rejected. Nothing was written.", ""],
        failed: [`Not saved: ${body.error || "the TMS refused it"}.`, "bad"],
        unknown: ["The TMS did not confirm the result. Check the TMS before trying again.", "bad"],
      };
      const [text, cls] = texts[body.status] || [`Status: ${body.status}`, ""];
      say(text, cls);
      const heads = { done: "Test case · saved", duplicate: "Test case · already in the TMS", rejected: "Proposed test case · rejected" };
      if (isTicket && heads[body.status]) head.textContent = heads[body.status];
      if (body.receipt) card.appendChild(el("div", "meta", body.receipt));
    } catch (_) {
      say("No connection to the server. The result is unknown: check the TMS before trying again.", "bad");
    }
    scrollDown();
  };
  approve.addEventListener("click", () => decide("approve"));
  reject.addEventListener("click", () => decide("reject"));
  return card;
}

function errorText(status, body) {
  const err = body && body.error;
  if (err === "rate_limited") return `Too many questions in a minute. Try again in ${body.retry_after_s || 60} s.`;
  if (err === "budget_exceeded") return "Today's budget of your account is used up. It resets at midnight UTC.";
  if (status === 422) return "The question is empty or too long (up to 2000 characters).";
  if (err === "model_unavailable") return "The model service does not answer now. Try again in a minute.";
  if (status === 503) return "The service is not available now. Try again later.";
  return "Something went wrong on the server. Try again.";
}

// Server-Sent Events of a fetch body: blocks split by a blank line, `event:` and `data:` lines; `:` lines are pings.
async function readEvents(stream, onEvent) {
  const reader = stream.pipeThrough(new TextDecoderStream()).getReader();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += value;
    let cut;
    while ((cut = buf.indexOf("\n\n")) >= 0) {
      const block = buf.slice(0, cut);
      buf = buf.slice(cut + 2);
      let kind = "message", data = "";
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) kind = line.slice(6).trim();
        else if (line.startsWith("data:")) data += line.slice(5).trim();
      }
      if (!data) continue;
      try { onEvent(kind, JSON.parse(data)); } catch (_) { /* a broken event is skipped */ }
    }
  }
}

function setBusy(busy) {
  $("send-btn").hidden = busy;
  $("stop-btn").hidden = !busy;
  $("question").disabled = busy;
  if (!busy) $("question").focus();
}

$("stop-btn").addEventListener("click", () => { if (controller) controller.abort(); });

$("ask-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const q = $("question").value.trim();
  if (q.length < 3 || controller) return;
  $("question").value = "";
  grow();
  ask(q);
});

$("question").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    $("ask-form").requestSubmit();
  }
});

function grow() {
  const t = $("question");
  t.style.height = "auto";
  t.style.height = Math.min(t.scrollHeight, 180) + "px";
}
$("question").addEventListener("input", grow);

for (const b of document.querySelectorAll(".example")) {
  b.addEventListener("click", () => { $("question").value = b.textContent; grow(); $("ask-form").requestSubmit(); });
}

show(session.key ? "chat" : "login");
