const express = require('express');
const http = require('http');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const multer = require('multer');
const WebSocket = require('ws');

const app = express();
const server = http.createServer(app);
const PORT = Number(process.env.PORT || 3000);
const ADMIN_PASSWORD = String(process.env.ADMIN_PASSWORD || '').trim();

if (ADMIN_PASSWORD.length < 20) {
  console.error(`ADMIN_PASSWORD is missing or too short. Received length: ${ADMIN_PASSWORD.length}`);
  process.exit(1);
}

app.disable('x-powered-by');
app.use(express.json({ limit: '20mb' }));

// Persistent storage: set DATA_DIR=/app/data in Gerdoo Cloud.
const configuredDataDir = String(process.env.DATA_DIR || '').trim();
const dataDir = configuredDataDir ? path.resolve(configuredDataDir) : (fs.existsSync('/app/data') ? '/app/data' : path.join(__dirname, 'data'));
const uploadsDir = path.join(dataDir, 'uploads');
const stateFile = path.join(dataDir, 'state.json');
const inventoryDir = path.join(dataDir, 'inventories');
const scanTempDir = path.join(dataDir, 'scan-temp');
fs.mkdirSync(uploadsDir, { recursive: true });
fs.mkdirSync(inventoryDir, { recursive: true });
fs.mkdirSync(scanTempDir, { recursive: true });

const devices = new Map();
const commands = new Map();
const transfers = new Map();
const downloadTickets = new Map();
const phoneSockets = new Map();
const lastPushWakeAt = new Map();
// Keep in-progress scan batches separate from the published device inventory.
// This avoids rewriting the entire state.json and serving huge partial lists per batch.
const scanStaging = new Map();
const wss = new WebSocket.Server({ noServer: true, maxPayload: 1024 * 1024 });

const upload = multer({ dest: uploadsDir, limits: { fileSize: 5 * 1024 * 1024 * 1024 } });
const hash = value => crypto.createHash('sha256').update(String(value)).digest('hex');

function safeEqual(a, b) {
  const x = Buffer.from(hash(a));
  const y = Buffer.from(hash(b));
  return crypto.timingSafeEqual(x, y);
}

// ---------- مدیریت حافظه و ذخیره ----------
let saveTimer = null;
let dirty = false;
let stateLoaded = false;
const stateFileExistedAtStartup = fs.existsSync(stateFile);
let stateLoadFailed = false;

function markDirty() {
  dirty = true;
  if (saveTimer) return;
  saveTimer = setTimeout(() => {
    saveTimer = null;
    if (dirty) {
      dirty = false;
      saveStateNow();
    }
  }, 1500); // حداکثر هر ۱.۵ ثانیه یک‌بار ذخیره
}

function inventoryPath(deviceId) {
  return path.join(inventoryDir, `${hash(deviceId)}.json`);
}
function scanTempPath(commandId) {
  return path.join(scanTempDir, `${hash(commandId)}.jsonl`);
}
function writeInventory(deviceId, files, folders, updatedAt) {
  const target = inventoryPath(deviceId);
  const tmp = `${target}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify({ files, folders, updatedAt }), 'utf8');
  fs.renameSync(tmp, target);
}
function readInventory(device) {
  if (Array.isArray(device.files) || Array.isArray(device.folders)) {
    return { files: device.files || [], folders: device.folders || [], updatedAt: device.filesUpdatedAt || null };
  }
  try {
    const raw = fs.readFileSync(inventoryPath(device.deviceId), 'utf8');
    const value = JSON.parse(raw);
    return {
      files: Array.isArray(value.files) ? value.files : [],
      folders: Array.isArray(value.folders) ? value.folders : [],
      updatedAt: value.updatedAt || device.filesUpdatedAt || null
    };
  } catch (_) {
    return { files: [], folders: [], updatedAt: device.filesUpdatedAt || null };
  }
}
function publishInventory(device, files, folders) {
  const updatedAt = Date.now();
  writeInventory(device.deviceId, files, folders, updatedAt);
  device.filesUpdatedAt = updatedAt;
  delete device.files;
  delete device.folders;
}

function saveStateNow() {
  // Never replace a missing/corrupt previous state with an empty state.
  // A first-time enrollment is allowed to create the initial state.
  if (stateLoadFailed) {
    console.error('[storage] save skipped: existing state could not be parsed; original state file is preserved');
    return;
  }
  if (!stateLoaded && stateFileExistedAtStartup && devices.size === 0) {
    console.warn('[storage] save skipped: existing state was not loaded; refusing to overwrite it');
    return;
  }
  try {
    // فقط داده‌های لازم را نگه می‌داریم
    const state = {
      devices: [...devices.values()].map(({ files, folders, ...device }) => device),
      commands: [...commands.values()].slice(-200),      // حداکثر ۲۰۰ دستور اخیر
      transfers: [...transfers.values()].slice(-300).map(({ savedPath, ...t }) => ({ ...t, savedPath }))
    };
    const tmp = `${stateFile}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(state));
    fs.renameSync(tmp, stateFile);
  } catch (e) {
    console.error('saveState failed:', e.message);
  }
}

function loadState() {
  if (!fs.existsSync(stateFile)) {
    console.error(`[storage] state file not found: ${stateFile}; previous devices cannot be restored from this volume`);
    return;
  }
  try {
    const s = JSON.parse(fs.readFileSync(stateFile, 'utf8'));
    if (!s || typeof s !== 'object' || !Array.isArray(s.devices) ||
        (s.commands !== undefined && !Array.isArray(s.commands)) ||
        (s.transfers !== undefined && !Array.isArray(s.transfers))) {
      throw new Error('state.json has an invalid structure');
    }
    for (const d of s.devices || []) if (d && d.deviceId) {
      if (Array.isArray(d.files) || Array.isArray(d.folders)) {
        writeInventory(d.deviceId, d.files || [], d.folders || [], d.filesUpdatedAt || Date.now());
        delete d.files;
        delete d.folders;
      }
      devices.set(d.deviceId, d);
    }
    for (const c of s.commands || []) if (c && c.id) commands.set(c.id, c);
    for (const t of s.transfers || []) if (t && t.id) transfers.set(t.id, t);
    stateLoaded = true;
    console.log(`Loaded ${devices.size} devices, ${commands.size} commands, ${transfers.size} transfers`);
  } catch (e) {
    stateLoadFailed = true;
    console.error('[storage] Could not load state; original file was left untouched:', e.message);
  }
}
loadState();

// پاک‌سازی دوره‌ای حافظه (هر ۱۰ دقیقه)
setInterval(() => {
  const now = Date.now();
  const maxAge = 24 * 60 * 60 * 1000; // ۲۴ ساعت

  for (const [id, c] of commands) {
    if (c.status !== 'pending' && c.status !== 'delivered' && (now - (c.createdAt || 0)) > maxAge) {
      commands.delete(id);
    }
  }
  for (const [id, t] of transfers) {
    if (t.status === 'complete' || t.status === 'cancelled') {
      if ((now - (t.completedAt || t.cancelledAt || t.createdAt || 0)) > maxAge) {
        transfers.delete(id);
      }
    }
  }
  markDirty();
  console.log(`Memory cleanup: devices=${devices.size}, commands=${commands.size}, transfers=${transfers.size}`);
}, 10 * 60 * 1000);

// Retry commands that were fetched by the phone but never produced a result.
// A five-minute lease avoids quickly duplicating slow scans or large uploads.
setInterval(() => {
  const now = Date.now();
  let changed = false;
  for (const command of commands.values()) {
    if (command.status !== 'delivered') continue;
    if (!command.deliveredAt || now - command.deliveredAt < 5 * 60 * 1000) continue;

    const attempts = Number(command.attempts || 1);
    if (attempts >= (command.type === 'transfer' ? 10 : 3)) {
      command.status = 'failed';
      command.failedAt = now;
      command.error = command.error || 'phone_did_not_complete_command_after_3_attempts';
      const transfer = transfers.get(command.id);
      if (transfer && !['complete', 'cancelled'].includes(transfer.status)) {
        transfer.status = 'failed';
        transfer.error = command.error;
        transfer.failedAt = now;
      }
      changed = true;
      console.error(`[command] failed after retries device=${command.deviceId} command=${command.id} type=${command.type}`);
      continue;
    }

    command.status = 'pending';
    command.deliveredAt = null;
    const transfer = transfers.get(command.id);
    if (transfer && !['complete', 'cancelled'].includes(transfer.status)) {
      transfer.status = 'queued';
      transfer.retryAt = now;
    }
    changed = true;
    console.warn(`[command] retry queued device=${command.deviceId} command=${command.id} attempt=${attempts + 1}`);
    void sendPushyWake(command.deviceId);
  }
  if (changed) markDirty();
}, 30 * 1000);

setInterval(() => {
  const cutoff = Date.now() - 30 * 60 * 1000;
  for (const [id, stage] of scanStaging) {
    if ((stage.startedAt || 0) < cutoff) {
      scanStaging.delete(id);
      try { fs.unlinkSync(stage.tempPath); } catch (_) {}
    }
  }
}, 60 * 1000);

// ---------- middleware ----------
function admin(req, res, next) {
  const token = (req.headers.authorization || '').replace(/^Bearer /, '');
  if (!safeEqual(token, ADMIN_PASSWORD)) return res.status(401).json({ error: 'unauthorized' });
  next();
}

function phone(req, res, next) {
  const token = (req.headers.authorization || '').replace(/^Bearer /, '');
  const tokenHash = hash(token);
  const device = [...devices.values()].find(d => d.tokenHash === tokenHash && d.approved && !d.revoked);
  if (!device) return res.status(401).json({ error: 'device_not_approved_or_revoked' });
  req.device = device;
  next();
}

async function sendPushyWake(deviceId) {
  const device = devices.get(deviceId);
  const apiKey = String(process.env.PUSHY_SECRET_API_KEY || '').trim();
  if (!device || !device.pushyToken || !apiKey) return;
  const now = Date.now();
  if (now - (lastPushWakeAt.get(deviceId) || 0) < 5000) return;
  lastPushWakeAt.set(deviceId, now);
  try {
    const response = await fetch(`https://api.pushy.me/push?api_key=${encodeURIComponent(apiKey)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        to: device.pushyToken,
        data: { action: 'WAKE', deviceId }
      }),
      signal: AbortSignal.timeout(10000)
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok || result.success !== true) {
      console.error(`[pushy] wake failed device=${deviceId} http=${response.status} reason=${result.code || result.error || 'unknown_error'}`);
    } else {
      console.log(`[pushy] wake accepted device=${deviceId}`);
    }
  } catch (e) {
    console.error(`[pushy] wake error device=${deviceId}:`, e.message);
  }
}


// Select Android phones with Pushy tokens. Legacy records without a platform
// are included for backward compatibility; Windows records are never targeted.
function getAndroidWakeTargets() {
  return [...devices.values()].filter(d => {
    const platform = String(d.clientPlatform || '').toLowerCase();
    return d.approved && !d.revoked && !!d.pushyToken && platform !== 'windows';
  });
}

const RECONNECT_WAKE_INTERVAL_MS = 5 * 60 * 1000;
function sendPeriodicReconnectWakes() {
  const approved = [...devices.values()].filter(d => d.approved && !d.revoked);
  const targets = getAndroidWakeTargets();
  const missingTokens = approved.filter(d => String(d.clientPlatform || '').toLowerCase() !== 'windows' && !d.pushyToken);
  console.log(`[reconnect] 5-minute wake: androidTargets=${targets.length}, approvedWithoutPushyToken=${missingTokens.length}`);
  for (const device of targets) void sendPushyWake(device.deviceId);
}

function createCommand(deviceId, type, extra = {}) {
  const id = crypto.randomBytes(12).toString('hex');
  const command = { id, deviceId, type, ...extra, status: 'pending', createdAt: Date.now() };
  commands.set(id, command);
  // Notify through WebSocket when available AND send Pushy as a background wake-up.
  // An open socket in the server does not prove that the Android service is running.
  const socket = phoneSockets.get(deviceId);
  if (socket && socket.readyState === WebSocket.OPEN) {
    try {
      socket.send(JSON.stringify({ type: 'command_available', commandId: id }));
      console.log(`[command] websocket notified device=${deviceId} command=${id}`);
    } catch (e) {
      console.error(`[command] websocket notify failed device=${deviceId}:`, e.message);
    }
  }
  void sendPushyWake(deviceId);
  markDirty();
  return command;
}

// ---------- routes ----------

function cleanPhonePath(value) {
  return String(value ?? '').replace(/\\/g, '/').trim().replace(/\s*\/\s*/g, '/').replace(/\/{2,}/g, '/');
}
function normalizePhoneFile(item) {
  if (!item || typeof item !== 'object') return null;
  const normalized = {};
  for (const [key, value] of Object.entries(item)) normalized[String(key).replace(/\s+/g, '').toLowerCase()] = value;
  const filePath = cleanPhonePath(normalized.path ?? normalized.filepath ?? normalized.uri);
  if (!filePath) return null;
  const name = String(normalized.name ?? path.basename(filePath)).trim() || path.basename(filePath);
  const size = Number(normalized.size ?? 0), modified = Number(normalized.modified ?? normalized.lastmodified ?? 0);
  return { path: filePath, name, size: Number.isFinite(size) ? size : 0, modified: Number.isFinite(modified) ? modified : 0 };
}

app.use(express.static(path.join(__dirname, 'public')));
app.get('/health', (_req, res) => {
  let writable = false;
  try { fs.accessSync(dataDir, fs.constants.W_OK); writable = true; } catch (_) {}
  res.json({ ok: true, storage: { dataDir, uploadsDir, writable }, memory: process.memoryUsage() });
});

app.post('/api/admin/login', (req, res) => {
  try {
    if (!safeEqual(req.body?.password || '', ADMIN_PASSWORD)) return res.status(401).json({ error: 'unauthorized' });
    res.json({ ok: true });
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

app.get('/api/admin/devices', admin, (_req, res) => {
  try {
    // فایل‌ها از endpoint جداگانه /files خوانده می‌شوند؛ آن‌ها را در هر refresh نفرست.
    res.json([...devices.values()].map(({ tokenHash, files, ...device }) => device));
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

app.post('/api/admin/devices/:id/approve', admin, (req, res) => {
  try {
    const device = devices.get(req.params.id);
    if (!device || device.revoked) return res.status(404).json({ error: 'not_found' });
    device.approved = true;
    device.approvedAt = Date.now();
    markDirty();
    res.json({ ok: true });
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

app.post('/api/admin/devices/:id/revoke', admin, (req, res) => {
  try {
    const device = devices.get(req.params.id);
    if (!device) return res.status(404).json({ error: 'not_found' });
    device.revoked = true;
    device.tokenHash = '';
    markDirty();
    res.json({ ok: true });
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

app.post('/api/admin/devices/:id/scan', admin, (req, res) => {
  try {
    const device = devices.get(req.params.id);
    if (!device || !device.approved || device.revoked) {
      return res.status(404).json({ error: 'device_not_available' });
    }
    const rawSectionId = String(req.body?.sectionId || '').trim();
    const requestedId = rawSectionId.length >= 2
      ? rawSectionId[0].toUpperCase() + rawSectionId.slice(1)
      : rawSectionId;
    if (device.clientPlatform === 'windows') {
      const availableSections = Array.isArray(device.scanSections) ? device.scanSections : [];
      let selectedSection = availableSections.find(section => section.id === requestedId);

      // Backward compatibility: older dashboard builds sent only a drive letter
      // or no section id. Resolve that to the first known section on that drive.
      const legacyDrive = requestedId.match(/^([A-Z]):(?:[\\\\/].*)?$/);
      if (!selectedSection && legacyDrive && legacyDrive[1] !== 'C') {
        const requestedPath = requestedId.replace(/\\\\/g, '/').replace(/\/+$/, '').toLowerCase();
        selectedSection = availableSections.find(section => {
          const label = String(section.label || '').replace(/\\\\/g, '/').replace(/\/+$/, '').toLowerCase();
          return requestedPath.length > 2 && label === requestedPath;
        }) || availableSections.find(section => String(section.id || '').startsWith(legacyDrive[1] + ':#'));
      }
      if (!selectedSection && !requestedId && availableSections.length) {
        selectedSection = availableSections[0];
      }
      if (!selectedSection) {
        return res.status(409).json({
          error: availableSections.length ? 'scan_sections_stale' : 'scan_sections_not_synced',
          message: availableSections.length
            ? 'فهرست بخش‌ها قدیمی است؛ برنامه ویندوز را باز کنید و درخواست بررسی را تأیید کنید.'
            : 'فهرست بخش‌ها هنوز از برنامه ویندوز دریافت نشده است؛ برنامه را باز کنید و درخواست بررسی را تأیید کنید.',
          sectionsCount: availableSections.length,
          requestedSectionId: requestedId || null
        });
      }
      const sectionId = selectedSection.id;
      // Release the previous active inventory before scanning another section.
      // Device identity, registration, uploads and transfer history remain untouched.
      writeInventory(device.deviceId, [], [], Date.now());
      device.filesUpdatedAt = Date.now();
      for (const [id, command] of commands) {
        if (command.deviceId === req.params.id && command.type === 'list' &&
            ['pending', 'delivered'].includes(command.status)) {
          command.status = 'cancelled';
          command.cancelledAt = Date.now();
          const stage = scanStaging.get(id);
          if (stage?.tempPath) { try { fs.unlinkSync(stage.tempPath); } catch (_) {} }
          scanStaging.delete(id);
        }
      }
      const command = createCommand(req.params.id, 'list', { sectionId });
      markDirty();
      return res.json({ commandId: command.id, sectionId, reused: false });
    }
    const active = [...commands.values()].find(c =>
      c.deviceId === req.params.id && c.type === 'list' &&
      ['pending', 'delivered'].includes(c.status)
    );
    const command = active || createCommand(req.params.id, 'list');
    res.json({ commandId: command.id, reused: Boolean(active) });
  } catch (e) {
    console.error('scan error:', e.message);
    res.status(500).json({ error: 'server_error' });
  }
});

app.get('/api/admin/commands/:id', admin, (req, res) => {
  const command = commands.get(req.params.id);
  if (!command || command.type !== 'list') return res.status(404).json({ error: 'command_not_found' });
  const device = devices.get(command.deviceId);
  res.json({
    id: command.id,
    type: command.type,
    status: command.status,
    attempts: Number(command.attempts || 0),
    error: command.error || null,
    createdAt: command.createdAt || null,
    deliveredAt: command.deliveredAt || null,
    completedAt: command.completedAt || null,
    failedAt: command.failedAt || null,
    retryAt: command.retryAt || null,
    deviceLastSeen: device?.lastSeen || null
  });
});

app.get('/api/admin/devices/:id/files', admin, (req, res) => {
  try {
    const device = devices.get(req.params.id);
    if (!device) return res.status(404).json({ error: 'not_found' });
    const inventory = readInventory(device);
    const files = inventory.files.map(normalizePhoneFile).filter(Boolean);
    res.json({ files, folders: inventory.folders, updatedAt: inventory.updatedAt });
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

app.post('/api/admin/devices/:id/transfers', admin, (req, res) => {
  try {
    const device = devices.get(req.params.id);
    if (!device || !device.approved || device.revoked) {
      return res.status(404).json({ error: 'device_not_available' });
    }
    const requestedPath = cleanPhonePath(req.body?.path);
    const knownFile = (readInventory(device).files || []).map(normalizePhoneFile).find(file => file && file.path === requestedPath);
    if (!knownFile) return res.status(400).json({ error: 'file_not_in_latest_device_listing' });

    const command = createCommand(req.params.id, 'transfer', { path: knownFile.path });
    transfers.set(command.id, {
      id: command.id,
      deviceId: req.params.id,
      name: path.basename(knownFile.path),
      path: knownFile.path,
      status: 'queued',
      createdAt: command.createdAt,
      studentName: `${device.firstName || ''} ${device.lastName || ''}`.trim()
    });
    markDirty();
    res.json({ transferId: command.id, status: 'queued' });
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

app.post('/api/admin/devices/:id/transfers/batch', admin, (req, res) => {
  try {
    const device = devices.get(req.params.id);
    if (!device) return res.status(404).json({ error: 'device_not_found' });
    const paths = Array.isArray(req.body.paths) ? [...new Set(req.body.paths.map(cleanPhonePath))] : [];
    if (!paths.length || paths.length > 100) return res.status(400).json({ error: 'invalid_batch_size' });
    const created = [];
    for (const requestedPath of paths) {
      const knownFile = (readInventory(device).files || []).map(normalizePhoneFile).find(file => file && file.path === requestedPath);
      if (!knownFile) continue;
      const command = createCommand(req.params.id, 'transfer', { path: knownFile.path });
      transfers.set(command.id, {
        id: command.id, deviceId: req.params.id, path: knownFile.path,
        name: knownFile.name || path.basename(knownFile.path),
        size: Number(knownFile.size || 0), status: 'queued', createdAt: Date.now()
      });
      created.push(command.id);
    }
    if (!created.length) return res.status(400).json({ error: 'no_valid_files' });
    markDirty();
    res.json({ transferIds: created, count: created.length, status: 'queued' });
  } catch (e) {
    console.error('batch transfer error:', e.message);
    res.status(500).json({ error: 'server_error' });
  }
});

app.post('/api/admin/transfers/:id/cancel', admin, (req, res) => {
  try {
    const transfer = transfers.get(req.params.id);
    const command = commands.get(req.params.id);
    if (!transfer || !command || !['queued', 'delivered', 'processing'].includes(transfer.status)) {
      return res.status(409).json({ error: 'transfer_not_cancellable' });
    }
    transfer.status = 'cancelled';
    transfer.cancelledAt = Date.now();
    command.status = 'cancelled';
    markDirty();
    res.json({ ok: true });
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

app.get('/api/admin/transfers', admin, (_req, res) => {
  try {
    res.json([...transfers.values()]);
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

app.post('/api/admin/transfers/:id/download-ticket', admin, (req, res) => {
  try {
    const transfer = transfers.get(req.params.id);
    if (!transfer || transfer.status !== 'complete' || !transfer.savedPath || !fs.existsSync(transfer.savedPath)) {
      return res.status(404).json({ error: 'not_ready' });
    }
    const ticket = crypto.randomBytes(24).toString('hex');
    downloadTickets.set(ticket, { transferId: transfer.id, expiresAt: Date.now() + 60_000 });
    res.json({ ticket });
  } catch (e) {
    res.status(500).json({ error: 'download_ticket_failed' });
  }
});

app.get('/api/admin/transfers/:id/download', (req, res) => {
  try {
    const ticket = String(req.query.ticket || '');
    const ticketData = downloadTickets.get(ticket);
    if (!ticketData || ticketData.transferId !== req.params.id || ticketData.expiresAt < Date.now()) {
      return res.status(401).json({ error: 'invalid_or_expired_download_ticket' });
    }
    downloadTickets.delete(ticket);
    const transfer = transfers.get(req.params.id);
    if (!transfer || transfer.status !== 'complete' || !transfer.savedPath || !fs.existsSync(transfer.savedPath)) {
      return res.status(404).json({ error: 'not_ready' });
    }
    res.download(transfer.savedPath, transfer.name);
  } catch (e) {
    res.status(500).json({ error: 'download_failed' });
  }
});

// Short-lived, one-time ticket for viewing an image inline in the dashboard.
const previewTickets = new Map();
const previewMimeTypes = {
  '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png',
  '.gif': 'image/gif', '.webp': 'image/webp', '.bmp': 'image/bmp'
};

app.post('/api/admin/transfers/:id/preview-ticket', admin, (req, res) => {
  try {
    const transfer = transfers.get(req.params.id);
    if (!transfer || transfer.status !== 'complete' || !transfer.savedPath || !fs.existsSync(transfer.savedPath)) {
      return res.status(404).json({ error: 'not_ready' });
    }
    const ext = path.extname(transfer.name || transfer.savedPath).toLowerCase();
    if (!previewMimeTypes[ext]) return res.status(415).json({ error: 'unsupported_image_type' });
    const ticket = crypto.randomBytes(24).toString('hex');
    previewTickets.set(ticket, { transferId: transfer.id, expiresAt: Date.now() + 60_000 });
    res.json({ ticket });
  } catch (e) {
    res.status(500).json({ error: 'preview_ticket_failed' });
  }
});

app.get('/api/admin/transfers/:id/preview', (req, res) => {
  try {
    const ticket = String(req.query.ticket || '');
    const ticketData = previewTickets.get(ticket);
    if (!ticketData || ticketData.transferId !== req.params.id || ticketData.expiresAt < Date.now()) {
      return res.status(401).json({ error: 'invalid_or_expired_preview_ticket' });
    }
    previewTickets.delete(ticket);
    const transfer = transfers.get(req.params.id);
    if (!transfer || transfer.status !== 'complete' || !transfer.savedPath || !fs.existsSync(transfer.savedPath)) {
      return res.status(404).json({ error: 'not_ready' });
    }
    const ext = path.extname(transfer.name || transfer.savedPath).toLowerCase();
    const mime = previewMimeTypes[ext];
    if (!mime) return res.status(415).json({ error: 'unsupported_image_type' });
    res.setHeader('Content-Type', mime);
    res.setHeader('Content-Disposition', 'inline; filename="preview' + ext + '"');
    res.setHeader('X-Content-Type-Options', 'nosniff');
    res.sendFile(path.resolve(transfer.savedPath));
  } catch (e) {
    res.status(500).json({ error: 'preview_failed' });
  }
});

// ثبت‌نام دستگاه
app.post('/api/phone/enroll', (req, res) => {
  try {
    const { deviceId, firstName, lastName, major } = req.body || {};
    if (![deviceId, firstName, lastName, major].every(v => typeof v === 'string' && v.trim().length > 0 && v.length < 160)) {
      return res.status(400).json({ error: 'invalid_profile' });
    }
    if (devices.has(deviceId)) return res.status(409).json({ error: 'device_already_registered' });

    const token = crypto.randomBytes(32).toString('hex');
    const safeFolder = `${firstName.trim()}_${lastName.trim()}_${deviceId}`
      .replace(/[^a-zA-Z0-9._\-\u0600-\u06FF]/g, '_')
      .slice(0, 120);
    const userDir = path.join(uploadsDir, safeFolder);
    fs.mkdirSync(userDir, { recursive: true });

    devices.set(deviceId, {
      deviceId,
      firstName: firstName.trim(),
      lastName: lastName.trim(),
      major: major.trim(),
      tokenHash: hash(token),
      approved: true,
      revoked: false,
      pairedAt: Date.now(),
      lastSeen: Date.now(),
      files: [],
      folders: [],
      uploadFolder: safeFolder
    });
    markDirty();
    res.json({ deviceId, token, approvalRequired: false });
  } catch (e) {
    console.error('enroll error:', e.message);
    res.status(500).json({ error: 'server_error' });
  }
});

app.post('/api/phone/pushy-token', phone, (req, res) => {
  const pushyToken = String(req.body?.pushyToken || '').trim();
  if (!/^[a-zA-Z0-9_-]{16,256}$/.test(pushyToken)) {
    return res.status(400).json({ error: 'invalid_pushy_token' });
  }
  req.device.pushyToken = pushyToken;
  // A device that successfully registers a Pushy token is an Android client.
  // Windows section registration uses a separate endpoint and marks Windows explicitly.
  req.device.clientPlatform = 'android';
  req.device.pushyTokenUpdatedAt = Date.now();
  markDirty();
  console.log(`[pushy] Android token registered device=${req.device.deviceId}`);
  res.json({ ok: true, platform: 'android' });
});

app.post('/api/phone/sections', phone, (req, res) => {
  try {
    const incoming = Array.isArray(req.body?.sections) ? req.body.sections : [];
    const uniqueSections = new Map();
    for (const item of incoming.slice(0, 5000)) {
      const rawId = String(item?.id || '').trim();
      const id = rawId.length >= 2 ? rawId[0].toUpperCase() + rawId.slice(1) : rawId;
      const label = String(item?.label || id).trim().slice(0, 180);
      if (!/^[A-Z]:#[a-f0-9]{24}$/.test(id) || id.startsWith('C:')) continue;
      uniqueSections.set(id, {
        id, label,
        freeBytes: Math.max(0, Number(item?.freeBytes) || 0),
        totalBytes: Math.max(0, Number(item?.totalBytes) || 0)
      });
    }
    req.device.scanSections = [...uniqueSections.values()];
    req.device.clientPlatform = 'windows';
    req.device.sectionsUpdatedAt = Date.now();
    markDirty();
    res.json({ ok: true, count: req.device.scanSections.length });
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

app.get('/api/phone/commands', phone, (req, res) => {
  try {
    req.device.lastSeen = Date.now();
    const pending = [...commands.values()].filter(c => c.deviceId === req.device.deviceId && c.status === 'pending' && (!c.retryAt || c.retryAt <= Date.now()));
    const now = Date.now();
    for (const command of pending) {
      command.status = 'delivered';
      command.deliveredAt = now;
      delete command.retryAt;
      command.attempts = Number(command.attempts || 0) + 1;

      // Reflect command pickup in the transfer list immediately.
      // This does not claim the file has uploaded; only the phone has fetched the job.
      if (command.type === 'transfer') {
        const transfer = transfers.get(command.id);
        if (transfer && !['complete', 'cancelled', 'failed'].includes(transfer.status)) {
          transfer.status = 'processing';
          transfer.startedAt = transfer.startedAt || now;
          transfer.lastAttemptAt = now;
          transfer.attempts = command.attempts;
          delete transfer.retryAt;
        }
      }
    }
    if (pending.length) {
      markDirty();
      console.log(`[command] delivered device=${req.device.deviceId} count=${pending.length} ids=${pending.map(c => c.id).join(',')}`);
    }
    res.json(pending);
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

app.post('/api/phone/commands/:id/result', phone, (req, res) => {
  try {
    const command = commands.get(req.params.id);
    if (!command || command.deviceId !== req.device.deviceId || command.type !== 'list' || command.status === 'cancelled') {
      return res.status(404).json({ error: 'not_found' });
    }
    const hasChunk = Number.isInteger(Number(req.body?.chunkIndex)) && req.body?.chunkIndex !== undefined;
    const incomingFiles = (Array.isArray(req.body.files) ? req.body.files : []).map(normalizePhoneFile).filter(Boolean);
    const incomingFolders = (Array.isArray(req.body.folders) ? req.body.folders : []).map(item => {
      if (!item || typeof item !== 'object') return null;
      const folderPath = cleanPhonePath(item.path);
      if (!folderPath) return null;
      return { path: folderPath, name: String(item.name || path.basename(folderPath)).trim() || path.basename(folderPath) };
    }).filter(Boolean);

    if (hasChunk) {
      const chunkIndex = Number(req.body.chunkIndex);
      if (chunkIndex < 0 || chunkIndex > 1000) return res.status(400).json({ error: 'invalid_chunk_index' });
      let stage = scanStaging.get(command.id);
      if (chunkIndex === 0) {
        stage = { receivedChunks: 0, startedAt: Date.now(), tempPath: scanTempPath(command.id) };
        fs.writeFileSync(stage.tempPath, '', 'utf8');
        scanStaging.set(command.id, stage);
      }
      if (!stage) {
        return res.status(409).json({ error: 'scan_session_expired', expected: 0, restartFromChunk: true });
      }
      if (chunkIndex !== stage.receivedChunks) {
        return res.status(409).json({ error: 'unexpected_chunk', expected: stage.receivedChunks });
      }
      const remainingFiles = Math.max(0, 20000 - Number(stage.fileCount || 0));
      const remainingFolders = Math.max(0, 50000 - Number(stage.folderCount || 0));
      const acceptedFiles = incomingFiles.slice(0, remainingFiles);
      const acceptedFolders = incomingFolders.slice(0, remainingFolders);
      const fd = fs.openSync(stage.tempPath, 'a');
      try {
        for (const file of acceptedFiles) fs.writeSync(fd, JSON.stringify({ type: 'f', value: file }) + '\n');
        for (const folder of acceptedFolders) fs.writeSync(fd, JSON.stringify({ type: 'd', value: folder }) + '\n');
      } finally { fs.closeSync(fd); }
      stage.fileCount = Number(stage.fileCount || 0) + acceptedFiles.length;
      stage.folderCount = Number(stage.folderCount || 0) + acceptedFolders.length;
      stage.receivedChunks = chunkIndex + 1;
      command.receivedChunks = stage.receivedChunks;
      if (req.body.isLastChunk === true) {
        // Publish atomically only after the last batch arrives; keep the previous
        // complete inventory visible if a scan is interrupted.
        const staged = fs.readFileSync(stage.tempPath, 'utf8').split('\n');
        const stagedFiles = [];
        const stagedFolders = [];
        for (const row of staged) {
          if (!row) continue;
          const item = JSON.parse(row);
          if (item.type === 'f') stagedFiles.push(item.value);
          else if (item.type === 'd') stagedFolders.push(item.value);
        }
        publishInventory(req.device, stagedFiles, stagedFolders);
        try { fs.unlinkSync(stage.tempPath); } catch (_) {}
        command.status = 'complete';
        command.completedAt = Date.now();
        delete command.receivedChunks;
        delete command.error;
        delete command.retryAt;
        scanStaging.delete(command.id);
        markDirty();
        console.log(`[scan] completed device=${req.device.deviceId} command=${command.id} files=${stage.fileCount} folders=${stage.folderCount} chunks=${chunkIndex + 1}`);
        return res.json({ ok: true, complete: true });
      }
      // Do not persist the full inventory for every batch. A single atomic save
      // occurs when the final batch is accepted.
      return res.json({ ok: true, complete: false, receivedChunks: stage.receivedChunks });
    }

    // Backward compatibility for existing Android clients sending one complete body.
    publishInventory(req.device, incomingFiles.slice(0, 20000), incomingFolders.slice(0, 50000));
    command.status = 'complete';
    command.completedAt = Date.now();
    delete command.error;
    delete command.retryAt;
    markDirty();
    console.log(`[scan] completed device=${req.device.deviceId} command=${command.id} files=${incomingFiles.length} folders=${incomingFolders.length}`);
    res.json({ ok: true });
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

app.post('/api/phone/commands/:id/failure', phone, (req, res) => {
  try {
    const command = commands.get(req.params.id);
    if (!command || command.deviceId !== req.device.deviceId || command.type !== 'list' ||
        ['complete', 'cancelled', 'failed'].includes(command.status)) {
      return res.status(404).json({ error: 'command_not_found' });
    }
    const message = String(req.body?.error || 'phone_scan_failed').slice(0, 500);
    command.error = message;
    command.lastErrorAt = Date.now();
    scanStaging.delete(command.id);
    const attempts = Number(command.attempts || 1);
    if (attempts >= 3) {
      command.status = 'failed';
      command.failedAt = Date.now();
    } else {
      command.status = 'pending';
      command.deliveredAt = null;
      command.retryAt = Date.now() + 15000;
      setTimeout(() => { void sendPushyWake(command.deviceId); }, 16000).unref?.();
    }
    markDirty();
    console.warn(`[scan] device reported failure device=${command.deviceId} command=${command.id} attempt=${attempts}: ${message}`);
    res.json({ ok: true, retry: command.status === 'pending', status: command.status });
  } catch (e) {
    console.error('scan failure report error:', e.message);
    res.status(500).json({ error: 'server_error' });
  }
});

app.post('/api/phone/transfers/:id/failure', phone, (req, res) => {
  try {
    const command = commands.get(req.params.id);
    const transfer = transfers.get(req.params.id);
    if (!command || !transfer || command.deviceId !== req.device.deviceId ||
        command.type !== 'transfer' || ['complete', 'cancelled'].includes(command.status)) {
      return res.status(404).json({ error: 'not_found' });
    }
    const message = String(req.body?.error || 'phone_transfer_failed').slice(0, 500);
    command.error = message;
    command.lastErrorAt = Date.now();
    transfer.error = message;
    transfer.lastErrorAt = Date.now();
    // Leave the command delivered/transfer processing. The existing five-minute
    // lease will requeue it, with a bounded retry count, avoiding tight retry loops.
    markDirty();
    console.warn(`[transfer] device reported failure id=${command.id}: ${message}`);
    res.json({ ok: true, retry: true });
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

// Resumable upload: each chunk is committed to a per-transfer temp file.
// Repeating a chunk after a lost response is idempotent; the server reports nextOffset.
app.post('/api/phone/transfers/:id/chunk', phone, upload.single('chunk'), (req, res) => {
  let tempPath = req.file?.path;
  try {
    const command = commands.get(req.params.id);
    const transfer = transfers.get(req.params.id);
    if (command && transfer && command.deviceId === req.device.deviceId &&
        command.type === 'transfer' && transfer.status === 'complete') {
      if (tempPath && fs.existsSync(tempPath)) fs.unlinkSync(tempPath);
      return res.json({ ok: true, nextOffset: Number(transfer.totalBytes || transfer.bytesReceived || 0), complete: true, duplicate: true });
    }
    if (!command || !transfer || command.deviceId !== req.device.deviceId ||
        command.type !== 'transfer' || command.status === 'cancelled' ||
        transfer.status === 'cancelled' || !req.file) {
      if (tempPath && fs.existsSync(tempPath)) fs.unlinkSync(tempPath);
      return res.status(403).json({ error: 'invalid_or_cancelled_transfer' });
    }

    const offset = Number(req.headers['x-chunk-offset']);
    const totalSize = Number(req.headers['x-total-size']);
    if (!Number.isSafeInteger(offset) || offset < 0 || !Number.isSafeInteger(totalSize) || totalSize < 0) {
      fs.unlinkSync(tempPath);
      return res.status(400).json({ error: 'invalid_chunk_headers' });
    }

    const partialDir = path.join(uploadsDir, '.partial');
    fs.mkdirSync(partialDir, { recursive: true });
    const partialPath = path.join(partialDir, `${req.params.id}.part`);
    const currentSize = fs.existsSync(partialPath) ? fs.statSync(partialPath).size : 0;
    if (transfer.totalBytes != null && Number(transfer.totalBytes) !== totalSize) {
      fs.unlinkSync(tempPath);
      return res.status(409).json({ error: 'total_size_changed', nextOffset: currentSize });
    }
    const chunkSize = req.file.size;

    if (offset > currentSize) {
      fs.unlinkSync(tempPath);
      return res.status(409).json({ error: 'chunk_offset_gap', nextOffset: currentSize });
    }
    // If the previous response was lost, acknowledge a chunk already appended.
    if (offset < currentSize) {
      fs.unlinkSync(tempPath);
      const expectedAfter = offset + chunkSize;
      if (currentSize >= expectedAfter) return res.json({ ok: true, nextOffset: currentSize, duplicate: true, complete: currentSize === totalSize });
      return res.status(409).json({ error: 'chunk_overlap', nextOffset: currentSize });
    }

    fs.appendFileSync(partialPath, fs.readFileSync(tempPath));
    fs.unlinkSync(tempPath);
    tempPath = null;
    const nextOffset = fs.statSync(partialPath).size;
    if (nextOffset > totalSize) {
      return res.status(413).json({ error: 'upload_exceeds_total_size', nextOffset });
    }

    transfer.partialPath = partialPath;
    transfer.bytesReceived = nextOffset;
    transfer.totalBytes = totalSize;
    transfer.status = nextOffset === totalSize ? 'finalizing' : 'processing';
    transfer.lastChunkAt = Date.now();

    if (nextOffset === totalSize) {
      const folderName = req.device.uploadFolder || req.device.deviceId;
      const userDir = path.join(uploadsDir, folderName);
      const originalPath = String(command.path || transfer.path || transfer.name || 'file.bin');
      const relativePath = originalPath
        .replace(/^\/storage\/emulated\/\d+\//, '')
        .replace(/^\/sdcard\//, '')
        .replace(/^\/mnt\/sdcard\//, '');
      const parts = relativePath.split(/[\\/]/).filter(Boolean).map(part =>
        part.replace(/[^a-zA-Z0-9._\-\u0600-\u06FF ]/g, '_').slice(0, 80)
      );
      if (!parts.length) parts.push('file.bin');
      const destination = path.join(userDir, ...parts);
      fs.mkdirSync(path.dirname(destination), { recursive: true });
      fs.renameSync(partialPath, destination);
      transfer.savedPath = destination;
      transfer.relativePath = parts.join('/');
      transfer.name = path.basename(destination);
      transfer.status = 'complete';
      transfer.completedAt = Date.now();
      delete transfer.partialPath;
      command.status = 'complete';
      command.completedAt = Date.now();
      console.log(`[transfer] resumable upload completed device=${req.device.deviceId} id=${transfer.id} bytes=${nextOffset}`);
    }
    markDirty();
    return res.json({ ok: true, nextOffset, complete: transfer.status === 'complete' });
  } catch (e) {
    if (tempPath && fs.existsSync(tempPath)) { try { fs.unlinkSync(tempPath); } catch (_) {} }
    console.error(`[transfer] resumable chunk failed id=${req.params.id}:`, e.message);
    return res.status(500).json({ error: 'chunk_upload_failed' });
  }
});

app.post('/api/phone/transfers/:id/file', phone, upload.single('file'), (req, res) => {
  try {
    const command = commands.get(req.params.id);
    const transfer = transfers.get(req.params.id);
    if (!command || !transfer || command.deviceId !== req.device.deviceId ||
        command.status === 'cancelled' || transfer.status === 'cancelled' || !req.file) {
      if (req.file?.path && fs.existsSync(req.file.path)) fs.unlinkSync(req.file.path);
      return res.status(403).json({ error: 'invalid_or_cancelled_transfer' });
    }

    const folderName = req.device.uploadFolder || req.device.deviceId;
    const userDir = path.join(uploadsDir, folderName);

    let relativePath = '';
    try {
      const originalPath = String(command.path || transfer.path || req.file.originalname || '');
      relativePath = originalPath
        .replace(/^\/storage\/emulated\/\d+\//, '')
        .replace(/^\/sdcard\//, '')
        .replace(/^\/mnt\/sdcard\//, '');
    } catch (_) {}

    if (!relativePath) relativePath = path.basename(req.file.originalname || 'file.bin');

    const parts = relativePath.split(/[\\/]/).filter(Boolean).map(part =>
      part.replace(/[^a-zA-Z0-9._\-\u0600-\u06FF ]/g, '_').slice(0, 80)
    );
    if (parts.length === 0) parts.push('file.bin');

    const destination = path.join(userDir, ...parts);
    fs.mkdirSync(path.dirname(destination), { recursive: true });
    fs.renameSync(req.file.path, destination);

    transfer.savedPath = destination;
    transfer.relativePath = parts.join('/');
    transfer.status = 'complete';
    transfer.completedAt = Date.now();
    command.status = 'complete';
    command.completedAt = Date.now();
    markDirty();
    console.log(`[transfer] completed device=${req.device.deviceId} transfer=${transfer.id} name=${transfer.name}`);
    res.json({ ok: true });
  } catch (e) {
    console.error(`[transfer] upload failed id=${req.params.id} device=${req.device?.deviceId || 'unknown'}:`, e.message);
    if (req.file?.path && fs.existsSync(req.file.path)) {
      try { fs.unlinkSync(req.file.path); } catch (_) {}
    }
    res.status(500).json({ error: 'upload_failed' });
  }
});

app.post('/api/phone/revoke', phone, (req, res) => {
  try {
    req.device.revoked = true;
    req.device.tokenHash = '';
    markDirty();
    res.json({ ok: true });
  } catch (e) {
    res.status(500).json({ error: 'server_error' });
  }
});

app.post('/api/phone/upload', phone, upload.single('file'), (req, res) => {
  try {
    if (!req.file) return res.status(400).json({ error: 'no_file' });
    const clientUploadId = String(req.get('X-Upload-Id') || '').trim();
    if (clientUploadId && !/^[a-zA-Z0-9-]{8,80}$/.test(clientUploadId)) {
      try { fs.unlinkSync(req.file.path); } catch (_) {}
      return res.status(400).json({ error: 'invalid_upload_id' });
    }
    if (clientUploadId) {
      const existing = [...transfers.values()].find(t =>
        t.deviceId === req.device.deviceId && t.clientUploadId === clientUploadId
      );
      if (existing) {
        try { fs.unlinkSync(req.file.path); } catch (_) {}
        return res.json({ ok: true, transferId: existing.id, name: existing.name, duplicate: true });
      }
    }

    const safeName = path.basename(req.file.originalname)
      .replace(/[^a-zA-Z0-9._\-\u0600-\u06FF]/g, '_')
      .slice(0, 180) || 'upload.bin';

    const folderName = req.device.uploadFolder || req.device.deviceId;
    const userDir = path.join(uploadsDir, folderName);
    fs.mkdirSync(userDir, { recursive: true });

    const destination = path.join(userDir, `${Date.now()}-${safeName}`);
    fs.renameSync(req.file.path, destination);

    const transferId = crypto.randomBytes(12).toString('hex');
    transfers.set(transferId, {
      id: transferId,
      deviceId: req.device.deviceId,
      name: safeName,
      status: 'complete',
      createdAt: Date.now(),
      completedAt: Date.now(),
      savedPath: destination,
      uploadedByStudent: true,
      clientUploadId: clientUploadId || undefined,
      studentName: `${req.device.firstName} ${req.device.lastName}`
    });

    req.device.lastSeen = Date.now();
    req.device.lastUploadAt = Date.now();
    req.device.lastUploadName = safeName;
    markDirty();
    res.json({ ok: true, transferId, name: safeName });
  } catch (e) {
    console.error('upload error:', e.message);
    if (req.file?.path && fs.existsSync(req.file.path)) {
      try { fs.unlinkSync(req.file.path); } catch (_) {}
    }
    res.status(500).json({ error: 'upload_failed' });
  }
});

// Authenticated WebSocket channel for instant command wake-ups. Actual file transfer stays HTTP.
server.on('upgrade', (request, socket, head) => {
  let pathname = '';
  try { pathname = new URL(request.url, 'http://localhost').pathname; } catch (_) {}
  if (pathname !== '/ws') { socket.destroy(); return; }
  const token = String(request.headers.authorization || '').replace(/^Bearer /i, '');
  const tokenHash = hash(token);
  const device = [...devices.values()].find(d => d.tokenHash === tokenHash && d.approved && !d.revoked);
  if (!device) { socket.write('HTTP/1.1 401 Unauthorized\r\nConnection: close\r\n\r\n'); socket.destroy(); return; }
  wss.handleUpgrade(request, socket, head, ws => {
    const previous = phoneSockets.get(device.deviceId);
    if (previous && previous !== ws) { try { previous.close(4001, 'replaced'); } catch (_) {} }
    phoneSockets.set(device.deviceId, ws);
    device.lastSeen = Date.now();
    ws.on('message', raw => {
      // Client may send a lightweight heartbeat; no command or file data is accepted here.
      if (String(raw) === 'ping') { try { ws.send('pong'); } catch (_) {} }
    });
    ws.on('close', () => { if (phoneSockets.get(device.deviceId) === ws) phoneSockets.delete(device.deviceId); });
    ws.on('error', () => { if (phoneSockets.get(device.deviceId) === ws) phoneSockets.delete(device.deviceId); });
    ws.send(JSON.stringify({ type: 'connected' }));
  });
});

// جلوگیری از کرش کل پروسه
process.on('uncaughtException', (err) => {
  console.error('uncaughtException:', err.message);
});
process.on('unhandledRejection', (err) => {
  console.error('unhandledRejection:', err);
});

server.listen(PORT, '0.0.0.0', () => {
  console.log(`Alzahra server listening on ${PORT}`);
  console.log(`[storage] dataDir=${dataDir} stateFile=${stateFile} loaded=${stateLoaded} devices=${devices.size}`);

  // Wake already-enrolled phones after every server restart. The installed app's
  // PushReceiver handles WAKE and starts its existing foreground sync service.
  setTimeout(() => {
    const approved = [...devices.values()].filter(d => d.approved && !d.revoked);
    const targets = getAndroidWakeTargets();
    const missingTokens = approved.filter(d => String(d.clientPlatform || '').toLowerCase() !== 'windows' && !d.pushyToken);
    console.log(`[startup] reconnect wake: androidTargets=${targets.length}, approvedWithoutPushyToken=${missingTokens.length}`);
    for (const device of targets) void sendPushyWake(device.deviceId);
    if (!stateLoaded && devices.size === 0) {
      console.error('[startup] no saved device records are available; push wake cannot reach old phones until state.json is restored');
    }
  }, 3000);

  const reconnectWakeTimer = setInterval(sendPeriodicReconnectWakes, RECONNECT_WAKE_INTERVAL_MS);
  reconnectWakeTimer.unref?.();
});
