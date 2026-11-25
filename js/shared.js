// Shared JavaScript for PDF Suite Pro v3.4 (100% Offline Ready)

window.currentFiles = {};
const _objectUrlsByTool = {};

// === Navegação Lateral Unificada ===
const SUITE_NAV_ITEMS = [
  { id: 'index.html', icon: '🏠', label: 'Início', rootPath: 'index.html', toolPath: '../index.html' },
  { id: 'compress.html', icon: '🗜️', label: 'Comprimir PDF', rootPath: 'tools/compress.html', toolPath: 'compress.html' },
  { id: 'zip.html', icon: '📦', label: 'ZIP Pastas & PDFs', rootPath: 'tools/zip.html', toolPath: 'zip.html' },
  { id: 'edit.html', icon: '✏️', label: 'Editar PDF', rootPath: 'tools/edit.html', toolPath: 'edit.html' },
  { id: 'organize.html', icon: '📑', label: 'Organizar Páginas', rootPath: 'tools/organize.html', toolPath: 'organize.html' },
  { id: 'split.html', icon: '✂️', label: 'Dividir PDF', rootPath: 'tools/split.html', toolPath: 'split.html' },
  { id: 'merge.html', icon: '📄', label: 'Juntar PDFs', rootPath: 'tools/merge.html', toolPath: 'merge.html' },
  { id: 'sign.html', icon: '✍️', label: 'Assinar / Carimbar', rootPath: 'tools/sign.html', toolPath: 'sign.html' },
  { id: 'extract_images.html', icon: '🖼️', label: 'Extrair Imagens', rootPath: 'tools/extract_images.html', toolPath: 'extract_images.html' },
  { id: 'converters.html', icon: '🔄', label: 'Conversores', rootPath: 'tools/converters.html', toolPath: 'converters.html' },
  { id: 'other.html', icon: '🛡️', label: 'Segurança & Marca D\'Água', rootPath: 'tools/other.html', toolPath: 'other.html' }
];

function renderUnifiedSidebar() {
  const nav = document.querySelector('#sidebar .sidebar-nav');
  if (!nav) return;

  const path = window.location.pathname.replace(/\\/g, '/');
  const isInTools = path.includes('/tools/');
  let currentFile = path.split('/').pop() || 'index.html';
  if (currentFile === '') currentFile = 'index.html';

  nav.textContent = '';
  SUITE_NAV_ITEMS.forEach(item => {
    const a = document.createElement('a');
    a.href = isInTools ? item.toolPath : item.rootPath;
    a.className = 'nav-item' + (currentFile === item.id ? ' active' : '');
    a.title = item.label;

    const iconSpan = document.createElement('span');
    iconSpan.className = 'icon';
    iconSpan.textContent = item.icon;

    const labelDiv = document.createElement('div');
    labelDiv.className = 'label';
    labelDiv.textContent = item.label;

    a.appendChild(iconSpan);
    a.appendChild(labelDiv);
    nav.appendChild(a);
  });

  // Rodapé de status do servidor na sidebar
  const sidebar = document.getElementById('sidebar');
  if (sidebar && !document.getElementById('sidebarServerBadge')) {
    const footer = document.createElement('div');
    footer.id = 'sidebarServerBadge';
    footer.className = 'sidebar-server-footer';
    footer.innerHTML = '<span class="dot"></span><span class="txt">Verificando motor...</span>';
    sidebar.appendChild(footer);

    PdfBridge.checkServer().then(info => {
      const dot = footer.querySelector('.dot');
      const txt = footer.querySelector('.txt');
      if (info && info.status === 'online') {
        footer.classList.add('online');
        dot.style.background = '#34d399';
        txt.textContent = `Motor Python Online (v${info.version || '3.4'})`;
      } else {
        footer.classList.add('offline');
        dot.style.background = '#fbbf24';
        txt.textContent = 'Modo Navegador Offline';
      }
    });
  }
}

// Impede que o navegador abra um PDF acidentalmente ao arrastar fora da dropzone
function preventWindowFileDrop() {
  window.addEventListener('dragover', e => e.preventDefault(), false);
  window.addEventListener('drop', e => e.preventDefault(), false);
}

document.addEventListener('DOMContentLoaded', () => {
  renderUnifiedSidebar();
  preventWindowFileDrop();
  try {
    if (localStorage.getItem('pdfSuiteSidebarCollapsed') === '1') {
      const container = document.querySelector('.container');
      const sidebar = document.getElementById('sidebar');
      if (container && sidebar) {
        container.classList.add('collapsed');
        sidebar.classList.add('collapsed');
      }
    }
  } catch { /* ignore storage errors */ }
});

// === Utilitários de UI ===

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function toggleSidebar() {
  const container = document.querySelector('.container');
  const sidebar = document.getElementById('sidebar');
  if (container && sidebar) {
    const collapsed = container.classList.toggle('collapsed');
    sidebar.classList.toggle('collapsed', collapsed);
    try {
      localStorage.setItem('pdfSuiteSidebarCollapsed', collapsed ? '1' : '0');
    } catch { /* ignore storage errors */ }
  }
}

function formatFileSize(bytes) {
  if (!bytes || bytes <= 0) return '0 Bytes';
  const k = 1024;
  const sizes = ['Bytes', 'KB', 'MB', 'GB'];
  const i = Math.min(sizes.length - 1, Math.floor(Math.log(bytes) / Math.log(k)));
  return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
}

function showToast(message, type = 'info', durationMs = 4200) {
  let container = document.getElementById('suiteToastContainer');
  if (!container) {
    container = document.createElement('div');
    container.id = 'suiteToastContainer';
    container.className = 'suite-toast-container';
    document.body.appendChild(container);
  }

  const icons = { success: '✅', error: '⚠️', warning: '💡', info: 'ℹ️' };
  const toast = document.createElement('div');
  toast.className = `suite-toast suite-toast-${type}`;

  const iconEl = document.createElement('span');
  iconEl.textContent = icons[type] || 'ℹ️';

  const msgEl = document.createElement('span');
  msgEl.style.flex = '1';
  msgEl.textContent = String(message);

  const closeBtn = document.createElement('button');
  closeBtn.className = 'suite-toast-close';
  closeBtn.textContent = '×';
  closeBtn.onclick = () => toast.remove();

  toast.appendChild(iconEl);
  toast.appendChild(msgEl);
  toast.appendChild(closeBtn);
  container.appendChild(toast);

  if (durationMs > 0) {
    setTimeout(() => {
      toast.style.opacity = '0';
      toast.style.transform = 'translateY(10px)';
      setTimeout(() => toast.remove(), 250);
    }, durationMs);
  }
}

function showErrorMessage(toolId, message) {
  const errorContainer = document.getElementById(`${toolId}Error`) || createErrorContainer(toolId);
  errorContainer.textContent = '';

  const box = document.createElement('div');
  box.style.cssText = 'background: #fef2f2; color: #991b1b; border: 1px solid #fecaca; padding: 12px 16px; border-radius: 10px; margin: 12px 0; font-size: 14px;';

  const strong = document.createElement('strong');
  strong.textContent = '⚠️ Atenção: ';
  box.appendChild(strong);
  box.appendChild(document.createTextNode(String(message)));

  errorContainer.appendChild(box);
  errorContainer.style.display = 'block';
}

function clearErrorMessage(toolId) {
  const errorContainer = document.getElementById(`${toolId}Error`);
  if (errorContainer) {
    errorContainer.style.display = 'none';
    errorContainer.textContent = '';
  }
}

function createErrorContainer(toolId) {
  const existingContainer = document.getElementById(`${toolId}Error`);
  if (existingContainer) return existingContainer;

  const container = document.createElement('div');
  container.id = `${toolId}Error`;
  container.style.display = 'none';

  const specificCard = document.getElementById(toolId) || document.getElementById('tool-card') || document.querySelector('.card');
  if (specificCard) {
    const toolHeader = specificCard.querySelector('.tool-header');
    if (toolHeader && toolHeader.parentNode) {
      toolHeader.parentNode.insertBefore(container, toolHeader.nextSibling);
      return container;
    }
    specificCard.prepend(container);
    return container;
  }
  document.body.prepend(container);
  return container;
}

function validateFile(file, toolId) {
  const maxSize = ['compress', 'proCompress', 'split', 'merge'].includes(toolId)
    ? 3 * 1024 * 1024 * 1024
    : 300 * 1024 * 1024;

  if (file.size > maxSize) {
    return { isValid: false, message: `Arquivo muito grande. Máximo: ${formatFileSize(maxSize)}` };
  }
  if (file.size === 0) {
    return { isValid: false, message: 'O arquivo selecionado está vazio.' };
  }
  return { isValid: true, message: '' };
}

function showFileInfo(file, containerId) {
  let infoContainer = document.getElementById(`${containerId}Info`);
  if (!infoContainer) {
    infoContainer = document.createElement('div');
    infoContainer.id = `${containerId}Info`;
    infoContainer.className = 'file-info-container';
    infoContainer.style.cssText = 'margin: 12px 0; padding: 12px 16px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; font-size: 13px; color: #475569; display: flex; flex-wrap: wrap; gap: 16px;';

    const specificSection = document.getElementById(containerId) || document.querySelector('.card');
    const controls = specificSection ? specificSection.querySelector('.controls') : document.querySelector('.controls');
    if (controls && controls.parentNode) {
      controls.parentNode.insertBefore(infoContainer, controls);
    }
  }

  const sizeFormatted = formatFileSize(file.size);
  const lastModified = new Date(file.lastModified).toLocaleString('pt-BR');

  infoContainer.innerHTML = `
    <div><strong>📄 Arquivo:</strong> ${escapeHtml(file.name)}</div>
    <div><strong>📏 Tamanho:</strong> ${escapeHtml(sizeFormatted)}</div>
    <div><strong>📅 Modificado:</strong> ${escapeHtml(lastModified)}</div>
  `;
}

// === Drag & Drop Universal ===
function bindDropzone(dropzoneEl, inputEl, onFilesCallback) {
  if (!dropzoneEl || !inputEl) return;

  dropzoneEl.addEventListener('click', (e) => {
    if (e.target.tagName === 'INPUT') return;
    inputEl.click();
  });

  inputEl.addEventListener('change', (e) => {
    if (e.target.files && e.target.files.length > 0) {
      onFilesCallback(Array.from(e.target.files));
    }
  });

  ['dragenter', 'dragover'].forEach(evt => {
    dropzoneEl.addEventListener(evt, (e) => {
      e.preventDefault();
      e.stopPropagation();
      dropzoneEl.classList.add('dragover');
    });
  });

  ['dragleave', 'drop'].forEach(evt => {
    dropzoneEl.addEventListener(evt, (e) => {
      e.preventDefault();
      e.stopPropagation();
      dropzoneEl.classList.remove('dragover');
    });
  });

  dropzoneEl.addEventListener('drop', (e) => {
    const dt = e.dataTransfer;
    if (dt && dt.files && dt.files.length > 0) {
      onFilesCallback(Array.from(dt.files));
    }
  });
}

function setupDragAndDrop(input) {
  if (!input || !input.parentElement) return;
  const container = input.parentElement;
  container.style.position = 'relative';

  ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(eventName => {
    container.addEventListener(eventName, (e) => {
      e.preventDefault();
      e.stopPropagation();
    }, false);
  });

  ['dragenter', 'dragover'].forEach(eventName => {
    container.addEventListener(eventName, () => {
      container.style.backgroundColor = 'rgba(59, 130, 246, 0.08)';
      container.style.borderColor = '#1e40af';
    }, false);
  });

  ['dragleave', 'drop'].forEach(eventName => {
    container.addEventListener(eventName, () => {
      container.style.backgroundColor = '';
      container.style.borderColor = '';
    }, false);
  });

  container.addEventListener('drop', (e) => {
    const dt = e.dataTransfer;
    if (dt && dt.files && dt.files.length > 0) {
      input.files = dt.files;
      input.dispatchEvent(new Event('change', { bubbles: true }));
    }
  }, false);
}

// === Helpers de Progresso e Download ===
function updateProgress(toolId, percent, text) {
  const bar = document.getElementById(`${toolId}ProgressBar`);
  const status = document.getElementById(`${toolId}Status`);
  const wrap = document.getElementById(`${toolId}Progress`);

  if (wrap) wrap.style.display = 'block';
  if (bar) bar.style.width = `${Math.max(0, Math.min(100, percent))}%`;
  if (status && text !== undefined) status.textContent = text;
}

function startProcessing(toolId, text) {
  clearErrorMessage(toolId);
  const btn = document.getElementById(`${toolId}Btn`);
  if (btn) btn.disabled = true;
  const dlContainer = document.getElementById(`${toolId}Download`);
  if (dlContainer) dlContainer.textContent = '';
  updateProgress(toolId, 5, text);
}

function finishProcessing(toolId, blob, fileName, customSuccessMsg) {
  const btn = document.getElementById(`${toolId}Btn`);
  if (btn) btn.disabled = false;

  if (!blob && customSuccessMsg && customSuccessMsg.toLowerCase().startsWith('erro')) {
    const wrap = document.getElementById(`${toolId}Progress`);
    if (wrap) wrap.style.display = 'none';
    showErrorMessage(toolId, customSuccessMsg.replace(/^erro:\s*/i, ''));
    showToast(customSuccessMsg, 'error');
    return;
  }

  updateProgress(toolId, 100, customSuccessMsg || 'Concluído com sucesso!');

  if (blob && fileName) {
    if (_objectUrlsByTool[toolId]) {
      URL.revokeObjectURL(_objectUrlsByTool[toolId]);
    }
    const url = URL.createObjectURL(blob);
    _objectUrlsByTool[toolId] = url;

    const dlContainer = document.getElementById(`${toolId}Download`);
    if (dlContainer) {
      dlContainer.textContent = '';
      const link = document.createElement('a');
      link.href = url;
      link.download = fileName;
      link.className = 'download-link';
      link.textContent = `📥 Baixar ${fileName}`;
      dlContainer.appendChild(link);
    }
  }
}

// === Gerador ZIP 100% Offline no Navegador (Sem CDN / Sem JSZip) ===
const _CRC32_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let k = 0; k < 8; k++) {
      c = (c & 1) ? (0xEDB88320 ^ (c >>> 1)) : (c >>> 1);
    }
    table[i] = c >>> 0;
  }
  return table;
})();

function crc32Bytes(u8) {
  let crc = 0xFFFFFFFF;
  for (let i = 0; i < u8.length; i++) {
    crc = _CRC32_TABLE[(crc ^ u8[i]) & 0xFF] ^ (crc >>> 8);
  }
  return (crc ^ 0xFFFFFFFF) >>> 0;
}

function createZipBlob(entries) {
  // entries: [{ name: string, data: Uint8Array }]
  const encoder = new TextEncoder();
  const localParts = [];
  const centralParts = [];
  let offset = 0;

  for (const entry of entries) {
    const nameBytes = encoder.encode(entry.name);
    const data = entry.data instanceof Uint8Array ? entry.data : new Uint8Array(entry.data);
    const crc = crc32Bytes(data);

    // Local file header (30 bytes + name)
    const localHeader = new Uint8Array(30 + nameBytes.length);
    const lv = new DataView(localHeader.buffer);
    lv.setUint32(0, 0x04034b50, true);
    lv.setUint16(4, 20, true);
    lv.setUint16(6, 0x0800, true); // UTF-8 flag
    lv.setUint16(8, 0, true);      // STORE (no extra compression needed for PDFs/JPGs)
    lv.setUint16(10, 0, true);
    lv.setUint16(12, 0x21, true);
    lv.setUint32(14, crc, true);
    lv.setUint32(18, data.length, true);
    lv.setUint32(22, data.length, true);
    lv.setUint16(26, nameBytes.length, true);
    lv.setUint16(28, 0, true);
    localHeader.set(nameBytes, 30);

    // Central directory header (46 bytes + name)
    const centralHeader = new Uint8Array(46 + nameBytes.length);
    const cv = new DataView(centralHeader.buffer);
    cv.setUint32(0, 0x02014b50, true);
    cv.setUint16(4, 20, true);
    cv.setUint16(6, 20, true);
    cv.setUint16(8, 0x0800, true);
    cv.setUint16(10, 0, true);
    cv.setUint16(12, 0, true);
    cv.setUint16(14, 0x21, true);
    cv.setUint32(16, crc, true);
    cv.setUint32(20, data.length, true);
    cv.setUint32(24, data.length, true);
    cv.setUint16(28, nameBytes.length, true);
    cv.setUint16(30, 0, true);
    cv.setUint16(32, 0, true);
    cv.setUint16(34, 0, true);
    cv.setUint16(36, 0, true);
    cv.setUint32(38, 0, true);
    cv.setUint32(42, offset, true);
    centralHeader.set(nameBytes, 46);

    localParts.push(localHeader, data);
    centralParts.push(centralHeader);
    offset += localHeader.length + data.length;
  }

  let centralSize = 0;
  for (const c of centralParts) centralSize += c.length;

  const eocd = new Uint8Array(22);
  const ev = new DataView(eocd.buffer);
  ev.setUint32(0, 0x06054b50, true);
  ev.setUint16(4, 0, true);
  ev.setUint16(6, 0, true);
  ev.setUint16(8, entries.length, true);
  ev.setUint16(10, entries.length, true);
  ev.setUint32(12, centralSize, true);
  ev.setUint32(16, offset, true);
  ev.setUint16(20, 0, true);

  return new Blob([...localParts, ...centralParts, eocd], { type: 'application/zip' });
}

// Gerador ZIP com compressão DEFLATE real no navegador (usando CompressionStream nativo — zero dependências)
async function deflateRawBytesBrowser(u8) {
  if (typeof CompressionStream === 'undefined') return null;
  try {
    const cs = new CompressionStream('deflate-raw');
    const writer = cs.writable.getWriter();
    writer.write(u8);
    writer.close();
    const res = new Response(cs.readable);
    const buf = await res.arrayBuffer();
    return new Uint8Array(buf);
  } catch {
    return null;
  }
}

async function createCompressedZipBlob(entries, useDeflate = true, onProgress = null) {
  // entries: [{ name: string, data: Uint8Array }]
  const encoder = new TextEncoder();
  const localParts = [];
  const centralParts = [];
  let offset = 0;

  for (let i = 0; i < entries.length; i++) {
    const entry = entries[i];
    if (onProgress) onProgress(Math.round(((i + 1) / entries.length) * 95), entry.name);

    const nameBytes = encoder.encode(entry.name);
    const rawData = entry.data instanceof Uint8Array ? entry.data : new Uint8Array(entry.data);
    const crc = crc32Bytes(rawData);

    let method = 0; // STORE
    let payload = rawData;

    if (useDeflate && rawData.length > 64) {
      const deflated = await deflateRawBytesBrowser(rawData);
      if (deflated && deflated.length < rawData.length) {
        method = 8; // DEFLATE
        payload = deflated;
      }
    }

    const localHeader = new Uint8Array(30 + nameBytes.length);
    const lv = new DataView(localHeader.buffer);
    lv.setUint32(0, 0x04034b50, true);
    lv.setUint16(4, 20, true);
    lv.setUint16(6, 0x0800, true);
    lv.setUint16(8, method, true);
    lv.setUint16(10, 0, true);
    lv.setUint16(12, 0x21, true);
    lv.setUint32(14, crc, true);
    lv.setUint32(18, payload.length, true);
    lv.setUint32(22, rawData.length, true);
    lv.setUint16(26, nameBytes.length, true);
    lv.setUint16(28, 0, true);
    localHeader.set(nameBytes, 30);

    const centralHeader = new Uint8Array(46 + nameBytes.length);
    const cv = new DataView(centralHeader.buffer);
    cv.setUint32(0, 0x02014b50, true);
    cv.setUint16(4, 20, true);
    cv.setUint16(6, 20, true);
    cv.setUint16(8, 0x0800, true);
    cv.setUint16(10, method, true);
    cv.setUint16(12, 0, true);
    cv.setUint16(14, 0x21, true);
    cv.setUint32(16, crc, true);
    cv.setUint32(20, payload.length, true);
    cv.setUint32(24, rawData.length, true);
    cv.setUint16(28, nameBytes.length, true);
    cv.setUint16(30, 0, true);
    cv.setUint16(32, 0, true);
    cv.setUint16(34, 0, true);
    cv.setUint16(36, 0, true);
    cv.setUint32(38, 0, true);
    cv.setUint32(42, offset, true);
    centralHeader.set(nameBytes, 46);

    localParts.push(localHeader, payload);
    centralParts.push(centralHeader);
    offset += localHeader.length + payload.length;
  }

  let centralSize = 0;
  for (const c of centralParts) centralSize += c.length;

  const eocd = new Uint8Array(22);
  const ev = new DataView(eocd.buffer);
  ev.setUint32(0, 0x06054b50, true);
  ev.setUint16(4, 0, true);
  ev.setUint16(6, 0, true);
  ev.setUint16(8, entries.length, true);
  ev.setUint16(10, entries.length, true);
  ev.setUint32(12, centralSize, true);
  ev.setUint32(16, offset, true);
  ev.setUint16(20, 0, true);

  return new Blob([...localParts, ...centralParts, eocd], { type: 'application/zip' });
}

// === Cliente Unificado de Comunicação com o Servidor Python ===
class PdfBridge {
  static getBaseUrl() {
    if (window.location.protocol.startsWith('http') && window.location.port === '5001') {
      return '';
    }
    return 'http://127.0.0.1:5001';
  }

  static downloadUrl(taskId, query = '') {
    return `${PdfBridge.getBaseUrl()}/download/${encodeURIComponent(taskId)}${query}`;
  }

  static async checkServer() {
    const baseUrl = PdfBridge.getBaseUrl();
    try {
      const controller = new AbortController();
      const t = setTimeout(() => controller.abort(), 2500);
      const res = await fetch(`${baseUrl}/status`, { method: 'GET', signal: controller.signal });
      clearTimeout(t);
      if (!res.ok) return null;
      return await res.json();
    } catch {
      return null;
    }
  }

  static async runTask(endpoint, formData, options = {}) {
    const { onProgress = null, pollMs = 600 } = options;
    const baseUrl = PdfBridge.getBaseUrl();

    let res;
    try {
      res = await fetch(`${baseUrl}${endpoint}`, {
        method: 'POST',
        body: formData
      });
    } catch {
      throw new Error('Servidor Python local offline. Execute iniciar_suite.bat para usar este recurso.');
    }

    let payload = {};
    try {
      payload = await res.json();
    } catch {
      payload = {};
    }

    if (!res.ok) {
      throw new Error(payload.error || `Erro no servidor (${res.status})`);
    }

    const taskId = payload.task_id;
    if (!taskId) {
      throw new Error('Resposta inválida do servidor (task_id ausente).');
    }

    let transientErrors = 0;
    while (true) {
      await new Promise(r => setTimeout(r, pollMs));
      try {
        const progRes = await fetch(`${baseUrl}/progress/${encodeURIComponent(taskId)}`);
        if (!progRes.ok) {
          const errJson = await progRes.json().catch(() => ({}));
          throw new Error(errJson.error || `Falha ao consultar progresso (${progRes.status})`);
        }
        const progData = await progRes.json();
        transientErrors = 0;

        if (progData.status === 'completed') {
          if (onProgress) onProgress(100, progData.detail || 'Concluído!', progData);
          return {
            taskId,
            data: progData,
            downloadUrl: PdfBridge.downloadUrl(taskId)
          };
        }

        if (progData.status === 'error') {
          throw new Error(progData.error_msg || 'Ocorreu um erro durante o processamento.');
        }

        if (onProgress) {
          onProgress(progData.progress || 15, progData.detail || 'Processando...', progData);
        }
      } catch (err) {
        // Se for erro definitivo de negócio, propaga imediatamente
        if (err.message && !err.message.includes('Failed to fetch') && !err.message.includes('NetworkError')) {
          throw err;
        }
        transientErrors++;
        if (transientErrors >= 4) {
          throw new Error('Conexão perdida com o servidor local durante o processamento.');
        }
      }
    }
  }
}
