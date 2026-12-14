import {
  apiGet,
  apiPost,
  apiPut,
  createIcon,
  escapeHtml,
  formatDuration,
  formatRelativeTime,
  formatTime,
  formatTokens,
  formatTokensExact,
  showToast,
} from '../api.js';

function fmtUsd(val) {
  const n = Number(val || 0);
  if (!Number.isFinite(n) || n <= 0) return '$0.00';
  if (n < 0.01) return `$${n.toFixed(4)}`;
  if (n < 1) return `$${n.toFixed(3)}`;
  return `$${n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function fmtCny(val) {
  const n = Number(val || 0);
  if (!Number.isFinite(n) || n <= 0) return '¥0.00';
  if (n < 0.01) return `¥${n.toFixed(4)}`;
  if (n < 1) return `¥${n.toFixed(3)}`;
  return `¥${n.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

const RANGES = [
  { id: 'today', label: '今日' },
  { id: '24h', label: '24 小时' },
  { id: '7d', label: '7 天' },
  { id: '30d', label: '30 天' },
  { id: 'all', label: '全部' },
];

const FILTERS = [
  { id: 'all', label: '全部会话' },
  { id: 'group', label: '群聊' },
  { id: 'dm', label: '私聊' },
  { id: 'system', label: '后台' },
];

const SORTS = [
  { id: 'total_tokens', label: '按总消耗' },
  { id: 'calls', label: '按调用次数' },
  { id: 'avg_tokens', label: '按单轮均值' },
  { id: 'silent_tokens', label: '按沉默监听' },
  { id: 'last_active', label: '按最近活跃' },
];

const SOURCE_META = {
  chat: { label: '主对话', cls: 'badge-accent' },
  history_followup: { label: '翻查历史', cls: 'badge-info' },
  memory_extract: { label: '记忆提炼', cls: 'badge-success' },
  memory_sleep: { label: '夜间整理', cls: 'badge-info' },
  log_backfill: { label: '日志回溯', cls: '' },
};

const COLOR_REPLY = 'var(--accent)';
const COLOR_SILENT = 'var(--chart-muted)';
const COLOR_MEMORY = 'var(--info)';

function getAvatarUrl(chatType, targetId) {
  const id = String(targetId || '').replace(/\D/g, '');
  if (!id) return '';
  if (chatType === 'group') return `https://p.qlogo.cn/gh/${id}/${id}/100/`;
  if (chatType === 'dm') return `https://q1.qlogo.cn/g?b=qq&nk=${id}&s=100`;
  return '';
}

function renderAvatar(chatType, targetId, name, sizeCls = 'avatar-sm') {
  const url = getAvatarUrl(chatType, targetId);
  const initial = escapeHtml((String(name || '?').trim()[0] || '?').toUpperCase());
  if (!url) {
    return `<span class="avatar ${sizeCls}">${chatType === 'system' ? createIcon('cpu', 14) : initial}</span>`;
  }
  return `
    <span class="avatar ${sizeCls}">
      <img src="${escapeHtml(url)}" alt="" loading="lazy" data-tok-avatar="1" />
      <span class="tok-avatar-fallback" style="display:none;">${initial}</span>
    </span>
  `;
}

function typeLabel(chatType) {
  if (chatType === 'group') return '群聊';
  if (chatType === 'dm') return '私聊';
  return '后台';
}

function legendHtml() {
  return `
    <span class="legend">
      <span class="legend-item"><span class="legend-swatch" style="background:${COLOR_REPLY};"></span>回复</span>
      <span class="legend-item"><span class="legend-swatch" style="background:${COLOR_SILENT};"></span>沉默监听</span>
      <span class="legend-item"><span class="legend-swatch" style="background:${COLOR_MEMORY};opacity:0.85;"></span>后台记忆</span>
    </span>
  `;
}

function renderTrendChart(buckets, chartId) {
  const list = Array.isArray(buckets) ? buckets : [];
  if (!list.length) {
    return '<div class="empty-state" style="padding:40px 12px;">暂无该时段的消耗趋势</div>';
  }
  const maxVal = Math.max(1, ...list.map((b) => Number(b.total_tokens || 0)));
  const W = 640;
  const H = 200;
  const padL = 46;
  const padR = 4;
  const padT = 12;
  const padB = 24;
  const chartW = W - padL - padR;
  const chartH = H - padT - padB;
  const step = chartW / list.length;
  const barW = Math.max(5, Math.min(18, step * 0.58));
  const tickEvery = list.length <= 8 ? 1 : list.length <= 16 ? 2 : list.length <= 25 ? 4 : Math.ceil(list.length / 7);

  const grid = [0, 0.5, 1].map((ratio) => {
    const y = padT + chartH * (1 - ratio);
    return `
      <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="var(--border-subtle)" />
      <text x="${padL - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" fill="var(--text-muted)" font-size="10">${escapeHtml(formatTokens(maxVal * ratio))}</text>
    `;
  }).join('');

  const bars = list.map((b, i) => {
    const tot = Number(b.total_tokens || 0);
    const rep = Number(b.reply_tokens || 0);
    const sil = Number(b.silent_tokens || 0);
    const x = padL + i * step + (step - barW) / 2;
    const totalH = tot > 0 ? Math.max(2, (tot / maxVal) * chartH) : 0;
    const scale = tot > 0 ? totalH / tot : 0;
    const repH = rep * scale;
    const silH = sil * scale;
    const memH = Math.max(0, totalH - repH - silH);
    const yBase = padT + chartH;
    const yRep = yBase - repH;
    const ySil = yRep - silH;
    const yMem = ySil - memH;
    const showTick = i % tickEvery === 0 || i === list.length - 1;
    return `
      <g class="tok-chart-col" data-chart="${escapeHtml(chartId)}" data-idx="${i}">
        <rect x="${(padL + i * step).toFixed(1)}" y="${padT}" width="${step.toFixed(1)}" height="${chartH}" fill="transparent" />
        ${memH > 0.3 ? `<rect x="${x.toFixed(1)}" y="${yMem.toFixed(1)}" width="${barW.toFixed(1)}" height="${memH.toFixed(1)}" rx="2" fill="${COLOR_MEMORY}" opacity="0.85" />` : ''}
        ${silH > 0.3 ? `<rect x="${x.toFixed(1)}" y="${ySil.toFixed(1)}" width="${barW.toFixed(1)}" height="${silH.toFixed(1)}" rx="2" fill="${COLOR_SILENT}" />` : ''}
        ${repH > 0.3 ? `<rect x="${x.toFixed(1)}" y="${yRep.toFixed(1)}" width="${barW.toFixed(1)}" height="${repH.toFixed(1)}" rx="2" fill="${COLOR_REPLY}" />` : ''}
        ${showTick ? `<text x="${(x + barW / 2).toFixed(1)}" y="${H - 6}" text-anchor="middle" fill="var(--text-muted)" font-size="10">${escapeHtml(String(b.label || ''))}</text>` : ''}
      </g>
    `;
  }).join('');

  return `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block;" role="img" aria-label="Token 消耗趋势">${grid}${bars}</svg>`;
}

function renderStackedBar(replyTok, silentTok, memoryTok, totalTok) {
  const tot = Math.max(1, Number(totalTok || 0));
  const repPct = Math.min(100, (Number(replyTok || 0) / tot) * 100);
  const silPct = Math.min(100 - repPct, (Number(silentTok || 0) / tot) * 100);
  const memPct = Math.min(100 - repPct - silPct, (Number(memoryTok || 0) / tot) * 100);
  return `
    <div class="tok-bar-track" aria-hidden="true">
      ${repPct > 0 ? `<div class="tok-bar-reply" style="width:${repPct.toFixed(1)}%;"></div>` : ''}
      ${silPct > 0 ? `<div class="tok-bar-silent" style="width:${silPct.toFixed(1)}%;"></div>` : ''}
      ${memPct > 0 ? `<div class="tok-bar-memory" style="width:${memPct.toFixed(1)}%;"></div>` : ''}
    </div>
  `;
}

export async function mount(container, ctx) {
  let rangeKey = RANGES.some((r) => r.id === ctx.params?.range) ? ctx.params.range : '24h';
  let chatFilter = FILTERS.some((f) => f.id === ctx.params?.filter) ? ctx.params.filter : 'all';
  let sortBy = 'total_tokens';
  let searchQuery = '';

  let dashboard = null;
  let billing = null;
  let billingUnavailable = false;
  let billingDrawerOpen = false;
  let savingBilling = false;
  let sendingReport = false;
  let selectedChatKey = String(ctx.params?.chat || '').trim();
  let chatDetail = null;
  let detailLoading = false;
  let detailError = '';
  let syncing = false;
  let hoveringChart = false;
  let destroyed = false;
  let pollTimer = null;
  let detailReqSeq = 0;

  container.innerHTML = `
    <div id="tok-main"></div>
    <div class="drawer-backdrop" id="tok-drawer-backdrop"></div>
    <aside class="drawer" id="tok-drawer" aria-label="会话消耗明细" aria-hidden="true"></aside>
    <aside class="drawer" id="bill-drawer" aria-label="计费与预算设置" aria-hidden="true"></aside>
  `;
  const mainEl = container.querySelector('#tok-main');
  const drawerEl = container.querySelector('#tok-drawer');
  const billDrawerEl = container.querySelector('#bill-drawer');
  const backdropEl = container.querySelector('#tok-drawer-backdrop');

  const onAvatarError = (e) => {
    const img = e.target;
    if (img && img.tagName === 'IMG' && img.dataset?.tokAvatar === '1') {
      img.style.display = 'none';
      const fallback = img.nextElementSibling;
      if (fallback && fallback.classList.contains('tok-avatar-fallback')) {
        fallback.style.display = 'inline';
      }
    }
  };
  container.addEventListener('error', onAvatarError, true);

  function renderHeaderActions() {
    const el = ctx.setActions(`
      <button type="button" class="btn btn-secondary" id="bill-report-btn" ${sendingReport || billingUnavailable ? 'disabled' : ''} title="立即私聊发送一份 API 账单日报给管理员 QQ">
        ${createIcon('chat', 15)}${sendingReport ? '推送中…' : '推送账单到 QQ'}
      </button>
      <button type="button" class="btn btn-primary" id="bill-settings-btn" ${billingUnavailable ? 'disabled' : ''} title="配置 $300 额度、日/月预算上限、超额策略、模型单价与每日日报">
        ${createIcon('sliders', 15)}计费与预算设置
      </button>
      <button type="button" class="btn btn-secondary" id="tok-sync-btn" ${syncing ? 'disabled' : ''} title="从 cc-connect.log 增量同步历史轮次">
        <span class="${syncing ? 'spin' : ''}">${createIcon('download', 15)}</span>同步日志
      </button>
    `);
    el?.querySelector('#bill-report-btn')?.addEventListener('click', () => triggerSendBillingReport());
    el?.querySelector('#bill-settings-btn')?.addEventListener('click', () => openBillingDrawer());
    el?.querySelector('#tok-sync-btn')?.addEventListener('click', () => triggerSync());
  }

  async function fetchDashboard({ silent = false, loadSelectedDetail = true } = {}) {
    try {
      const qs = new URLSearchParams({ range: rangeKey, filter: chatFilter, sort: sortBy });
      const bqs = new URLSearchParams({ range: rangeKey });
      const [data, billData] = await Promise.all([
        apiGet(`/api/tokens?${qs.toString()}`),
        apiGet(`/api/billing?${bqs.toString()}`).catch(() => null),
      ]);
      if (destroyed) return;
      dashboard = data;
      billing = billData;
      billingUnavailable = !billData;
      render();
      if (loadSelectedDetail && selectedChatKey) {
        await fetchChatDetail(selectedChatKey, { silent: true });
      }
    } catch (err) {
      if (destroyed || silent) return;
      mainEl.innerHTML = `
        <div class="card">
          <div class="empty-state">
            <div class="empty-state-icon">${createIcon('alert', 20)}</div>
            <div class="empty-state-title">加载 Token 统计失败</div>
            <div class="text-sm">${escapeHtml(err.message)}</div>
            <button type="button" class="btn btn-primary btn-sm mt-8" id="tok-retry-btn">${createIcon('refresh', 14)} 重试</button>
          </div>
        </div>
      `;
      mainEl.querySelector('#tok-retry-btn')?.addEventListener('click', () => fetchDashboard());
    }
  }

  async function fetchChatDetail(sessionKey, { silent = false } = {}) {
    const key = String(sessionKey || '').trim();
    if (!key) {
      closeDetail();
      return;
    }
    const seq = ++detailReqSeq;
    selectedChatKey = key;
    if (!silent) {
      detailLoading = true;
      detailError = '';
      renderDrawer();
      render();
    }
    try {
      const qs = new URLSearchParams({ range: rangeKey, limit: '50' });
      const data = await apiGet(`/api/tokens/chat/${encodeURIComponent(key)}?${qs.toString()}`);
      if (destroyed || seq !== detailReqSeq) return;
      chatDetail = data;
      detailLoading = false;
      detailError = '';
      renderDrawer();
    } catch (err) {
      if (destroyed || seq !== detailReqSeq) return;
      detailLoading = false;
      detailError = err.message || '加载明细失败';
      renderDrawer();
    }
  }

  function closeDetail() {
    selectedChatKey = '';
    chatDetail = null;
    detailError = '';
    detailLoading = false;
    detailReqSeq += 1;
    renderDrawer();
    render();
  }

  function openBillingDrawer() {
    if (!billing?.config) return;
    selectedChatKey = '';
    billingDrawerOpen = true;
    renderDrawer();
    renderBillingDrawer();
  }

  function closeBillingDrawer() {
    billingDrawerOpen = false;
    renderBillingDrawer();
  }

  async function triggerSendBillingReport() {
    if (sendingReport) return;
    sendingReport = true;
    renderHeaderActions();
    try {
      await apiPost('/api/billing/send-report', { kind: 'daily' });
      if (!destroyed) showToast('已向管理员 QQ 私聊发送实时账单日报', 'success');
    } catch (err) {
      if (!destroyed) showToast(`推送账单失败：${err.message}`, 'error');
    } finally {
      if (!destroyed) {
        sendingReport = false;
        renderHeaderActions();
      }
    }
  }

  function renderBillingDrawer() {
    const open = Boolean(billingDrawerOpen);
    billDrawerEl.classList.toggle('open', open);
    backdropEl.classList.toggle('open', open || Boolean(selectedChatKey));
    billDrawerEl.setAttribute('aria-hidden', open ? 'false' : 'true');
    if (!open || !billing?.config) return;

    const cfg = billing.config;
    const pricing = cfg.pricing || {};
    const modelKeys = Object.keys(pricing).filter((k) => k !== 'default');
    const hhmm = `${String(cfg.daily_report_hour ?? 21).padStart(2, '0')}:${String(cfg.daily_report_minute ?? 0).padStart(2, '0')}`;

    billDrawerEl.innerHTML = `
      <div class="drawer-head">
        <div>
          <h2 class="drawer-title">计费与预算设置</h2>
          <div class="drawer-sub">修改保存后立即热生效，无需重启机器人</div>
        </div>
        <button type="button" class="btn btn-ghost btn-icon" id="bill-drawer-close" title="关闭">${createIcon('x', 18)}</button>
      </div>
      <div class="drawer-body">
        <form id="bill-config-form" class="stack">
          <div class="card">
            <div class="card-header"><h3 class="card-title">Google Cloud 试用金与汇率</h3></div>
            <div class="card-body stack-sm">
              <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;">
                <label class="form-group">
                  <span class="text-xs text-muted">试用金总额 (USD)</span>
                  <input class="input" type="number" step="0.01" min="0" name="credit_total_usd" value="${Number(cfg.credit_total_usd ?? 300)}" />
                </label>
                <label class="form-group">
                  <span class="text-xs text-muted">其他处已用抵扣 (USD)</span>
                  <input class="input" type="number" step="0.01" min="0" name="credit_initial_spent_usd" value="${Number(cfg.credit_initial_spent_usd ?? 0)}" />
                </label>
                <label class="form-group">
                  <span class="text-xs text-muted">试用金到期日</span>
                  <input class="input" type="text" name="credit_expires_at" value="${escapeHtml(cfg.credit_expires_at || '')}" placeholder="YYYY-MM-DD" />
                </label>
                <label class="form-group">
                  <span class="text-xs text-muted">汇率 (1 USD → CNY)</span>
                  <input class="input" type="number" step="0.01" min="1" name="usd_to_cny" value="${Number(cfg.usd_to_cny ?? 7.25)}" />
                </label>
              </div>
            </div>
          </div>

          <div class="card">
            <div class="card-header"><h3 class="card-title">预算上限与超额控制</h3></div>
            <div class="card-body stack-sm">
              <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;">
                <label class="form-group">
                  <span class="text-xs text-muted">累计总预算上限 (USD，0=不限)</span>
                  <input class="input" type="number" step="1" min="0" name="total_budget_usd" value="${Number(cfg.total_budget_usd ?? 0)}" />
                </label>
                <label class="form-group">
                  <span class="text-xs text-muted">每日预算上限 (USD，0=不限)</span>
                  <input class="input" type="number" step="0.1" min="0" name="daily_budget_usd" value="${Number(cfg.daily_budget_usd ?? 0)}" />
                </label>
                <label class="form-group">
                  <span class="text-xs text-muted">每月预算上限 (USD，0=不限)</span>
                  <input class="input" type="number" step="0.5" min="0" name="monthly_budget_usd" value="${Number(cfg.monthly_budget_usd ?? 0)}" />
                </label>
                <label class="form-group">
                  <span class="text-xs text-muted">超预算触发动作</span>
                  <select class="select" name="over_budget_action">
                    <option value="switch_agy" ${cfg.over_budget_action === 'switch_agy' ? 'selected' : ''}>自动切换 Antigravity CLI (agy)（达到赠金或预算上限）</option>
                    <option value="downgrade" ${cfg.over_budget_action === 'downgrade' ? 'selected' : ''}>自动降级省钱模型（推荐）</option>
                    <option value="pause_group" ${cfg.over_budget_action === 'pause_group' ? 'selected' : ''}>暂停群聊（管理员私聊保留）</option>
                    <option value="pause_all" ${cfg.over_budget_action === 'pause_all' ? 'selected' : ''}>暂停全部非管理员会话</option>
                    <option value="warn" ${cfg.over_budget_action === 'warn' ? 'selected' : ''}>仅私聊提醒管理员</option>
                  </select>
                </label>
                <label class="form-group">
                  <span class="text-xs text-muted">超额降级模型（≥100%）</span>
                  <input class="input" type="text" name="downgrade_model" value="${escapeHtml(cfg.downgrade_model || 'gemini-3.8-flash')}" />
                </label>
                <label class="form-group">
                  <span class="text-xs text-muted">二级降智阈值 (%，0=关闭)</span>
                  <input class="input" type="number" step="10" min="0" max="1000" name="tier2_budget_pct" value="${Number(cfg.tier2_budget_pct ?? 200)}" />
                </label>
                <label class="form-group">
                  <span class="text-xs text-muted">二级降智模型（≥200%）</span>
                  <input class="input" type="text" name="tier2_downgrade_model" value="${escapeHtml(cfg.tier2_downgrade_model || 'gemini-3.5-flash-lite')}" />
                </label>
                <label class="form-group">
                  <span class="text-xs text-muted">预算预警阈值 (%)</span>
                  <input class="input" type="number" step="5" min="0" max="100" name="alert_threshold_pct" value="${Number(cfg.alert_threshold_pct ?? 80)}" />
                </label>
              </div>
              <div class="text-xs text-muted">管理员私聊永远不会被暂停，随时可发 <code>/账单</code>、<code>/总预算 280</code> 或 <code>/预算 0</code> 调整。</div>
            </div>
          </div>

          <div class="card">
            <div class="card-header"><h3 class="card-title">每日账单日报（私聊推送）</h3></div>
            <div class="card-body stack-sm">
              <div class="row-between">
                <label class="row-sm" style="cursor:pointer;">
                  <input type="checkbox" name="daily_report_enabled" ${cfg.daily_report_enabled ? 'checked' : ''} />
                  <span class="text-sm">每天定时私聊向管理员推送花费与剩余额度</span>
                </label>
                <input class="input" type="time" name="daily_report_time" value="${hhmm}" style="width:120px;" />
              </div>
            </div>
          </div>

          <div class="card">
            <div class="card-header">
              <h3 class="card-title">模型单价表（USD / 百万 Token）</h3>
              <span class="text-xs text-muted">思考 Token 按输出单价计费</span>
            </div>
            <div class="card-body" style="padding:8px 12px;">
              <table class="data-table">
                <thead>
                  <tr><th>模型</th><th style="width:88px;">输入</th><th style="width:88px;">缓存读</th><th style="width:88px;">输出+思考</th></tr>
                </thead>
                <tbody>
                  ${modelKeys.map((m) => {
                    const p = pricing[m] || {};
                    return `
                      <tr data-price-model="${escapeHtml(m)}">
                        <td class="mono text-xs">${escapeHtml(m)}</td>
                        <td><input class="input input-sm" type="number" step="0.001" min="0" data-price-field="input" value="${Number(p.input ?? 0)}" /></td>
                        <td><input class="input input-sm" type="number" step="0.001" min="0" data-price-field="cached_input" value="${Number(p.cached_input ?? 0)}" /></td>
                        <td><input class="input input-sm" type="number" step="0.001" min="0" data-price-field="output" value="${Number(p.output ?? 0)}" /></td>
                      </tr>
                    `;
                  }).join('')}
                </tbody>
              </table>
            </div>
          </div>

          <div class="row" style="justify-content:flex-end;gap:10px;">
            <button type="button" class="btn btn-secondary" id="bill-cancel-btn">取消</button>
            <button type="submit" class="btn btn-primary" id="bill-save-btn" ${savingBilling ? 'disabled' : ''}>${savingBilling ? '保存中…' : '保存设置'}</button>
          </div>
        </form>
      </div>
    `;

    billDrawerEl.querySelector('#bill-drawer-close')?.addEventListener('click', closeBillingDrawer);
    billDrawerEl.querySelector('#bill-cancel-btn')?.addEventListener('click', closeBillingDrawer);
    billDrawerEl.querySelector('#bill-config-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (savingBilling) return;
      const form = e.currentTarget;
      const fd = new FormData(form);
      const timeStr = String(fd.get('daily_report_time') || '21:00');
      const [hh, mm] = timeStr.split(':').map((x) => parseInt(x, 10));
      const newPricing = {};
      billDrawerEl.querySelectorAll('tr[data-price-model]').forEach((tr) => {
        const m = tr.dataset.priceModel;
        newPricing[m] = {
          input: Number(tr.querySelector('[data-price-field="input"]')?.value || 0),
          cached_input: Number(tr.querySelector('[data-price-field="cached_input"]')?.value || 0),
          output: Number(tr.querySelector('[data-price-field="output"]')?.value || 0),
        };
      });
      const payload = {
        credit_total_usd: Number(fd.get('credit_total_usd') || 0),
        credit_initial_spent_usd: Number(fd.get('credit_initial_spent_usd') || 0),
        credit_expires_at: String(fd.get('credit_expires_at') || '').trim(),
        usd_to_cny: Number(fd.get('usd_to_cny') || 7.25),
        daily_budget_usd: Number(fd.get('daily_budget_usd') || 0),
        monthly_budget_usd: Number(fd.get('monthly_budget_usd') || 0),
        total_budget_usd: Number(fd.get('total_budget_usd') || 0),
        over_budget_action: String(fd.get('over_budget_action') || 'downgrade'),
        downgrade_model: String(fd.get('downgrade_model') || 'gemini-3.8-flash').trim(),
        tier2_budget_pct: Number(fd.get('tier2_budget_pct') ?? 200),
        tier2_downgrade_model: String(fd.get('tier2_downgrade_model') || 'gemini-3.5-flash-lite').trim(),
        alert_threshold_pct: Number(fd.get('alert_threshold_pct') || 80),
        daily_report_enabled: Boolean(form.querySelector('input[name="daily_report_enabled"]')?.checked),
        daily_report_hour: Number.isFinite(hh) ? hh : 21,
        daily_report_minute: Number.isFinite(mm) ? mm : 0,
        pricing: newPricing,
      };
      savingBilling = true;
      renderBillingDrawer();
      try {
        await apiPut('/api/billing/config', payload);
        if (destroyed) return;
        showToast('计费与预算设置已保存并热生效', 'success');
        billingDrawerOpen = false;
        savingBilling = false;
        renderBillingDrawer();
        await fetchDashboard({ silent: true });
      } catch (err) {
        if (!destroyed) {
          savingBilling = false;
          showToast(`保存失败：${err.message}`, 'error');
          renderBillingDrawer();
        }
      }
    });
  }

  async function triggerSync() {
    if (syncing) return;
    syncing = true;
    renderHeaderActions();
    try {
      const res = await apiPost('/api/tokens/sync', { force: false });
      if (destroyed) return;
      const ins = Number(res?.inserted || 0);
      showToast(ins > 0 ? `已从日志新增同步 ${ins} 条轮次记录` : '已是最新，没有新增记录', 'success');
      await fetchDashboard({ silent: true });
      ctx.refreshGlobalStatus?.({ silent: true });
    } catch (err) {
      if (!destroyed) showToast(`同步失败：${err.message}`, 'error');
    } finally {
      if (!destroyed) {
        syncing = false;
        renderHeaderActions();
      }
    }
  }

  function getFilteredChats() {
    const list = Array.isArray(dashboard?.chats) ? dashboard.chats : [];
    const q = searchQuery.trim().toLowerCase();
    if (!q) return list;
    return list.filter((c) =>
      String(c.name || '').toLowerCase().includes(q) ||
      String(c.session_key || '').toLowerCase().includes(q) ||
      String(c.target_id || '').toLowerCase().includes(q));
  }

  // -------------------------------------------------------------------------
  // Drawer: single chat detail
  // -------------------------------------------------------------------------
  function renderDrawer() {
    const open = Boolean(selectedChatKey);
    drawerEl.classList.toggle('open', open);
    backdropEl.classList.toggle('open', open || Boolean(billingDrawerOpen));
    drawerEl.setAttribute('aria-hidden', open ? 'false' : 'true');
    if (!open) return;

    const closeBtn = `<button type="button" class="btn btn-ghost btn-icon" data-tok-close title="关闭" aria-label="关闭">${createIcon('x', 18)}</button>`;

    if (detailLoading && (!chatDetail || chatDetail.chat?.session_key !== selectedChatKey)) {
      drawerEl.innerHTML = `
        <div class="drawer-head"><div><h2 class="drawer-title">正在加载明细…</h2></div>${closeBtn}</div>
        <div class="drawer-body">
          <div class="loading-skeleton" style="height:96px;"></div>
          <div class="loading-skeleton" style="height:220px;"></div>
          <div class="loading-skeleton" style="height:260px;"></div>
        </div>
      `;
      bindDrawer();
      return;
    }
    if (detailError) {
      drawerEl.innerHTML = `
        <div class="drawer-head"><div><h2 class="drawer-title">明细加载失败</h2><div class="drawer-sub">${escapeHtml(detailError)}</div></div>${closeBtn}</div>
        <div class="drawer-body"><div class="empty-state"><button type="button" class="btn btn-primary btn-sm" id="tok-detail-retry">${createIcon('refresh', 14)} 重试</button></div></div>
      `;
      bindDrawer();
      drawerEl.querySelector('#tok-detail-retry')?.addEventListener('click', () => fetchChatDetail(selectedChatKey));
      return;
    }
    if (!chatDetail || !chatDetail.chat) return;

    const c = chatDetail.chat;
    const dTrend = Array.isArray(chatDetail.trend) ? chatDetail.trend : [];
    const members = Array.isArray(chatDetail.top_members) ? chatDetail.top_members : [];
    const recent = Array.isArray(chatDetail.recent_events) ? chatDetail.recent_events : [];
    const exactCalls = Number(c.exact_calls || 0);
    const cacheRate = c.cache_hit_rate != null ? Number(c.cache_hit_rate) : null;

    const prevScroll = drawerEl.querySelector('.drawer-body')?.scrollTop || 0;
    const sameChat = drawerEl.dataset.chat === selectedChatKey;
    drawerEl.dataset.chat = selectedChatKey;
    drawerEl.innerHTML = `
      <div class="drawer-head">
        <div class="row" style="gap:14px;min-width:0;">
          ${renderAvatar(c.chat_type, c.target_id, c.name, 'avatar-lg')}
          <div style="min-width:0;">
            <h2 class="drawer-title truncate">${escapeHtml(c.name || c.session_key)}</h2>
            <div class="drawer-sub">
              ${escapeHtml(typeLabel(c.chat_type))}${c.target_id ? ` · <span class="mono">${escapeHtml(c.target_id)}</span>` : ''}
              · ${escapeHtml(chatDetail.range_label || '')} · 占总消耗 ${Number(c.share_pct || 0).toFixed(1)}%
              · 最近活跃 ${c.last_active_iso ? escapeHtml(formatRelativeTime(c.last_active_iso)) : '--'}
            </div>
          </div>
        </div>
        <div class="row-sm" style="flex-shrink:0;">
          ${c.chat_type !== 'system' ? `<button type="button" class="btn btn-secondary btn-sm" data-tok-open-session="${escapeHtml(c.session_key)}">${createIcon('chat', 14)}聊天记录</button>` : ''}
          ${closeBtn}
        </div>
      </div>

      <div class="drawer-body">
        <div class="kpi-strip">
          <div class="kpi">
            <span class="kpi-label">总消耗</span>
            <span class="kpi-value" style="font-size:24px;" title="${escapeHtml(formatTokensExact(c.total_tokens))} tokens">${escapeHtml(formatTokens(c.total_tokens))}</span>
            <span class="kpi-sub">${Number(c.calls || 0).toLocaleString()} 次调用</span>
          </div>
          <div class="kpi">
            <span class="kpi-label">单轮均值</span>
            <span class="kpi-value" style="font-size:24px;">${escapeHtml(formatTokens(c.avg_tokens))}</span>
            <span class="kpi-sub">上下文峰值 ${escapeHtml(formatTokens(c.max_context_used))}</span>
          </div>
          <div class="kpi">
            <span class="kpi-label">沉默监听</span>
            <span class="kpi-value" style="font-size:24px;">${Number(c.silent_share_pct || 0).toFixed(1)}<span class="kpi-unit">%</span></span>
            ${renderStackedBar(c.reply_tokens, c.silent_tokens, c.memory_tokens, c.total_tokens)}
          </div>
          <div class="kpi">
            <span class="kpi-label">${exactCalls > 0 ? '新输入' : '后台记忆'}</span>
            <span class="kpi-value" style="font-size:24px;">${escapeHtml(formatTokens(exactCalls > 0 ? c.input_tokens : c.memory_tokens))}</span>
            <span class="kpi-sub">${exactCalls > 0
              ? `缓存 ${escapeHtml(formatTokens(c.cached_read_tokens))} · 输出 ${escapeHtml(formatTokens(c.output_tokens))}${cacheRate !== null ? ` · 命中 ${cacheRate.toFixed(1)}%` : ''}`
              : `日志回溯 ${Number(c.log_backfill_calls || 0)} 次`}</span>
          </div>
        </div>

        <div class="section">
          <div class="section-head">
            <h3 class="section-title" style="font-size:15px;">消耗趋势</h3>
            ${legendHtml()}
          </div>
          <div>
            <div id="tok-detail-chart-wrap">${renderTrendChart(dTrend, 'detail')}</div>
            <div class="chart-readout mt-8" id="tok-detail-chart-readout">将鼠标移到柱上查看该时段消耗</div>
          </div>
        </div>

        <div class="section">
          <div class="section-head">
            <h3 class="section-title" style="font-size:15px;">触发消耗的成员</h3>
            <span class="text-xs text-muted">前 ${Math.min(10, members.length)} 位</span>
          </div>
          ${members.length ? `
            <div class="card">
              <table class="data-table">
                <thead><tr><th style="width:40px;">#</th><th>成员</th><th style="text-align:right;">回复 / 潜水</th><th style="text-align:right;">消耗</th><th style="text-align:right;width:70px;">占比</th></tr></thead>
                <tbody>
                  ${members.slice(0, 10).map((m, idx) => `
                    <tr>
                      <td class="text-muted tabular">${idx + 1}</td>
                      <td>${m.sender_id
                        ? `<button type="button" class="link-btn" style="color:var(--text);" data-tok-user="${escapeHtml(m.sender_id)}">${escapeHtml(m.sender_name || m.sender_id)}</button>`
                        : `<span>${escapeHtml(m.sender_name || '未知')}</span>`}</td>
                      <td class="tabular text-muted" style="text-align:right;">${Number(m.reply_calls || 0)} / ${Number(m.silent_calls || 0)}</td>
                      <td class="tabular font-semibold" style="text-align:right;" title="${escapeHtml(formatTokensExact(m.total_tokens))} tokens">${escapeHtml(formatTokens(m.total_tokens))}</td>
                      <td class="tabular text-muted" style="text-align:right;">${Number(m.share_pct || 0).toFixed(1)}%</td>
                    </tr>
                  `).join('')}
                </tbody>
              </table>
            </div>
          ` : '<div class="card"><div class="empty-state" style="padding:28px;">暂无成员消耗记录</div></div>'}
        </div>

        <div class="section">
          <div class="section-head">
            <h3 class="section-title" style="font-size:15px;">最近调用</h3>
            <span class="text-xs text-muted">最新 ${recent.length} 条，含主对话、历史翻查与后台记忆</span>
          </div>
          ${recent.length ? `
            <div class="card table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th style="width:96px;">时间</th><th>触发人</th><th style="width:96px;">来源</th><th style="width:110px;">结果</th>
                    <th style="text-align:right;">新入 / 缓存 / 输出</th><th style="width:80px;text-align:right;">总量</th><th style="width:64px;text-align:right;">耗时</th>
                  </tr>
                </thead>
                <tbody>
                  ${recent.map((ev) => {
                    const sm = SOURCE_META[ev.source] || { label: ev.source, cls: '' };
                    const isMem = ev.source === 'memory_extract' || ev.source === 'memory_sleep';
                    const status = isMem
                      ? '<span class="text-muted text-sm">后台提炼</span>'
                      : ev.is_silent
                        ? '<span class="text-muted text-sm">潜水</span>'
                        : `<span class="row-sm text-sm"><span class="status-dot online" style="width:6px;height:6px;"></span>回复${ev.response_len ? ` ${ev.response_len} 字` : ''}</span>`;
                    const split = ev.precision === 'exact'
                      ? `<span class="mono text-xs text-secondary">${escapeHtml(formatTokens(ev.input_tokens))} / ${escapeHtml(formatTokens(ev.cached_read_tokens))} / ${escapeHtml(formatTokens(ev.output_tokens))}</span>`
                      : '<span class="text-xs text-muted">仅总量</span>';
                    return `
                      <tr>
                        <td class="mono text-xs text-muted">${escapeHtml(formatTime(ev.time_iso))}</td>
                        <td class="truncate" style="max-width:150px;" title="${escapeHtml(ev.sender_name || ev.sender_id || '--')}">${escapeHtml(ev.sender_name || ev.sender_id || '--')}</td>
                        <td><span class="badge badge-sm ${sm.cls}">${escapeHtml(sm.label)}</span></td>
                        <td>${status}</td>
                        <td style="text-align:right;">${split}</td>
                        <td class="tabular font-semibold" style="text-align:right;" title="${escapeHtml(formatTokensExact(ev.total_tokens))} tokens">${escapeHtml(formatTokens(ev.total_tokens))}</td>
                        <td class="tabular text-xs text-muted" style="text-align:right;">${formatDuration(ev.duration_sec)}</td>
                      </tr>
                    `;
                  }).join('')}
                </tbody>
              </table>
            </div>
          ` : '<div class="card"><div class="empty-state" style="padding:28px;">该时间段内暂无记录</div></div>'}
        </div>
      </div>
    `;
    if (sameChat && prevScroll) {
      const body = drawerEl.querySelector('.drawer-body');
      if (body) body.scrollTop = prevScroll;
    }
    bindDrawer();
    bindChartHover(drawerEl, '#tok-detail-chart-wrap', '#tok-detail-chart-readout', dTrend, '将鼠标移到柱上查看该时段消耗');
  }

  function bindDrawer() {
    drawerEl.querySelectorAll('[data-tok-close]').forEach((b) => b.addEventListener('click', closeDetail));
    drawerEl.querySelectorAll('[data-tok-open-session]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const key = btn.dataset.tokOpenSession;
        if (key) ctx.navigate('sessions', { sessionKey: key });
      });
    });
    drawerEl.querySelectorAll('[data-tok-user]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const uid = btn.dataset.tokUser;
        if (uid) ctx.navigate('memory', { userId: uid });
      });
    });
  }

  // -------------------------------------------------------------------------
  // Main page
  // -------------------------------------------------------------------------
  function render() {
    renderHeaderActions();
    if (!dashboard) return;
    const sum = dashboard.summary || {};
    const trend = Array.isArray(dashboard.trend) ? dashboard.trend : [];
    const groupShares = Array.isArray(dashboard.group_shares) ? dashboard.group_shares : [];
    const chats = getFilteredChats();

    const totalTok = Number(sum.total_tokens || 0);
    const totalCalls = Number(sum.total_calls || 0);
    const groupTok = Number(sum.group_tokens || 0);
    const groupPct = Number(sum.group_share_pct || 0);
    const silentTok = Number(sum.silent_tokens || 0);
    const silentPct = Number(sum.silent_share_pct || 0);
    const exactCalls = Number(sum.exact_calls || 0);
    const logCalls = Number(sum.log_backfill_calls || 0);
    const cacheRate = sum.cache_hit_rate != null ? Number(sum.cache_hit_rate) : null;
    const topGroup = sum.top_group || null;
    const chatCosts = billing?.chat_costs || {};

    const billingSectionHtml = (() => {
      if (billingUnavailable) {
        return `
          <div class="card">
            <div class="card-body row-between">
              <div class="text-sm text-secondary">API 计费后端接口尚未加载（重启 WebUI 控制台后即可启用实时计费与预算管理）。</div>
            </div>
          </div>
        `;
      }
      if (!billing) return '';
      const rngB = billing.range || {};
      const todB = billing.today || {};
      const monB = billing.month || {};
      const cr = billing.credit || {};
      const bud = billing.budget || {};
      const cfg = billing.config || {};
      const models = Array.isArray(billing.by_model) ? billing.by_model : [];
      const repTime = `${String(cfg.daily_report_hour ?? 21).padStart(2, '0')}:${String(cfg.daily_report_minute ?? 0).padStart(2, '0')}`;
      const budBadge = bud.is_tier2
        ? `<span class="badge badge-sm badge-danger">≥${Number(bud.tier2_budget_pct || 200)}% 降智 · ${escapeHtml(bud.tier2_downgrade_model || 'gemini-3.5-flash-lite')}</span>`
        : bud.is_over_budget
          ? `<span class="badge badge-sm badge-danger">已超额 · ${escapeHtml(bud.over_budget_action_label || '')}</span>`
          : (bud.daily_budget_usd > 0 || bud.monthly_budget_usd > 0 || bud.total_budget_usd > 0)
            ? '<span class="badge badge-sm badge-success">预算正常</span>'
            : '<span class="badge badge-sm">未设上限</span>';

      const bk = billing.backend || {};
      const isAgy = Boolean(bk.is_using_agy);
      const agyReady = Boolean(bk.agy_available);
      const autoSwitchOn = cfg.over_budget_action === 'switch_agy';
      const cap = Number(bud.switch_limit_usd || 0);
      const creditLeft = cap ? Number(bud.switch_remaining_usd) : Number(cr.remaining_usd);
      const creditMax = cap || Number(cr.total_usd);
      const percentUsed = creditMax > 0 ? (1 - creditLeft / creditMax) * 100 : 0;
      const agyQ = billing.agy_quota || {};
      const q5h = agyQ.window_5h || {};
      const q7d = agyQ.window_7d || {};
      const qTod = agyQ.today || {};
      const fmtAgyModels = (arr) => {
        if (!Array.isArray(arr) || !arr.length) return '暂无调用记录';
        return arr.slice(0, 3).map((x) => `${escapeHtml(x.model)} ${Number(x.calls || 0)}次`).join(' · ');
      };

      const agyQuotaCardHtml = isAgy ? `
        <div class="card">
          <div class="card-header">
            <h3 class="card-title">Antigravity CLI (agy) 订阅额度追踪 · 5h 滚动窗口 & 周用量</h3>
            <span class="badge badge-sm badge-primary">订阅制 · $0 API 消耗</span>
          </div>
          <div class="card-body stack-sm">
            <div class="kpi-strip">
              <div class="kpi">
                <span class="kpi-label">近 5 小时窗口（5h 限额参考）</span>
                <span class="kpi-value">${Number(q5h.calls || 0).toLocaleString()} <span class="kpi-unit">次调用</span></span>
                <span class="kpi-sub">总计 ${escapeHtml(formatTokens(q5h.total_tokens || 0))} tok · ${escapeHtml(q5h.next_release_label || '当前 5h 窗口空闲')}</span>
                <span class="kpi-sub text-xs">${fmtAgyModels(q5h.by_model)}</span>
              </div>
              <div class="kpi">
                <span class="kpi-label">近 7 天周用量（周额度参考）</span>
                <span class="kpi-value">${Number(q7d.calls || 0).toLocaleString()} <span class="kpi-unit">次调用</span></span>
                <span class="kpi-sub">总计 ${escapeHtml(formatTokens(q7d.total_tokens || 0))} tok · 日均 ${Number(q7d.avg_daily_calls || 0)} 次 / ${escapeHtml(formatTokens(q7d.avg_daily_tokens || 0))}</span>
                <span class="kpi-sub text-xs">${fmtAgyModels(q7d.by_model)}</span>
              </div>
              <div class="kpi">
                <span class="kpi-label">今日 agy 订阅消耗</span>
                <span class="kpi-value">${escapeHtml(formatTokens(qTod.total_tokens || 0))} <span class="kpi-unit">tok</span></span>
                <span class="kpi-sub">今日 ${Number(qTod.calls || 0).toLocaleString()} 次调用 · 不扣减 Vertex $300 赠金</span>
              </div>
            </div>
            <div class="text-xs text-muted">
              ${escapeHtml(agyQ.note || '基于本机 agy 实际调用统计（Antigravity 官方 CLI 暂未开放查询云端 5h / 周剩余百分比接口）')}
            </div>
          </div>
        </div>
      ` : '';

      return `
        <section class="stack">
          <div class="card">
            <div class="card-body row-between" style="flex-wrap:wrap;gap:12px;">
              <div class="stack-xs">
                <div class="row-sm" style="align-items:center;flex-wrap:wrap;">
                  <span class="text-sm font-medium">当前模型来源：</span>
                  <span class="badge ${isAgy ? 'badge-primary' : 'badge-success'}">${escapeHtml(bk.backend_label || (isAgy ? 'Antigravity CLI (agy)' : 'Gemini API'))}</span>
                  <span class="badge badge-sm ${agyReady ? 'badge-success' : 'badge-warning'}" title="${escapeHtml(bk.agy_reason || '')}">
                    本地 agy CLI：${agyReady ? '已就绪' : '未检测到'}
                  </span>
                  <span class="badge badge-sm ${autoSwitchOn ? 'badge-primary' : ''}">
                    ${cap ? '累计达 ' + escapeHtml(fmtUsd(cap)) : '达到预算'} 自动切 agy：${autoSwitchOn ? '已开启' : '未开启'}
                  </span>
                </div>
                <div class="text-xs text-muted">
                  ${agyReady
                    ? `可执行路径：<code>${escapeHtml(bk.agy_path || 'agy')}</code> · 达到总预算或 Vertex $300 Spend Cap 时可自动无缝切换并重启。`
                    : `${escapeHtml(bk.agy_reason || '未找到 agy CLI')}（安装并登录后可一键或到额自动切换）`}
                </div>
              </div>
              <div class="row-sm" style="flex-wrap:wrap;">
                ${!autoSwitchOn ? `<button class="btn btn-sm btn-secondary" id="bill-btn-enable-auto-agy">开启到额自动切 agy</button>` : ''}
                <button class="btn btn-sm ${isAgy ? 'btn-secondary' : 'btn-primary'}" id="bill-btn-switch-backend" data-target-backend="${isAgy ? 'gemini_api' : 'agy'}">
                  ${isAgy ? '切回 Gemini API (Vertex)' : '立即切换为 agy CLI'}
                </button>
              </div>
            </div>
          </div>

          ${agyQuotaCardHtml}

          ${isAgy ? `
            <div class="row-between" style="padding:2px 4px;">
              <span class="text-xs text-muted">Vertex AI / Gemini API 计费卡片已置灰暂停（当前走 agy 订阅，$0 API 消耗；下方数据仅为历史记录与切回 API 时的备用规则）</span>
              <span class="badge badge-sm">API 计费已暂停</span>
            </div>
          ` : ''}

          <div class="kpi-strip" style="${isAgy ? 'opacity:0.52;filter:grayscale(0.65);' : ''}">
            <div class="kpi">
              <span class="kpi-label">API 费用 · ${escapeHtml(dashboard.range_label || '')}${isAgy ? '（已暂停）' : ''}</span>
              <span class="kpi-value" title="约 ${escapeHtml(fmtCny(rngB.cny))}">${escapeHtml(fmtUsd(rngB.usd))}</span>
              <span class="kpi-sub">约 ${escapeHtml(fmtCny(rngB.cny))} · 今日 ${escapeHtml(fmtUsd(todB.usd))} · 本月 ${escapeHtml(fmtUsd(monB.usd))}</span>
            </div>
            <div class="kpi clickable" id="bill-kpi-credit" title="点击调整试用金与预算">
              <span class="kpi-label"><span>${cap ? '距累计切换上限（估算）' : '试用金余额估算'}${isAgy ? '（冻结）' : ''}</span>${createIcon('arrowUpRight', 14)}</span>
              <span class="kpi-value">${escapeHtml(fmtUsd(creditLeft))}</span>
              <div class="progress-bar" style="height:5px;margin:4px 0;"><div class="progress-fill" style="width:${Math.min(100, Math.max(1, percentUsed)).toFixed(1)}%;"></div></div>
              <span class="kpi-sub">约 ${escapeHtml(fmtCny(creditLeft * Number(cfg.usd_to_cny || 0)))} / ${escapeHtml(fmtUsd(creditMax))}${cr.days_left != null ? ` · 剩 ${cr.days_left} 天到期` : ''}</span>
            </div>
            <div class="kpi clickable" id="bill-kpi-budget" title="点击设置总/日/月预算上限与超额动作">
              <span class="kpi-label"><span>预算控制</span>${isAgy ? '<span class="badge badge-sm">agy 模式免限</span>' : budBadge}</span>
              <span class="kpi-value" style="font-size:20px;">${bud.daily_budget_usd > 0
                ? `${escapeHtml(fmtUsd(todB.usd))} <span class="kpi-unit">/ ${escapeHtml(fmtUsd(bud.daily_budget_usd))}</span>`
                : (bud.monthly_budget_usd > 0
                  ? `${escapeHtml(fmtUsd(monB.usd))} <span class="kpi-unit">/ ${escapeHtml(fmtUsd(bud.monthly_budget_usd))}</span>`
                  : (bud.total_budget_usd > 0
                    ? `${escapeHtml(fmtUsd(cr.total_spent_usd))} <span class="kpi-unit">/ ${escapeHtml(fmtUsd(bud.total_budget_usd))}</span>`
                    : '未限额'))}</span>
              <span class="kpi-sub">${isAgy ? '当前运行于 agy CLI 订阅模式，不会触发 API 超额拦截' : (bud.daily_budget_usd > 0
                ? `今日已用 ${Number(bud.daily_used_pct || 0).toFixed(1)}% · 策略：${escapeHtml(bud.over_budget_action_label || '')}`
                : (bud.monthly_budget_usd > 0
                  ? `本月已用 ${Number(bud.monthly_used_pct || 0).toFixed(1)}% · 策略：${escapeHtml(bud.over_budget_action_label || '')}`
                  : (bud.total_budget_usd > 0
                    ? `总预算已用 ${Number(bud.total_used_pct || 0).toFixed(1)}% · 策略：${escapeHtml(bud.over_budget_action_label || '')}`
                    : `私聊发 /总预算 280 或点此设置上限`)))}</span>
            </div>
            <div class="kpi clickable" id="bill-kpi-report" title="点击修改每日私聊推送时间">
              <span class="kpi-label">每日账单日报</span>
              <span class="kpi-value" style="font-size:22px;">${cfg.daily_report_enabled ? escapeHtml(repTime) : '已关闭'}</span>
              <span class="kpi-sub">${cfg.daily_report_enabled
                ? (billing.report_state?.last_daily_report_date ? `上次推送：${escapeHtml(billing.report_state.last_daily_report_date)}` : '每天自动私聊推送给管理员')
                : '点此开启每日自动私聊汇报'}</span>
            </div>
          </div>

          ${models.length ? `
            <div class="card table-wrap">
              <div class="card-header">
                <h3 class="card-title">按模型用量与费用明细 · ${escapeHtml(dashboard.range_label || '')}</h3>
                <span class="text-xs text-muted">agy 订阅调用不扣 API 费用 · API 思考 Token 按输出单价计费</span>
              </div>
              <table class="data-table">
                <thead>
                  <tr>
                    <th>模型</th>
                    <th style="text-align:right;">调用</th>
                    <th style="text-align:right;">新输入 / 缓存 / 输出+思考</th>
                    <th style="text-align:right;">单价 ($/1M)</th>
                    <th style="text-align:right;">费用 (USD / CNY)</th>
                    <th style="text-align:right;width:72px;">占比</th>
                  </tr>
                </thead>
                <tbody>
                  ${models.map((m) => {
                    const p = m.pricing || {};
                    const isSub = m.backend === 'agy' || String(m.model || '').includes('(agy 订阅)');
                    const billOut = Number(m.output_tokens || 0) + Number(m.thought_tokens || 0);
                    return `
                      <tr>
                        <td class="mono font-semibold text-sm">${escapeHtml(m.model)}</td>
                        <td class="tabular text-muted" style="text-align:right;">${Number(m.calls || 0).toLocaleString()}</td>
                        <td class="mono text-xs text-secondary" style="text-align:right;">${escapeHtml(formatTokens(m.input_tokens))} / ${escapeHtml(formatTokens(m.cached_read_tokens))} / ${escapeHtml(formatTokens(billOut))}</td>
                        <td class="mono text-xs text-muted" style="text-align:right;">${isSub ? '订阅包含' : `$${Number(p.input ?? 0)} / $${Number(p.cached_input ?? 0)} / $${Number(p.output ?? 0)}`}</td>
                        <td class="tabular font-semibold" style="text-align:right;">${isSub ? '<span class="badge badge-sm badge-primary">agy $0</span>' : `${escapeHtml(fmtUsd(m.usd))} <span class="text-xs text-muted">(${escapeHtml(fmtCny(m.cny))})</span>`}</td>
                        <td class="tabular text-muted" style="text-align:right;">${isSub ? '—' : `${Number(m.share_pct || 0).toFixed(1)}%`}</td>
                      </tr>
                    `;
                  }).join('')}
                </tbody>
              </table>
            </div>
          ` : ''}
        </section>
      `;
    })();

    mainEl.innerHTML = `
      <div class="stack-lg">
        <div class="toolbar-bar">
          <div class="tabs" role="tablist" aria-label="统计时间范围">
            ${RANGES.map((r) => `<button type="button" class="tab-btn ${rangeKey === r.id ? 'active' : ''}" data-tok-range="${r.id}">${escapeHtml(r.label)}</button>`).join('')}
          </div>
          <div class="row wrap">
            ${exactCalls > 0 || logCalls > 0 ? `
              <span class="text-xs text-muted" title="精确分项来自 agy-acp-wrapper 与后台记忆提炼；日志回溯来自历史 cc-connect.log">
                ${exactCalls > 0 ? `精确记录 ${exactCalls.toLocaleString()}` : ''}${exactCalls > 0 && logCalls > 0 ? ' · ' : ''}${logCalls > 0 ? `日志回溯 ${logCalls.toLocaleString()}` : ''}
              </span>
            ` : ''}
            <div class="filter-pills" role="group" aria-label="会话类型">
              ${FILTERS.map((f) => `<button type="button" class="pill-btn ${chatFilter === f.id ? 'active' : ''}" data-tok-filter="${f.id}">${escapeHtml(f.label)}</button>`).join('')}
            </div>
          </div>
        </div>

        ${billingSectionHtml}

        <section class="kpi-strip">
          <div class="kpi">
            <span class="kpi-label">总消耗 · ${escapeHtml(dashboard.range_label || '')}</span>
            <span class="kpi-value" title="${escapeHtml(formatTokensExact(totalTok))} tokens">${escapeHtml(formatTokens(totalTok))}</span>
            <span class="kpi-sub">${totalCalls.toLocaleString()} 次调用 · 均 ${escapeHtml(formatTokens(sum.avg_tokens_per_call))}/次</span>
          </div>
          <div class="kpi ${topGroup ? 'clickable' : ''}" ${topGroup ? `data-tok-select="${escapeHtml(topGroup.session_key)}" title="查看最高消耗群"` : ''}>
            <span class="kpi-label"><span>群聊消耗</span>${topGroup ? createIcon('arrowUpRight', 14) : ''}</span>
            <span class="kpi-value" title="${escapeHtml(formatTokensExact(groupTok))} tokens">${escapeHtml(formatTokens(groupTok))}</span>
            <span class="kpi-sub">${topGroup
              ? `占 ${groupPct.toFixed(1)}% · 最高 <span class="truncate" style="max-width:120px;display:inline-block;vertical-align:bottom;">${escapeHtml(topGroup.name)}</span>`
              : `活跃群 ${Number(sum.active_groups_count || 0)} · 私聊 ${Number(sum.active_dms_count || 0)}`}</span>
          </div>
          <div class="kpi">
            <span class="kpi-label">沉默监听</span>
            <span class="kpi-value ${silentPct >= 70 ? 'text-amber' : ''}">${silentPct.toFixed(1)}<span class="kpi-unit">%</span></span>
            <span class="kpi-sub">${escapeHtml(formatTokens(silentTok))} · ${Number(sum.silent_calls || 0)} 次潜水${silentPct >= 50 ? ` · <button type="button" class="link-btn" style="color:var(--accent);font-size:12.5px;" data-tok-nav="plugins">去省流</button>` : ''}</span>
          </div>
          <div class="kpi">
            <span class="kpi-label">${exactCalls > 0 ? '新输入 / 缓存 / 输出' : '后台记忆'}</span>
            <span class="kpi-value">${escapeHtml(formatTokens(exactCalls > 0 ? sum.input_tokens : sum.memory_tokens))}</span>
            <span class="kpi-sub">${exactCalls > 0
              ? `缓存 ${escapeHtml(formatTokens(sum.cached_read_tokens))} · 输出 ${escapeHtml(formatTokens(sum.output_tokens))}${cacheRate !== null ? ` · 命中 ${cacheRate.toFixed(1)}%` : ''}`
              : '新会话将自动记录输入 / 缓存 / 思考分项'}</span>
          </div>
        </section>

        <section class="overview-analytics-grid">
          <div class="card">
            <div class="card-header">
              <h3 class="card-title">消耗趋势</h3>
              ${legendHtml()}
            </div>
            <div class="card-body">
              <div id="tok-main-chart-wrap">${renderTrendChart(trend, 'main')}</div>
              <div class="chart-readout mt-8" id="tok-main-chart-readout">将鼠标移到柱上查看各时段消耗构成</div>
            </div>
          </div>

          <div class="card" style="display:flex;flex-direction:column;">
            <div class="card-header">
              <h3 class="card-title">各群占比</h3>
              <span class="text-xs text-muted">点击查看明细</span>
            </div>
            <div style="padding:8px;flex:1;min-height:0;">
              ${groupShares.length ? `
                <div class="tok-share-list" style="max-height:268px;overflow-y:auto;">
                  ${groupShares.map((g, idx) => `
                    <div class="tok-share-item ${selectedChatKey === g.session_key ? 'is-selected' : ''}" data-tok-select="${escapeHtml(g.session_key)}">
                      <div class="row-between">
                        <div class="row-sm flex-1" style="min-width:0;">
                          <span class="text-xs text-muted tabular" style="width:16px;">${idx + 1}</span>
                          <span class="truncate text-sm">${escapeHtml(g.name || g.session_key)}</span>
                        </div>
                        <div class="row-sm tabular" style="flex-shrink:0;">
                          <strong class="text-sm">${escapeHtml(formatTokens(g.total_tokens))}</strong>
                          <span class="text-xs text-muted" style="min-width:42px;text-align:right;">${Number(g.share_pct || 0).toFixed(1)}%</span>
                        </div>
                      </div>
                      <div class="row" style="gap:10px;padding-left:22px;">
                        <div class="progress-bar flex-1" style="height:4px;"><div class="progress-fill" style="width:${Math.min(100, Math.max(2, Number(g.share_pct || 0))).toFixed(1)}%;"></div></div>
                        <span class="text-xs text-muted tabular" style="flex-shrink:0;">${Number(g.calls || 0)} 次 · 潜水 ${Number(g.silent_share_pct || 0).toFixed(0)}%</span>
                      </div>
                    </div>
                  `).join('')}
                </div>
              ` : '<div class="empty-state" style="padding:40px 12px;">该时间段暂无群聊记录</div>'}
            </div>
          </div>
        </section>

        <section class="section">
          <div class="section-head">
            <div>
              <h2 class="section-title">全部会话 <span class="text-muted" style="font-weight:500;">${chats.length}</span></h2>
              <p class="section-desc">点击任意一行，在右侧查看该会话的消耗明细。</p>
            </div>
            <div class="row-sm wrap">
              <div class="search-box" style="width:220px;">
                <span class="search-icon">${createIcon('search', 14)}</span>
                <input type="text" id="tok-search-input" value="${escapeHtml(searchQuery)}" placeholder="搜索群名或 QQ 号" autocomplete="off" />
                ${searchQuery ? `<button type="button" class="search-clear" id="tok-search-clear" title="清空">${createIcon('x', 12)}</button>` : ''}
              </div>
              <select class="select" id="tok-sort-select" style="width:132px;" aria-label="排序方式">
                ${SORTS.map((s) => `<option value="${s.id}" ${sortBy === s.id ? 'selected' : ''}>${escapeHtml(s.label)}</option>`).join('')}
              </select>
            </div>
          </div>
          <div class="card table-wrap">
            ${chats.length ? `
              <table class="data-table">
                <thead>
                  <tr>
                    <th style="min-width:220px;">会话</th>
                    <th style="min-width:170px;">消耗</th>
                    <th style="text-align:right;">预估费用</th>
                    <th style="text-align:right;">单轮均值</th>
                    <th>调用</th>
                    <th style="text-align:right;">沉默占比</th>
                    <th style="text-align:right;">上下文峰值</th>
                    <th style="text-align:right;">最近活跃</th>
                  </tr>
                </thead>
                <tbody>
                  ${chats.map((c) => {
                    const silPct = Number(c.silent_share_pct || 0);
                    const cc = chatCosts[c.session_key];
                    return `
                      <tr class="clickable ${selectedChatKey === c.session_key ? 'tok-row-active' : ''}" data-tok-select="${escapeHtml(c.session_key)}">
                        <td>
                          <div class="row" style="gap:10px;">
                            ${renderAvatar(c.chat_type, c.target_id, c.name, 'avatar-sm')}
                            <div style="min-width:0;line-height:1.35;">
                              <div class="truncate font-semibold" style="max-width:220px;" title="${escapeHtml(c.name || c.session_key)}">${escapeHtml(c.name || c.session_key)}</div>
                              <div class="text-xs text-muted">${escapeHtml(typeLabel(c.chat_type))}${c.target_id ? ` · <span class="mono">${escapeHtml(c.target_id)}</span>` : ''}</div>
                            </div>
                          </div>
                        </td>
                        <td>
                          <div class="row-between tabular" style="margin-bottom:6px;">
                            <strong title="${escapeHtml(formatTokensExact(c.total_tokens))} tokens">${escapeHtml(formatTokens(c.total_tokens))}</strong>
                            <span class="text-xs text-muted">${Number(c.share_pct || 0).toFixed(1)}%</span>
                          </div>
                          ${renderStackedBar(c.reply_tokens, c.silent_tokens, c.memory_tokens, c.total_tokens)}
                        </td>
                        <td class="tabular" style="text-align:right;white-space:nowrap;">${cc
                          ? `<div class="font-semibold text-sm">${escapeHtml(fmtUsd(cc.usd))}</div><div class="text-xs text-muted">${escapeHtml(fmtCny(cc.cny))}</div>`
                          : '<span class="text-muted">--</span>'}</td>
                        <td class="tabular text-secondary" style="text-align:right;">${escapeHtml(formatTokens(c.avg_tokens))}</td>
                        <td class="tabular text-sm text-secondary" style="white-space:nowrap;">${Number(c.calls || 0)} <span class="text-muted text-xs">回 ${Number(c.reply_calls || 0)} · 潜 ${Number(c.silent_calls || 0)}${Number(c.memory_calls || 0) > 0 ? ` · 记 ${Number(c.memory_calls)}` : ''}</span></td>
                        <td class="tabular ${silPct >= 75 ? 'text-amber' : 'text-secondary'}" style="text-align:right;">${silPct.toFixed(1)}%</td>
                        <td class="tabular text-muted" style="text-align:right;">${Number(c.max_context_used || 0) > 0 ? escapeHtml(formatTokens(c.max_context_used)) : '--'}</td>
                        <td class="text-sm text-muted" style="text-align:right;white-space:nowrap;">${c.last_active_iso ? escapeHtml(formatRelativeTime(c.last_active_iso)) : '--'}</td>
                      </tr>
                    `;
                  }).join('')}
                </tbody>
              </table>
            ` : `
              <div class="empty-state">
                <div class="empty-state-icon">${createIcon('barChart', 20)}</div>
                <div class="empty-state-title">${searchQuery ? '没有匹配的会话' : '这个时间范围内没有消耗记录'}</div>
                <div class="text-sm">${searchQuery ? '换个关键词试试，或清空搜索。' : '可以切换到「全部」查看历史，或点击右上角「同步日志」。'}</div>
              </div>
            `}
          </div>
        </section>
      </div>
    `;

    bindEvents(trend);
  }

  function bindChartHover(root, wrapSel, readoutSel, buckets, defaultText) {
    const wrap = root.querySelector(wrapSel);
    const readout = root.querySelector(readoutSel);
    if (!wrap || !readout) return;
    wrap.addEventListener('mouseenter', () => { hoveringChart = true; });
    wrap.addEventListener('mouseleave', () => {
      hoveringChart = false;
      readout.textContent = defaultText;
    });
    wrap.querySelectorAll('.tok-chart-col').forEach((col) => {
      col.addEventListener('mouseenter', () => {
        const b = buckets[Number(col.dataset.idx)];
        if (!b) return;
        readout.textContent =
          `${b.label}　共 ${formatTokens(b.total_tokens)}（${formatTokensExact(b.total_tokens)}）· ` +
          `回复 ${formatTokens(b.reply_tokens)} · 沉默 ${formatTokens(b.silent_tokens)}` +
          (Number(b.memory_tokens || 0) > 0 ? ` · 记忆 ${formatTokens(b.memory_tokens)}` : '') +
          ` · ${Number(b.calls || 0)} 次调用`;
      });
    });
  }

  function bindEvents(mainTrend) {
    mainEl.querySelectorAll('[data-tok-nav]').forEach((el) => {
      el.addEventListener('click', (e) => {
        e.stopPropagation();
        ctx.navigate(el.dataset.tokNav);
      });
    });

    mainEl.querySelectorAll('[data-tok-range]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const next = btn.dataset.tokRange;
        if (next && next !== rangeKey) {
          rangeKey = next;
          fetchDashboard();
        }
      });
    });

    mainEl.querySelectorAll('[data-tok-filter]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const next = btn.dataset.tokFilter;
        if (next && next !== chatFilter) {
          chatFilter = next;
          fetchDashboard();
        }
      });
    });

    const searchInput = mainEl.querySelector('#tok-search-input');
    searchInput?.addEventListener('input', () => {
      const pos = searchInput.selectionStart;
      searchQuery = searchInput.value;
      render();
      const nextInput = mainEl.querySelector('#tok-search-input');
      if (nextInput) {
        nextInput.focus();
        if (pos != null) nextInput.setSelectionRange(pos, pos);
      }
    });
    mainEl.querySelector('#tok-search-clear')?.addEventListener('click', () => {
      searchQuery = '';
      render();
    });

    mainEl.querySelector('#tok-sort-select')?.addEventListener('change', (e) => {
      sortBy = e.target.value || 'total_tokens';
      fetchDashboard({ loadSelectedDetail: false });
    });

    mainEl.querySelectorAll('[data-tok-select]').forEach((el) => {
      el.addEventListener('click', (e) => {
        if (e.target.closest('button')) return;
        const key = el.dataset.tokSelect;
        if (key) fetchChatDetail(key);
      });
    });

    mainEl.querySelectorAll('#bill-kpi-credit, #bill-kpi-budget, #bill-kpi-report').forEach((el) => {
      el.addEventListener('click', () => openBillingDrawer());
    });

    mainEl.querySelector('#bill-btn-enable-auto-agy')?.addEventListener('click', async () => {
      try {
        await apiPut('/api/billing/config', { over_budget_action: 'switch_agy' });
        showToast('已开启「达到赠金或预算上限后自动切换 agy」', 'success');
        await fetchDashboard({ loadSelectedDetail: false });
      } catch (e) {
        showToast(`设置失败：${e.message || e}`, 'error');
      }
    });

    mainEl.querySelector('#bill-btn-switch-backend')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const target = btn?.dataset?.targetBackend || 'agy';
      const label = target === 'agy' ? 'Antigravity CLI (agy)' : 'Gemini API (Vertex)';
      if (!window.confirm(`将把模型来源切换为 ${label}（LLM_BACKEND=${target}），并自动重启机器人以立即生效。确认继续吗？`)) {
        return;
      }
      btn.disabled = true;
      try {
        await apiPost('/api/billing/switch-backend', { backend: target, restart: true });
        showToast(`已切换为 ${label}，机器人正在重启（约 5 秒后恢复）`, 'success');
        await fetchDashboard({ loadSelectedDetail: false });
      } catch (err) {
        showToast(`切换失败：${err.message || err}`, 'error');
      } finally {
        btn.disabled = false;
      }
    });

    bindChartHover(mainEl, '#tok-main-chart-wrap', '#tok-main-chart-readout', mainTrend, '将鼠标移到柱上查看各时段消耗构成');
  }

  backdropEl.addEventListener('click', () => {
    if (billingDrawerOpen) closeBillingDrawer();
    if (selectedChatKey) closeDetail();
  });
  const onKeyDown = (e) => {
    if (e.key === 'Escape' && !document.querySelector('.modal-backdrop')) {
      if (billingDrawerOpen) closeBillingDrawer();
      else if (selectedChatKey) closeDetail();
    }
  };
  document.addEventListener('keydown', onKeyDown);

  renderHeaderActions();
  await fetchDashboard({ loadSelectedDetail: false });
  if (selectedChatKey) fetchChatDetail(selectedChatKey);

  pollTimer = setInterval(() => {
    if (!destroyed && !document.hidden && !syncing && !hoveringChart && document.activeElement?.id !== 'tok-search-input') {
      fetchDashboard({ silent: true, loadSelectedDetail: Boolean(selectedChatKey) });
    }
  }, 20000);

  return {
    cleanup() {
      destroyed = true;
      if (pollTimer) clearInterval(pollTimer);
      document.removeEventListener('keydown', onKeyDown);
      container.removeEventListener('error', onAvatarError, true);
    },
    async refresh() {
      await fetchDashboard({ silent: false, loadSelectedDetail: Boolean(selectedChatKey) });
    },
  };
}
