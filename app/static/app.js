const GSM_BASIC = new Set(
  "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
);
const GSM_EXT = new Set("^{}\\[~]|€\f");
const STARTERS = [
  ["Reminder", "Hey {first_name}, a quick reminder from us. Reply STOP to opt out."],
  ["Invite", "Hi {first_name}, you're invited. Reply YES if you can make it, or STOP to opt out."],
];
const STATUS = {
  draft: "Draft",
  sending: "Sending",
  sent: "Sent",
  partial: "Partly failed",
  failed: "Failed",
  cancelled: "Cancelled",
  queued: "Queued",
  skipped: "Skipped",
};

const state = {
  route: "desk",
  campaignId: null,
  stats: null,
  credits: { configured: false, balance: null, detail: "" },
  contactId: null,
  composing: false,
  campaignFilter: "ongoing",
  peopleTag: "all",
  contacts: [],
  lists: [],
  campaigns: [],
  campaign: null,
  settings: null,
  peopleQuery: "",
  peopleList: "all",
  selected: new Set(),
  blast: { name: "", body: "", audience: "all", list_id: "", paste: "" },
  preview: null,
  editingId: null,
  pendingSend: null,
};

let hashSeq = 0;
let previewSeq = 0;
let previewTimer = 0;
let polling = false;

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[ch]));
}

function prettyPhone(phone) {
  const ph = /^\+63(\d{3})(\d{3})(\d{4})$/.exec(phone || "");
  if (ph) return `0${ph[1]} ${ph[2]} ${ph[3]}`;
  const us = /^\+1(\d{3})(\d{3})(\d{4})$/.exec(phone || "");
  if (us) return `(${us[1]}) ${us[2]}-${us[3]}`;
  return phone || "";
}

function fmt(iso) {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

function personalize(body, name, phone) {
  const full = (name || "").trim();
  const first = full.split(/\s+/)[0] || "";
  return String(body || "").replace(/\{(name|first_name|firstname|phone)\}/gi, (_all, key) => {
    const token = key.toLowerCase();
    if (token === "name") return full || "there";
    if (token === "phone") return phone || "";
    return first || "there";
  });
}

function segmentInfo(text) {
  const value = text || "";
  let unicode = false;
  for (const ch of value) {
    if (!GSM_BASIC.has(ch) && !GSM_EXT.has(ch)) unicode = true;
  }
  const units = unicode
    ? value.length
    : [...value].reduce((sum, ch) => sum + (GSM_EXT.has(ch) ? 2 : 1), 0);
  const single = unicode ? 70 : 160;
  const multi = unicode ? 67 : 153;
  let segments = 0;
  if (units > 0) segments = units <= single ? 1 : Math.ceil(units / multi);
  return { encoding: unicode ? "Unicode" : "GSM-7", units, segments };
}

async function api(path, options = {}) {
  const opts = { ...options };
  if (opts.body && !(opts.body instanceof FormData)) {
    opts.headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  }
  const response = await fetch(path, opts);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    let detail = data.detail;
    if (Array.isArray(detail)) detail = detail.map((item) => item.msg).filter(Boolean).join(" ");
    throw new Error(detail || "Something went wrong.");
  }
  return data;
}

function toast(message) {
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = message;
  document.getElementById("toasts").appendChild(el);
  setTimeout(() => el.remove(), 4600);
}

function openModal(html) {
  const root = document.getElementById("modal-root");
  root.innerHTML = `<div class="modal-back">${html}</div>`;
  root.querySelector(".modal-back").addEventListener("click", (event) => {
    if (event.target === event.currentTarget) closeModal();
  });
  const field = root.querySelector("input, textarea, select");
  if (field) field.focus();
}

function closeModal() {
  document.getElementById("modal-root").innerHTML = "";
  state.pendingSend = null;
}

function ask(title, body, label, onYes) {
  state.pendingYes = onYes;
  openModal(`
    <form class="modal" id="confirm-form">
      <h2>${esc(title)}</h2>
      <p>${esc(body)}</p>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" data-action="close-modal">Cancel</button>
        <button type="submit" class="btn btn-danger">${esc(label)}</button>
      </div>
    </form>
  `);
}

function pill(status) {
  return `<span class="pill ${esc(status)}">${esc(STATUS[status] || status)}</span>`;
}

function progressOf(campaign) {
  if (!campaign.total) return 0;
  const done = campaign.sent + campaign.failed + campaign.skipped + campaign.cancelled;
  return Math.round((done / campaign.total) * 100);
}

function audienceKey() {
  const blast = state.blast;
  return [blast.audience, blast.list_id || "", (blast.paste || "").trim()].join("|");
}

function matchingPreview() {
  if (!state.preview || state.preview.audience_key !== audienceKey()) return null;
  return state.preview;
}

function currentSample() {
  const preview = matchingPreview();
  if (preview && preview.sample) return preview.sample;
  return { name: "Alex Morgan", phone: "+639170000100" };
}

function renderedBody() {
  if (!state.blast.body.trim()) return "";
  const sample = currentSample();
  return personalize(state.blast.body, sample.name, sample.phone);
}

function paintMode() {
  const mode = document.getElementById("mode-badge");
  const send = document.getElementById("send-badge");
  if (mode && state.settings) {
    const live = state.settings.mode === "live";
    mode.textContent = live ? (state.settings.ready ? "Live" : "Live · setup") : "Demo";
    mode.className = live ? "mode live" : "mode";
  }
  if (send) send.hidden = !state.campaigns.some((campaign) => campaign.status === "sending");
  document.querySelectorAll(".nav [data-nav]").forEach((button) => {
    const on = button.dataset.nav === state.route;
    button.classList.toggle("active", on);
    if (on) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
}

function paintPhone() {
  const bubble = document.getElementById("preview-body");
  if (!bubble) return;
  const text = renderedBody();
  bubble.textContent = text || "Your message shows up here.";
  bubble.classList.toggle("is-empty", !text);
  const who = document.getElementById("preview-who");
  const preview = matchingPreview();
  if (who) {
    who.textContent = preview && preview.sample
      ? `Preview for ${preview.sample.name || "them"}`
      : "Preview";
  }
}

function paintSummary() {
  const box = document.getElementById("blast-summary");
  const button = document.getElementById("send-btn");
  if (!box) return;
  const preview = matchingPreview();
  const info = segmentInfo(renderedBody());
  if (!preview) {
    box.innerHTML = `<p class="fine">Counting who will get this…</p>`;
  } else {
    const hint = preview.hint ? `<p class="fine">${esc(preview.hint)}</p>` : "";
    const lengthNote = info.segments > 1
      ? `<p class="fine">${esc(info.encoding)} · ${info.units} units. Carriers split this into ${info.segments} texts. Length changes with the name.</p>`
      : `<p class="fine">${esc(info.encoding)} · ${info.units} units. Length changes with the name.</p>`;
    box.innerHTML = `
      <div class="sum-row"><span>Will receive it</span><strong>${preview.recipients}</strong></div>
      <div class="sum-row"><span>Opted out, skipped</span><strong>${preview.skipped}</strong></div>
      <div class="sum-row"><span>This text</span><strong>${info.segments}</strong></div>
      ${lengthNote}
      ${hint}
    `;
  }
  if (button) button.textContent = preview && preview.recipients ? `Send to ${preview.recipients}` : "Send blast";
}

function viewHtml() {
  if (state.route === "contacts") return state.contactId ? contactDetailHtml() : peopleHtml();
  if (state.route === "campaigns") {
    if (state.composing) return blastHtml();
    if (state.campaignId) return detailHtml();
    return activityHtml();
  }
  if (state.route === "settings") return settingsHtml();
  return deskHtml();
}

function render() {
  const active = document.activeElement;
  const focusId = active && active.id ? active.id : "";
  const start = active && typeof active.selectionStart === "number" ? active.selectionStart : null;
  const end = active && typeof active.selectionEnd === "number" ? active.selectionEnd : null;
  const scroller = document.querySelector(".content");
  const top = scroller ? scroller.scrollTop : 0;
  document.getElementById("view").innerHTML = viewHtml();
  paintMode();
  const next = document.querySelector(".content");
  if (next) next.scrollTop = top;
  if (focusId) {
    const el = document.getElementById(focusId);
    if (el) {
      el.focus();
      if (start != null && el.setSelectionRange) {
        try { el.setSelectionRange(start, end); } catch (_err) { /* ignore */ }
      }
    }
  }
  const all = document.getElementById("select-all");
  if (all) {
    const visible = visibleContacts();
    const selected = visible.filter((contact) => state.selected.has(contact.id)).length;
    all.checked = visible.length > 0 && selected === visible.length;
    all.indeterminate = selected > 0 && selected < visible.length;
  }
  if (state.composing) {
    paintPhone();
    paintSummary();
  }
}

function creditLabel() {
  const balance = state.credits && state.credits.balance;
  if (balance == null || balance === "") return "—";
  const number = Number(balance);
  return Number.isFinite(number) ? number.toLocaleString() : String(balance);
}

function deskHtml() {
  const stats = state.stats || { contacts: 0, reachable: 0, sent: 0, opted_out: 0, sending: 0, drafts: 0 };
  const ongoing = state.campaigns.filter((campaign) => campaign.status === "sending");
  const rows = ongoing.length
    ? ongoing.map((campaign) => `
      <tr class="clickable" data-action="open-campaign" data-id="${campaign.id}">
        <td>${esc(campaign.name)}</td>
        <td>${pill(campaign.status)}</td>
        <td style="min-width:140px">
          <div class="bar"><span style="width:${progressOf(campaign)}%"></span></div>
          <div class="fine">${campaign.sent} of ${campaign.total}</div>
        </td>
      </tr>`).join("")
    : `<tr><td colspan="3"><div class="empty">No campaign is sending right now.</div></td></tr>`;
  const creditNote = state.credits && state.credits.detail
    ? state.credits.detail
    : "Credits left on your bulksms.com.ph account.";
  return `
    <div class="content"><div class="page">
      <header class="page-head">
        <div>
          <div class="kicker">Home</div>
          <h1>Dashboard</h1>
          <p class="lede">Ongoing campaigns and the credits you have left. Top up opens the BulkSMS purchase page.</p>
        </div>
        <button type="button" class="btn btn-primary" data-nav="campaigns/new">New campaign</button>
      </header>
      <section class="home-top">
        <article class="card credit-card">
          <span class="kicker">Credits left</span>
          <b>${esc(creditLabel())}</b>
          <p class="fine">${esc(creditNote)}</p>
          <a class="btn btn-primary" href="https://www.bulksms.com.ph/buy_reload.php" target="_blank" rel="noopener">Top up</a>
        </article>
        <article class="card">
          <h2>Ongoing</h2>
          <p class="fine" style="margin: 6px 0 12px">${stats.drafts || 0} draft${stats.drafts === 1 ? "" : "s"} waiting.</p>
          <div class="table-wrap">
            <table>
              <thead><tr><th>Campaign</th><th>Status</th><th>Progress</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
        </article>
      </section>
      <section class="stats">
        <article class="stat"><b>${stats.sending || 0}</b><span>Sending</span></article>
        <article class="stat"><b>${stats.contacts}</b><span>Contacts</span></article>
        <article class="stat"><b>${stats.sent}</b><span>Texts sent</span></article>
        <article class="stat"><b>${stats.opted_out}</b><span>Opted out</span></article>
      </section>
    </div></div>`;
}

function visibleContacts() {
  const query = state.peopleQuery.trim().toLowerCase();
  const digits = query.replace(/\D/g, "");
  return state.contacts.filter((contact) => {
    if (state.peopleList !== "all" && !contact.lists.some((list) => list.id === state.peopleList)) return false;
    if (state.peopleTag !== "all" && !(contact.tags || []).some((tag) => tag.toLowerCase() === state.peopleTag.toLowerCase())) return false;
    if (!query) return true;
    const hay = `${contact.name} ${contact.phone} ${prettyPhone(contact.phone)} ${contact.notes} ${(contact.tags || []).join(" ")}`.toLowerCase();
    return hay.includes(query) || (digits && contact.phone.includes(digits));
  });
}

function splitTags(value) {
  return String(value || "").split(/[,;|]/).map((tag) => tag.trim()).filter(Boolean);
}

function tagChips() {
  const tags = [];
  const seen = new Set();
  state.contacts.forEach((contact) => {
    (contact.tags || []).forEach((tag) => {
      const key = tag.toLowerCase();
      if (seen.has(key)) return;
      seen.add(key);
      tags.push(tag);
    });
  });
  if (!tags.length) return "";
  const chips = [`<button type="button" class="chip ${state.peopleTag === "all" ? "on" : ""}" data-action="filter-tag" data-tag="all">All tags</button>`]
    .concat(tags.map((tag) => `<button type="button" class="chip ${state.peopleTag.toLowerCase() === tag.toLowerCase() ? "on" : ""}" data-action="filter-tag" data-tag="${esc(tag)}">${esc(tag)}</button>`))
    .join("");
  return `<div class="chips">${chips}</div>`;
}

function peopleHtml() {
  const chips = [`<button type="button" class="chip ${state.peopleList === "all" ? "on" : ""}" data-action="filter-list" data-list="all">Everyone <span>${state.contacts.length}</span></button>`]
    .concat(state.lists.map((list) => `
      <span style="display:inline-flex;gap:4px;align-items:center">
        <button type="button" class="chip ${state.peopleList === list.id ? "on" : ""}" data-action="filter-list" data-list="${list.id}">
          ${esc(list.name)} <span>${list.reachable}</span>
        </button>
        <button type="button" class="icon-btn" data-action="delete-list" data-id="${list.id}" aria-label="Delete ${esc(list.name)}">×</button>
      </span>`))
    .join("");
  const rows = visibleContacts().map((contact) => `
    <tr class="${contact.opted_out ? "opted" : ""}">
      <td><input class="row-check" type="checkbox" data-id="${contact.id}" ${state.selected.has(contact.id) ? "checked" : ""} aria-label="Select ${esc(contact.name || contact.phone)}"></td>
      <td><button type="button" class="btn small" data-action="open-contact" data-id="${contact.id}">${esc(contact.name || prettyPhone(contact.phone))}</button></td>
      <td class="phone-cell">${esc(prettyPhone(contact.phone))}</td>
      <td><div class="tags">${(contact.lists || []).map((list) => `<span class="tag">${esc(list.name)}</span>`).join("") || "—"}</div></td>
      <td><div class="tags">${(contact.tags || []).map((tag) => `<span class="tag">${esc(tag)}</span>`).join("") || "—"}</div></td>
      <td>${contact.opted_out ? `<span class="pill skipped">Opted out</span>` : `<span class="pill sent">Reachable</span>`}</td>
      <td>
        <div class="row-actions">
          <button type="button" class="btn small" data-action="edit-person" data-id="${contact.id}">Edit</button>
          <button type="button" class="btn small" data-action="toggle-opt" data-id="${contact.id}">${contact.opted_out ? "Opt in" : "Opt out"}</button>
          <button type="button" class="btn small btn-danger" data-action="delete-person" data-id="${contact.id}">Delete</button>
        </div>
      </td>
    </tr>`).join("");
  const listOptions = state.lists.map((list) => `<option value="${list.id}">${esc(list.name)}</option>`).join("");
  return `
    <div class="content"><div class="page">
      <header class="page-head">
        <div>
          <div class="kicker">Address book</div>
          <h1>Contacts</h1>
          <p class="lede">Upload a CSV, group people, and open a contact to add notes and tags. Numbers like 0917 123 4567 are saved as Philippine mobiles.</p>
        </div>
        <div class="actions">
          <button type="button" class="btn" data-action="import-people">Upload CSV</button>
          <button type="button" class="btn btn-primary" data-action="add-person">Add contact</button>
        </div>
      </header>
      <div class="chips">${chips}<button type="button" class="btn small" data-action="new-list">New group</button></div>
      ${tagChips()}
      <div class="toolbar">
        <input class="search" id="people-search" value="${esc(state.peopleQuery)}" placeholder="Search name or number" aria-label="Search people">
      </div>
      <div class="card" id="bulk-bar" ${state.selected.size ? "" : "hidden"}>
        <div class="toolbar">
          <strong id="bulk-count">${state.selected.size} selected</strong>
          <select id="bulk-list" aria-label="Group">${listOptions || `<option value="">No groups yet</option>`}</select>
          <button type="button" class="btn small" data-action="bulk-add">Add to group</button>
          ${state.peopleList !== "all" ? `<button type="button" class="btn small" data-action="bulk-remove">Remove from this group</button>` : ""}
          <button type="button" class="btn small btn-ghost" data-action="clear-selection">Clear</button>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th><input id="select-all" type="checkbox" aria-label="Select everyone visible"></th>
              <th>Name</th><th>Phone</th><th>Groups</th><th>Tags</th><th>Status</th><th></th>
            </tr>
          </thead>
          <tbody>${rows || `<tr><td colspan="7"><div class="empty">No contacts match.</div></td></tr>`}</tbody>
        </table>
      </div>
    </div></div>`;
}

function contactDetailHtml() {
  const person = state.contacts.find((contact) => contact.id === state.contactId);
  if (!person) {
    return `<div class="content"><div class="page"><h1>That contact is gone.</h1><button type="button" class="btn" data-nav="contacts">Back</button></div></div>`;
  }
  const groups = state.lists.map((list) => `
    <label class="check-row">
      <input type="checkbox" name="list_ids" value="${list.id}" ${person.lists.some((item) => item.id === list.id) ? "checked" : ""}>
      ${esc(list.name)}
    </label>`).join("");
  return `
    <div class="content"><div class="page">
      <header class="page-head">
        <div>
          <div class="kicker"><button type="button" class="btn small" data-nav="contacts">Back</button></div>
          <h1>${esc(person.name || "Contact")}</h1>
          <p class="lede">${esc(prettyPhone(person.phone))} · ${person.opted_out ? "Opted out" : "Reachable"}</p>
        </div>
        <div class="actions">
          <button type="button" class="btn" data-action="toggle-opt" data-id="${person.id}">${person.opted_out ? "Opt in" : "Opt out"}</button>
          <button type="button" class="btn btn-danger" data-action="delete-person" data-id="${person.id}">Delete</button>
        </div>
      </header>
      <form class="card stack" id="contact-detail-form">
        <label class="field">Name <input name="name" value="${esc(person.name)}"></label>
        <label class="field">Phone <input name="phone" value="${esc(person.phone)}" required></label>
        <label class="field">Notes
          <textarea name="notes" style="min-height:120px">${esc(person.notes || "")}</textarea>
        </label>
        <label class="field">Tags
          <input name="tags" value="${esc((person.tags || []).join(", "))}" placeholder="vip, saturday">
        </label>
        <p class="fine">Separate tags with commas.</p>
        <div class="stack">
          <strong>Groups</strong>
          ${groups || `<p class="fine">No groups yet.</p>`}
        </div>
        <div class="modal-actions">
          <button type="submit" class="btn btn-primary">Save details</button>
        </div>
      </form>
    </div></div>`;
}

function blastHtml() {
  const listOptions = state.lists.map((list) => `
    <option value="${list.id}" ${String(state.blast.list_id) === String(list.id) ? "selected" : ""}>
      ${esc(list.name)} · ${list.reachable} reachable
    </option>`).join("");
  const audienceFields = state.blast.audience === "list"
    ? `<label class="field">List
        <select id="blast-list">${listOptions || `<option value="">No lists yet</option>`}</select>
      </label>`
    : state.blast.audience === "paste"
      ? `<label class="field">Numbers
          <textarea id="blast-paste" placeholder="09171234567&#10;Riley Cho, 09181234567">${esc(state.blast.paste)}</textarea>
        </label>`
      : "";
  const liveWarning = state.settings && state.settings.mode === "live" && !state.settings.ready
    ? `<div class="banner">Live mode needs your BulkSMS username and password. <a href="#settings">Open settings</a>.</div>`
    : `<div class="banner quiet">${state.settings && state.settings.mode === "live" ? "Live mode will text real phones through bulksms.com.ph." : "Demo mode is on. Nothing leaves this computer."}</div>`;
  return `
    <div class="content"><div class="page">
      <header class="page-head">
        <div>
          <div class="kicker"><button type="button" class="btn small" data-nav="campaigns">Back</button></div>
          <h1>New campaign</h1>
          <p class="lede">Write the text, then save a draft or send it. Names fill in per person.</p>
        </div>
      </header>
      ${liveWarning}
      <div class="blast-grid">
        <div class="stack">
          <div class="card stack">
            <div class="seg" role="group" aria-label="Audience">
              <button type="button" data-audience="all" class="${state.blast.audience === "all" ? "on" : ""}">Everyone</button>
              <button type="button" data-audience="list" class="${state.blast.audience === "list" ? "on" : ""}">A group</button>
              <button type="button" data-audience="paste" class="${state.blast.audience === "paste" ? "on" : ""}">Pasted numbers</button>
            </div>
            ${audienceFields}
          </div>
          <div class="card stack">
            <div class="token-row">
              ${STARTERS.map((starter, index) => `<button type="button" class="btn small" data-starter="${index}">${esc(starter[0])}</button>`).join("")}
              <button type="button" class="btn small" data-token="{first_name}">First name</button>
              <button type="button" class="btn small" data-token="{name}">Full name</button>
              <button type="button" class="btn small" data-action="add-stop">Add STOP line</button>
            </div>
            <label class="field">Message
              <textarea id="blast-body" placeholder="Hey {first_name}, ...">${esc(state.blast.body)}</textarea>
            </label>
            <label class="field">Internal name
              <input id="blast-name" value="${esc(state.blast.name)}" placeholder="Optional, for your activity log">
            </label>
          </div>
        </div>
        <div class="stack">
          <div class="card preview-card">
            <div class="phone">
              <div class="phone-top"><span id="preview-who">Preview</span><span>SMS</span></div>
              <div class="bubble is-empty" id="preview-body">Your message shows up here.</div>
            </div>
          </div>
          <div class="card" id="blast-summary"></div>
          <button type="button" class="btn btn-primary btn-block" id="send-btn" data-action="open-send">Send blast</button>
          <button type="button" class="btn btn-ghost btn-block" data-action="save-draft">Save draft</button>
        </div>
      </div>
    </div></div>`;
}

function campaignBucket(campaign) {
  if (campaign.status === "draft") return "drafts";
  if (campaign.status === "sending") return "ongoing";
  return "sent";
}

function activityHtml() {
  const filter = state.campaignFilter || "ongoing";
  const visible = state.campaigns.filter((campaign) => campaignBucket(campaign) === filter);
  const empty = {
    ongoing: "No campaign is sending.",
    sent: "No sent campaigns yet.",
    drafts: "No drafts yet. Write one and save it.",
  }[filter];
  const rows = visible.map((campaign) => `
    <tr class="clickable" data-action="open-campaign" data-id="${campaign.id}">
      <td>${esc(campaign.name)}</td>
      <td>${esc(campaign.list_name || "—")}</td>
      <td>${pill(campaign.status)}</td>
      <td style="min-width:140px">
        <div class="bar" aria-hidden="true"><span style="width:${progressOf(campaign)}%"></span></div>
        <div class="fine">${campaign.sent} sent · ${campaign.failed} failed · ${campaign.skipped} skipped</div>
      </td>
      <td>${esc(fmt(campaign.created_at))}</td>
    </tr>`).join("");
  return `
    <div class="content"><div class="page">
      <header class="page-head">
        <div>
          <div class="kicker">Sending</div>
          <h1>Campaigns</h1>
          <p class="lede">Ongoing sends stay at the top. Drafts stay here until you send them.</p>
        </div>
        <button type="button" class="btn btn-primary" data-nav="campaigns/new">New campaign</button>
      </header>
      <div class="seg" role="group" aria-label="Campaign status">
        <button type="button" data-action="campaign-filter" data-filter="ongoing" class="${filter === "ongoing" ? "on" : ""}">Ongoing</button>
        <button type="button" data-action="campaign-filter" data-filter="sent" class="${filter === "sent" ? "on" : ""}">Sent</button>
        <button type="button" data-action="campaign-filter" data-filter="drafts" class="${filter === "drafts" ? "on" : ""}">Drafts</button>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Campaign</th><th>Audience</th><th>Status</th><th>Result</th><th>When</th></tr></thead>
          <tbody>${rows || `<tr><td colspan="5"><div class="empty">${empty}</div></td></tr>`}</tbody>
        </table>
      </div>
    </div></div>`;
}

function detailHtml() {
  const campaign = state.campaign;
  if (!campaign) {
    return `<div class="content"><div class="page"><h1>That campaign is gone.</h1><button type="button" class="btn" data-nav="campaigns">Back</button></div></div>`;
  }
  const messages = (campaign.messages || []).map((message) => `
    <tr>
      <td>${esc(message.name || "—")}</td>
      <td class="phone-cell">${esc(prettyPhone(message.phone))}</td>
      <td>${pill(message.status)}</td>
      <td>${esc(message.error || message.provider_id || "")}</td>
    </tr>`).join("");
  const actions = [];
  if (campaign.status === "sending") {
    actions.push(`<button type="button" class="btn btn-danger" data-action="cancel-campaign" data-id="${campaign.id}">Stop blast</button>`);
  } else if (campaign.status === "draft") {
    actions.push(`<button type="button" class="btn btn-primary" data-action="send-draft" data-id="${campaign.id}">Send draft</button>`);
    actions.push(`<button type="button" class="btn" data-action="edit-draft" data-id="${campaign.id}">Edit in composer</button>`);
  } else {
    actions.push(`<button type="button" class="btn" data-action="edit-draft" data-id="${campaign.id}">Open in composer</button>`);
  }
  if (campaign.status !== "sending") {
    actions.push(`<button type="button" class="btn btn-danger" data-action="delete-campaign" data-id="${campaign.id}">Delete</button>`);
  }
  return `
    <div class="content"><div class="page">
      <header class="page-head">
        <div>
          <div class="kicker"><button type="button" class="btn small" data-nav="campaigns">Back</button></div>
          <h1>${esc(campaign.name)}</h1>
          <p class="lede">${esc(campaign.list_name || "Audience")} · ${esc(fmt(campaign.created_at))}</p>
        </div>
        <div class="actions">${pill(campaign.status)}${actions.join("")}</div>
      </header>
      <div class="bar" aria-label="Progress"><span style="width:${progressOf(campaign)}%"></span></div>
      <div class="detail-grid">
        <article class="card stack">
          <h2>Message</h2>
          <div class="message-pre">${esc(campaign.body || "—")}</div>
          ${campaign.error ? `<p class="fine">${esc(campaign.error)}</p>` : ""}
        </article>
        <article class="card">
          <div class="counts">
            <div><b>${campaign.sent}</b><span>Sent</span></div>
            <div><b>${campaign.failed}</b><span>Failed</span></div>
            <div><b>${campaign.skipped}</b><span>Skipped</span></div>
            <div><b>${campaign.cancelled}</b><span>Cancelled</span></div>
          </div>
        </article>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Name</th><th>Phone</th><th>Status</th><th>Detail</th></tr></thead>
          <tbody>${messages || `<tr><td colspan="4"><div class="empty">${campaign.status === "draft" ? "Drafts don't send until you confirm." : "No recipients were snapshotted."}</div></td></tr>`}</tbody>
        </table>
      </div>
    </div></div>`;
}

function settingsHtml() {
  const settings = state.settings || { mode: "demo", username: "", sender: "", has_password: false, password_hint: "" };
  return `
    <div class="content"><div class="page">
      <header>
        <div class="kicker">Delivery</div>
        <h1>Settings</h1>
        <p class="lede">This desk is only on this computer. Live texts go out through your bulksms.com.ph account. The password stays in the local database.</p>
      </header>
      <form class="card stack" id="settings-form">
        <div class="seg" role="group" aria-label="Sending mode">
          <label class="check-row"><input type="radio" name="mode" value="demo" ${settings.mode !== "live" ? "checked" : ""}> Demo</label>
          <label class="check-row"><input type="radio" name="mode" value="live" ${settings.mode === "live" ? "checked" : ""}> Live via BulkSMS</label>
        </div>
        <label class="field">Username
          <input name="username" value="${esc(settings.username)}" autocomplete="off" placeholder="Your iSMS username">
        </label>
        <label class="field">Password
          <input name="password" type="password" value="" autocomplete="new-password" placeholder="${esc(settings.has_password ? `Saved ${settings.password_hint}. Type to replace.` : "Your iSMS password")}">
        </label>
        <label class="field">Sender ID
          <input name="sender" value="${esc(settings.sender)}" maxlength="11" placeholder="Optional, up to 11 letters or numbers">
        </label>
        <p class="fine">bulksms.com.ph only accepts API calls from an IP you whitelist in the iSMS portal. A sender ID is optional and is what people see instead of a number.</p>
        <div class="modal-actions">
          <button type="submit" class="btn btn-primary">Save</button>
          <button type="button" class="btn" data-action="check-balance">Check balance</button>
          <button type="button" class="btn btn-ghost" data-action="forget-password">Forget password</button>
        </div>
      </form>
      <form class="card stack" id="test-form">
        <h2>Test one number</h2>
        <p class="fine">In demo mode this only checks the number. In live mode it sends a short test that includes STOP.</p>
        <label class="field">Phone
          <input name="to" placeholder="09171234567" required>
        </label>
        <button type="submit" class="btn">Run test</button>
      </form>
      <p class="fine">Start the desk later by double-clicking start.bat. It opens http://127.0.0.1:8741</p>
    </div></div>`;
}

function readHash() {
  const raw = (location.hash || "#home").slice(1);
  const [head, id] = raw.split("/");
  const aliases = { desk: "home", people: "contacts", activity: "campaigns" };
  let route = aliases[head] || head;
  let section = id || "";
  if (head === "blast") {
    route = "campaigns";
    section = "new";
  }
  const known = ["home", "contacts", "campaigns", "settings"];
  state.route = known.includes(route) ? route : "home";
  state.contactId = state.route === "contacts" && section ? Number(section) : null;
  state.composing = state.route === "campaigns" && section === "new";
  state.campaignId = state.route === "campaigns" && section && section !== "new" ? Number(section) : null;
  const titles = { home: "Home", contacts: "Contacts", campaigns: "Campaigns", settings: "Settings" };
  document.title = `${state.composing ? "New campaign" : titles[state.route]} · Blast`;
}

function go(hash) {
  if (location.hash === `#${hash}`) {
    onHash();
    return;
  }
  location.hash = hash;
}

async function onHash() {
  const seq = ++hashSeq;
  readHash();
  if (state.route === "campaigns" && state.campaignId) {
    try {
      state.campaign = await api(`/api/campaigns/${state.campaignId}`);
    } catch (error) {
      state.campaign = null;
      toast(error.message);
    }
  }
  if (state.route === "home") {
    try { state.credits = await api("/api/credits"); } catch (_error) { /* keep the last balance */ }
  }
  if (seq !== hashSeq) return;
  render();
  if (state.composing) previewBlast();
}

async function loadAll() {
  const [stats, contacts, lists, campaigns, settings] = await Promise.all([
    api("/api/stats"),
    api("/api/contacts"),
    api("/api/lists"),
    api("/api/campaigns"),
    api("/api/settings"),
  ]);
  state.stats = stats;
  state.contacts = contacts.contacts;
  state.lists = lists.lists;
  state.campaigns = campaigns.campaigns;
  state.settings = settings;
  try { state.credits = await api("/api/credits"); } catch (_error) { /* balance can load later */ }
}

async function reloadPeople() {
  const [contacts, lists, stats] = await Promise.all([
    api("/api/contacts"),
    api("/api/lists"),
    api("/api/stats"),
  ]);
  state.contacts = contacts.contacts;
  state.lists = lists.lists;
  state.stats = stats;
}

function schedulePreview() {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(previewBlast, 180);
}

async function previewBlast() {
  const seq = ++previewSeq;
  const blast = state.blast;
  try {
    const data = await api("/api/preview", {
      method: "POST",
      body: JSON.stringify({
        body: blast.body,
        audience: blast.audience,
        list_id: blast.audience === "list" && blast.list_id ? Number(blast.list_id) : null,
        paste: blast.paste,
      }),
    });
    if (seq !== previewSeq) return;
    state.preview = data;
  } catch (error) {
    if (seq !== previewSeq) return;
    state.preview = {
      recipients: 0,
      skipped: 0,
      hint: error.message,
      sample: null,
      audience_key: audienceKey(),
    };
  }
  paintPhone();
  paintSummary();
}

function syncBlastFromDom() {
  const body = document.getElementById("blast-body");
  const name = document.getElementById("blast-name");
  const paste = document.getElementById("blast-paste");
  const list = document.getElementById("blast-list");
  if (body) state.blast.body = body.value;
  if (name) state.blast.name = name.value;
  if (paste) state.blast.paste = paste.value;
  if (list) state.blast.list_id = list.value;
}

function personModal(person) {
  state.editingId = person ? person.id : null;
  const lists = state.lists.map((list) => `
    <label class="check-row">
      <input type="checkbox" name="list_ids" value="${list.id}" ${person && person.lists.some((item) => item.id === list.id) ? "checked" : ""}>
      ${esc(list.name)}
    </label>`).join("");
  openModal(`
    <form class="modal" id="person-form">
      <h2>${person ? "Edit person" : "Add person"}</h2>
      <label class="field">Name <input id="person-name" name="name"></label>
      <label class="field">Phone <input id="person-phone" name="phone" required placeholder="09171234567"></label>
      <label class="field">Notes <textarea id="person-notes" name="notes" style="min-height:80px"></textarea></label>
      <label class="field">Tags <input id="person-tags" name="tags" placeholder="vip, saturday"></label>
      <div class="stack">${lists || `<p class="fine">No groups yet. You can still save the contact.</p>`}</div>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" data-action="close-modal">Cancel</button>
        <button type="submit" class="btn btn-primary">Save</button>
      </div>
    </form>
  `);
  document.getElementById("person-name").value = person ? person.name : "";
  document.getElementById("person-phone").value = person ? person.phone : "";
  document.getElementById("person-notes").value = person ? person.notes : "";
  document.getElementById("person-tags").value = person && person.tags ? person.tags.join(", ") : "";
}

function importModal() {
  const options = [`<option value="">Don't add to a group</option>`]
    .concat(state.lists.map((list) => `<option value="${list.id}">${esc(list.name)}</option>`))
    .join("");
  openModal(`
    <form class="modal" id="import-form">
      <h2>Upload CSV</h2>
      <p>Use a CSV with a phone column. Name, notes, and tags columns are optional. Or put one number per line.</p>
      <label class="field">File <input name="file" type="file" accept=".csv,text/csv,text/plain" required></label>
      <label class="field">Add them to a group <select name="list_id">${options}</select></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" data-action="close-modal">Cancel</button>
        <button type="submit" class="btn btn-primary">Import</button>
      </div>
    </form>
  `);
}

function listModal() {
  openModal(`
    <form class="modal" id="list-form">
      <h2>New group</h2>
      <label class="field">Name <input name="name" required placeholder="Saturday guests"></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" data-action="close-modal">Cancel</button>
        <button type="submit" class="btn btn-primary">Create</button>
      </div>
    </form>
  `);
}

function sendModal(draft) {
  const preview = matchingPreview();
  const count = draft ? "the people in this draft" : `${preview ? preview.recipients : "these"} people`;
  const mode = state.settings && state.settings.mode === "live"
    ? "Live mode is on. This sends real texts through bulksms.com.ph."
    : "Demo mode is on. Nothing leaves this computer.";
  openModal(`
    <form class="modal" id="send-form">
      <h2>Send to ${esc(String(count))}?</h2>
      <p>${esc(mode)} Opted-out people are skipped.</p>
      <label class="check-row">
        <input id="consent-check" type="checkbox">
        Everyone receiving this asked to hear from me, and the message tells them how to opt out.
      </label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" data-action="close-modal">Cancel</button>
        <button type="submit" class="btn btn-primary" id="confirm-send" disabled>Send blast</button>
      </div>
    </form>
  `);
}

async function saveContactDetail(form) {
  const listIds = [...form.querySelectorAll("input[name=list_ids]:checked")].map((input) => Number(input.value));
  await api(`/api/contacts/${state.contactId}`, {
    method: "PATCH",
    body: JSON.stringify({
      name: form.name.value,
      phone: form.phone.value,
      notes: form.notes.value,
      list_ids: listIds,
      tags: splitTags(form.tags.value),
    }),
  });
  toast("Contact saved.");
  await reloadPeople();
  render();
}

async function savePerson(form) {
  const listIds = [...form.querySelectorAll("input[name=list_ids]:checked")].map((input) => Number(input.value));
  const payload = {
    name: form.name.value,
    phone: form.phone.value,
    notes: form.notes.value,
    list_ids: listIds,
    tags: splitTags(form.tags ? form.tags.value : ""),
  };
  if (state.editingId) {
    await api(`/api/contacts/${state.editingId}`, { method: "PATCH", body: JSON.stringify(payload) });
    toast("Contact updated.");
  } else {
    await api("/api/contacts", { method: "POST", body: JSON.stringify(payload) });
    toast("Contact added.");
  }
  closeModal();
  await reloadPeople();
  render();
}

async function importPeople(form) {
  const data = new FormData(form);
  const result = await api("/api/contacts/import", { method: "POST", body: data });
  closeModal();
  await reloadPeople();
  render();
  const invalid = result.invalid_count ? ` ${result.invalid_count} rows had no usable number.` : "";
  toast(`Added ${result.created}, updated ${result.updated}.${invalid}`);
}

async function saveList(form) {
  await api("/api/lists", { method: "POST", body: JSON.stringify({ name: form.name.value }) });
  closeModal();
  await reloadPeople();
  render();
  toast("Group created.");
}

async function saveSettings(form, clearToken = false) {
  state.settings = await api("/api/settings", {
    method: "PUT",
    body: JSON.stringify({
      mode: form.querySelector("input[name=mode]:checked").value,
      username: form.username.value,
      password: clearToken ? "" : form.password.value,
      sender: form.sender.value,
      clear_password: clearToken,
    }),
  });
  toast(clearToken ? "Password forgotten." : "Settings saved.");
  render();
}

async function sendTest(form) {
  const result = await api("/api/settings/test", {
    method: "POST",
    body: JSON.stringify({ to: form.to.value }),
  });
  toast(result.demo ? result.detail : `Test sent to ${prettyPhone(result.to)}.`);
}

async function confirmSend() {
  const checked = document.getElementById("consent-check");
  if (!checked || !checked.checked) {
    toast("Confirm they asked to receive this.");
    return;
  }
  const button = document.getElementById("confirm-send");
  if (button) button.disabled = true;
  const pending = state.pendingSend;
  let campaign;
  if (pending && pending.id) {
    campaign = await api(`/api/campaigns/${pending.id}/send`, {
      method: "POST",
      body: JSON.stringify({ consent: true }),
    });
  } else {
    const blast = state.blast;
    campaign = await api("/api/campaigns", {
      method: "POST",
      body: JSON.stringify({
        name: blast.name,
        body: blast.body,
        audience: blast.audience,
        list_id: blast.audience === "list" && blast.list_id ? Number(blast.list_id) : null,
        paste: blast.paste,
        consent: true,
        send: true,
      }),
    });
  }
  closeModal();
  state.campaigns = (await api("/api/campaigns")).campaigns;
  if (campaign.hint) toast(campaign.hint);
  toast("Blast started.");
  go(`campaigns/${campaign.id}`);
}

async function saveDraft() {
  syncBlastFromDom();
  if (!state.blast.body.trim()) {
    toast("Write a message first.");
    return;
  }
  const blast = state.blast;
  const campaign = await api("/api/campaigns", {
    method: "POST",
    body: JSON.stringify({
      name: blast.name,
      body: blast.body,
      audience: blast.audience,
      list_id: blast.audience === "list" && blast.list_id ? Number(blast.list_id) : null,
      paste: blast.paste,
      consent: false,
      send: false,
    }),
  });
  state.campaigns = (await api("/api/campaigns")).campaigns;
  toast("Draft saved.");
  go(`campaigns/${campaign.id}`);
}

function loadComposer(campaign) {
  state.blast = {
    name: campaign.name || "",
    body: campaign.body || "",
    audience: campaign.audience || "all",
    list_id: campaign.list_id ? String(campaign.list_id) : "",
    paste: campaign.paste || "",
  };
  go("campaigns/new");
}

async function onClick(event) {
  const audience = event.target.closest("[data-audience]");
  if (audience) {
    syncBlastFromDom();
    state.blast.audience = audience.dataset.audience;
    if (state.blast.audience === "list" && !state.blast.list_id && state.lists[0]) {
      state.blast.list_id = String(state.lists[0].id);
    }
    render();
    previewBlast();
    return;
  }
  const nav = event.target.closest("[data-nav]");
  if (nav && !event.target.closest("form")) {
    go(nav.dataset.nav);
    return;
  }
  const token = event.target.closest("[data-token]");
  if (token) {
    const field = document.getElementById("blast-body");
    const value = token.dataset.token;
    const start = field.selectionStart ?? field.value.length;
    const end = field.selectionEnd ?? field.value.length;
    field.value = field.value.slice(0, start) + value + field.value.slice(end);
    state.blast.body = field.value;
    field.focus();
    field.setSelectionRange(start + value.length, start + value.length);
    paintPhone();
    schedulePreview();
    return;
  }
  const starter = event.target.closest("[data-starter]");
  if (starter) {
    const field = document.getElementById("blast-body");
    field.value = STARTERS[Number(starter.dataset.starter)][1];
    state.blast.body = field.value;
    paintPhone();
    schedulePreview();
    return;
  }
  const button = event.target.closest("[data-action]");
  if (!button) {
    const row = event.target.closest("[data-action='open-campaign'], tr[data-action]");
    if (row && row.dataset.action === "open-campaign") go(`campaigns/${row.dataset.id}`);
    return;
  }
  const action = button.dataset.action;
  const id = Number(button.dataset.id);
  try {
    if (action === "close-modal") closeModal();
    else if (action === "add-person") personModal(null);
    else if (action === "edit-person") personModal(state.contacts.find((contact) => contact.id === id));
    else if (action === "import-people") importModal();
    else if (action === "new-list") listModal();
    else if (action === "filter-list") {
      state.peopleList = button.dataset.list === "all" ? "all" : Number(button.dataset.list);
      render();
    } else if (action === "filter-tag") {
      state.peopleTag = button.dataset.tag || "all";
      render();
    } else if (action === "campaign-filter") {
      state.campaignFilter = button.dataset.filter || "ongoing";
      render();
    } else if (action === "open-contact") {
      go(`contacts/${id}`);
    } else if (action === "clear-selection") {
      state.selected.clear();
      render();
    } else if (action === "delete-list") {
      const list = state.lists.find((item) => item.id === id);
      ask("Delete this group?", `${list ? list.name : "This group"} will be removed. Contacts stay in your book.`, "Delete group", async () => {
        await api(`/api/lists/${id}`, { method: "DELETE" });
        if (state.peopleList === id) state.peopleList = "all";
        closeModal();
        await reloadPeople();
        render();
      });
    } else if (action === "delete-person") {
      const person = state.contacts.find((contact) => contact.id === id);
      ask("Delete this contact?", `${person ? person.name || person.phone : "This contact"} will be removed from every group.`, "Delete", async () => {
        await api(`/api/contacts/${id}`, { method: "DELETE" });
        state.selected.delete(id);
        closeModal();
        await reloadPeople();
        if (state.contactId === id) go("contacts");
        else render();
      });
    } else if (action === "toggle-opt") {
      const person = state.contacts.find((contact) => contact.id === id);
      if (!person) return;
      if (person.opted_out) {
        ask("Opt back in?", "Only do this if they asked to hear from you again.", "Opt in", async () => {
          await api(`/api/contacts/${id}`, { method: "PATCH", body: JSON.stringify({ opted_out: false }) });
          closeModal();
          await reloadPeople();
          render();
        });
      } else {
        await api(`/api/contacts/${id}`, { method: "PATCH", body: JSON.stringify({ opted_out: true }) });
        await reloadPeople();
        render();
        toast("Marked as opted out. Blasts will skip them.");
      }
    } else if (action === "bulk-add") {
      const listId = Number(document.getElementById("bulk-list").value);
      if (!listId) return toast("Create a group first.");
      await api(`/api/lists/${listId}/members`, {
        method: "POST",
        body: JSON.stringify({ contact_ids: [...state.selected] }),
      });
      state.selected.clear();
      await reloadPeople();
      render();
      toast("Added to the list.");
    } else if (action === "bulk-remove") {
      await Promise.all([...state.selected].map((contactId) => api(
        `/api/lists/${state.peopleList}/members/${contactId}`,
        { method: "DELETE" }
      )));
      state.selected.clear();
      await reloadPeople();
      render();
      toast("Removed from the list.");
    } else if (action === "add-stop") {
      const field = document.getElementById("blast-body");
      if (!/stop/i.test(field.value)) {
        field.value = `${field.value.trim()}\n\nReply STOP to opt out.`.trim();
        state.blast.body = field.value;
        paintPhone();
        schedulePreview();
      }
    } else if (action === "open-send") {
      syncBlastFromDom();
      if (!state.blast.body.trim()) return toast("Write a message first.");
      await previewBlast();
      const preview = matchingPreview();
      if (!preview || !preview.recipients) return toast(preview && preview.hint ? preview.hint : "Nobody to message.");
      if (state.settings && state.settings.mode === "live" && !state.settings.ready) {
        return toast("Add your BulkSMS username and password in Settings before a live blast.");
      }
      state.pendingSend = { id: null };
      sendModal(false);
    } else if (action === "save-draft") {
      await saveDraft();
    } else if (action === "open-campaign") {
      go(`campaigns/${button.dataset.id}`);
    } else if (action === "send-draft") {
      state.pendingSend = { id };
      sendModal(true);
    } else if (action === "edit-draft") {
      const campaign = state.campaign && state.campaign.id === id ? state.campaign : state.campaigns.find((item) => item.id === id);
      if (campaign) loadComposer(campaign);
    } else if (action === "cancel-campaign") {
      await api(`/api/campaigns/${id}/cancel`, { method: "POST" });
      toast("Stopping the blast.");
      state.campaign = await api(`/api/campaigns/${id}`);
      state.campaigns = (await api("/api/campaigns")).campaigns;
      render();
    } else if (action === "delete-campaign") {
      ask("Delete this blast?", "The log for this blast will be removed from this computer.", "Delete", async () => {
        await api(`/api/campaigns/${id}`, { method: "DELETE" });
        closeModal();
        state.campaigns = (await api("/api/campaigns")).campaigns;
        state.stats = await api("/api/stats");
        go("campaigns");
      });
    } else if (action === "forget-password") {
      const form = document.getElementById("settings-form");
      await saveSettings(form, true);
    } else if (action === "check-balance") {
      const form = document.getElementById("settings-form");
      const result = await api("/api/settings/balance", {
        method: "POST",
        body: JSON.stringify({ username: form.username.value, password: form.password.value }),
      });
      toast(`BulkSMS balance: ${result.balance} credits.`);
    }
  } catch (error) {
    toast(error.message);
  }
}

function onInput(event) {
  const target = event.target;
  if (target.id === "people-search") {
    state.peopleQuery = target.value;
    render();
  } else if (target.id === "blast-body") {
    state.blast.body = target.value;
    paintPhone();
    paintSummary();
    schedulePreview();
  } else if (target.id === "blast-name") {
    state.blast.name = target.value;
  } else if (target.id === "blast-paste") {
    state.blast.paste = target.value;
    paintSummary();
    schedulePreview();
  }
}

function onChange(event) {
  const target = event.target;
  if (target.id === "consent-check") {
    const button = document.getElementById("confirm-send");
    if (button) button.disabled = !target.checked;
  } else if (target.id === "blast-list") {
    state.blast.list_id = target.value;
    previewBlast();
  } else if (target.classList.contains("row-check")) {
    const id = Number(target.dataset.id);
    if (target.checked) state.selected.add(id);
    else state.selected.delete(id);
    const bar = document.getElementById("bulk-bar");
    const count = document.getElementById("bulk-count");
    if (bar) bar.hidden = state.selected.size === 0;
    if (count) count.textContent = `${state.selected.size} selected`;
    const all = document.getElementById("select-all");
    if (all) {
      const visible = visibleContacts();
      const selected = visible.filter((contact) => state.selected.has(contact.id)).length;
      all.checked = visible.length > 0 && selected === visible.length;
      all.indeterminate = selected > 0 && selected < visible.length;
    }
  } else if (target.id === "select-all") {
    visibleContacts().forEach((contact) => {
      if (target.checked) state.selected.add(contact.id);
      else state.selected.delete(contact.id);
    });
    render();
  }
}

async function onSubmit(event) {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  event.preventDefault();
  try {
    if (form.id === "person-form") await savePerson(form);
    else if (form.id === "contact-detail-form") await saveContactDetail(form);
    else if (form.id === "import-form") await importPeople(form);
    else if (form.id === "list-form") await saveList(form);
    else if (form.id === "settings-form") await saveSettings(form);
    else if (form.id === "test-form") await sendTest(form);
    else if (form.id === "send-form") await confirmSend();
    else if (form.id === "confirm-form" && state.pendingYes) {
      const yes = state.pendingYes;
      state.pendingYes = null;
      await yes();
    }
  } catch (error) {
    toast(error.message);
    const button = form.querySelector("button[type=submit]");
    if (button) button.disabled = false;
  }
}

async function poll() {
  if (polling) return;
  if (!state.campaigns.some((campaign) => campaign.status === "sending")) return;
  polling = true;
  try {
    state.campaigns = (await api("/api/campaigns")).campaigns;
    const still = state.campaigns.some((campaign) => campaign.status === "sending");
    if (state.route === "campaigns" && state.campaignId) {
      state.campaign = await api(`/api/campaigns/${state.campaignId}`);
    }
    paintMode();
    if (state.route === "home" || state.route === "campaigns") render();
    if (!still) {
      state.stats = await api("/api/stats");
      toast("Campaign finished.");
      if (state.route === "home" || state.route === "campaigns") render();
    }
  } catch (_error) {
    /* keep polling on the next tick */
  } finally {
    polling = false;
  }
}

async function init() {
  document.body.addEventListener("click", onClick);
  document.body.addEventListener("input", onInput);
  document.body.addEventListener("change", onChange);
  document.body.addEventListener("submit", onSubmit);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeModal();
  });
  window.addEventListener("hashchange", () => { onHash(); });
  try {
    await loadAll();
  } catch (error) {
    document.getElementById("view").innerHTML = `<div class="content"><div class="page"><h1>Blast couldn't load</h1><p class="lede">${esc(error.message)}</p></div></div>`;
    return;
  }
  if (!location.hash) location.hash = "home";
  else onHash();
  setInterval(poll, 800);
}

init();
