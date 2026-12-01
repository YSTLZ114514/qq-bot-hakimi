import {
  apiDelete,
  apiGet,
  apiPost,
  apiPut,
  copyText,
  createIcon,
  escapeHtml,
  showToast,
} from '../api.js';

const TABS = [
  { id: 'companion', label: '主动陪伴与日记' },
  { id: 'bili', label: 'B 站摸鱼与足迹' },
  { id: 'slang', label: '群聊黑话词典' },
];

function safeExternalUrl(url) {
  const s = String(url || '').trim();
  return /^https?:\/\//i.test(s) ? s : '';
}

export async function mount(container, ctx) {
  let activeTab = TABS.some((t) => t.id === ctx.params?.tab) ? ctx.params.tab : 'companion';
  let data = null;
  let busyAction = '';
  let saving = false;
  let destroyed = false;

  container.innerHTML = '<div id="comp-root"></div>';
  const rootEl = container.querySelector('#comp-root');

  function renderHeaderActions() {
    const el = ctx.setActions(`
      <button type="button" class="btn btn-secondary" data-comp-act="morning_greeting" ${busyAction ? 'disabled' : ''}>
        ${createIcon('sparkles', 14)}${busyAction === 'morning_greeting' ? '发送中…' : '测早安'}
      </button>
      <button type="button" class="btn btn-secondary" data-comp-act="owner_share" ${busyAction ? 'disabled' : ''}>
        ${createIcon('chat', 14)}${busyAction === 'owner_share' ? '分享中…' : '主动分享给主人'}
      </button>
      <button type="button" class="btn btn-primary" data-comp-act="bili_browse" ${busyAction ? 'disabled' : ''}>
        ${createIcon('refresh', 14)}${busyAction === 'bili_browse' ? '逛站中…' : '立刻逛一趟 B 站'}
      </button>
    `);
    el?.querySelectorAll('[data-comp-act]').forEach((btn) => {
      btn.addEventListener('click', () => triggerAction(btn.dataset.compAct));
    });
  }

  async function loadData({ silent = false } = {}) {
    try {
      const res = await apiGet('/api/companion');
      if (destroyed) return;
      data = res;
      render();
    } catch (err) {
      if (destroyed || silent) return;
      rootEl.innerHTML = `
        <div class="card">
          <div class="empty-state">
            <div class="empty-state-icon">${createIcon('alert', 20)}</div>
            <div class="empty-state-title">加载陪伴与 B 站模块失败</div>
            <div class="text-sm text-muted">${escapeHtml(err.message)}（若刚更新后端代码，请重启一次 WebUI 控制台后刷新）</div>
            <button type="button" class="btn btn-primary btn-sm mt-8" id="comp-retry">重试</button>
          </div>
        </div>
      `;
      rootEl.querySelector('#comp-retry')?.addEventListener('click', () => loadData());
    }
  }

  async function triggerAction(act, extraPayload = {}) {
    if (!act || busyAction) return;
    busyAction = act;
    renderHeaderActions();
    render();
    try {
      const res = await apiPost('/api/companion/action', { action: act, ...(extraPayload || {}) });
      if (destroyed) return;
      if (act === 'bili_browse') {
        const cnt = (res?.picked || []).length;
        showToast(cnt > 0 ? `逛完 B 站啦，新挑出 ${cnt} 个有趣视频记入笔记` : (res?.note || '这次没刷到新视频'), 'success');
      } else if (act === 'bili_sync_inbox') {
        showToast(`已同步 ${(res?.items || []).length} 条 B 站收到的回复并生成草稿`, 'success');
      } else if (act === 'bili_share') {
        showToast(`已向 ${res?.sent || 0} 个白名单群分享：${res?.video?.title || ''}`, 'success');
      } else if (act === 'bili_comment_video' || act === 'bili_auto_comment_now') {
        showToast(`已发表视频评论：「${(res?.content || '').slice(0, 28)}」`, 'success');
      } else if (act === 'bili_reply_inbox' || act === 'bili_auto_reply_now') {
        showToast(`已回复 B 站网友：「${(res?.content || '').slice(0, 28)}」`, 'success');
      } else if (act === 'write_diary') {
        showToast('已写好今日小日记' + (res?.pushed_dm ? '并私聊发给主人' : ''), 'success');
      } else {
        showToast('已私聊发送给主人', 'success');
      }
      await loadData({ silent: true });
    } catch (err) {
      if (!destroyed) showToast(`执行失败：${err.message}`, 'error');
    } finally {
      if (!destroyed) {
        busyAction = '';
        renderHeaderActions();
        render();
      }
    }
  }

  function renderCompanionTab() {
    const cfg = data?.config || {};
    const st = data?.state || {};
    const diaries = Array.isArray(data?.diaries) ? data.diaries : [];
    const hist = Array.isArray(st.history) ? st.history : [];

    return `
      <div class="stack-lg">
        <div class="kpi-strip">
          <div class="kpi">
            <span class="kpi-label">定时早安 / 晚安</span>
            <span class="kpi-value" style="font-size:20px;">${cfg.morning_enabled ? escapeHtml(cfg.morning_time) : '关'} / ${cfg.night_enabled ? escapeHtml(cfg.night_time) : '关'}</span>
            <span class="kpi-sub">上次早安：${escapeHtml(st.last_morning_date || '尚未发送')} · 补发窗口 ${Number(cfg.morning_grace_hours || 3)}h</span>
          </div>
          <div class="kpi">
            <span class="kpi-label">主动向主人分享/惦记</span>
            <span class="kpi-value" style="font-size:20px;">${cfg.owner_share_enabled ? `${Number(st.owner_share_count_today || 0)} / ${Number(cfg.owner_share_daily_max ?? 1)} 次` : '已关闭'}</span>
            <span class="kpi-sub">间隔 ≥${Number(cfg.owner_share_min_gap_hours ?? 8)}h · 勿扰 ${escapeHtml(cfg.quiet_start)}–${escapeHtml(cfg.quiet_end)}</span>
          </div>
          <div class="kpi">
            <span class="kpi-label">每日小日记</span>
            <span class="kpi-value" style="font-size:20px;">${cfg.diary_enabled ? escapeHtml(cfg.diary_time) : '已关闭'}</span>
            <span class="kpi-sub">共 ${diaries.length} 篇 · ${cfg.diary_push_dm ? '写完自动私聊推送' : '仅保存在本页'}</span>
          </div>
          <div class="kpi">
            <span class="kpi-label">自然收尾 & 黑话词典</span>
            <span class="kpi-value" style="font-size:20px;">${cfg.closure_enabled ? '已开启' : '关闭'} · ${(data?.slang || []).length} 词</span>
            <span class="kpi-sub">群友发「嗯/好/拜拜」自动收手防尬聊</span>
          </div>
        </div>

        <form id="comp-cfg-form" class="card">
          <div class="card-header">
            <h3 class="card-title">主动陪伴、问候与日记设置</h3>
            <button type="submit" class="btn btn-primary btn-sm" ${saving ? 'disabled' : ''}>${saving ? '保存中…' : '保存设置'}</button>
          </div>
          <div class="card-body stack">
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px;">
              <label class="form-group">
                <span class="row-sm text-sm"><input type="checkbox" name="morning_enabled" ${cfg.morning_enabled ? 'checked' : ''} /> 启用定时早安问候</span>
                <input class="input mt-4" type="time" name="morning_time" value="${escapeHtml(cfg.morning_time || '08:30')}" />
              </label>
              <label class="form-group">
                <span class="row-sm text-sm"><input type="checkbox" name="night_enabled" ${cfg.night_enabled ? 'checked' : ''} /> 启用定时晚安问候</span>
                <input class="input mt-4" type="time" name="night_time" value="${escapeHtml(cfg.night_time || '23:30')}" />
              </label>
              <label class="form-group">
                <span class="row-sm text-sm"><input type="checkbox" name="diary_enabled" ${cfg.diary_enabled ? 'checked' : ''} /> 启用每晚小日记</span>
                <input class="input mt-4" type="time" name="diary_time" value="${escapeHtml(cfg.diary_time || '22:30')}" />
              </label>
              <label class="form-group">
                <span class="text-xs text-muted">日记与聊天附加选项</span>
                <div class="stack-xs mt-4">
                  <label class="row-sm text-sm"><input type="checkbox" name="diary_push_dm" ${cfg.diary_push_dm ? 'checked' : ''} /> 写完日记私聊推给主人</label>
                  <label class="row-sm text-sm"><input type="checkbox" name="closure_enabled" ${cfg.closure_enabled ? 'checked' : ''} /> 群聊自然收尾检测</label>
                  <label class="row-sm text-sm"><input type="checkbox" name="slang_enabled" ${cfg.slang_enabled ? 'checked' : ''} /> 群聊黑话按需注入</label>
                </div>
              </label>
            </div>
            <hr style="border:none;border-top:1px solid var(--border-subtle);" />
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:14px;">
              <label class="form-group">
                <span class="row-sm text-sm"><input type="checkbox" name="owner_share_enabled" ${cfg.owner_share_enabled ? 'checked' : ''} /> 主动向主人分享/惦记</span>
                <span class="text-xs text-muted mt-4">随机分享 B 站新发现或关心问候</span>
              </label>
              <label class="form-group">
                <span class="text-xs text-muted">每日主动分享上限（次）</span>
                <input class="input" type="number" min="0" max="10" name="owner_share_daily_max" value="${Number(cfg.owner_share_daily_max ?? 2)}" />
              </label>
              <label class="form-group">
                <span class="text-xs text-muted">两次主动分享最小间隔（小时）</span>
                <input class="input" type="number" min="1" max="12" name="owner_share_min_gap_hours" value="${Number(cfg.owner_share_min_gap_hours ?? 4)}" />
              </label>
              <label class="form-group">
                <span class="text-xs text-muted">勿扰开始</span>
                <input class="input" type="time" name="quiet_start" value="${escapeHtml(cfg.quiet_start || '00:30')}" />
              </label>
              <label class="form-group">
                <span class="text-xs text-muted">勿扰结束</span>
                <input class="input" type="time" name="quiet_end" value="${escapeHtml(cfg.quiet_end || '08:00')}" />
              </label>
            </div>
          </div>
        </form>

        <div class="overview-analytics-grid">
          <div class="card">
            <div class="card-header">
              <h3 class="card-title">每日小日记</h3>
              <button type="button" class="btn btn-secondary btn-sm" data-comp-act="write_diary" ${busyAction ? 'disabled' : ''}>
                ${busyAction === 'write_diary' ? '正在写…' : '立刻写一篇'}
              </button>
            </div>
            <div class="card-body stack-sm" style="max-height:360px;overflow-y:auto;">
              ${diaries.length ? diaries.slice(0, 8).map((d) => `
                <div style="padding:10px 12px;border:1px solid var(--border-subtle);border-radius:8px;">
                  <div class="row-between">
                    <strong class="text-sm">${escapeHtml(d.title || d.date || '小日记')}</strong>
                    <span class="text-xs text-muted mono">${escapeHtml(d.created_at || d.date || '')}</span>
                  </div>
                  <div class="text-sm text-secondary mt-4" style="white-space:pre-wrap;line-height:1.6;">${escapeHtml(d.content || '')}</div>
                </div>
              `).join('') : '<div class="empty-state" style="padding:32px;">还没有小日记，点右上角立刻写一篇试试~</div>'}
            </div>
          </div>

          <div class="card">
            <div class="card-header">
              <h3 class="card-title">最近主动推送记录</h3>
              <button type="button" class="btn btn-secondary btn-sm" data-comp-act="night_greeting" ${busyAction ? 'disabled' : ''}>测晚安</button>
            </div>
            <div class="card-body stack-sm" style="max-height:360px;overflow-y:auto;">
              ${hist.length ? hist.slice(0, 12).map((h) => `
                <div style="padding:8px 10px;border:1px solid var(--border-subtle);border-radius:8px;">
                  <div class="row-between">
                    <span class="badge badge-sm ${h.ok ? 'badge-success' : 'badge-danger'}">${escapeHtml(h.kind || '')}</span>
                    <span class="text-xs text-muted mono">${escapeHtml(h.at || '')}</span>
                  </div>
                  <div class="text-sm text-secondary mt-4" style="white-space:pre-wrap;">${escapeHtml(h.text || '')}</div>
                </div>
              `).join('') : '<div class="empty-state" style="padding:32px;">暂无主动问候/分享记录</div>'}
            </div>
          </div>
        </div>
      </div>
    `;
  }

  function renderBiliTab() {
    const cfg = data?.config || {};
    const bili = data?.bili || {};
    const acct = bili.account || {};
    const videos = Array.isArray(bili.videos) ? bili.videos : [];
    const replies = Array.isArray(bili.inbox_replies) ? bili.inbox_replies : [];
    const sentComments = Array.isArray(bili.sent_comments) ? bili.sent_comments : [];
    const footprints = Array.isArray(bili.footprints) ? bili.footprints : [];
    const dyns = Array.isArray(bili.dynamics) ? bili.dynamics : [];

    return `
      <div class="stack-lg">
        <div class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">B 站账号与自动化配置</h3>
              <div class="text-xs text-muted mt-2">
                账号：<strong>${escapeHtml(acct.name || '未配置')}</strong> (UID ${escapeHtml(acct.mid || '--')})
                · 凭据：${acct.has_write_credentials ? '<span class="text-success">登录态完整（支持读写评论/回复）</span>' : acct.has_credentials ? '<span class="text-warning">仅只读凭据（缺 bili_jct）</span>' : '<span class="text-danger">未找到凭据</span>'}
                · 今日已发评论/回复：<strong>${Number(bili.sent_today_count || 0)} / ${Number(cfg.bili_comment_daily_max ?? 3)}</strong>
                ${safeExternalUrl(acct.space_url) ? ` · <a href="${escapeHtml(safeExternalUrl(acct.space_url))}" target="_blank" rel="noopener noreferrer">打开 B 站空间 ↗</a>` : ''}
              </div>
            </div>
            <div class="row-sm">
              <button type="button" class="btn btn-secondary btn-sm" data-comp-act="bili_sync_inbox" ${busyAction ? 'disabled' : ''}>
                ${busyAction === 'bili_sync_inbox' ? '同步中…' : '刷新收到的回复'}
              </button>
              <button type="button" class="btn btn-secondary btn-sm" data-comp-act="bili_share" ${busyAction ? 'disabled' : ''}>
                ${busyAction === 'bili_share' ? '分享中…' : '分享视频到群'}
              </button>
            </div>
          </div>
          <form id="bili-cfg-form" class="card-body stack">
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:14px;align-items:end;">
              <label class="form-group">
                <span class="row-sm text-sm"><input type="checkbox" name="bili_auto_browse" ${cfg.bili_auto_browse ? 'checked' : ''} /> 定时后台逛 B 站</span>
                <span class="text-xs text-muted mt-4">API 用 3.5-flash-lite / agy 自动用 4-hydrogen</span>
              </label>
              <label class="form-group">
                <span class="text-xs text-muted">逛站间隔（小时）</span>
                <input class="input" type="number" min="1" max="24" name="bili_browse_interval_hours" value="${Number(cfg.bili_browse_interval_hours ?? 4)}" />
              </label>
              <label class="form-group">
                <span class="row-sm text-sm"><input type="checkbox" name="bili_auto_share_groups" ${cfg.bili_auto_share_groups ? 'checked' : ''} /> 定时分享高分视频到群</span>
                <span class="text-xs text-muted mt-4">默认关闭防刷屏，可随时开</span>
              </label>
              <label class="form-group">
                <span class="text-xs text-muted">群分享时间点（逗号分隔）</span>
                <input class="input" type="text" name="bili_share_times" value="${escapeHtml(cfg.bili_share_times || '12:30,18:30,21:30')}" />
              </label>
              <label class="form-group">
                <span class="text-xs text-muted">分享最低评分 (10-20)</span>
                <input class="input" type="number" min="10" max="20" name="bili_share_min_score" value="${Number(cfg.bili_share_min_score ?? 14)}" />
              </label>
              <label class="form-group">
                <span class="row-sm text-sm"><input type="checkbox" name="bili_sync_dynamics_to_groups" ${cfg.bili_sync_dynamics_to_groups ? 'checked' : ''} /> 同步自己的新动态到群</span>
                <span class="row-sm text-sm mt-4"><input type="checkbox" name="bili_check_replies" ${cfg.bili_check_replies ? 'checked' : ''} /> 定时查收 B 站新回复</span>
              </label>
            </div>
            <hr style="border:none;border-top:1px solid var(--border-subtle);" />
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(185px,1fr));gap:14px;align-items:end;">
              <label class="form-group">
                <span class="row-sm text-sm"><input type="checkbox" name="bili_auto_reply_inbox" ${cfg.bili_auto_reply_inbox ? 'checked' : ''} /> 自动回复收到的 B 站评论</span>
                <span class="text-xs text-muted mt-4">仅回近 7 天新回复，不重复回复</span>
              </label>
              <label class="form-group">
                <span class="row-sm text-sm"><input type="checkbox" name="bili_auto_comment_videos" ${cfg.bili_auto_comment_videos ? 'checked' : ''} /> 自动在高分视频下发评论</span>
                <span class="text-xs text-muted mt-4">每个视频最多评 1 次，带直达记录</span>
              </label>
              <label class="form-group">
                <span class="text-xs text-muted">每日评论/回复上限 (1-10)</span>
                <input class="input" type="number" min="1" max="10" name="bili_comment_daily_max" value="${Number(cfg.bili_comment_daily_max ?? 3)}" />
              </label>
              <label class="form-group">
                <span class="text-xs text-muted">评论最小冷却（分钟）</span>
                <input class="input" type="number" min="10" max="360" name="bili_comment_cooldown_mins" value="${Number(cfg.bili_comment_cooldown_mins ?? 60)}" />
              </label>
              <label class="form-group">
                <span class="text-xs text-muted">自动评论最低评分 (10-20)</span>
                <input class="input" type="number" min="10" max="20" name="bili_comment_min_score" value="${Number(cfg.bili_comment_min_score ?? 16)}" />
              </label>
              <label class="form-group">
                <span class="row-sm text-sm"><input type="checkbox" name="bili_comment_notify_dm" ${cfg.bili_comment_notify_dm ? 'checked' : ''} /> 发完私聊汇报主人链接</span>
                <span class="text-xs text-muted mt-4">默认关闭防话痨，主动问起也会如实告诉你</span>
              </label>
              <div>
                <button type="submit" class="btn btn-primary btn-sm" ${saving ? 'disabled' : ''}>${saving ? '保存中…' : '保存 B 站设置'}</button>
              </div>
            </div>
          </form>
        </div>

        <div class="card table-wrap">
          <div class="card-header">
            <h3 class="card-title">AI 已发出的 B 站评论与回复记录（精确查位置 · 共 ${sentComments.length} 条）</h3>
            <div class="row-sm">
              <button type="button" class="btn btn-secondary btn-sm" data-comp-act="bili_auto_comment_now" ${busyAction ? 'disabled' : ''}>
                ${busyAction === 'bili_auto_comment_now' ? '评论中…' : '挑高分视频发 1 条评论'}
              </button>
              <button type="button" class="btn btn-secondary btn-sm" data-comp-act="bili_auto_reply_now" ${busyAction ? 'disabled' : ''}>
                ${busyAction === 'bili_auto_reply_now' ? '回复中…' : '自动回复最新 1 条评论'}
              </button>
            </div>
          </div>
          ${sentComments.length ? `
            <table class="data-table">
              <thead><tr><th style="width:130px;">时间 / 类型</th><th>目标视频 / 网友</th><th>AI 发出的评论正文</th><th style="width:120px;text-align:right;">状态 / 位置</th></tr></thead>
              <tbody>
                ${sentComments.slice(0, 25).map((c) => `
                  <tr>
                    <td>
                      <span class="badge badge-sm ${c.ok ? 'badge-success' : 'badge-danger'}">${escapeHtml(c.kind || '评论')}</span>
                      <div class="text-xs text-muted mono mt-2">${escapeHtml(c.at || '')}</div>
                    </td>
                    <td>
                      <div class="font-semibold text-sm">${escapeHtml(c.title || c.bvid || 'B站动态/视频')}</div>
                      <div class="text-xs text-muted">${c.target_user ? `回复 @${escapeHtml(c.target_user)} · ` : ''}${c.bvid ? `<span class="mono">${escapeHtml(c.bvid)}</span>` : ''}${c.rpid ? ` · rpid ${escapeHtml(c.rpid)}` : ''}</div>
                    </td>
                    <td class="text-sm text-secondary">${escapeHtml(c.content || '')}${!c.ok && c.error ? `<div class="text-xs text-danger mt-2">${escapeHtml(c.error)}</div>` : ''}</td>
                    <td style="text-align:right;white-space:nowrap;">
                      ${safeExternalUrl(c.url) ? `<a class="btn btn-secondary btn-sm" href="${escapeHtml(safeExternalUrl(c.url))}" target="_blank" rel="noopener noreferrer">直达楼层 ↗</a>` : '<span class="text-muted">--</span>'}
                    </td>
                  </tr>
                `).join('')}
              </tbody>
            </table>
          ` : '<div class="empty-state" style="padding:28px;">还没有由 AI 主动发出的 B 站评论，可在下方点击「发送回复 / 去评论」或在私聊发 /评论b站 BV号</div>'}
        </div>

        <div class="card table-wrap">
          <div class="card-header">
            <h3 class="card-title">B 站收到的回复 & 一键回复（点击直达评论位置）</h3>
            <span class="text-xs text-muted">共 ${replies.length} 条 · 可直接一键发送 AI 草稿到 B 站</span>
          </div>
          ${replies.length ? `
            <table class="data-table">
              <thead><tr><th style="width:120px;">时间 / 网友</th><th>评论位置与对方内容</th><th>AI 回复草稿 / 已回内容</th><th style="width:185px;text-align:right;">操作</th></tr></thead>
              <tbody>
                ${replies.map((r) => `
                  <tr>
                    <td>
                      <div class="font-semibold text-sm">${escapeHtml(r.from_name || '')}</div>
                      <div class="text-xs text-muted mono">${escapeHtml(r.at || '')}</div>
                    </td>
                    <td>
                      <div class="text-xs text-muted">${r.title ? `《${escapeHtml(r.title)}》` : 'B站动态/视频'}</div>
                      <div class="text-sm mt-2">${escapeHtml(r.content || '')}</div>
                    </td>
                    <td class="text-sm text-secondary">
                      ${r.replied_at
                        ? `<span class="badge badge-sm badge-success">已于 ${escapeHtml(r.replied_at)} 回复</span><div class="mt-2">${escapeHtml(r.reply_text || r.draft_reply || '')}</div>`
                        : (r.draft_reply ? escapeHtml(r.draft_reply) : '<span class="text-muted">点右上角「刷新收到的回复」生成草稿</span>')}
                    </td>
                    <td style="text-align:right;white-space:nowrap;">
                      ${!r.replied_at ? `<button type="button" class="btn btn-primary btn-sm" data-bili-reply="${escapeHtml(r.id || '')}" ${busyAction ? 'disabled' : ''}>发送回复</button>` : ''}
                      ${r.draft_reply && !r.replied_at ? `<button type="button" class="btn btn-ghost btn-sm" data-copy-text="${escapeHtml(r.draft_reply)}">复制</button>` : ''}
                      ${safeExternalUrl(r.reply_url || r.url) ? `<a class="btn btn-secondary btn-sm" href="${escapeHtml(safeExternalUrl(r.reply_url || r.url))}" target="_blank" rel="noopener noreferrer">直达 ↗</a>` : ''}
                    </td>
                  </tr>
                `).join('')}
              </tbody>
            </table>
          ` : '<div class="empty-state" style="padding:28px;">暂无已同步的 B 站回复，点右上角「刷新收到的回复」拉取</div>'}
        </div>

        <div class="card table-wrap">
          <div class="card-header">
            <h3 class="card-title">最近逛 B 站看过的视频笔记 (${videos.length})</h3>
            <span class="text-xs text-muted">今日已逛 ${Number(bili.browse_count_today || 0)} 次</span>
          </div>
          ${videos.length ? `
            <table class="data-table">
              <thead><tr><th style="width:68px;">评分</th><th>视频与 UP 主</th><th>看片短评</th><th style="width:155px;text-align:right;">状态 / 评论</th></tr></thead>
              <tbody>
                ${videos.slice(0, 20).map((v) => `
                  <tr>
                    <td><span class="badge badge-sm ${Number(v.score || 0) >= 16 ? 'badge-accent' : ''}">${Number(v.score || 0)} 分</span></td>
                    <td>
                      <div>${safeExternalUrl(v.url) ? `<a href="${escapeHtml(safeExternalUrl(v.url))}" target="_blank" rel="noopener noreferrer" class="font-semibold text-sm">${escapeHtml(v.title || v.bvid)}</a>` : `<span class="font-semibold text-sm">${escapeHtml(v.title || v.bvid)}</span>`}</div>
                      <div class="text-xs text-muted">${escapeHtml(v.owner || '')}${v.bvid ? ` · <span class="mono">${escapeHtml(v.bvid)}</span>` : ''}${v.watched_at ? ` · ${escapeHtml(v.watched_at)}` : ''}</div>
                    </td>
                    <td class="text-sm text-secondary">${escapeHtml(v.note || v.share_comment || '')}</td>
                    <td style="text-align:right;white-space:nowrap;">
                      ${v.commented_at && safeExternalUrl(v.comment_url)
                        ? `<a class="badge badge-sm badge-success" href="${escapeHtml(safeExternalUrl(v.comment_url))}" target="_blank" rel="noopener noreferrer">已评论 ↗</a>`
                        : `<button type="button" class="btn btn-secondary btn-sm" data-bili-comment="${escapeHtml(v.bvid || '')}" ${busyAction ? 'disabled' : ''}>去评论</button>`}
                    </td>
                  </tr>
                `).join('')}
              </tbody>
            </table>
          ` : '<div class="empty-state" style="padding:28px;">暂无逛站记录，点右上角「立刻逛一趟 B 站」试试</div>'}
        </div>

        <div class="card table-wrap">
          <div class="card-header">
            <h3 class="card-title">B 站空间动态与历史足迹查询（可查在哪条视频下发过动态/评论）</h3>
            <span class="text-xs text-muted">动态 ${dyns.length} 条 · 历史足迹 ${footprints.length} 条</span>
          </div>
          ${(dyns.length || footprints.length) ? `
            <table class="data-table">
              <thead><tr><th style="width:130px;">时间 / 类型</th><th>内容与目标视频</th><th style="width:88px;text-align:right;">位置</th></tr></thead>
              <tbody>
                ${dyns.slice(0, 8).map((d) => `
                  <tr>
                    <td><span class="badge badge-sm badge-info">空间动态</span><div class="text-xs text-muted mt-2">${escapeHtml(d.pub_time || '')}</div></td>
                    <td class="text-sm">${escapeHtml(d.text || d.title || '')}</td>
                    <td style="text-align:right;"><a class="btn btn-secondary btn-sm" href="https://t.bilibili.com/${encodeURIComponent(String(d.id || ''))}" target="_blank" rel="noopener noreferrer">查看 ↗</a></td>
                  </tr>
                `).join('')}
                ${footprints.slice(0, 15).map((f) => `
                  <tr>
                    <td><span class="badge badge-sm">${escapeHtml(f.kind || '足迹')}</span><div class="text-xs text-muted mono mt-2">${escapeHtml(f.at || '')}</div></td>
                    <td class="text-sm">${escapeHtml(f.text || f.target || '')}${f.bvid ? ` <span class="mono text-xs text-muted">(${escapeHtml(f.bvid)})</span>` : ''}</td>
                    <td style="text-align:right;">${safeExternalUrl(f.url) ? `<a class="btn btn-secondary btn-sm" href="${escapeHtml(safeExternalUrl(f.url))}" target="_blank" rel="noopener noreferrer">直达 ↗</a>` : '<span class="text-muted">--</span>'}</td>
                  </tr>
                `).join('')}
              </tbody>
            </table>
          ` : '<div class="empty-state" style="padding:28px;">暂无历史足迹</div>'}
        </div>
      </div>
    `;
  }

  function renderSlangTab() {
    const slang = Array.isArray(data?.slang) ? data.slang : [];
    return `
      <div class="stack-lg">
        <form id="slang-add-form" class="card">
          <div class="card-header"><h3 class="card-title">教机器人新的群聊黑话 / 内部梗</h3></div>
          <div class="card-body">
            <div style="display:grid;grid-template-columns:200px 1fr auto;gap:12px;align-items:end;">
              <label class="form-group">
                <span class="text-xs text-muted">黑话 / 梗词</span>
                <input class="input" type="text" name="term" placeholder="例如：群内黑话词" required />
              </label>
              <label class="form-group">
                <span class="text-xs text-muted">含义解释（聊天提到该词时自动按需注入给 AI）</span>
                <input class="input" type="text" name="meaning" placeholder="例如：群友们平时常聚的群聊" required />
              </label>
              <button type="submit" class="btn btn-primary">添加词条</button>
            </div>
          </div>
        </form>

        <div class="card table-wrap">
          <div class="card-header">
            <h3 class="card-title">已收录的群聊黑话 (${slang.length})</h3>
            <span class="text-xs text-muted">也可在管理员私聊发送 /学黑话 词=含义 快速添加</span>
          </div>
          ${slang.length ? `
            <table class="data-table">
              <thead><tr><th style="width:180px;">词条</th><th>含义</th><th style="width:110px;">录入日期</th><th style="width:76px;text-align:right;">操作</th></tr></thead>
              <tbody>
                ${slang.map((s) => `
                  <tr>
                    <td class="font-semibold">${escapeHtml(s.term || '')}</td>
                    <td class="text-sm text-secondary">${escapeHtml(s.meaning || '')}</td>
                    <td class="text-xs text-muted mono">${escapeHtml(s.updated_at || s.created_at || '')}</td>
                    <td style="text-align:right;">
                      <button type="button" class="btn btn-ghost btn-sm text-danger" data-slang-del="${escapeHtml(s.id || '')}">删除</button>
                    </td>
                  </tr>
                `).join('')}
              </tbody>
            </table>
          ` : '<div class="empty-state" style="padding:32px;">暂无黑话词条，在上方添加第一条吧~</div>'}
        </div>
      </div>
    `;
  }

  function render() {
    renderHeaderActions();
    if (!data) return;
    rootEl.innerHTML = `
      <div class="stack-lg">
        <div class="toolbar-bar">
          <div class="tabs" role="tablist">
            ${TABS.map((t) => `<button type="button" class="tab-btn ${activeTab === t.id ? 'active' : ''}" data-comp-tab="${t.id}">${escapeHtml(t.label)}</button>`).join('')}
          </div>
          <span class="text-xs text-muted">私聊快捷指令：/早安 /日记 /写日记 /分享主人 /b站 /逛b站 /b站足迹 /黑话</span>
        </div>
        ${activeTab === 'companion' ? renderCompanionTab() : activeTab === 'bili' ? renderBiliTab() : renderSlangTab()}
      </div>
    `;

    rootEl.querySelectorAll('[data-comp-tab]').forEach((btn) => {
      btn.addEventListener('click', () => {
        activeTab = btn.dataset.compTab;
        render();
      });
    });

    rootEl.querySelectorAll('[data-comp-act]').forEach((btn) => {
      btn.addEventListener('click', () => triggerAction(btn.dataset.compAct));
    });

    rootEl.querySelectorAll('[data-copy-text]').forEach((btn) => {
      btn.addEventListener('click', () => copyText(btn.dataset.copyText, '已复制回复草稿'));
    });

    rootEl.querySelectorAll('[data-bili-reply]').forEach((btn) => {
      btn.addEventListener('click', () => triggerAction('bili_reply_inbox', { item_id: btn.dataset.biliReply }));
    });

    rootEl.querySelectorAll('[data-bili-comment]').forEach((btn) => {
      btn.addEventListener('click', () => triggerAction('bili_comment_video', { bvid: btn.dataset.biliComment }));
    });

    rootEl.querySelector('#comp-cfg-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (saving) return;
      const form = e.currentTarget;
      const fd = new FormData(form);
      const patch = {
        morning_enabled: Boolean(form.querySelector('[name="morning_enabled"]')?.checked),
        morning_time: String(fd.get('morning_time') || '08:30'),
        night_enabled: Boolean(form.querySelector('[name="night_enabled"]')?.checked),
        night_time: String(fd.get('night_time') || '23:30'),
        diary_enabled: Boolean(form.querySelector('[name="diary_enabled"]')?.checked),
        diary_time: String(fd.get('diary_time') || '22:30'),
        diary_push_dm: Boolean(form.querySelector('[name="diary_push_dm"]')?.checked),
        closure_enabled: Boolean(form.querySelector('[name="closure_enabled"]')?.checked),
        slang_enabled: Boolean(form.querySelector('[name="slang_enabled"]')?.checked),
        owner_share_enabled: Boolean(form.querySelector('[name="owner_share_enabled"]')?.checked),
        owner_share_daily_max: Number(fd.get('owner_share_daily_max') ?? 1),
        owner_share_min_gap_hours: Number(fd.get('owner_share_min_gap_hours') || 8),
        quiet_start: String(fd.get('quiet_start') || '00:30'),
        quiet_end: String(fd.get('quiet_end') || '08:00'),
      };
      saving = true;
      render();
      try {
        await apiPut('/api/companion/config', patch);
        showToast('陪伴与问候配置已保存并热生效', 'success');
        saving = false;
        await loadData({ silent: true });
      } catch (err) {
        saving = false;
        showToast(`保存失败：${err.message}`, 'error');
        render();
      }
    });

    rootEl.querySelector('#bili-cfg-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (saving) return;
      const form = e.currentTarget;
      const fd = new FormData(form);
      const patch = {
        bili_auto_browse: Boolean(form.querySelector('[name="bili_auto_browse"]')?.checked),
        bili_browse_interval_hours: Number(fd.get('bili_browse_interval_hours') || 4),
        bili_auto_share_groups: Boolean(form.querySelector('[name="bili_auto_share_groups"]')?.checked),
        bili_share_times: String(fd.get('bili_share_times') || '12:30,18:30,21:30'),
        bili_share_min_score: Number(fd.get('bili_share_min_score') || 14),
        bili_sync_dynamics_to_groups: Boolean(form.querySelector('[name="bili_sync_dynamics_to_groups"]')?.checked),
        bili_check_replies: Boolean(form.querySelector('[name="bili_check_replies"]')?.checked),
        bili_auto_reply_inbox: Boolean(form.querySelector('[name="bili_auto_reply_inbox"]')?.checked),
        bili_auto_comment_videos: Boolean(form.querySelector('[name="bili_auto_comment_videos"]')?.checked),
        bili_comment_daily_max: Number(fd.get('bili_comment_daily_max') || 3),
        bili_comment_cooldown_mins: Number(fd.get('bili_comment_cooldown_mins') || 60),
        bili_comment_min_score: Number(fd.get('bili_comment_min_score') || 16),
        bili_comment_notify_dm: Boolean(form.querySelector('[name="bili_comment_notify_dm"]')?.checked),
      };
      saving = true;
      render();
      try {
        await apiPut('/api/companion/config', patch);
        showToast('B 站配置已保存并热生效', 'success');
        saving = false;
        await loadData({ silent: true });
      } catch (err) {
        saving = false;
        showToast(`保存失败：${err.message}`, 'error');
        render();
      }
    });

    rootEl.querySelector('#slang-add-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const form = e.currentTarget;
      const fd = new FormData(form);
      try {
        await apiPost('/api/companion/slang', {
          term: String(fd.get('term') || '').trim(),
          meaning: String(fd.get('meaning') || '').trim(),
        });
        showToast('已添加群聊黑话词条', 'success');
        await loadData({ silent: true });
      } catch (err) {
        showToast(`添加失败：${err.message}`, 'error');
      }
    });

    rootEl.querySelectorAll('[data-slang-del]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        try {
          await apiDelete(`/api/companion/slang/${encodeURIComponent(btn.dataset.slangDel)}`);
          showToast('已删除词条', 'success');
          await loadData({ silent: true });
        } catch (err) {
          showToast(`删除失败：${err.message}`, 'error');
        }
      });
    });
  }

  renderHeaderActions();
  await loadData();

  return {
    cleanup() {
      destroyed = true;
    },
    async refresh() {
      await loadData();
    },
  };
}
