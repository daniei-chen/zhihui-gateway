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

  const resultPromise = new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(new Error('读取 Electron 窗口状态超时。')), 15000);
    socket.addEventListener('message', (event) => {
      const packet = JSON.parse(event.data);
      if (packet.id !== 1) return;
      clearTimeout(timeout);
      if (packet.error) reject(new Error(packet.error.message));
      else if (packet.result?.exceptionDetails) {
        reject(new Error(packet.result.exceptionDetails.text || 'Electron 页面状态脚本执行失败。'));
      } else resolve(packet.result?.result?.value);
    });
  });

  socket.send(JSON.stringify({
    id: 1,
    method: 'Runtime.evaluate',
    params: {
      expression: `((async () => {
        const waitFor = async (predicate, timeout = 4000) => {
          const deadline = Date.now() + timeout;
          while (Date.now() < deadline) {
            if (predicate()) return true;
            await new Promise((resolve) => setTimeout(resolve, 100));
          }
          return predicate();
        };
        const normalizedPath = path => path.replace(/\\/+$/, '') || '/';
        const navigationLink = path => [...document.querySelectorAll('.zh-console-sidebar-item[href]')]
          .find(item => normalizedPath(new URL(item.href).pathname) === path);
        const response = await fetch('/api/me');
        const identity = response.ok ? await response.json() : null;
        const platformResponse = await fetch('/api/platforms');
        const platforms = platformResponse.ok ? await platformResponse.json() : null;
        const sidebarReady = await waitFor(() =>
          ['collapsed', 'expanded'].includes(document.documentElement.dataset.zhihuiSidebar));
        const collapsedNav = document.documentElement.dataset.zhihuiSidebar === 'collapsed';
        const collapseButton = document.querySelector('.zh-console-sidebar-toggle');
        if (!collapsedNav && collapseButton) {
          collapseButton.click();
        }
        const collapsedWorks = await waitFor(() =>
          document.documentElement.dataset.zhihuiSidebar === 'collapsed');
        if (collapsedWorks && collapseButton) {
          collapseButton.click();
          await waitFor(() => document.documentElement.dataset.zhihuiSidebar === 'expanded');
        }
        const accountsLink = navigationLink('/accounts');
        if (accountsLink) {
          accountsLink.click();
        }
        const routeChanged = await waitFor(() => normalizedPath(location.pathname) === '/accounts', 6000);
        if (routeChanged) {
          navigationLink('/dashboard')?.click();
          await waitFor(() => normalizedPath(location.pathname) === '/dashboard', 6000);
        }
        return JSON.stringify({
          title: document.title,
          url: location.href,
          identity,
          platforms,
          sidebarReady,
          sidebar: Boolean(document.querySelector('.zh-console-sidebar')),
          selectedPill: Boolean(document.querySelector('.zh-console-sidebar-indicator.is-ready')),
          loginForm: Boolean(document.querySelector('input[name="username"]')),
          collapsedWorks,
          routeChanged,
          navigation: [...document.querySelectorAll('.zh-console-sidebar-item')]
            .map((item) => item.innerText.trim()).filter(Boolean),
        });
      })())`,
      awaitPromise: true,
      returnByValue: true,
    },
  }));

  try {
    const value = await resultPromise;
    if (typeof value !== 'string') {
      throw new Error(`Electron 页面状态响应格式异常：${JSON.stringify(value)}`);
    }
    const state = JSON.parse(value);
    if (!state.identity || state.identity.role !== 'admin') {
      throw new Error(`Electron 窗口未获得本机管理员会话：${JSON.stringify(state)}`);
    }
    if (!state.platforms || state.platforms.total !== 1 ||
        state.platforms.platforms[0]?.id !== 'workbuddy' ||
        !state.platforms.platforms[0]?.enabled) {
      throw new Error(`Electron 平台接口未通过验收：${JSON.stringify(state.platforms)}`);
    }
    if (!state.sidebarReady || !state.sidebar || !state.selectedPill || state.loginForm ||
        !state.collapsedWorks || !state.routeChanged) {
      throw new Error(`Electron 控制台侧栏或免登录状态未通过验收：${JSON.stringify(state)}`);
    }
    console.log(JSON.stringify(state));
  } finally {
    socket.close();
  }
}

main().catch((error) => {
  console.error(error.stack || error.message);
  process.exitCode = 1;
});
