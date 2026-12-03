import {
  apiDelete,
  apiGet,
  apiPost,
  apiPut,
  confirmModal,
  copyText,
  createIcon,
  escapeHtml,
  showToast,
} from '../api.js';

const MAX_UPLOAD_BYTES = 5 * 1024 * 1024;
const ALLOWED_MIME = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp']);

function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n <= 0) return '--';
  if (n < 1024) return `${n}B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)}KB`;
  return `${(n / (1024 * 1024)).toFixed(1)}MB`;
}

function guessNameFromFilename(fname) {
  const base = String(fname || '')
    .replace(/^.*[\\/]/, '')
    .replace(/\.[^.]+$/, '')
    .replace(/^\d+[_-\s]+/, '')
    .replace(/[_-]+/g, ' ')
    .trim();
  return base.slice(0, 24);
}

function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(new Error('读取图片文件失败'));
    reader.readAsDataURL(file);
  });
}

export async function mount(container, ctx) {
  let disposed = false;
  let allItems = [];
  let categories = [];
  let pluginEnabled = true;
  let searchQuery = '';
  let activeCategory = 'all';
  let cacheBust = Date.now();
  let activeModalClose = null;

  ctx.setActions(`
    <button type="button" class="btn btn-secondary btn-sm" id="memes-go-plugin-btn">
      ${createIcon('puzzle', 14)} 插件配置
    </button>
    <button type="button" class="btn btn-primary btn-sm" id="memes-upload-btn">
      ${createIcon('plus', 14)} 上传表情包
    </button>
  `);

  container.innerHTML = `
    <div class="stack">
      <div class="card">
        <div class="card-body meme-toolbar">
          <div class="meme-toolbar-top">
            <div class="meme-search-wrap">
              <span class="meme-search-icon">${createIcon('search', 15)}</span>
              <input type="search" class="input" id="meme-search-input" placeholder="搜索编号、名称、关键词或分类…" autocomplete="off" />
            </div>
            <div class="meme-stats-pills" id="meme-stats-pills"></div>
          </div>
          <div class="meme-cat-bar" id="meme-cat-bar"></div>
        </div>
      </div>

      <div id="meme-grid-slot">
        <div class="meme-grid">
          <div class="loading-skeleton" style="height:240px;"></div>
          <div class="loading-skeleton" style="height:240px;"></div>
          <div class="loading-skeleton" style="height:240px;"></div>
          <div class="loading-skeleton" style="height:240px;"></div>
        </div>
      </div>
    </div>
  `;

  const searchInput = container.querySelector('#meme-search-input');
  const statsSlot = container.querySelector('#meme-stats-pills');
  const catBar = container.querySelector('#meme-cat-bar');
  const gridSlot = container.querySelector('#meme-grid-slot');

  function getFilteredItems() {
    const q = searchQuery.trim().toLowerCase();
    return allItems.filter((it) => {
      if (activeCategory !== 'all' && it.category !== activeCategory) return false;
      if (!q) return true;
      const hay = `${it.id} ${it.name} ${it.category} ${it.keywords || ''} ${it.emoji || ''}`.toLowerCase();
      return hay.includes(q);
    });
  }

  function renderStats() {
    const filtered = getFilteredItems();
    const countLabel =
      filtered.length === allItems.length
        ? `共 ${allItems.length} 张`
        : `显示 ${filtered.length} / ${allItems.length} 张`;
    const pluginBadge = pluginEnabled
      ? `<span class="badge badge-success">${createIcon('check', 12)} 表情包插件已启用</span>`
      : `<button type="button" class="btn btn-secondary btn-sm" id="meme-enable-plugin-btn" style="height:26px;font-size:12px;">
           ${createIcon('alert', 12)} 插件未启用 · 点此开启
         </button>`;

    statsSlot.innerHTML = `
      <span class="badge badge-neutral mono">${escapeHtml(countLabel)}</span>
      ${pluginBadge}
    `;

    statsSlot.querySelector('#meme-enable-plugin-btn')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        await apiPut('/api/plugins/hakimi_memes', { enabled: true });
        pluginEnabled = true;
        showToast('已启用「哈基米专属表情包」插件并同步到聊天沙盒', 'success');
        renderStats();
      } catch (err) {
        showToast(`启用插件失败：${err.message}`, 'error');
        btn.disabled = false;
      }
    });
  }

  function renderCategories() {
    const counts = new Map();
    for (const it of allItems) {
      counts.set(it.category, (counts.get(it.category) || 0) + 1);
    }
    const usedCats = categories.filter((c) => counts.get(c) > 0);
    const chips = [
      `<button type="button" class="meme-cat-chip ${activeCategory === 'all' ? 'is-active' : ''}" data-cat="all">全部 (${allItems.length})</button>`,
      ...usedCats.map(
        (c) =>
          `<button type="button" class="meme-cat-chip ${activeCategory === c ? 'is-active' : ''}" data-cat="${escapeHtml(c)}">${escapeHtml(c)} (${counts.get(c) || 0})</button>`
      ),
    ];
    catBar.innerHTML = chips.join('');
    catBar.querySelectorAll('.meme-cat-chip').forEach((btn) => {
      btn.addEventListener('click', () => {
        activeCategory = btn.getAttribute('data-cat') || 'all';
        renderCategories();
        renderStats();
        renderGrid();
      });
    });
  }

  function renderGrid() {
    const items = getFilteredItems();
    if (!items.length) {
      gridSlot.innerHTML = `
        <div class="card">
          <div class="empty-state">
            <div class="empty-state-icon">${createIcon('image', 22)}</div>
            <div class="empty-state-title">${allItems.length ? '没有匹配的表情包' : '表情包库还是空的'}</div>
            <div class="text-sm text-muted">
              ${allItems.length ? '换个关键词或分类试试，也可以直接上传一张新的。' : '点击右上角「上传表情包」添加第一张专属贴图吧。'}
            </div>
            <div class="row mt-12">
              ${allItems.length ? '<button type="button" class="btn btn-secondary btn-sm" id="meme-clear-filter-btn">清空筛选</button>' : ''}
              <button type="button" class="btn btn-primary btn-sm" id="meme-empty-upload-btn">${createIcon('plus', 14)} 上传表情包</button>
            </div>
          </div>
        </div>
      `;
      gridSlot.querySelector('#meme-clear-filter-btn')?.addEventListener('click', () => {
        searchQuery = '';
        activeCategory = 'all';
        if (searchInput) searchInput.value = '';
        renderCategories();
        renderStats();
        renderGrid();
      });
      gridSlot.querySelector('#meme-empty-upload-btn')?.addEventListener('click', () => openMemeModal(null));
      return;
    }

    const cards = items
      .map((it) => {
        const imgUrl = `${it.url}?v=${it.mtime || cacheBust}`;
        const title = `${it.name}${it.emoji ? ' ' + it.emoji : ''}`;
        const kwText = it.keywords || '未设置关键词';
        return `
          <article class="meme-card" data-meme-id="${escapeHtml(it.id)}">
            <div class="meme-thumb-wrap" data-action="edit" title="点击预览或编辑 #${escapeHtml(it.id)}">
              <span class="meme-id-badge">#${escapeHtml(it.id)}</span>
              <span class="meme-size-badge">${escapeHtml(formatBytes(it.size_bytes))}</span>
              ${
                it.exists
                  ? `<img class="meme-thumb" src="${escapeHtml(imgUrl)}" alt="${escapeHtml(it.name)}" loading="lazy" />`
                  : `<span class="text-sm text-muted">文件缺失</span>`
              }
            </div>
            <div class="meme-card-body">
              <div class="meme-card-title">
                <span class="meme-card-name" title="${escapeHtml(title)}">${escapeHtml(title)}</span>
                <span class="badge badge-neutral" style="font-size:11px;flex-shrink:0;">${escapeHtml(it.category)}</span>
              </div>
              <div class="meme-card-kw" title="${escapeHtml(kwText)}">${escapeHtml(kwText)}</div>
              <div class="meme-card-actions">
                <button type="button" class="btn btn-ghost btn-sm" data-action="copy" title="复制发送指令 [[MEME:${escapeHtml(it.id)}]]">
                  ${createIcon('copy', 13)} 复制
                </button>
                <button type="button" class="btn btn-secondary btn-sm" data-action="edit" title="编辑名称、关键词或替换图片">
                  ${createIcon('edit', 13)} 编辑
                </button>
                <button type="button" class="btn btn-ghost btn-sm" data-action="delete" title="删除该表情包" style="color:var(--danger);flex:0 0 32px;">
                  ${createIcon('trash', 13)}
                </button>
              </div>
            </div>
          </article>
        `;
      })
      .join('');

    gridSlot.innerHTML = `<div class="meme-grid">${cards}</div>`;

    gridSlot.querySelectorAll('.meme-card').forEach((card) => {
      const mid = card.getAttribute('data-meme-id');
      const item = allItems.find((x) => x.id === mid);
      if (!item) return;

      card.querySelectorAll('[data-action="copy"]').forEach((btn) => {
        btn.addEventListener('click', () => copyText(`[[MEME:${item.id}]]`, `已复制 [[MEME:${item.id}]]`));
      });
      card.querySelectorAll('[data-action="edit"]').forEach((el) => {
        el.addEventListener('click', () => openMemeModal(item));
      });
      card.querySelectorAll('[data-action="delete"]').forEach((btn) => {
        btn.addEventListener('click', () => handleDelete(item));
      });
    });
  }

  async function handleDelete(item) {
    const ok = await confirmModal({
      title: `删除表情包 #${item.id}`,
      message: `确定永久删除「${item.name}」（${item.filename}）吗？删除后会自动从 AI 表情目录移除。`,
      confirmText: '确认删除',
      cancelText: '取消',
      danger: true,
    });
    if (!ok || disposed) return;
    try {
      const res = await apiDelete(`/api/memes/${encodeURIComponent(item.id)}`);
      showToast(
        res && res.sandbox_synced === false
          ? `已删除 #${item.id}（沙盒同步失败：${res.sandbox_sync_error || '请手动同步'}）`
          : `已删除表情包 #${item.id}「${item.name}」并更新目录`,
        'success'
      );
      await loadMemes();
    } catch (err) {
      showToast(`删除失败：${err.message}`, 'error');
    }
  }

  function openMemeModal(existing) {
    if (typeof activeModalClose === 'function') activeModalClose();

    const isEdit = Boolean(existing);
    const root = document.getElementById('modal-root') || document.body;
    let selectedDataUrl = '';

    const backdrop = document.createElement('div');
    backdrop.className = 'modal-backdrop';
    backdrop.setAttribute('role', 'dialog');
    backdrop.setAttribute('aria-modal', 'true');

    const catOptionsHtml = categories
      .map((c) => `<option value="${escapeHtml(c)}"></option>`)
      .join('');

    const existingImgUrl = isEdit && existing.exists ? `${existing.url}?v=${existing.mtime || cacheBust}` : '';

    backdrop.innerHTML = `
      <div class="modal-dialog" style="max-width:520px;">
        <div class="modal-header">
          <h3 class="modal-title">${isEdit ? `编辑表情包 #${escapeHtml(existing.id)}` : '上传新表情包'}</h3>
          <button type="button" class="btn btn-ghost btn-icon btn-sm" data-close aria-label="关闭">
            ${createIcon('x', 16)}
          </button>
        </div>
        <form id="meme-modal-form">
          <div class="modal-body stack" style="gap:14px;">
            <div class="meme-dropzone" id="meme-dropzone" tabindex="0">
              <input type="file" id="meme-file-input" accept="image/png,image/jpeg,image/gif,image/webp" style="display:none;" />
              <div id="meme-preview-slot">
                ${
                  existingImgUrl
                    ? `<img class="meme-dropzone-preview" src="${escapeHtml(existingImgUrl)}" alt="${escapeHtml(existing.name)}" />`
                    : `<div style="color:var(--text-muted);display:inline-flex;">${createIcon('image', 32)}</div>`
                }
              </div>
              <div class="text-sm" id="meme-drop-hint">
                ${isEdit ? '点击或拖拽新图片到此处可替换原图（留空则保留原图）' : '点击选择图片，或直接拖拽表情包到此处'}
              </div>
              <div class="text-xs text-muted">支持 PNG / JPG / GIF / WEBP，单个文件上限 5 MB</div>
            </div>

            <div class="meme-form-grid">
              <label class="field">
                <span class="field-label">表情名称 <span style="color:var(--danger);">*</span></span>
                <input type="text" class="input" id="meme-name-input" maxlength="24" required
                  placeholder="例如：傲娇喷气 / 震惊喵"
                  value="${escapeHtml(isEdit ? existing.name : '')}" />
              </label>

              <label class="field">
                <span class="field-label">分类</span>
                <input type="text" class="input" id="meme-cat-input" list="meme-cat-datalist" maxlength="16"
                  placeholder="自定义 / 开心 / 傲娇…"
                  value="${escapeHtml(isEdit ? existing.category : '自定义')}" />
                <datalist id="meme-cat-datalist">${catOptionsHtml}</datalist>
              </label>
            </div>

            <div class="meme-form-grid">
              <label class="field" style="grid-column: 1 / -1;">
                <span class="field-label">触发关键词（方便搜索和描述情绪）</span>
                <input type="text" class="input" id="meme-kw-input" maxlength="120"
                  placeholder="例如：震惊,离谱,呆住,无语"
                  value="${escapeHtml(isEdit ? existing.keywords : '')}" />
              </label>
              <label class="field">
                <span class="field-label">代表 Emoji（可选）</span>
                <input type="text" class="input" id="meme-emoji-input" maxlength="8"
                  placeholder="如 😤 或 😹"
                  value="${escapeHtml(isEdit ? existing.emoji : '')}" />
              </label>
            </div>
          </div>

          <div class="modal-footer">
            <button type="button" class="btn btn-secondary" data-close>取消</button>
            <button type="submit" class="btn btn-primary" id="meme-submit-btn">
              ${createIcon('save', 14)} ${isEdit ? '保存修改' : '确认上传'}
            </button>
          </div>
        </form>
      </div>
    `;

    const close = () => {
      document.removeEventListener('keydown', onKey);
      backdrop.remove();
      if (activeModalClose === close) activeModalClose = null;
    };
    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        close();
      }
    };
    activeModalClose = close;
    document.addEventListener('keydown', onKey);
    backdrop.addEventListener('click', (e) => {
      if (e.target === backdrop) close();
    });
    backdrop.querySelectorAll('[data-close]').forEach((b) => b.addEventListener('click', close));

    const dropzone = backdrop.querySelector('#meme-dropzone');
    const fileInput = backdrop.querySelector('#meme-file-input');
    const previewSlot = backdrop.querySelector('#meme-preview-slot');
    const dropHint = backdrop.querySelector('#meme-drop-hint');
    const nameInput = backdrop.querySelector('#meme-name-input');
    const catInput = backdrop.querySelector('#meme-cat-input');
    const kwInput = backdrop.querySelector('#meme-kw-input');
    const emojiInput = backdrop.querySelector('#meme-emoji-input');
    const submitBtn = backdrop.querySelector('#meme-submit-btn');

    async function handleFile(file) {
      if (!file) return;
      if (file.type && !ALLOWED_MIME.has(file.type.toLowerCase())) {
        showToast('仅支持 PNG / JPG / GIF / WEBP 图片格式', 'warning');
        return;
      }
      if (file.size > MAX_UPLOAD_BYTES) {
        showToast('图片不能超过 5 MB', 'warning');
        return;
      }
      try {
        const dataUrl = await readFileAsDataUrl(file);
        selectedDataUrl = dataUrl;
        previewSlot.innerHTML = `<img class="meme-dropzone-preview" src="${escapeHtml(dataUrl)}" alt="预览" />`;
        dropHint.textContent = `已选择：${file.name} (${formatBytes(file.size)})`;
        if (!nameInput.value.trim()) {
          nameInput.value = guessNameFromFilename(file.name);
        }
      } catch (err) {
        showToast(err.message || '读取图片失败', 'error');
      }
    }

    dropzone.addEventListener('click', () => fileInput.click());
    dropzone.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        fileInput.click();
      }
    });
    fileInput.addEventListener('change', () => {
      if (fileInput.files && fileInput.files[0]) handleFile(fileInput.files[0]);
    });
    dropzone.addEventListener('dragover', (e) => {
      e.preventDefault();
      dropzone.classList.add('is-dragover');
    });
    dropzone.addEventListener('dragleave', () => dropzone.classList.remove('is-dragover'));
    dropzone.addEventListener('drop', (e) => {
      e.preventDefault();
      dropzone.classList.remove('is-dragover');
      const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) handleFile(f);
    });

    backdrop.querySelector('#meme-modal-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const name = nameInput.value.trim();
      if (!name) {
        showToast('请填写表情包名称', 'warning');
        nameInput.focus();
        return;
      }
      if (!isEdit && !selectedDataUrl) {
        showToast('请先选择一张表情包图片', 'warning');
        return;
      }

      const payload = {
        name,
        category: catInput.value.trim() || '自定义',
        keywords: kwInput.value.trim(),
        emoji: emojiInput.value.trim(),
      };
      if (selectedDataUrl) {
        payload.image_base64 = selectedDataUrl;
      }

      submitBtn.disabled = true;
      try {
        let res;
        if (isEdit) {
          res = await apiPut(`/api/memes/${encodeURIComponent(existing.id)}`, payload);
        } else {
          res = await apiPost('/api/memes', payload);
        }
        close();
        const savedId = (res && res.item && res.item.id) || (isEdit ? existing.id : '');
        showToast(
          isEdit
            ? `已保存表情包 #${savedId} 的修改并同步目录`
            : `已上传表情包 #${savedId}「${name}」并同步到 AI 目录`,
          'success'
        );
        await loadMemes();
      } catch (err) {
        showToast(`${isEdit ? '保存' : '上传'}失败：${err.message}`, 'error');
        submitBtn.disabled = false;
      }
    });

    root.appendChild(backdrop);
    if (isEdit) nameInput.focus();
  }

  async function loadMemes() {
    const data = await apiGet('/api/memes');
    if (disposed) return;
    allItems = Array.isArray(data && data.items) ? data.items : [];
    categories = Array.isArray(data && data.categories) ? data.categories : [];
    pluginEnabled = Boolean(data && data.plugin_enabled);
    cacheBust = Date.now();
    renderCategories();
    renderStats();
    renderGrid();
  }

  ctx.actionsEl?.querySelector('#memes-upload-btn')?.addEventListener('click', () => openMemeModal(null));
  ctx.actionsEl?.querySelector('#memes-go-plugin-btn')?.addEventListener('click', () => {
    ctx.navigate('plugins', { focus: 'hakimi_memes' });
  });

  searchInput?.addEventListener('input', () => {
    searchQuery = searchInput.value || '';
    renderStats();
    renderGrid();
  });

  await loadMemes();

  return {
    refresh: loadMemes,
    cleanup: () => {
      disposed = true;
      if (typeof activeModalClose === 'function') activeModalClose();
    },
  };
}
