() => {
  const allowed = new Set(['www.webofscience.com', 'webofscience.com', 'webofscience.clarivate.cn']);
  if (!allowed.has(location.hostname)) return {status: 'wrong_page'};
  const sid = performance.getEntriesByType('resource').some(r => {
    try { const u = new URL(r.name); return u.origin === location.origin && u.searchParams.has('SID'); }
    catch { return false; }
  });
  return {status: sid ? 'session_detected' : 'no_session', origin: location.origin,
          note: 'Session presence is not proof of search entitlement; call wos_search to verify.'};
}
