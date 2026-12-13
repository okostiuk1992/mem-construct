(() => {
  const view = document.getElementById("view");
  let digest, project, loading;
  const painted = new WeakMap();

  function browserLink(key) {
    return "api/projects/" + state.digest + "/sessions/open?" + new URLSearchParams({ key });
  }

  function conversation(key, data) {
    const split = key.indexOf(":");
    const id = key.slice(split + 1);
    const tool = key.slice(0, split);
    const parent = data.sessions[key].parent;
    return h("a", { href: browserLink(key), target: "_blank", rel: "noopener noreferrer", title: id },
      "Open " + tool + (parent ? " sub-agent · " : " chat · ") + id.slice(0, 8) + " ↗");
  }

  function usage(slot, data) {
    slot.hidden = !data.usage?.length;
    if (slot.hidden) { slot.replaceChildren(); return; }
    const headings = ["Agent", "Chats", "Tokens today", "Delivered", "Created", "Verified", "Verdicts", "Pass rate"];
    const rows = data.usage.map(({agent, sessions, tokens, stats, pass_rate}) => {
      const values = [agent, sessions, tokens.toLocaleString(), stats.delivered, stats.created, stats.verified,
        stats.passed + " passed · " + stats.failed + " failed", pass_rate == null ? "—" : pass_rate + "%"];
      return h("tr", {}, values.map((value, i) => h("td", { "data-label": headings[i] }, String(value))));
    });
    slot.replaceChildren(h("h2", {}, "Linked chats · Last 24 hours"),
      h("p", { class: "muted" }, "Today’s tokens include sub-agents in this repository. Memory counts cover linked tasks. Pass rates include only tasks with verdicts. These figures show association only."),
      h("div", { class: "table-wrap" }, h("table", { class: "stack" },
        h("thead", {}, h("tr", {}, headings.map(label => h("th", { scope: "col" }, label)))), h("tbody", {}, rows))));
  }

  function render(slot, data) {
    if (slot.hasAttribute("data-usage")) return usage(slot, data);
    const task = slot.dataset.sessions;
    const sessions = data.sessions || {};
    const keys = Object.keys(sessions).filter(key =>
      task ? data.tasks[key]?.includes(task) : !sessions[sessions[key].parent]);
    if (!keys.length) { slot.hidden = true; slot.replaceChildren(); return; }
    slot.hidden = false;
    const children = task ? keys.map(key => conversation(key, data)) : [h("strong", {}, "Agent Sessions · Last 24 hours")];
    if (!task) {
      children.push(h("a", { href: browserLink(""), target: "_blank", rel: "noopener noreferrer" }, "Connect Agent Sessions ↗"));
      for (const [status, label] of Object.entries({waiting:"Waiting", stalled:"Stalled", review:"Ready for review", active:"Active", idle:"Idle", archived:"Archived"})) {
        const group = keys.filter(key => data.sessions[key].status === status);
        if (group.length) children.push(h("details", {}, h("summary", {}, label + " (" + group.length + ")"),
          group.map(key => h("div", {}, conversation(key, data)))));
      }
    }
    if (slot.hasAttribute("data-finish") && keys.some(key => data.sessions[key].status === "review")) {
      const candidates = data.review[task] || [];
      const links = candidates.map(({id}) => h("a", { href: "#/" + state.digest + "/review?record=" + id }, "Review #" + id));
      children.unshift(h("strong", {}, "Session review"));
      children.push(...links, h("a", { href: "#/" + state.digest + "/sharing" }, "Review sharing options"),
        h("span", { class: "muted" }, "Check the changes in the chat. Decide on each memory and the task verdict separately. Mark only chats in Ready for review as reviewed in Agent Sessions."));
    }
    const paths = new Set(keys.flatMap(key => data.sessions[key].files || []));
    if (paths.size) {
      children.push(h("details", {}, h("summary", {}, "File overlaps (" + paths.size + ")"),
        h("p", { class: "muted" }, "Multiple chats edited these files. Check the changes for conflicts."),
        [...paths].map(path => h("div", {}, h("code", {}, path), " ",
          keys.filter(key => data.sessions[key].files.includes(path)).map(key => conversation(key, data))))));
    }
    slot.replaceChildren(...children);
  }

  async function update(force = false) {
    const current = state.digest;
    if (!current || !view.querySelector("[data-sessions]")) return;
    if ((force || digest !== current) && loading !== current) {
      loading = current;
      let next;
      try { next = await projectApi("sessions", {}, current); }
      catch { next = {}; }
      if (loading === current) loading = null;
      if (current !== state.digest) return;
      if (digest !== current || JSON.stringify(project) !== JSON.stringify(next)) project = next;
      digest = current;
    }
    if (digest !== current) return;
    for (const slot of view.querySelectorAll("[data-sessions]")) {
      if (painted.get(slot) === project) continue;
      painted.set(slot, project);
      render(slot, project);
    }
  }

  new MutationObserver(() => update()).observe(view, { childList: true, subtree: true });
  setInterval(() => update(true), 12000);
  update();
})();
