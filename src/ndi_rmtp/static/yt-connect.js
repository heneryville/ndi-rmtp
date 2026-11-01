// Google device-flow sign-in, shared by /setup and the stream page's connect step.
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
