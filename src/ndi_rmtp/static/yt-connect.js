// Google device-flow sign-in, used by the stream page's connect step.
async function ytConnect(ward, onCode) {
  const r = await fetch("/api/youtube/connect", { method: "POST", body: new URLSearchParams({ ward }) });
  let st = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(st.detail || `HTTP ${r.status}`);
  while (st.state === "pending") {
    onCode(st);
    await new Promise(res => setTimeout(res, 3000));
    st = await fetch(`/api/youtube/connect?ward=${encodeURIComponent(ward)}`).then(res => res.json());
  }
  return st;
}

// execCommand, not navigator.clipboard: the appliance is served over plain http, where that API is missing.
function copyText(text) {
  const ta = document.createElement("textarea");
  ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
  document.body.appendChild(ta); ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (_) {}
  ta.remove();
  return ok;
}
