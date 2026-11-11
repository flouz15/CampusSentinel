(function (global) {
  const config = global.__DASHBOARD_CONFIG__ || {};
  const TASK_FINISHED_TOPIC = '/bt_task_manager/task_finished';
  const apiBase = String(
    (global.__AMAP_APP__ && global.__AMAP_APP__.apiBase) || config.apiBase || 'http://127.0.0.1:5000/api',
  ).replace(/\/+$/, '');
  const dashboardKey = String(config.dashboardApiKey || config.xDashboardKey || '').trim();

  global.logRosbridgeDiagnostic = function (entry = {}) {
    const topic = String(entry.topic || '').trim();
    if (topic !== TASK_FINISHED_TOPIC) return;
    const payload = {
      timestamp: new Date().toISOString(),
      event: entry.event || 'unknown',
      client: entry.client || '',
      topic: topic,
      messageType: entry.messageType || '',
      data: entry.data == null ? '' : String(entry.data),
      expected: entry.expected || '',
      matched: typeof entry.matched === 'boolean' ? entry.matched : null,
      rosbridgeUrl: String(config.rosbridge?.url || ''),
      detail: entry.detail || '',
    };
    const headers = { 'Content-Type': 'application/json' };
    if (dashboardKey) headers['X-Dashboard-Key'] = dashboardKey;
    global.fetch(`${apiBase}/patrol/rosbridge-log`, {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
      keepalive: true,
    }).then((response) => {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
    }).catch(() => {});
  };
})(window);
