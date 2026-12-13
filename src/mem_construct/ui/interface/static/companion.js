(() => {
  const view = document.getElementById("view");
  let digest, project, loading;
  const painted = new WeakMap();

  function conversation(key, data) {
    const split = key.indexOf(":");
    const id = key.slice(split + 1);
    const tool = key.slice(0, split);
    const parent = data.sessions[key].parent;
    const url = new URL(parent ? "/agent" : "/s", "http://127.0.0.1:7340");
    url.search = new URLSearchParams(parent ? { tool: parent.split(":")[0],
      id: parent.slice(parent.indexOf(":") + 1), agent: id } : { tool, id });
    return h("a", { href: url.href, target: "_blank", rel: "noopener noreferrer", title: id },
      "Open " + tool + (parent ? " sub-agent · " : " chat · ") + id.slice(0, 8) + " ↗");
  }

  function render(slot, data) {
    const task = slot.dataset.sessions;
    const keys = Object.keys(data.sessions || {}).filter(key => task ? data.tasks[key]?.includes(task) : !data.sessions[key].parent);
    if (!keys.length) { slot.hidden = true; slot.replaceChildren(); return; }
    slot.hidden = false;
    const children = task ? keys.map(key => conversation(key, data)) : [h("strong", {}, "Agent Sessions · Last 24 hours")];
    if (!task) {
      for (const [status, label] of Object.entries({waiting:"Waiting", stalled:"Stalled", review:"Ready for review", active:"Active", idle:"Idle", archived:"Archived"})) {
        const group = keys.filter(key => data.sessions[key].status === status);
        if (group.length) children.push(h("details", {}, h("summary", {}, label + " (" + group.length + ")"),
          group.map(key => h("div", {}, conversation(key, data)))));
      }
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
