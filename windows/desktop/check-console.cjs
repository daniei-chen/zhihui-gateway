const port = Number(process.argv[2]);
if (!Number.isInteger(port) || port < 1 || port > 65535) {
  throw new Error('用法：node check-console.cjs <Electron 调试端口>');
}

async function main() {
  const response = await fetch(`http://127.0.0.1:${port}/json/list`);
  if (!response.ok) throw new Error(`Electron 调试端点返回 HTTP ${response.status}`);
  const targets = await response.json();
  const target = targets.find((item) => item.type === 'page' && /\/dashboard(?:\/|$)/.test(item.url));
  if (!target) throw new Error('Electron 窗口尚未打开控制台仪表盘。');

  const socket = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, {once: true});
    socket.addEventListener('error', reject, {once: true});
  });

  let nextId = 0;
  const pending = new Map();
  socket.addEventListener('message', (event) => {
    const packet = JSON.parse(event.data);
    const request = pending.get(packet.id);
    if (!request) return;
    pending.delete(packet.id);
    clearTimeout(request.timeout);
    if (packet.error) request.reject(new Error(packet.error.message));
    else if (packet.result?.exceptionDetails) {
      const details = packet.result.exceptionDetails;
      request.reject(new Error(details.exception?.description || details.text || 'Electron 页面脚本执行失败。'));
    } else request.resolve(packet.result);
  });

  function send(method, params = {}) {
    const id = ++nextId;
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        pending.delete(id);
        reject(new Error(`Electron DevTools 命令超时：${method}`));
      }, 15000);
      pending.set(id, {resolve, reject, timeout});
      socket.send(JSON.stringify({id, method, params}));
    });
  }

  async function evaluate(expression, awaitPromise = true) {
    const result = await send('Runtime.evaluate', {
      expression,
      awaitPromise,
      returnByValue: true,
    });
    return result?.result?.value;
  }

  async function waitForPath(path, timeout = 10000) {
    const deadline = Date.now() + timeout;
    while (Date.now() < deadline) {
      try {
        const current = await evaluate("location.pathname.replace(/\\/+$/, '') || '/'");
        if (current === path) return true;
      } catch {
        // A full-page link briefly replaces the execution context during navigation.
      }
      await new Promise((resolve) => setTimeout(resolve, 150));
    }
    return false;
  }

  async function waitForNavigation(path, timeout = 15000) {
    const deadline = Date.now() + timeout;
    while (Date.now() < deadline) {
      try {
        const ready = await evaluate(`(() => {
          const visible = element => Boolean(element.getClientRects().length
            && getComputedStyle(element).visibility !== 'hidden');
          return [...document.querySelectorAll(
            '[data-slot="dock-root"] a[href], .zh-console-sidebar-item[href]')]
            .some(item => visible(item)
              && new URL(item.href).pathname.replace(/\\/+$/, '') === ${JSON.stringify(path)});
        })()`);
        if (ready) return;
      } catch {
        // Wait for the new document and its client navigation to mount.
      }
      await new Promise((resolve) => setTimeout(resolve, 150));
    }
    throw new Error(`Electron 页面导航没有就绪：${path}`);
  }

  try {
    await waitForNavigation('/accounts');
    const initial = await evaluate(`(async () => {
      const visible = element => Boolean(element && element.getClientRects().length
        && getComputedStyle(element).visibility !== 'hidden');
      const normalizedPath = path => path.replace(/\\/+$/, '') || '/';
      const navigationLink = path => [...document.querySelectorAll(
        '[data-slot="dock-root"] a[href], .zh-console-sidebar-item[href]')]
        .find(item => visible(item) && normalizedPath(new URL(item.href).pathname) === path);
      const response = await fetch('/api/me');
      const identity = response.ok ? await response.json() : null;
      const platformResponse = await fetch('/api/platforms');
      const platforms = platformResponse.ok ? await platformResponse.json() : null;
      const navigationReady = Boolean(navigationLink('/accounts'));
      const navigationLayout = visible(document.querySelector('.zh-console-sidebar'))
        ? 'legacy-sidebar' : 'manager';
      const dockVisible = visible(document.querySelector('[data-slot="dock-root"]'));
      return {title: document.title, identity, platforms, navigationReady,
        navigationLayout, dockVisible,
        loginForm: Boolean(document.querySelector('input[name="username"]'))};
    })()`);

    if (!initial?.identity || initial.identity.role !== 'admin') {
      throw new Error(`Electron 窗口未获得本机管理员会话：${JSON.stringify(initial)}`);
    }
    if (!initial.platforms || initial.platforms.total !== 1 ||
        initial.platforms.platforms[0]?.id !== 'workbuddy' ||
        !initial.platforms.platforms[0]?.enabled) {
      throw new Error(`Electron 平台接口未通过验收：${JSON.stringify(initial?.platforms)}`);
    }
    // The first install in the upgrade test intentionally runs the previous
    // release, whose navigation can use a different layout. The upgraded
    // release is checked separately below for the Manager dock layout.
    if (!initial.navigationReady || initial.loginForm) {
      throw new Error(`Electron 控制台导航或免登录状态未通过验收：${JSON.stringify(initial)}`);
    }

    await evaluate(`(() => {
      const visible = element => Boolean(element && element.getClientRects().length
        && getComputedStyle(element).visibility !== 'hidden');
      const link = [...document.querySelectorAll(
        '[data-slot="dock-root"] a[href], .zh-console-sidebar-item[href]')]
        .find(item => visible(item) && new URL(item.href).pathname.replace(/\\/+$/, '') === '/accounts');
      if (!link) throw new Error('找不到账号页面导航入口。');
      link.click();
      return true;
    })()`, false);
    const accountsRouteChanged = await waitForPath('/accounts');
    if (!accountsRouteChanged) throw new Error('Electron 导航没有打开账号页面。');

    await waitForNavigation('/dashboard');
    await evaluate(`(() => {
      const visible = element => Boolean(element && element.getClientRects().length
        && getComputedStyle(element).visibility !== 'hidden');
      const link = [...document.querySelectorAll(
        '[data-slot="dock-root"] a[href], .zh-console-sidebar-item[href]')]
        .find(item => visible(item) && new URL(item.href).pathname.replace(/\\/+$/, '') === '/dashboard');
      if (!link) throw new Error('找不到仪表盘导航入口。');
      link.click();
      return true;
    })()`, false);
    const dashboardRouteChanged = await waitForPath('/dashboard');
    if (!dashboardRouteChanged) throw new Error('Electron 导航没有返回仪表盘。');

    await waitForNavigation('/accounts');
    const finalState = await evaluate(`({url: location.href,
      navigationLayout: document.querySelector('.zh-console-sidebar') ? 'legacy-sidebar' : 'manager',
      dockVisible: Boolean(document.querySelector('[data-slot="dock-root"]')
        && document.querySelector('[data-slot="dock-root"]').getClientRects().length)})`);
    const state = {...initial, ...finalState, routeChanged: accountsRouteChanged && dashboardRouteChanged};
    console.log(JSON.stringify(state));
  } finally {
    for (const request of pending.values()) clearTimeout(request.timeout);
    pending.clear();
    socket.close();
  }
}

main().catch((error) => {
  console.error(error.stack || error.message);
  process.exitCode = 1;
});
