async () => {
  const input = __WOS_INPUT__;
  const allowed = new Set(['www.webofscience.com', 'webofscience.com', 'webofscience.clarivate.cn']);
  if (!allowed.has(location.hostname)) return {transportError: 'wrong_page'};
  const entries = performance.getEntriesByType('resource').filter(r => {
    try { return new URL(r.name).origin === location.origin; } catch { return false; }
  });
  const sid = entries.slice().reverse().map(r => new URL(r.name).searchParams.get('SID')).find(Boolean);
  if (!sid) return {transportError: 'no_session'};
  const endpoints = new Set(['runQuerySearch', 'runQueryRefine', 'runQueryGetRecordsStream']);
  if (!endpoints.has(input.endpoint)) return {transportError: 'invalid_endpoint'};
  const start = performance.now();
  try {
    const response = await fetch('/api/wosnx/core/' + input.endpoint + '?SID=' + encodeURIComponent(sid), {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'text/plain;charset=UTF-8', 'Accept': 'application/x-ndjson'},
      body: JSON.stringify(input.body), signal: AbortSignal.timeout(input.timeoutMs)
    });
    const raw = await response.text();
    if (raw.length > 16000000) return {transportError: 'response_too_large'};
    let events;
    try { events = raw.trim().split('\n').filter(Boolean).map(line => JSON.parse(line)); }
    catch { return {transportError: 'invalid_response', httpStatus: response.status}; }
    return {httpStatus: response.status, origin: location.origin, events,
            elapsedSeconds: Math.round((performance.now() - start) / 10) / 100};
  } catch (error) {
    return {transportError: ['TimeoutError', 'AbortError'].includes(error.name) ? 'timeout' : 'network_error'};
  }
}
