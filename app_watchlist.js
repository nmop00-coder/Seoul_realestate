/* 관심단지(watchlist) + 수집 호가(asking.json) 모듈. index.html 에서 SRE 로 사용. */
const SRE = (() => {
  const REPO = "nmop00-coder/Seoul_realestate";
  const API = `https://api.github.com/repos/${REPO}/contents/watchlist.json`;
  let watch = { limits: { total_max: 200, fast_max: 20 }, items: [] };
  let asking = { meta: {}, items: {} };
  let listeners = [];
  let pending = 0;
  let queue = Promise.resolve();

  const idOf = (d) => `${d.gu}|${d.dong}|${d.name}|${Math.floor(parseFloat(d.area))}㎡`;
  const token = () => { try { return localStorage.getItem("gh_pat") || ""; } catch (e) { return ""; } };
  const emit = () => listeners.forEach((f) => f());

  async function getJSON(url) {
    const r = await fetch(`${url}${url.includes("?") ? "&" : "?"}t=${Date.now()}`, { cache: "no-store" });
    if (!r.ok) throw new Error(url + " " + r.status);
    return r.json();
  }

  /* 최신 asking.json / watchlist.json 읽기 (화면 갱신은 호출한 쪽에서) */
  async function refresh() {
    try { asking = await getJSON("./asking.json"); } catch (e) { /* 아직 없음 */ }
    if (pending > 0) return; // 저장 중에는 낙관적 상태 유지
    let w = null;
    const pat = token();
    if (pat) { // Pages 배포 지연을 피하려고 토큰이 있으면 API 로 최신본을 읽음
      try {
        const r = await fetch(API, { headers: { Authorization: `Bearer ${pat}`, Accept: "application/vnd.github.raw+json" }, cache: "no-store" });
        if (r.ok) w = await r.json();
      } catch (e) {}
    }
    if (!w) { try { w = await getJSON("./watchlist.json"); } catch (e) {} }
    if (w && Array.isArray(w.items)) watch = w;
  }

  const get = (d) => watch.items.find((x) => x.id === idOf(d));
  const counts = () => ({ total: watch.items.length, fast: watch.items.filter((x) => x.fast).length });

  function capError(fast, alreadyFast) {
    const c = counts(), L = watch.limits;
    if (!alreadyFast && fast && c.fast >= L.fast_max) return `30분 수집은 최대 ${L.fast_max}개입니다 (현재 ${c.fast}개)`;
    return null;
  }

  let askToken = null;
  const setTokenPrompt = (f) => { askToken = f; };
  async function checkToken(t) {
    const r = await fetch(API, { headers: { Authorization: `Bearer ${t}`, Accept: "application/vnd.github+json" }, cache: "no-store" });
    return r.ok;
  }
  async function ensureToken() {
    if (token()) return true;
    const t = askToken ? await askToken() : window.prompt("관심단지 저장용 GitHub 토큰을 입력하세요.\n(이 저장소 전용, Contents 쓰기 권한만)");
    if (!t) return false;
    try { localStorage.setItem("gh_pat", t.trim()); } catch (e) {}
    return true;
  }

  /* apply(items) 를 서버의 최신 목록에 적용해 저장 → 다른 기기·PC 수집기가 바꾼 내용을 덮어쓰지 않음 */
  async function push(apply, tries = 3) {
    const head = { Authorization: `Bearer ${token()}`, Accept: "application/vnd.github+json" };
    const cur = await fetch(API, { headers: head, cache: "no-store" });
    if (cur.status === 401 || cur.status === 403) { localStorage.removeItem("gh_pat"); throw new Error("토큰이 올바르지 않습니다. 다시 시도해 주세요"); }
    if (!cur.ok && cur.status !== 404) throw new Error("저장 실패 (" + cur.status + ")");
    let sha, base = watch;
    if (cur.ok) {
      const j = await cur.json();
      sha = j.sha;
      const remote = JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(j.content), (c) => c.charCodeAt(0))));
      if (remote && Array.isArray(remote.items)) base = remote;
    }
    const body = { ...base, items: apply(base.items) };
    const res = await fetch(API, {
      method: "PUT", headers: head,
      body: JSON.stringify({
        message: "watchlist update",
        content: btoa(unescape(encodeURIComponent(JSON.stringify(body, null, 2)))),
        ...(sha ? { sha } : {}),
      }),
    });
    if (res.status === 409 && tries > 1) return push(apply, tries - 1);
    if (!res.ok) throw new Error("저장 실패 (" + res.status + ")");
    return body;
  }

  /* 낙관적 갱신 → 저장 실패 시 되돌림. 저장은 순서대로 처리 */
  function mutate(apply) {
    const prev = watch.items;
    watch = { ...watch, items: apply(prev) }; pending++; emit();
    const p = queue.then(() => push(apply));
    queue = p.catch(() => {});
    return p.then((saved) => { pending--; if (!pending) { watch = saved; emit(); } return { ok: true }; })
      .catch((err) => { pending--; watch = { ...watch, items: prev }; emit(); throw err; });
  }

  async function add(d, fast = false) {
    const c = counts(), L = watch.limits;
    if (c.total >= L.total_max) return { ok: false, why: `관심단지는 최대 ${L.total_max}개입니다 (현재 ${c.total}개)` };
    const why = capError(fast, false); if (why) return { ok: false, why };
    if (!(await ensureToken())) return { ok: false, why: "토큰이 필요합니다" };
    const item = { id: idOf(d), gu: d.gu, dong: d.dong, name: d.name, area: `${Math.floor(parseFloat(d.area))}㎡`, areaExact: d.area, fast, zigbangId: null };
    return mutate((items) => (items.some((x) => x.id === item.id) ? items : [...items, item]));
  }
  async function remove(d) {
    if (!(await ensureToken())) return { ok: false, why: "토큰이 필요합니다" };
    return mutate((items) => items.filter((x) => x.id !== idOf(d)));
  }
  async function setFast(d, fast) {
    const w = get(d);
    const why = capError(fast, w && w.fast); if (why) return { ok: false, why };
    if (!(await ensureToken())) return { ok: false, why: "토큰이 필요합니다" };
    return mutate((items) => items.map((x) => (x.id === idOf(d) ? { ...x, fast } : x)));
  }
  /* ☆ 관심 → ★ 관심(순환 수집) → ⚡ 30분 → 해제 */
  async function cycle(d) {
    const w = get(d);
    if (!w) return add(d, false);
    if (!w.fast) return setFast(d, true);
    return remove(d);
  }

  return {
    refresh, get, counts, cycle, idOf, add, remove, setFast, setTokenPrompt, checkToken,
    get items() { return watch.items; },
    asking: (d) => asking.items[idOf(d)],
    get meta() { return asking.meta || {}; },
    get limits() { return watch.limits; },
    onChange: (f) => listeners.push(f),
  };
})();
