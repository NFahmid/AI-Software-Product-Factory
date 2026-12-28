"use strict";

/*
 * The review viewer page. Everything it shows arrives as JSON from the viewer server and is drawn
 * with textContent / text nodes only: diffs, file names, story and review text are untrusted. There
 * is no inline script or style, no HTML string is ever built, and the page has no way to change
 * anything: it only issues GET requests.
 */
(function () {
  const POLL_MS = 3000;
  const PAGE_LIMIT = 500;
  const app = document.getElementById("app");

  // ----- small helpers ---------------------------------------------------------------------

  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    for (const [key, value] of Object.entries(props || {})) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") el.className = value;
      else if (key === "text") el.textContent = value;
      else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
      else if (key === "href") {
        if (/^https?:\/\//i.test(value)) {
          el.setAttribute("href", value);
          el.setAttribute("rel", "noopener noreferrer");
          el.setAttribute("target", "_blank");
        }
      } else el.setAttribute(key, value === true ? "" : String(value));
    }
    for (const kid of kids.flat()) {
      if (kid === null || kid === undefined || kid === false) continue;
      el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }

  async function getJson(url, etag) {
    const headers = etag ? { "If-None-Match": etag } : {};
    const res = await fetch(url, { credentials: "same-origin", cache: "no-store", headers });
    if (res.status === 304) return { notModified: true, etag };
    let body = null;
    try {
      body = await res.json();
    } catch (e) {
      body = null;
    }
    if (!res.ok) {
      const error = new Error((body && body.message) || "The request failed (" + res.status + ").");
      error.status = res.status;
      throw error;
    }
    return { data: body, etag: res.headers.get("ETag") };
  }

  const KIND = {
    passed: "ok", succeeded: "ok", met: "ok", SUCCEEDED: "ok", ACTIVE: "ok", SAVED: "ok",
    failed: "err", error: "err", timed_out: "err", not_met: "err", FAILED: "err", LOST: "err", MISSING: "err",
    changes_required: "warn", not_verifiable: "warn", IN_PROGRESS: "warn", skipped: "",
  };

  function chip(text, status) {
    const kind = KIND[status === undefined ? text : status] || "";
    return h("span", { class: "chip " + kind, text: String(text).toLowerCase().replace(/_/g, " ") });
  }

  const short = (sha) => (sha ? String(sha).slice(0, 7) : "-");
  const LETTER = { added: "A", modified: "M", deleted: "D", renamed: "R" };

  function note(text, kind) {
    return h("p", { class: kind || "muted", text });
  }

  function fatal(message) {
    app.replaceChildren(h("p", { class: "pad err", text: message }));
  }

  // ----- diff pane -------------------------------------------------------------------------

  function appendRows(body, rows) {
    for (const row of rows) {
      const tr = h("tr", { class: row.kind });
      if (row.kind === "hunk" || row.kind === "note" || row.kind === "binary") {
        tr.append(h("td", { colspan: 4, text: row.old_text || "" }));
      } else {
        tr.append(
          h("td", { class: "no old-no", text: row.old_no === null ? "" : String(row.old_no) }),
          h("td", { class: "code old", text: row.old_text === null ? "" : row.old_text }),
          h("td", { class: "no new-no", text: row.new_no === null ? "" : String(row.new_no) }),
          h("td", { class: "code new", text: row.new_text === null ? "" : row.new_text }),
        );
      }
      body.append(tr);
    }
  }

  // ``urlFor(path, offset)`` builds the diff request; the pane draws one file at a time.
  function createDiffPane(urlFor) {
    const el = h("div");
    let ticket = 0;

    function build(path, data) {
      const body = h("tbody");
      appendRows(body, data.rows);
      const parts = [];
      if (data.note) parts.push(h("p", { class: "banner", text: data.note }));
      if (data.truncated) parts.push(h("p", { class: "banner", text: "This file is large: only its start is shown." }));
      parts.push(h("h3", { class: "mono", text: path }));
      parts.push(h("div", { class: "diff-wrap" }, h("table", { class: "diff" }, body)));
      if (data.next_offset !== null && data.next_offset !== undefined) {
        const more = h("button", { text: "Show more", type: "button" });
        let next = data.next_offset;
        more.addEventListener("click", async () => {
          more.disabled = true;
          try {
            const page = await getJson(urlFor(path, next));
            appendRows(body, page.data.rows);
            if (page.data.next_offset === null) more.remove();
            else {
              next = page.data.next_offset;
              more.disabled = false;
            }
          } catch (e) {
            more.disabled = false;
            more.after(h("span", { class: "err", text: " " + e.message }));
          }
        });
        parts.push(h("p", {}, more, " ", h("span", { class: "muted", text: data.total + " rows in all" })));
      }
      return parts;
    }

    async function show(path) {
      const mine = ++ticket;
      el.replaceChildren(note("Loading..."));
      try {
        const res = await getJson(urlFor(path, 0));
        if (mine === ticket) el.replaceChildren(...build(path, res.data));
      } catch (e) {
        if (mine === ticket) el.replaceChildren(note(e.message, "err"));
      }
    }

    function clear(message) {
      ticket++;
      el.replaceChildren(note(message || "Select a file."));
    }

    return { el, show, clear };
  }

  // ----- the file list ---------------------------------------------------------------------

  function fileItem(file, selected, onSelect) {
    const letter = LETTER[file.status] || "M";
    const label = file.old_path ? file.old_path + " → " + file.path : file.path;
    return h(
      "button",
      { class: "item" + (selected ? " on" : ""), type: "button", onclick: onSelect },
      h("span", { class: "letter " + letter, text: letter }),
      h("span", { class: "grow mono", text: label }),
      file.binary
        ? h("span", { class: "muted", text: "bin" })
        : h("span", {}, h("span", { class: "plus", text: "+" + file.additions }), " ", h("span", { class: "minus", text: "−" + file.deletions })),
    );
  }

  // Shared by both pages: a list of files (from ``load()``) whose selected file is drawn in ``pane``.
  function createFiles(pane, emptyText) {
    const el = h("div");
    const state = { files: [], selected: null, message: null };

    function draw() {
      if (state.message) {
        el.replaceChildren(note(state.message));
        return;
      }
      if (!state.files.length) {
        el.replaceChildren(note(emptyText));
        return;
      }
      el.replaceChildren(
        ...state.files.map((file) =>
          fileItem(file, file.path === state.selected, () => select(file.path)),
        ),
      );
    }

    function select(path) {
      state.selected = path;
      draw();
      pane.show(path);
    }

    function set(files, message) {
      const keep = state.files.length && state.selected;
      state.files = files || [];
      state.message = message || null;
      if (state.message || !state.files.length) {
        state.selected = null;
        draw();
        pane.clear(state.message || emptyText);
        return;
      }
      const stay = keep && state.files.some((f) => f.path === keep);
      select(stay ? keep : state.files[0].path);
    }

    function step(delta) {
      if (!state.files.length) return;
      const at = state.files.findIndex((f) => f.path === state.selected);
      const next = Math.min(state.files.length - 1, Math.max(0, at + delta));
      select(state.files[next].path);
    }

    return { el, set, step, state };
  }

  function onKeys(files) {
    document.addEventListener("keydown", (event) => {
      const tag = (event.target && event.target.tagName) || "";
      if (event.ctrlKey || event.metaKey || event.altKey || tag === "SELECT" || tag === "INPUT") return;
      if (event.key === "j") files.step(1);
      else if (event.key === "k") files.step(-1);
    });
  }

  // ----- panels ----------------------------------------------------------------------------

  function renderStory(summary, iteration) {
    const story = summary.story || {};
    const review = iteration && iteration.review;
    const verdicts = {};
    for (const r of (review && review.criteria_results) || []) {
      const n = String(r.criterion_id || "").replace(/\D/g, "");
      if (n) verdicts[n] = r;
    }
    const parts = [h("h3", { text: (story.id || "") + " " + (story.title || "") })];
    if (story.as_a) parts.push(h("p", { text: "As a " + story.as_a + ", I want " + story.i_want + " so that " + story.so_that + "." }));
    const list = h("ol");
    (story.criteria || []).forEach((text, index) => {
      const verdict = verdicts[String(index + 1)];
      list.append(
        h("li", {}, text, verdict ? [" ", chip(verdict.verdict)] : null,
          verdict && verdict.evidence ? h("div", { class: "muted", text: verdict.evidence }) : null),
      );
    });
    parts.push(h("h2", { text: "Acceptance criteria" }), list.children.length ? list : note("No criteria."));
    return parts;
  }

  function renderCi(iteration) {
    if (!iteration) return [note("No iteration yet.")];
    const ci = iteration.ci;
    if (!ci) return [note("CI has not run for this iteration yet.")];
    const counts = ci.counts || {};
    const parts = [
      h("p", {}, "CI ", chip(ci.status || "?"), " ",
        h("span", { class: "muted", text: (counts.passed || 0) + " passed, " + (counts.failed || 0) + " failed, " + (counts.skipped || 0) + " skipped" })),
    ];
    const rows = (ci.checks || []).map((c) =>
      h("tr", {}, h("td", { text: c.name }), h("td", {}, chip(c.status || "?")),
        h("td", { text: c.exit_code === null || c.exit_code === undefined ? "-" : String(c.exit_code) }),
        h("td", { text: c.duration_seconds === null || c.duration_seconds === undefined ? "-" : c.duration_seconds + "s" }),
        h("td", { text: c.required ? "yes" : "" })),
    );
    parts.push(h("table", { class: "plain" },
      h("thead", {}, h("tr", {}, ["Check", "Status", "Exit", "Time", "Required"].map((t) => h("th", { text: t })))),
      h("tbody", {}, rows)));
    for (const c of ci.checks || []) {
      if (c.output_tail) parts.push(h("h3", { text: c.name + " (output, last lines)" }), h("pre", { class: "out", text: c.output_tail }));
      else if (c.failure_reason) parts.push(note(c.name + ": " + c.failure_reason, "err"));
    }
    return parts;
  }

  function issueCards(title, items) {
    if (!items || !items.length) return [note(title + ": none")];
    const out = [h("h3", { text: title })];
    for (const item of items) {
      if (typeof item !== "object" || item === null) {
        out.push(h("div", { class: "card", text: String(item) }));
        continue;
      }
      const head = [item.id, item.severity, item.category, item.location].filter(Boolean).join("  ·  ");
      out.push(h("div", { class: "card" }, head ? h("div", { class: "meta", text: head }) : null,
        h("div", { text: item.description || item.behaviour || "" }),
        item.suggested_fix || item.suggested_test ? h("div", { class: "muted", text: "Fix: " + (item.suggested_fix || item.suggested_test) }) : null));
    }
    return out;
  }

  function renderReview(iteration) {
    if (!iteration) return [note("No iteration yet.")];
    const review = iteration.review;
    if (!review) return [note("The Reviewer has not judged this iteration yet.")];
    const parts = [h("p", {}, "Decision ", chip(review.decision || "?"), " ", h("span", { class: "muted", text: review.review_id || "" })),
      h("p", { text: review.summary || "" })];
    const results = review.criteria_results || [];
    if (results.length) {
      parts.push(h("table", { class: "plain" },
        h("thead", {}, h("tr", {}, ["Criterion", "Verdict", "Evidence"].map((t) => h("th", { text: t })))),
        h("tbody", {}, results.map((r) => h("tr", {}, h("td", { text: r.criterion_id }), h("td", {}, chip(r.verdict || "?")), h("td", { text: r.evidence || "" }))))));
    }
    parts.push(...issueCards("Blocking issues", review.blocking_issues));
    parts.push(...issueCards("Non-blocking issues", review.non_blocking_issues));
    parts.push(...issueCards("Test gaps", review.test_gaps));
    parts.push(...issueCards("Security concerns", review.security_concerns));
    return parts;
  }

  // ----- the running app -------------------------------------------------------------------

  const APP_URL = /^http:\/\/127\.0\.0\.1:\d{1,5}\/$/;
  const APP_STATE = {
    RUNNING: ["running", "ok"], STARTING: ["starting", "warn"], INSTALLING: ["installing dependencies", "warn"],
    STOPPING: ["stopping", "warn"], STOPPED: ["stopped", ""], FAILED: ["could not run", "err"],
  };

  function renderApp(s) {
    const app = s.app;
    const parts = [h("h3", { text: "Running app" })];
    if (!app) {
      parts.push(note(s.panels.app));
      return parts;
    }
    const [label, kind] = APP_STATE[app.state] || [String(app.state), ""];
    parts.push(h("p", {}, h("span", { class: "chip " + kind, text: label })));
    // Only the factory's own loopback address becomes a link.
    if (app.state === "RUNNING" && typeof app.url === "string" && APP_URL.test(app.url)) {
      parts.push(h("p", {}, h("a", { href: app.url, target: "_blank", rel: "noopener noreferrer", text: app.url })));
      parts.push(note("The app runs in the sandbox with no network access. It stops when the delivery ends or nobody uses it for a while."));
    }
    if (app.reason) parts.push(h("pre", { class: "out", text: String(app.reason) }));
    return parts;
  }

  // ----- screenshots -----------------------------------------------------------------------

  const SHOT_STATE = {
    compared: ["compared", ""],
    new_page: ["new page", "ok"],
    removed: ["removed", "warn"],
    after_failed: ["failed to render after the change", "err"],
    before_failed: ["could not render before", "warn"],
    failed: ["failed to render", "err"],
  };

  function shotUrl(versionId, iteration, name) {
    return "/shots/" + encodeURIComponent(versionId) + "/" + iteration + "/" + encodeURIComponent(name);
  }

  function shotImage(versionId, iteration, name, label) {
    if (!name) return h("div", { class: "shot empty muted", text: label + ": none" });
    return h("figure", { class: "shot" },
      h("img", { src: shotUrl(versionId, iteration, name), alt: label, loading: "lazy" }),
      h("figcaption", { class: "muted", text: label }));
  }

  // Before and after on top of each other; the slider moves the dividing line.
  function shotSlider(versionId, iteration, entry) {
    const wrap = h("div", { class: "slider" });
    const before = h("img", { src: shotUrl(versionId, iteration, entry.before), alt: "Before", class: "under" });
    const after = h("img", { src: shotUrl(versionId, iteration, entry.after), alt: "After", class: "over" });
    const range = h("input", { type: "range", min: 0, max: 100, value: 50, "aria-label": "Before / after" });
    const move = () => { after.style.clipPath = "inset(0 0 0 " + range.value + "%)"; };
    range.addEventListener("input", move);
    move();
    wrap.append(before, after);
    return h("div", {}, wrap, range);
  }

  function describeFor(manifest, entry) {
    const device = entry.viewport[0] <= 500 ? "mobile" : "desktop";
    return (manifest.descriptions || []).find((d) => d.route === entry.route && (d.viewport === device || d.viewport === "both"));
  }

  function renderEntry(manifest, entry, mode) {
    const version = manifest.version_id;
    const it = manifest.iteration;
    const [label, kind] = SHOT_STATE[entry.state] || [entry.state, ""];
    const head = h("div", {}, h("strong", { class: "mono", text: entry.route }), " ",
      h("span", { class: "muted", text: entry.viewport[0] + "x" + entry.viewport[1] }), " ",
      entry.kind === "extra" ? h("span", { class: "chip", text: "always captured" }) : null, " ",
      label ? h("span", { class: "chip " + kind, text: label }) : null, " ",
      entry.changed_ratio === null || entry.changed_ratio === undefined ? null
        : h("span", { class: "chip", text: (entry.changed_ratio * 100).toFixed(entry.changed_ratio < 0.01 ? 2 : 1) + "% changed" }),
      entry.size_changed ? h("span", { class: "chip warn", text: "page height changed" }) : null);
    const parts = [head];
    const description = describeFor(manifest, entry);
    if (description) {
      parts.push(h("p", { text: description.summary }));
      if ((description.changes || []).length) parts.push(h("ul", {}, description.changes.map((c) => h("li", { text: c }))));
    }
    if (mode === "slider" && entry.before && entry.after) {
      parts.push(shotSlider(version, it, entry));
    } else {
      parts.push(h("div", { class: "shots" },
        shotImage(version, it, entry.before, "Before"),
        shotImage(version, it, entry.after, "After"),
        shotImage(version, it, entry.diff, "Difference")));
    }
    if (entry.status_after !== null && entry.status_after !== undefined && entry.status_after >= 400) {
      parts.push(note("After the change the page answered HTTP " + entry.status_after + ".", "err"));
    }
    if ((entry.errors_after || []).length) parts.push(h("pre", { class: "out", text: entry.errors_after.join("\n") }));
    if (entry.error) parts.push(note(entry.error, "warn"));
    return h("div", { class: "card" }, parts);
  }

  function renderShots(manifest, state) {
    const status = manifest.status || "pending";
    const parts = [h("p", {}, "Screenshots ", chip(status), " ",
      h("span", { class: "muted", text: manifest.reason || "" }))];
    if (status === "pending") parts.push(note("Not captured yet. They are taken in the background after an iteration is fetched."));
    if (status === "no_ui") parts.push(note("This iteration changed no page."));
    if ((manifest.entries || []).length) {
      parts.push(h("div", { class: "seg" },
        h("button", { type: "button", class: state.mode === "side" ? "on" : "", text: "Side by side", onclick: () => { state.mode = "side"; state.redraw(); } }),
        h("button", { type: "button", class: state.mode === "slider" ? "on" : "", text: "Slider", onclick: () => { state.mode = "slider"; state.redraw(); } })));
    }
    for (const entry of manifest.entries || []) parts.push(renderEntry(manifest, entry, state.mode));
    for (const page of manifest.removed_pages || []) parts.push(note((page.route || page.path) + ": " + page.reason, "warn"));
    if ((manifest.not_captured || []).length) {
      parts.push(h("h3", { text: "Not captured" }));
      for (const item of manifest.not_captured) parts.push(note((item.route || item.path) + " - " + item.reason));
    }
    if (manifest.description_note) parts.push(note("Description: " + manifest.description_note));
    return parts;
  }

  // The last iteration of two versions: the "after" shots of the older next to the newer.
  function renderShotComparison(sides) {
    const older = sides.older;
    const newer = sides.newer;
    const key = (e) => e.route_hash + ":" + e.viewport[0];
    const left = {};
    for (const e of older.entries || []) if (e.after) left[key(e)] = e;
    const parts = [h("p", { class: "muted", text: older.story + "  →  " + newer.story })];
    let any = false;
    for (const e of newer.entries || []) {
      const other = left[key(e)];
      if (!e.after && !other) continue;
      any = true;
      parts.push(h("div", { class: "card" },
        h("div", {}, h("strong", { class: "mono", text: e.route }), " ", h("span", { class: "muted", text: e.viewport[0] + "x" + e.viewport[1] })),
        h("div", { class: "shots" },
          other ? shotImage(older.version_id, older.iteration, other.after, "Older version") : h("div", { class: "shot empty muted", text: "Older version: no page" }),
          e.after ? shotImage(newer.version_id, newer.iteration, e.after, "Newer version") : h("div", { class: "shot empty muted", text: "Newer version: no page" }))));
    }
    if (!any) parts.push(note("Neither version has screenshots of a changed page."));
    return parts;
  }

  // ----- the workflow page -----------------------------------------------------------------

  function workflowPage(workflowId) {
    const base = "/api/workflows/" + workflowId;
    const st = { summary: null, etag: null, iteration: null, against: "base", tab: "changes", follow: true, offline: false };
    const top = h("div", { class: "topbar" });
    const side = h("div", { class: "side" });
    const tabs = h("div", { class: "tabs" });
    const pane = h("div", { class: "pane" });
    const diff = createDiffPane((path, offset) =>
      base + "/diff?iteration=" + st.iteration + "&against=" + st.against + "&path=" + encodeURIComponent(path) + "&offset=" + offset + "&limit=" + PAGE_LIMIT);
    const files = createFiles(diff, "No files changed in this iteration.");
    const filesNote = h("div");
    const changes = h("div", {}, filesNote, diff.el);
    onKeys(files);
    app.replaceChildren(h("div", { class: "shell" }, top, h("div", { class: "body" }, side, h("div", { class: "main" }, tabs, pane))));

    const TABS = [["changes", "Changes"], ["story", "Story & criteria"], ["ci", "CI"], ["review", "Review"], ["shots", "Screenshots"], ["app", "App"]];
    const iterationOf = () => ((st.summary && st.summary.iterations) || []).find((i) => i.iteration === st.iteration) || null;

    function drawTop() {
      const s = st.summary;
      const story = s.story || {};
      const title = (story.id ? story.id + " " : "") + (story.title || s.workflow.name || "Workflow");
      const items = [h("h1", { text: title }), chip(s.workflow.state)];
      if (s.local_copy) items.push(h("span", { class: "chip", text: "local copy: " + s.local_copy.status.toLowerCase() }));
      if (s.version) items.push(chip("version: " + s.version.status, s.version.status));
      items.push(h("span", { class: "spacer" }));
      if (s.mr && s.mr.url) items.push(h("a", { href: s.mr.url, text: "Draft MR !" + (s.mr.iid || "") }));
      if (st.offline) items.push(h("span", { class: "chip warn", text: "reconnecting..." }));
      top.replaceChildren(...items);
    }

    function drawSide() {
      const its = (st.summary && st.summary.iterations) || [];
      const parts = [h("h2", { text: "Iterations" })];
      if (!its.length) parts.push(note("No engineering iteration yet."));
      for (const it of its) {
        parts.push(h("button", { class: "item" + (it.iteration === st.iteration ? " on" : ""), type: "button", onclick: () => pick(it.iteration) },
          h("span", { class: "grow", text: "Iteration " + it.iteration }),
          it.ci ? chip("ci " + (it.ci.status || "?"), it.ci.status) : null,
          it.review ? chip(it.review.decision || "?", it.review.decision) : null));
      }
      parts.push(h("h2", { text: "Changes shown against" }),
        h("div", { class: "seg" },
          h("button", { type: "button", class: st.against === "base" ? "on" : "", text: "Base", onclick: () => setAgainst("base") }),
          h("button", { type: "button", class: st.against === "previous" ? "on" : "", text: "Previous iteration", onclick: () => setAgainst("previous") })),
        h("h2", { text: "Files" }), files.el);
      side.replaceChildren(...parts);
    }

    function drawTabs() {
      tabs.replaceChildren(...TABS.map(([key, label]) => h("button", { type: "button", class: st.tab === key ? "on" : "", text: label, onclick: () => { st.tab = key; drawTabs(); drawPane(); } })));
    }

    const shotState = { mode: "side", manifest: null, key: null, redraw: () => {} };

    async function drawShots(it) {
      if (!it) {
        pane.replaceChildren(note("No iteration yet."));
        return;
      }
      const stamp = it.iteration + ":" + JSON.stringify(it.shots || null);
      shotState.redraw = () => pane.replaceChildren(...renderShots(shotState.manifest, shotState));
      if (shotState.key === stamp && shotState.manifest && shotState.manifest.iteration === it.iteration) {
        shotState.redraw();
        return;
      }
      pane.replaceChildren(note("Loading..."));
      try {
        const res = await getJson(base + "/shots?iteration=" + it.iteration);
        if (st.tab !== "shots" || st.iteration !== it.iteration) return;
        shotState.manifest = res.data;
        shotState.key = stamp;
        shotState.redraw();
      } catch (e) {
        if (st.tab === "shots") pane.replaceChildren(h("h3", { text: "Screenshots" }), note(e.status === 404 ? st.summary.panels.screenshots : e.message));
      }
    }

    function drawPane() {
      const it = iterationOf();
      const s = st.summary;
      if (st.tab === "changes") pane.replaceChildren(changes);
      else if (st.tab === "story") pane.replaceChildren(...renderStory(s, it));
      else if (st.tab === "ci") pane.replaceChildren(...renderCi(it));
      else if (st.tab === "review") pane.replaceChildren(...renderReview(it));
      else if (st.tab === "shots") drawShots(it);
      else pane.replaceChildren(...renderApp(s));
    }

    async function loadFiles() {
      if (st.iteration === null) {
        files.set([], "No engineering iteration yet.");
        return;
      }
      const wanted = st.iteration + "/" + st.against;
      try {
        const res = await getJson(base + "/files?iteration=" + st.iteration + "&against=" + st.against);
        if (wanted !== st.iteration + "/" + st.against) return;
        filesNote.replaceChildren(...(res.data.note ? [h("p", { class: "banner", text: res.data.note })] : []));
        files.set(res.data.files, null);
      } catch (e) {
        filesNote.replaceChildren();
        files.set([], e.message);
      }
      drawSide();
    }

    function pick(iteration) {
      const its = (st.summary && st.summary.iterations) || [];
      st.follow = its.length > 0 && iteration === its[its.length - 1].iteration;
      st.iteration = iteration;
      drawSide();
      drawPane();
      loadFiles();
    }

    function setAgainst(value) {
      if (st.against === value) return;
      st.against = value;
      drawSide();
      loadFiles();
    }

    function onSummary(previous) {
      const its = st.summary.iterations || [];
      const latest = its.length ? its[its.length - 1].iteration : null;
      const before = st.iteration;
      if (st.iteration === null || (st.follow && latest !== null && latest !== st.iteration)) st.iteration = latest;
      const sha = (list, n) => ((list || []).find((i) => i.iteration === n) || {}).commit_sha;
      const changed = before !== st.iteration || sha(previous && previous.iterations, st.iteration) !== sha(its, st.iteration);
      drawTop();
      drawSide();
      drawPane();
      if (changed) loadFiles();
    }

    async function poll() {
      try {
        const res = await getJson(base, st.etag);
        st.offline = false;
        if (!res.notModified) {
          const previous = st.summary;
          st.summary = res.data;
          st.etag = res.etag;
          if (!previous) drawTabs();
          onSummary(previous);
        } else if (st.summary) drawTop();
      } catch (e) {
        if (e.status === 404 || e.status === 401) return fatal(e.message);
        st.offline = true;
        if (st.summary) drawTop();
      }
      setTimeout(poll, POLL_MS);
    }

    poll();
  }

  // ----- the version comparison page -------------------------------------------------------

  function comparePage(older, newer) {
    const base = "/api/versions/" + older + "/compare/" + newer;
    const diff = createDiffPane((path, offset) => base + "/diff?path=" + encodeURIComponent(path) + "&offset=" + offset + "&limit=" + PAGE_LIMIT);
    const files = createFiles(diff, "The two versions have the same files.");
    onKeys(files);
    const head = h("div", { class: "topbar" }, h("h1", { text: "Compare two versions" }), h("span", { class: "muted", text: "older → newer" }));
    const side = h("div", { class: "side" }, h("h2", { text: "Files that differ" }), files.el);
    const pane = h("div", { class: "pane" }, diff.el);
    const tabs = h("div", { class: "tabs" });
    let loadedShots = null;
    function showTab(which) {
      tabs.replaceChildren(
        h("button", { type: "button", class: which === "files" ? "on" : "", text: "Changes", onclick: () => showTab("files") }),
        h("button", { type: "button", class: which === "shots" ? "on" : "", text: "Screenshots", onclick: () => showTab("shots") }));
      if (which === "files") {
        pane.replaceChildren(diff.el);
        return;
      }
      if (loadedShots) {
        pane.replaceChildren(...renderShotComparison(loadedShots));
        return;
      }
      pane.replaceChildren(note("Loading..."));
      getJson(base + "/shots").then(
        (res) => { loadedShots = res.data; if (tabs.querySelector(".on").textContent === "Screenshots") pane.replaceChildren(...renderShotComparison(loadedShots)); },
        (e) => pane.replaceChildren(note(e.message, "err")),
      );
    }
    showTab("files");
    app.replaceChildren(h("div", { class: "shell" }, head, h("div", { class: "body" }, side, h("div", { class: "main" }, tabs, pane))));
    getJson(base + "/files").then(
      (res) => {
        head.append(h("span", { class: "muted mono", text: short(res.data.older_sha) + " → " + short(res.data.newer_sha) }));
        files.set(res.data.files, null);
      },
      (e) => files.set([], e.message),
    );
  }

  // ----- routing ---------------------------------------------------------------------------

  const id = "([0-9a-fA-F-]{32,36})";
  const workflow = location.pathname.match(new RegExp("^/w/" + id + "$"));
  const compare = location.pathname.match(new RegExp("^/compare/" + id + "/" + id + "$"));
  if (workflow) workflowPage(workflow[1]);
  else if (compare) comparePage(compare[1], compare[2]);
  else app.replaceChildren(h("p", { class: "pad", text: "Open a workflow from the factory: /viewer in the terminal prints its link." }));
})();
