// Aura collections: queue selection, live calling-round status, party page refresh.
(() => {
  const inr = (value) => {
    const n = Math.round(Number(value) || 0);
    let s = String(Math.abs(n));
    if (s.length > 3) s = s.slice(0, -3).replace(/\B(?=(\d{2})+(?!\d))/g, ",") + "," + s.slice(-3);
    return (n < 0 ? "−" : "") + "₹" + s;
  };

  // ---- queue: pick parties, keep the action bar honest ----
  const form = document.getElementById("pick-form");
  if (form) {
    const picks = [...form.querySelectorAll("input.pick")];
    const all = document.getElementById("pick-all");
    const summary = document.getElementById("pick-summary");
    const go = document.getElementById("pick-go");
    const max = Number(form.dataset.max || 30);

    const update = () => {
      const chosen = picks.filter((p) => p.checked);
      const total = chosen.reduce((sum, p) => sum + Number(p.dataset.amount || 0), 0);
      const full = chosen.length >= max;
      picks.forEach((p) => {
        p.closest("tr").classList.toggle("picked", p.checked);
        p.disabled = !p.checked && full;
      });
      if (all) {
        all.checked = chosen.length > 0 && chosen.length === Math.min(picks.length, max);
        all.indeterminate = chosen.length > 0 && !all.checked;
      }
      if (go) {
        go.disabled = chosen.length === 0;
        go.textContent = chosen.length ? `Review ${chosen.length} ${chosen.length === 1 ? "call" : "calls"}` : "Review calls";
      }
      if (summary) {
        summary.textContent = chosen.length
          ? `${chosen.length} selected · asking for ${inr(total)}${full ? ` · ${max} is the most per round` : ""}`
          : "Select parties to call.";
      }
    };

    picks.forEach((p) => p.addEventListener("change", update));
    if (all) {
      all.addEventListener("change", () => {
        let n = 0;
        picks.forEach((p) => { p.checked = all.checked && n++ < max; });
        update();
      });
    }
    update();
  }

  // ---- calling round: poll until every call has an answer ----
  const batch = document.getElementById("batch");
  if (batch && batch.dataset.finished === "false") {
    const statusTag = document.getElementById("batch-status");
    const labels = { running: "Calling", done: "Finished", cancelled: "Stopped", interrupted: "Interrupted by restart" };

    const paint = (row, a) => {
      const st = row.querySelector(".st");
      const dot = document.createElement("span");
      dot.className = `dot s-${a.status}`;
      st.replaceChildren(dot, document.createTextNode(a.status_label));

      const res = row.querySelector(".res");
      res.replaceChildren();
      if (a.stamp) {
        const stamp = document.createElement("span");
        stamp.className = `stamp thunk${a.red ? " red" : ""}`;
        stamp.textContent = a.stamp;
        res.append(stamp);
      } else if (a.info) {
        const note = document.createElement("span");
        note.className = a.status === "failed" ? "err" : "muted";
        note.textContent = a.info;
        res.append(note);
      }
      row.querySelector(".dur").textContent = a.duration ? `${a.duration}s` : "";
    };

    const tick = async () => {
      let data;
      try {
        const response = await fetch(batch.dataset.statusUrl, { headers: { Accept: "application/json" } });
        if (response.status === 401) return location.reload();
        if (!response.ok) throw new Error(String(response.status));
        data = await response.json();
      } catch {
        setTimeout(tick, 6000);
        return;
      }
      for (const a of data.attempts) {
        const row = document.getElementById(`att-${a.id}`);
        if (row && row.dataset.status !== a.status) {
          row.dataset.status = a.status;
          paint(row, a);
        }
      }
      if (statusTag) {
        statusTag.textContent = labels[data.status] || data.status;
        statusTag.className = `tag status-${data.status}`;
      }
      if (data.status !== "running") document.querySelectorAll('form[action$="/cancel"]').forEach((f) => f.remove());
      if (!data.finished) setTimeout(tick, 3000);
    };
    setTimeout(tick, 2000);
  }

  // ---- party page: reload once the call in progress has a result ----
  const poll = document.querySelector("[data-party-poll]");
  if (poll) {
    const tick = async () => {
      try {
        const response = await fetch(poll.dataset.partyPoll, { headers: { Accept: "application/json" } });
        const data = await response.json();
        if (!data.in_flight) {
          location.reload();
          return;
        }
      } catch {
        /* keep polling */
      }
      setTimeout(tick, 4000);
    };
    setTimeout(tick, 4000);
  }
})();
