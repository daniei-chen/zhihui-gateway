const {app, BrowserWindow, dialog, ipcMain, Menu, session, shell} = require('electron');
const {autoUpdater} = require('electron-updater');
const crypto = require('node:crypto');
const fs = require('node:fs');
const fsp = require('node:fs/promises');
const http = require('node:http');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const {execFile, execFileSync, spawn} = require('node:child_process');
const {promisify} = require('node:util');

const execFileAsync = promisify(execFile);
const APP_NAME = '智汇网关';
const PRODUCT_VERSION = app.getVersion();
const LOOPBACK = '127.0.0.1';
const LEGACY_UNINSTALL_KEY = 'HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\WorkBuddyManager';

let mainWindow;
let tray;
let managerProcess;
let managerUrl;
let managerPort;
let upstreamPort;
let userDataRoot;
let dataRoot;
let upstreamDataRoot;
let currentConsoleUrl;
let isRefreshingSession = false;
let shutdownStarted = false;
let quitAfterShutdown = false;
let updatePromptOpen = false;
let updateDownloadStarted = false;
let manualUpdateCheck = false;
let updateCheckTimer;
let shutdownPromise;
let managerShutdownTimeoutMs = 615000;

if (process.env.ZH_DESKTOP_TEST_PORT) {
  app.commandLine.appendSwitch('remote-debugging-port', process.env.ZH_DESKTOP_TEST_PORT);
}

if (process.env.ZH_DESKTOP_TEST_USER_DATA) {
  app.setPath('userData', path.resolve(process.env.ZH_DESKTOP_TEST_USER_DATA));
} else {
  app.setPath('userData', path.join(app.getPath('appData'), 'ZhihuiGateway'));
}

const hasSingleInstance = app.requestSingleInstanceLock();
if (!hasSingleInstance) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (!mainWindow) return;
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
  });
}

function getPayloadRoot() {
  if (process.env.ZH_DESKTOP_PAYLOAD) return path.resolve(process.env.ZH_DESKTOP_PAYLOAD);
  if (app.isPackaged) return path.join(process.resourcesPath, 'payload');
  return path.resolve(__dirname, 'payload');
}

function getLegacyInstallLocations() {
  const locations = [path.join(os.homedir(), 'WorkBuddyManager')];
  try {
    const result = execFileSync('reg.exe', ['query', LEGACY_UNINSTALL_KEY, '/v', 'InstallLocation'], {
      encoding: 'utf8',
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'ignore'],
    });
    const match = result.match(/InstallLocation\s+REG_SZ\s+(.+)/i);
    if (match && match[1].trim()) locations.unshift(path.resolve(match[1].trim()));
  } catch {
    // A clean machine has no earlier WorkBuddy Manager uninstall entry.
  }
  return [...new Set(locations)];
}

async function copyIfMissing(source, target) {
  try {
    await fsp.access(target);
    return;
  } catch {
    // Import only when the new desktop profile has no copy yet.
  }
  await fsp.mkdir(path.dirname(target), {recursive: true});
  try {
    await fsp.access(source);
  } catch {
    return;
  }
  await fsp.mkdir(path.dirname(target), {recursive: true});
  await fsp.cp(source, target, {recursive: true, force: false, errorOnExist: true});
}

async function migrateLegacyData() {
  const marker = path.join(userDataRoot, 'legacy-data-migration.json');
  try {
    await fsp.access(marker);
    return;
  } catch {
    // The first launch after installing the Electron app may import legacy data.
  }

  let migratedFrom = '';
  const legacyLocations = process.env.ZH_DESKTOP_TEST_USER_DATA ? [] : getLegacyInstallLocations();
  for (const location of legacyLocations) {
    if (path.resolve(location).toLowerCase() === path.resolve(userDataRoot).toLowerCase()) continue;
    if (!fs.existsSync(path.join(location, 'server', 'main.py'))) continue;

    await copyIfMissing(path.join(location, '.env'), path.join(userDataRoot, '.env'));
    await copyIfMissing(path.join(location, 'data'), dataRoot);
    await copyIfMissing(path.join(location, 'upstream', 'auths'), path.join(upstreamDataRoot, 'auths'));
    await copyIfMissing(path.join(location, 'upstream', 'data'), path.join(upstreamDataRoot, 'data'));
    await copyIfMissing(path.join(location, 'upstream', 'config.json'), path.join(upstreamDataRoot, 'config.json'));
    migratedFrom = location;
    break;
  }

  await fsp.mkdir(userDataRoot, {recursive: true});
  await fsp.writeFile(marker, JSON.stringify({version: PRODUCT_VERSION, migratedFrom}, null, 2), {
    encoding: 'utf8',
    flag: 'wx',
  });
}

async function getFreePort(preferredPort = 0) {
  return new Promise((resolve, reject) => {
    const listener = net.createServer();
    listener.once('error', reject);
    listener.listen(preferredPort, LOOPBACK, () => {
      const address = listener.address();
      listener.close((error) => error ? reject(error) : resolve(address.port));
    });
  });
}

function parseDotEnv(content) {
  const values = {};
  for (const line of content.replace(/^\uFEFF/, '').split(/\r?\n/)) {
    const match = line.match(/^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$/);
    if (!match) continue;
    let value = match[2];
    if (value.length >= 2 &&
        ((value.startsWith('"') && value.endsWith('"')) ||
         (value.startsWith("'") && value.endsWith("'")))) {
      const quote = value[0];
      value = value.slice(1, -1);
      if (quote === '"') {
        value = value.replace(/\\n/g, '\n').replace(/\\r/g, '\r').replace(/\\"/g, '"');
      }
    } else {
      value = value.replace(/\s+#.*$/, '').trim();
    }
    values[match[1]] = value;
  }
  return values;
}

async function ensurePersistentDirectories() {
  userDataRoot = app.getPath('userData');
  dataRoot = path.join(userDataRoot, 'data');
  upstreamDataRoot = path.join(userDataRoot, 'upstream');
  await fsp.mkdir(userDataRoot, {recursive: true});
  await fsp.mkdir(upstreamDataRoot, {recursive: true});
  await migrateLegacyData();
  await fsp.mkdir(dataRoot, {recursive: true});
  await fsp.mkdir(path.join(upstreamDataRoot, 'auths'), {recursive: true});
  await fsp.mkdir(path.join(upstreamDataRoot, 'data'), {recursive: true});
  await fsp.mkdir(path.join(dataRoot, 'logs'), {recursive: true});

  const payloadRoot = getPayloadRoot();
  const runtimeVersionFile = path.join(upstreamDataRoot, 'desktop-runtime-version');
  let installedVersion = '';
  try {
    installedVersion = (await fsp.readFile(runtimeVersionFile, 'utf8')).trim();
  } catch {
    // A new profile has no bundled upstream binary yet.
  }
  if (installedVersion !== PRODUCT_VERSION) {
    const binarySource = path.join(payloadRoot, 'upstream', 'wb2api.exe');
    await fsp.access(binarySource);
    const binaryTarget = path.join(upstreamDataRoot, 'wb2api.exe');
    const pendingBinary = binaryTarget + '.new';
    await fsp.copyFile(binarySource, pendingBinary);
    await fsp.rename(pendingBinary, binaryTarget);
    for (const name of ['start-workbuddy2api.cmd', 'stop-workbuddy2api.cmd', 'status-workbuddy2api.cmd']) {
      const source = path.join(payloadRoot, 'upstream', name);
      if (fs.existsSync(source)) await fsp.copyFile(source, path.join(upstreamDataRoot, name));
    }
    await fsp.writeFile(runtimeVersionFile, PRODUCT_VERSION + '\n', 'utf8');
  }

  const upstreamConfigPath = path.join(upstreamDataRoot, 'config.json');
  let upstreamConfig;
  try {
    upstreamConfig = JSON.parse(await fsp.readFile(upstreamConfigPath, 'utf8'));
  } catch {
    upstreamConfig = JSON.parse(await fsp.readFile(path.join(payloadRoot, 'upstream', 'config.example.json'), 'utf8'));
  }
  upstreamPort = await getFreePort();
  upstreamConfig.listen = `${LOOPBACK}:${upstreamPort}`;
  if (!upstreamConfig.api_key || upstreamConfig.api_key === 'test_key') {
    upstreamConfig.api_key = 'wbk_' + crypto.randomBytes(32).toString('base64url');
  }
  upstreamConfig.auth_dir = path.join(upstreamDataRoot, 'auths');
  upstreamConfig.state_file = path.join(upstreamDataRoot, 'data', 'state.json');
  await fsp.writeFile(upstreamConfigPath, JSON.stringify(upstreamConfig, null, 2) + '\n', 'utf8');

  const envFile = path.join(userDataRoot, '.env');
  if (!fs.existsSync(envFile)) {
    await fsp.writeFile(envFile, '# 智汇网关本机设置。此文件和数据会在应用更新时保留。\n', 'utf8');
  }
  return {payloadRoot, upstreamConfig, upstreamConfigPath, envFile};
}

async function waitForHealth(url, child, label, timeoutMs = 45000) {
  const deadline = Date.now() + timeoutMs;
  let lastError;
  while (Date.now() < deadline) {
    if (child && child.exitCode !== null) {
      throw new Error(`${label} 提前退出，退出码 ${child.exitCode}`);
    }
    try {
      const response = await fetch(url, {signal: AbortSignal.timeout(2000)});
      if (response.ok) return;
      lastError = new Error(`${label} 返回 HTTP ${response.status}`);
    } catch (error) {
      lastError = error;
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error(`${label} 健康检查超时${lastError ? `：${lastError.message}` : ''}`);
}

async function runCommand(executable, args, cwd) {
  await execFileAsync(executable, args, {cwd, windowsHide: true, timeout: 30000});
}

async function createServerEnvironment({payloadRoot, upstreamConfig, upstreamConfigPath, envFile}) {
  const environment = {...process.env};
  for (const name of Object.keys(environment)) {
    if (/^WB(?:2API)?_/i.test(name)) delete environment[name];
  }
  const userEnvironment = parseDotEnv(await fsp.readFile(envFile, 'utf8'));
  const schema = JSON.parse(await fsp.readFile(path.join(payloadRoot, 'server', 'config-schema.json'), 'utf8'));
  const knownSettings = new Set(Object.keys(schema.settings || {}));
  for (const [name, value] of Object.entries(userEnvironment)) {
    if (knownSettings.has(name)) environment[name] = value;
  }

  environment.PYTHONUTF8 = '1';
  environment.PYTHONIOENCODING = 'utf-8';
  environment.PYTHONPATH = payloadRoot;
  environment.WB_MANAGER_HOST = LOOPBACK;
  environment.WB_MANAGER_PORT = String(managerPort);
  environment.WB_DATA_DIR = dataRoot;
  environment.WB_DB = path.join(dataRoot, 'manager.db');
  environment.WB_USERS_FILE = path.join(dataRoot, 'users.json');
  environment.WB_STATIC_DIR = path.join(payloadRoot, 'web', 'out');
  environment.WB_AUTH_DIR = path.join(upstreamDataRoot, 'auths');
  environment.WB_UPSTREAM_CONFIG = upstreamConfigPath;
  environment.WB_UPSTREAM_DIR = path.join(payloadRoot, 'upstream');
  environment.WB2API_MODE = 'native';
  environment.WB2API_BASE = `http://${LOOPBACK}:${upstreamPort}`;
  environment.WB2API_KEY = upstreamConfig.api_key;
  environment.WB2API_START_SCRIPT = path.join(upstreamDataRoot, 'start-workbuddy2api.cmd');
  environment.WB2API_STOP_SCRIPT = path.join(upstreamDataRoot, 'stop-workbuddy2api.cmd');
  environment.WB2API_LOG_FILE = path.join(upstreamDataRoot, 'data', 'server.err.log');
  environment.WB_SECURE_COOKIE = 'false';
  environment.WB_PUBLIC_ORIGIN = '';
  environment.WB_TRUST_FORWARDED_HOST = '0';
  environment.WB_DRAIN_TIMEOUT_SEC ||= '600';
  managerShutdownTimeoutMs = (Number(environment.WB_DRAIN_TIMEOUT_SEC) + 15) * 1000;
  if (!environment.WB_ADMIN_PASSWORD) {
    environment.WB_ADMIN_PASSWORD = crypto.randomBytes(36).toString('base64url');
  }
  if (process.env.ZH_DESKTOP_TEST_USER_DATA) {
    delete environment.ZH_DESKTOP_TEST_USER_DATA;
  }
  return {environment, envFile};
}

async function startUpstream(payloadInfo) {
  const startScript = path.join(upstreamDataRoot, 'start-workbuddy2api.cmd');
  const stopScript = path.join(upstreamDataRoot, 'stop-workbuddy2api.cmd');
  if (!fs.existsSync(startScript) || !fs.existsSync(stopScript)) {
    throw new Error('安装包缺少 WorkBuddy 上游启动文件。');
  }
  await runCommand('cmd.exe', ['/d', '/c', startScript], upstreamDataRoot);
  const healthUrl = `http://${LOOPBACK}:${upstreamPort}/healthz`;
  const deadline = Date.now() + 45000;
  let lastError;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(healthUrl, {signal: AbortSignal.timeout(2000)});
      const health = await response.json();
      if ((response.status === 200 || response.status === 503) &&
          response.headers.get('x-service') === 'workbuddy2api' &&
          health.service === 'workbuddy2api') {
        return health;
      }
      lastError = new Error(`WorkBuddy 上游身份检查返回 HTTP ${response.status}`);
    } catch (error) {
      lastError = error;
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error(`WorkBuddy 上游没有在 45 秒内通过进程健康检查${lastError ? `：${lastError.message}` : ''}`);
}

async function startManager(payloadInfo) {
  const envContents = await fsp.readFile(payloadInfo.envFile, 'utf8');
  const configuredPort = parseDotEnv(envContents).WB_MANAGER_PORT;
  if (configuredPort) {
    const port = Number(configuredPort);
    if (!/^\d+$/.test(configuredPort) || !Number.isInteger(port) || port < 1 || port > 65535) {
      throw new Error('本机设置中的 WB_MANAGER_PORT 必须是 1 到 65535 的整数。');
    }
    try {
      managerPort = await getFreePort(port);
    } catch (error) {
      throw new Error(`本机 API 端口 ${port} 无法使用（${error.code || error.message}）。请关闭占用程序，或在本机 .env 中调整 WB_MANAGER_PORT。`);
    }
  } else {
    try {
      managerPort = await getFreePort(7864);
    } catch (error) {
      if (error.code !== 'EADDRINUSE' && error.code !== 'EACCES') throw error;
      managerPort = await getFreePort();
    }
    await fsp.appendFile(payloadInfo.envFile, `\nWB_MANAGER_PORT=${managerPort}\n`, 'utf8');
  }
  managerUrl = `http://${LOOPBACK}:${managerPort}`;
  currentConsoleUrl = `${managerUrl}/dashboard`;
  const pythonExe = path.join(payloadInfo.payloadRoot, '.runtime', 'python', 'python.exe');
  await fsp.access(pythonExe);

  const logs = path.join(dataRoot, 'logs');
  const stdout = fs.createWriteStream(path.join(logs, 'manager.out.log'), {flags: 'a'});
  const stderr = fs.createWriteStream(path.join(logs, 'manager.err.log'), {flags: 'a'});
  const {environment} = await createServerEnvironment({...payloadInfo});
  managerProcess = spawn(pythonExe, [
    '-m', 'server.desktop',
  ], {
    cwd: payloadInfo.payloadRoot,
    env: environment,
    windowsHide: true,
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  managerProcess.stdout.pipe(stdout);
  managerProcess.stderr.pipe(stderr);
  managerProcess.stdin.on('error', (error) => {
    if (error.code !== 'EPIPE') console.error('本机服务控制管道失败', error);
  });
  managerProcess.once('error', (error) => console.error('Manager 启动失败', error));
  await waitForHealth(`${managerUrl}/api/healthz`, managerProcess, '智汇网关');
}

async function createDesktopSession() {
  const tokenPath = path.join(dataRoot, 'desktop-bootstrap.token');
  const challenge = crypto.randomBytes(48).toString('base64url');
  try {
    await fsp.unlink(tokenPath);
  } catch {
    // There is no challenge left from this application session.
  }
  await fsp.writeFile(tokenPath, challenge, {encoding: 'ascii', mode: 0o600, flag: 'wx'});
  try {
    const response = await new Promise((resolve, reject) => {
      const request = http.request(`${managerUrl}/api/desktop/session`, {
        method: 'POST',
        headers: {'X-Zhihui-Desktop-Bootstrap': challenge},
      }, (incoming) => {
        const chunks = [];
        incoming.on('data', (chunk) => chunks.push(chunk));
        incoming.on('end', () => resolve({
          statusCode: incoming.statusCode,
          headers: incoming.headers,
          body: Buffer.concat(chunks).toString('utf8'),
        }));
      });
      request.once('error', reject);
      request.end();
    });
    if (response.statusCode !== 200) {
      throw new Error(`本地会话建立失败，HTTP ${response.statusCode}`);
    }

    const setCookie = response.headers['set-cookie']?.[0];
    const cookiePair = setCookie?.match(/^([^=;]+)=([^;]*)/);
    if (!cookiePair) throw new Error('本地会话响应缺少管理员 Cookie。');
    const maxAge = setCookie.match(/(?:^|;)\s*max-age=(\d+)/i);
    const sameSite = setCookie.match(/(?:^|;)\s*samesite=(strict|lax|none)/i)?.[1]?.toLowerCase();
    const cookiePath = setCookie.match(/(?:^|;)\s*path=([^;]+)/i)?.[1] || '/';
    await session.defaultSession.cookies.set({
      url: managerUrl,
      name: cookiePair[1],
      value: cookiePair[2],
      path: cookiePath,
      httpOnly: /(?:^|;)\s*httponly(?:;|$)/i.test(setCookie),
      secure: /(?:^|;)\s*secure(?:;|$)/i.test(setCookie),
      sameSite: sameSite === 'none' ? 'no_restriction' : (sameSite || 'unspecified'),
      ...(maxAge ? {expirationDate: Date.now() / 1000 + Number(maxAge[1])} : {}),
    });

    const identityResponse = await session.defaultSession.fetch(`${managerUrl}/api/me`, {
      credentials: 'include',
    });
    if (!identityResponse.ok) throw new Error('本地管理员会话未通过网关身份校验。');
    const identity = await identityResponse.json();
    if (identity.username !== 'admin' || identity.role !== 'admin') {
      throw new Error('本地桌面会话没有管理员权限。');
    }
  } finally {
    try { await fsp.unlink(tokenPath); } catch {}
  }
}

function openExternal(url) {
  try {
    const parsed = new URL(url);
    if (parsed.protocol === 'https:' || parsed.protocol === 'http:') {
      void shell.openExternal(parsed.toString());
    }
  } catch {
    // Invalid URLs and non-web protocols never leave the application.
  }
}

function createMainWindow() {
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 960,
    minWidth: 1080,
    minHeight: 680,
    show: false,
    title: APP_NAME,
    backgroundColor: '#f7f8fb',
    autoHideMenuBar: false,
    icon: path.join(getPayloadRoot(), 'web', 'out', 'favicon.ico'),
    webPreferences: {
      session: session.defaultSession,
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  mainWindow.webContents.setWindowOpenHandler(({url}) => {
    if (url.startsWith('https://') || url.startsWith('http://')) openExternal(url);
    return {action: 'deny'};
  });
  mainWindow.webContents.on('will-navigate', (event, url) => {
    let target;
    try { target = new URL(url); } catch { event.preventDefault(); return; }
    if (target.origin !== managerUrl) {
      event.preventDefault();
      openExternal(url);
      return;
    }
    if (target.pathname === '/login' && !isRefreshingSession) {
      event.preventDefault();
      void refreshSessionAndReturn();
    }
  });
  mainWindow.webContents.on('did-navigate', (_event, url) => {
    if (url.startsWith(managerUrl) && !new URL(url).pathname.startsWith('/login')) {
      currentConsoleUrl = url;
    }
  });
  mainWindow.once('ready-to-show', () => mainWindow.show());
  mainWindow.on('closed', () => { mainWindow = null; });
  return mainWindow.loadURL(currentConsoleUrl);
}

async function refreshSessionAndReturn() {
  if (isRefreshingSession || !mainWindow) return;
  isRefreshingSession = true;
  try {
    await createDesktopSession();
    await mainWindow.loadURL(currentConsoleUrl || `${managerUrl}/dashboard`);
  } catch (error) {
    dialog.showErrorBox('本机会话已断开', `无法恢复智汇网关会话。\n${error.message}`);
  } finally {
    isRefreshingSession = false;
  }
}

function setUpdateMenuLabel(label) {
  const menu = Menu.getApplicationMenu();
  const item = menu?.getMenuItemById('check-for-updates');
  if (item) item.label = label;
}

async function offerUpdate(info, manual) {
  if (updatePromptOpen || updateDownloadStarted) return;
  updatePromptOpen = true;
  const result = await dialog.showMessageBox(mainWindow, {
    type: 'info',
    title: manual ? '发现智汇网关更新' : '智汇网关有新版本',
    message: `智汇网关 ${info.version} 已准备好。`,
    detail: '点击立即更新后，应用会下载并安装新版，然后重新打开。',
    buttons: ['立即更新', '稍后'],
    defaultId: 0,
    cancelId: 1,
    noLink: true,
  });
  updatePromptOpen = false;
  if (result.response !== 0) return;
  updateDownloadStarted = true;
  manualUpdateCheck = false;
  setUpdateMenuLabel('正在下载更新…');
  autoUpdater.downloadUpdate().catch((error) => {
    updateDownloadStarted = false;
    setUpdateMenuLabel('检查更新…');
    dialog.showErrorBox('更新下载失败', error.message);
  });
}

function installApplicationMenu() {
  const updateItem = {
    id: 'check-for-updates',
    label: '检查更新…',
    click: () => { void checkForUpdates(true); },
  };
  const template = [
    {
      label: APP_NAME,
      submenu: [
        {label: `版本 ${PRODUCT_VERSION}`, enabled: false},
        {type: 'separator'},
        updateItem,
        {type: 'separator'},
        {role: 'quit', label: '退出智汇网关'},
      ],
    },
    {role: 'editMenu'},
    {role: 'viewMenu'},
    {role: 'windowMenu'},
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

async function checkForUpdates(manual = false) {
  if (!app.isPackaged) {
    if (manual) dialog.showMessageBox(mainWindow, {message: '开发运行模式不检查应用更新。', buttons: ['确定']});
    return;
  }
  if (updateDownloadStarted) return;
  manualUpdateCheck = manual;
  setUpdateMenuLabel('正在检查更新…');
  try {
    await autoUpdater.checkForUpdates();
  } catch (error) {
    setUpdateMenuLabel('检查更新…');
    manualUpdateCheck = false;
    if (manual) dialog.showErrorBox('检查更新失败', error.message);
  }
}

function configureAutoUpdates() {
  if (!app.isPackaged) return;
  autoUpdater.autoDownload = false;
  autoUpdater.autoInstallOnAppQuit = false;
  autoUpdater.on('update-available', (info) => { void offerUpdate(info, manualUpdateCheck); });
  autoUpdater.on('update-not-available', (info) => {
    setUpdateMenuLabel('检查更新…');
    if (manualUpdateCheck) {
      manualUpdateCheck = false;
      void dialog.showMessageBox(mainWindow, {
        type: 'info',
        title: APP_NAME,
        message: '当前已是最新版本。',
        detail: `当前版本 ${info.version || PRODUCT_VERSION}`,
        buttons: ['确定'],
      });
    }
  });
  autoUpdater.on('update-downloaded', () => {
    setUpdateMenuLabel('正在安装更新…');
    shutdownStarted = true;
    void shutdownServices().then(() => {
      quitAfterShutdown = true;
      autoUpdater.quitAndInstall(true, true);
    }).catch(reportShutdownFailure);
  });
  autoUpdater.on('error', (error) => {
    setUpdateMenuLabel('检查更新…');
    if (manualUpdateCheck) dialog.showErrorBox('检查更新失败', error.message);
    manualUpdateCheck = false;
  });
}

function shutdownServices() {
  if (shutdownPromise) return shutdownPromise;
  clearTimeout(updateCheckTimer);
  shutdownPromise = (async () => {
    if (managerProcess && managerProcess.exitCode === null && managerProcess.signalCode === null) {
      await new Promise((resolve, reject) => {
        const child = managerProcess;
        const timeout = setTimeout(() => {
          child.removeListener('exit', exited);
          reject(new Error('本机网关仍在结束请求，请稍后重试退出。'));
        }, managerShutdownTimeoutMs);
        function exited(code) {
          clearTimeout(timeout);
          if (code === 0) resolve();
          else reject(new Error(`本机网关退出异常，退出码 ${code}`));
        }
        child.once('exit', exited);
        child.stdin.end('shutdown\n');
      });
    }
    if (upstreamDataRoot && fs.existsSync(path.join(upstreamDataRoot, 'stop-workbuddy2api.cmd'))) {
      await runCommand('cmd.exe', ['/d', '/c', path.join(upstreamDataRoot, 'stop-workbuddy2api.cmd')], upstreamDataRoot);
    }
  })();
  return shutdownPromise;
}

function reportShutdownFailure(error) {
  shutdownStarted = false;
  shutdownPromise = undefined;
  console.error('本机服务退出失败', error);
  dialog.showErrorBox('本机服务尚未退出', error.message);
}

ipcMain.handle('desktop:version', () => PRODUCT_VERSION);
ipcMain.handle('desktop:check-updates', () => checkForUpdates(true));

app.on('before-quit', (event) => {
  if (quitAfterShutdown || (!managerProcess && !upstreamDataRoot)) return;
  event.preventDefault();
  if (shutdownStarted) return;
  shutdownStarted = true;
  void shutdownServices().then(() => {
    quitAfterShutdown = true;
    app.quit();
  }).catch(reportShutdownFailure);
});

if (hasSingleInstance) {
  app.whenReady().then(async () => {
    try {
      const payloadInfo = await ensurePersistentDirectories();
      await startUpstream(payloadInfo);
      await startManager(payloadInfo);
      await createDesktopSession();
      installApplicationMenu();
      configureAutoUpdates();
      await createMainWindow();
      await fsp.writeFile(path.join(dataRoot, 'desktop-runtime.json'), JSON.stringify({
        version: PRODUCT_VERSION,
        manager_url: managerUrl,
        upstream_url: `http://${LOOPBACK}:${upstreamPort}`,
        process_id: process.pid,
      }, null, 2) + '\n', 'utf8');
      if (app.isPackaged) updateCheckTimer = setTimeout(() => { void checkForUpdates(false); }, 8000);
    } catch (error) {
      dialog.showErrorBox(`${APP_NAME} 启动失败`, `${error.message}\n\n本机数据保存在：${app.getPath('userData')}`);
      app.quit();
    }
  });
}

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});
