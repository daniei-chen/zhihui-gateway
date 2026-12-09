/* Local static-export acceptance with synthetic APIs; never opens production. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {spawn} = require('node:child_process');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const zh = require('../lib/i18n/locales/zh-CN.json');

const root = path.resolve(__dirname, '..');
const output = process.env.QA_OUTPUT || fs.mkdtempSync(path.join(os.tmpdir(), 'zhihui-browser-'));
fs.mkdirSync(output, {recursive: true});
const deferred = () => {
  let resolve;
  const promise = new Promise(yes => {resolve = yes;});
  return {promise, resolve};
};
async function observed(signal) {
  let timer;
  try {
    return await Promise.race([signal.promise, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error('expected synthetic request was not observed')), 15000);
    })]);
  } finally {clearTimeout(timer);}
}

// Route.fulfill only hands bytes to Playwright. Observe the browser's terminal
// event as well, before releasing any held response, so late replies cannot
// silently land after the assertion has already passed.
let heldSequence = 0;
function heldRequest(page, request, scenario) {
  const terminal = deferred(), fulfilled = deferred();
  const cleanup = () => {
    page.off('requestfinished', finished);
    page.off('requestfailed', failed);
  };
  const finished = candidate => {
    if (candidate !== request) return;
    cleanup(); terminal.resolve({state: 'received'});
  };
  const failed = candidate => {
    if (candidate !== request) return;
    cleanup(); terminal.resolve({state: 'failed', error: request.failure()?.errorText || ''});
  };
  page.on('requestfinished', finished);
  page.on('requestfailed', failed);
  return {id: 'held-' + (++heldSequence), scenario, request, terminal, fulfilled, cleanup};
}

async function fulfillHeld(route, held, response) {
  try {
    await route.fulfill({...response, headers: {'x-zhihui-acceptance': held.id}});
  } catch (error) {
    // Only a separately observed browser cancellation can justify this failure.
    held.fulfillError = error.message;
  } finally {held.fulfilled.resolve();}
}

async function rendered(page) {
  await observed({promise: page.evaluate(() => new Promise(resolve => {
    requestAnimationFrame(() => requestAnimationFrame(resolve));
  }))});
}

async function assertEnabled(locator) {
  await locator.waitFor();
  await locator.page().waitForFunction(element => !element.disabled, await locator.elementHandle());
  assert.equal(await locator.isEnabled(), true);
}

async function consumedHeld(page, held, result) {
  await observed(held.fulfilled);
  const terminal = await observed(held.terminal);
  const evidence = {scenario: held.scenario, url: held.request.url()};
  if (terminal.state === 'failed') {
    assert.match(terminal.error, /ERR_ABORTED|NS_BINDING_ABORTED|cancelled/i,
      'a failed request must be an observed client cancellation');
    await rendered(page);
    result.heldRequests.push({...evidence, terminal: 'cancelled', error: terminal.error});
    return 'cancelled';
  }
  assert.equal(held.fulfillError, undefined, 'a completed response must have been fulfilled successfully');
  const response = await held.request.response();
  assert.ok(response, 'requestfinished must have a response');
  assert.equal(await observed({promise: response.finished()}), null);
  // The injected observer records only after XHR loadend / fetch body reading
  // and two render frames. Network completion alone is not a DOM assertion.
  await page.waitForFunction(id => window.__zhihuiAcceptance.some(item => item.id === id), held.id);
  const receipt = await page.evaluate(id => window.__zhihuiAcceptance.find(item => item.id === id), held.id);
  assert.equal(receipt.status, response.status());
  result.heldRequests.push({...evidence, terminal: 'response_consumed', ...receipt});
  return 'response_consumed';
}

async function readyResponses(page, origin, paths, action) {
  const replies = paths.map(pathname => page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.origin === origin && url.pathname === pathname;
  }));
  const [responses] = await Promise.all([Promise.all(replies), action()]);
  for (const response of responses) {
    assert.equal(response.status(), 200, 'required synthetic API failed: ' + response.url());
    assert.equal(await observed({promise: response.finished()}), null);
  }
  await rendered(page);
  return responses;
}
const server = spawn(process.execPath, [path.join(__dirname, 'browser-reconstruction.cjs')], {
  cwd: root, env: {...process.env, QA_SERVE_ONLY: '0', QA_OUTPUT: output}, stdio: ['ignore', 'pipe', 'pipe'],
});
const originReady = new Promise((resolve, reject) => {
  const timer = setTimeout(() => reject(new Error('synthetic server did not start')), 10000);
  let text = '';
  server.stdout.on('data', chunk => {
    text += chunk;
    const match = text.match(/Synthetic console: (http:\/\/127\.0\.0\.1:\d+)/);
    if (match) {clearTimeout(timer); resolve(match[1]);}
  });
  server.once('error', reject);
  server.once('exit', code => {clearTimeout(timer); reject(new Error('synthetic server exited: ' + code));});
});

(async () => {
  let browser;
  const held = [];
  const result = {scope: 'loopback static export with synthetic API responses', scenarios: [],
    heldRequests: [], httpFailures: [], blockedRequests: [], errors: []};
  try {
    const origin = await originReady;
    const executablePath = process.env.PLAYWRIGHT_CHROMIUM || undefined;
    browser = await chromium.launch({headless: true, executablePath});
    const context = await browser.newContext({locale: 'zh-CN', viewport: {width: 1440, height: 1000}, reducedMotion: 'reduce'});
    await context.addInitScript(() => {
      window.__zhihuiAcceptance = [];
      const receipt = (id, status, transport) => {
        if (!id) return;
        requestAnimationFrame(() => requestAnimationFrame(() => {
          window.__zhihuiAcceptance.push({id, status, transport});
        }));
      };
      // Axios currently uses XHR. Preserve native behavior and only observe the
      // explicitly tagged fixture responses after the app's loadend handlers.
      const nativeOpen = XMLHttpRequest.prototype.open;
      XMLHttpRequest.prototype.open = function(...args) {
        this.addEventListener('loadend', () => {
          receipt(this.getResponseHeader('x-zhihui-acceptance'), this.status, 'xhr');
        }, {once: true});
        return nativeOpen.apply(this, args);
      };
      // Retain the same body-consumption boundary if the API switches adapters.
      const nativeFetch = window.fetch;
      window.fetch = async function(...args) {
        const response = await nativeFetch.apply(this, args);
        const id = response.headers.get('x-zhihui-acceptance');
        if (id) for (const method of ['json', 'text']) {
          const read = response[method].bind(response);
          response[method] = async (...readArgs) => {
            const body = await read(...readArgs);
            receipt(id, response.status, 'fetch');
            return body;
          };
        }
        return response;
      };
    });
    const sameOrigin = route => {
      if (new URL(route.request().url()).origin === origin) return true;
      result.blockedRequests.push(route.request().url());
      return false;
    };
    await context.route('**/*', route => {
      if (!sameOrigin(route)) return route.abort();
      if (new URL(route.request().url()).pathname === '/api/platforms') {
        return route.fulfill({json: {platforms: [{id: 'workbuddy', name: 'WorkBuddy', upstream_id: 0,
          readonly: false, enabled: true, capabilities: {}, note: 'Synthetic active platform'}], total: 1}});
      }
      return route.continue();
    });
    const page = await context.newPage();
    page.setDefaultTimeout(15000);
    page.on('pageerror', error => result.errors.push(error.message));
    const expectedHttpFailures = new WeakMap();
    page.on('response', response => {
      if (response.status() >= 400 && expectedHttpFailures.get(response.request()) !== response.status()) {
        result.httpFailures.push({url: response.url(), status: response.status()});
      }
    });
    const assertHealthy = () => {
      assert.deepEqual(result.errors, [], 'uncaught browser errors');
      assert.deepEqual(result.httpFailures, [], 'unexpected HTTP errors or missing static/API fixtures');
      assert.deepEqual(result.blockedRequests, [], 'browser attempted a non-loopback request');
    };
    for (const desktop of [false, true]) {
      const consolePage = await context.newPage();
      await consolePage.addInitScript(isDesktop => {
        localStorage.setItem('zhihui-gateway:sidebar-collapsed', 'true');
        if (isDesktop) window.zhihuiDesktop = {isDesktop: true};
      }, desktop);
      await consolePage.goto(origin + '/dashboard/');
      const dock = consolePage.locator('[data-slot="dock-root"]');
      await dock.locator('a[href="/accounts"]:visible').waitFor();
      assert.equal(await consolePage.locator('.zh-console-sidebar').count(), 0);
      const bounds = await consolePage.locator('#main-content').boundingBox();
      assert.ok(Math.abs(bounds.x + bounds.width / 2 - 720) < 2,
        'manager content must remain centered with an old sidebar preference');
      await consolePage.screenshot({path: path.join(output,
        desktop ? 'electron-manager-layout.png' : 'browser-manager-layout.png')});
      await dock.locator('a[href="/accounts"]:visible').click();
      await consolePage.waitForURL(/\/accounts\/?$/);
      await consolePage.setViewportSize({width: 390, height: 844});
      await consolePage.locator('[data-slot="dock-mobile-toggle"]').click();
      await dock.locator('a[href="/dashboard"]:visible').waitFor();
      await consolePage.close();
      result.scenarios.push((desktop ? 'Electron' : 'browser')
        + ' restores the centered manager layout and desktop/mobile dock with old sidebar preferences');
    }
    const cfgEntered = deferred(), cfgRelease = deferred(), cfgRequests = [], apiCalls = [];
    let gatewayLimit = null;
    const gatewayLimitWrites = [];
    let firstByteTimeout = null;
    const firstByteWrites = [];
    await page.route('**/api/settings/gateway-first-byte-timeout*', async route => {
      if (!sameOrigin(route)) return route.abort();
      if (route.request().method() === 'PUT') {
        firstByteTimeout = route.request().postDataJSON().seconds;
        firstByteWrites.push(firstByteTimeout);
      }
      await route.fulfill({json: {configured_seconds: firstByteTimeout, deployment_seconds: 300,
        effective_seconds: Math.min(firstByteTimeout ?? 300, 300), minimum_seconds: 30, maximum_seconds: 600}});
    });
    await page.route('**/api/settings/gateway-body-limit*', async route => {
      if (!sameOrigin(route)) return route.abort();
      if (route.request().method() === 'PUT') {
        gatewayLimit = route.request().postDataJSON().max_body_mb;
        gatewayLimitWrites.push(gatewayLimit);
      }
      await route.fulfill({json: {configured_mb: gatewayLimit, deployment_mb: 64, effective_mb: gatewayLimit ?? 64}});
    });
    await page.route('**/api/**', async route => {
      if (!sameOrigin(route)) return route.abort();
      const url = new URL(route.request().url());
      apiCalls.push(url.pathname);
      if (url.pathname === '/api/settings/upstream') {
        const request = heldRequest(page, route.request(), 'obsolete upstream configuration');
        held.push(request); cfgRequests.push(request);
        expectedHttpFailures.set(route.request(), 503);
        cfgEntered.resolve();
        await cfgRelease.promise;
        await fulfillHeld(route, request, {status: 503, json: {detail: 'Synthetic upstream unavailable'}});
      } else if (url.pathname === '/api/budgets/review') {
        await route.fulfill({json: {items: [], next_cursor: null, scanned_rows: 0,
          usage_unknown_is_zero: false, scope: 'main-supplier-usage-not-customer-wallet'}});
      } else if (url.pathname === '/api/logs/retention/status') {
        await route.fulfill({json: {enabled: false, sampled: false, ok: null,
          fresh: false, age_seconds: null, deleted_rows: 0}});
      } else await route.fallback();
    });
    await page.goto(origin + '/settings/upstream/');
    await observed(cfgEntered);
    await page.locator('a[href="/settings/users/"], a[href="/settings/users"]').first().click();
    await page.getByRole('table').waitFor();
    cfgRelease.resolve();
    await Promise.all(cfgRequests.map(request => consumedHeld(page, request, result)));
    assert.equal(await page.getByRole('table').isVisible(), true);
    assertHealthy();
    result.scenarios.push('users remain usable after obsolete upstream requests settle; terminals recorded separately');
    await readyResponses(page, origin, ['/api/settings/model-map'], () => page.goto(origin + '/settings/models/'));
    await page.getByText(zh.settings.mapNewAlias, {exact: true}).waitFor();
    await assertEnabled(page.getByPlaceholder('gpt-4o-mini', {exact: true}));
    assertHealthy();
    result.scenarios.push('model-map settings load independently of upstream configuration');
    const cfgCalls = apiCalls.filter(name => name === '/api/settings/upstream').length;
    const tabApis = {
      tokens: ['/api/tokens'], backup: ['/api/settings/pg-sync'],
      system: ['/api/system/versions', '/api/system/update-status', '/api/system/check-update',
        '/api/system/configuration', '/api/system/config', '/api/budgets/review', '/api/logs/retention/status'],
      about: [],
    };
    for (const tab of ['tokens', 'backup', 'system', 'about']) {
      const responses = await readyResponses(page, origin, tabApis[tab], () => page.goto(origin + '/settings/' + tab + '/'));
      if (tab === 'tokens') {
        await page.getByText(zh.settings.tokensNew, {exact: true}).waitFor();
        await page.getByText(zh.settings.tokensEmpty, {exact: true}).waitFor();
        await assertEnabled(page.locator('main').getByRole('textbox'));
      } else if (tab === 'backup') {
        await page.getByText(zh.pgSync.title, {exact: true}).waitFor();
        await assertEnabled(page.locator('#pg-host'));
        assert.equal(await page.locator('#pg-port').inputValue(), '5432');
      } else if (tab === 'system') {
        const releaseCenter = page.locator('[data-slot="zhihui-release-center"]');
        await releaseCenter.getByRole('heading', {name: zh.releaseCenter.title, exact: true}).waitFor();
        const versions = await responses.find(response => new URL(response.url()).pathname === '/api/system/versions').json();
        assert.equal(typeof versions.product.version, 'string');
        assert.ok(versions.product.version.length > 0);
        await releaseCenter.getByText(versions.product.version, {exact: true}).waitFor();
        await page.getByText(zh.budgetReview.empty, {exact: true}).waitFor();
        await page.getByText(zh.budgetReview.archiveDisabled, {exact: true}).waitFor();
      } else await page.getByText(zh.settings.aboutDesc, {exact: true}).waitFor();
      await page.waitForLoadState('networkidle');
      assertHealthy();
      assert.equal(apiCalls.filter(name => name === '/api/settings/upstream').length, cfgCalls);
    }
    await page.screenshot({path: path.join(output, 'independent-settings.png'), fullPage: false});
    result.scenarios.push('tokens, backup, system and about do not depend on the upstream endpoint');
    await page.unroute('**/api/**');

    const detailEntered = deferred(), delayedDetail = deferred(), detailRequests = [];
    const filterEntered = deferred(), delayedFilter = deferred(), filterRequests = [];
    const record = (id, model = 'model-' + id) => ({request_id: id, ts: 1793200000, status: 200, model,
      latency_ms: 10, size: 1, truncated: false});
    await page.route('**/api/traffic**', async route => {
      if (!sameOrigin(route)) return route.abort();
      const url = new URL(route.request().url());
      if (url.pathname === '/api/traffic/status') {
        return route.fulfill({json: {enabled: true, desired: true, effective: true,
          retention_hours: 24, max_records: 5000, limit_bytes: 1000, counter: {}, queued: 0, dir: 'synthetic'}});
      }
      if (url.pathname === '/api/traffic') {
        if (url.searchParams.get('status') === 'error') {
          const request = heldRequest(page, route.request(), 'obsolete traffic filter');
          held.push(request); filterRequests.push(request);
          filterEntered.resolve();
          await delayedFilter.promise;
          await fulfillHeld(route, request, {json: {enabled: true, records: [record('stale', 'stale-filter')]}});
          return;
        }
        const records = url.searchParams.get('status') === 'ok' ? [record('current')] : [record('A'), record('B')];
        return route.fulfill({json: {enabled: true, records}});
      }
      const id = url.pathname.split('/').at(-1);
      const payload = {json: {...record(id), path: '/v1/chat/completions',
        client: {marker: 'detail-' + id}, gateway: {}, response: {}, diff: []}};
      if (id === 'A') {
        const request = heldRequest(page, route.request(), 'closed traffic detail');
        held.push(request); detailRequests.push(request);
        detailEntered.resolve(); await delayedDetail.promise;
        await fulfillHeld(route, request, payload);
      } else await route.fulfill(payload);
    });
    await page.goto(origin + '/traffic/');
    await page.getByRole('row').filter({hasText: 'model-A'}).click();
    await page.getByRole('dialog').waitFor();
    await observed(detailEntered);
    await page.getByRole('button', {name: '关闭', exact: true}).click();
    await page.getByRole('dialog').waitFor({state: 'hidden'});
    await page.getByRole('row').filter({hasText: 'model-B'}).click();
    await page.getByRole('dialog').getByText(/detail-B/).waitFor();
    delayedDetail.resolve();
    const detailTerminals = await Promise.all(detailRequests.map(request => consumedHeld(page, request, result)));
    assert.ok(detailTerminals.every(terminal => terminal === 'cancelled'), 'closing detail must cancel its owned request');
    assert.doesNotMatch(await page.getByRole('dialog').innerText(), /detail-A/);
    assert.match(await page.getByRole('dialog').innerText(), /detail-B/);
    await page.screenshot({path: path.join(output, 'traffic-owned-detail.png'), fullPage: false});
    await page.getByRole('button', {name: '关闭', exact: true}).click();
    await page.getByRole('dialog').waitFor({state: 'hidden'});
    result.scenarios.push('closing a slow detail cancels its transport and preserves the next selection; non-cancellable races are covered by component tests');
    await page.getByRole('button', {name: '只看失败', exact: true}).click();
    await observed(filterEntered);
    await page.getByRole('button', {name: '只看成功', exact: true}).click();
    await page.getByRole('row').filter({hasText: 'model-current'}).waitFor();
    delayedFilter.resolve();
    await Promise.all(filterRequests.map(request => consumedHeld(page, request, result)));
    assert.doesNotMatch(await page.getByRole('table').innerText(), /stale-filter/);
    assert.match(await page.getByRole('table').innerText(), /model-current/);
    result.scenarios.push('obsolete filter requests settle before current rows are asserted; terminals recorded separately');
    const saveEntered = deferred(), saveRelease = deferred();
    const writes = [];
    let saveRequest;
    let config = {available: true, schedule: {checkin_enabled: true},
      features: {sanitize_blacklist_fingerprints: true}};
    await page.route('**/api/settings/upstream*', async route => {
      if (!sameOrigin(route)) return route.abort();
      if (route.request().method() === 'POST') {
        const body = route.request().postDataJSON();
        writes.push(body);
        saveRequest = heldRequest(page, route.request(), 'upstream save with newer draft');
        held.push(saveRequest);
        saveEntered.resolve();
        await saveRelease.promise;
        config = {...config, schedule: {...config.schedule, ...body.schedule}};
        await fulfillHeld(route, saveRequest, {json: {ok: true}});
      } else await route.fulfill({json: config});
    });
    await readyResponses(page, origin, ['/api/settings/upstream'], () => page.goto(origin + '/settings/upstream/'));
    const limitPanel = page.getByRole('region', {name: zh.settings.gatewayBodyLimit, exact: true});
    const limitInput = limitPanel.getByRole('spinbutton', {name: zh.settings.gatewayBodyLimitInput, exact: true});
    const saveLimit = limitPanel.getByRole('button', {name: zh.common.save, exact: true});
    await limitInput.fill('32');
    await saveLimit.click();
    await limitPanel.getByText(zh.settings.gatewayBodyLimitCurrent.replace('{size}', '32'), {exact: true}).waitFor();
    await readyResponses(page, origin, ['/api/settings/gateway-body-limit'], () => page.reload());
    await limitPanel.getByText(zh.settings.gatewayBodyLimitCurrent.replace('{size}', '32'), {exact: true}).waitFor();
    assert.equal(await limitInput.inputValue(), '32');
    await limitInput.fill('');
    await saveLimit.click();
    await limitPanel.getByText(zh.settings.gatewayBodyLimitCurrent.replace('{size}', '64'), {exact: true}).waitFor();
    assert.deepEqual(gatewayLimitWrites, [32, null]);
    result.scenarios.push('administrators can save and reset the gateway request body limit');
    const firstBytePanel = page.getByRole('region', {name: zh.settings.gatewayFirstByteTimeout, exact: true});
    const firstByteInput = firstBytePanel.getByRole('spinbutton', {name: zh.settings.gatewayFirstByteTimeoutInput, exact: true});
    const saveFirstByte = firstBytePanel.getByRole('button', {name: zh.common.save, exact: true});
    await firstByteInput.fill('120');
    await saveFirstByte.click();
    await firstBytePanel.getByText(zh.settings.gatewayFirstByteTimeoutCurrent.replace('{seconds}', '120'), {exact: true}).waitFor();
    await readyResponses(page, origin, ['/api/settings/gateway-first-byte-timeout'], () => page.reload());
    assert.equal(await firstByteInput.inputValue(), '120');
    await firstByteInput.fill('');
    await saveFirstByte.click();
    await firstBytePanel.getByText(zh.settings.gatewayFirstByteTimeoutCurrent.replace('{seconds}', '300'), {exact: true}).waitFor();
    assert.deepEqual(firstByteWrites, [120, null]);
    result.scenarios.push('first-byte waiting settings survive refresh and clearing follows deployment');
    const checkin = page.getByRole('switch', {name: '自动签到', exact: true});
    const fingerprint = page.getByRole('switch', {name: '出站请求指纹脱敏', exact: true});
    const schedule = page.getByText('定时任务', {exact: true})
      .locator('xpath=ancestor::div[contains(@class, "bg-muted")][1]');
    await checkin.click();
    await fingerprint.click();
    await schedule.getByRole('button', {name: zh.common.save, exact: true}).click();
    await observed(saveEntered);
    assert.deepEqual(writes, [{schedule: {checkin_enabled: false}}]);
    // Returning to the old value is still a newer edit than the held write.
    await checkin.click();
    const refreshed = page.waitForResponse(response => response.request().method() === 'GET'
      && new URL(response.url()).pathname === '/api/settings/upstream');
    saveRelease.resolve();
    const fresh = await refreshed;
    assert.equal(fresh.status(), 200);
    assert.equal(await observed({promise: fresh.finished()}), null);
    await consumedHeld(page, saveRequest, result);
    await rendered(page);
    assert.equal(await checkin.isChecked(), true);
    assert.equal(await fingerprint.isChecked(), false);
    await assertEnabled(schedule.getByRole('button', {name: zh.common.save, exact: true}));
    assert.equal(await schedule.getByRole('button', {name: zh.settings.revert, exact: true}).isVisible(), true);
    await page.screenshot({path: path.join(output, 'upstream-draft-preservation.png'), fullPage: false});
    result.scenarios.push('saving one card preserves other drafts and typing during the save, including a return to the old baseline');
    const tokenReadEntered = deferred(), tokenReadRelease = deferred();
    const tokenCreateEntered = deferred(), tokenCreateRelease = deferred(), tokenRefreshFailed = deferred();
    let tokenReads = 0, failedTokenRead, tokenCreation, failedTokenRefresh;
    const tokenWrites = [];
    const row = {id: 91, name: 'browser-synthetic-token', prefix: 'wb_synthetic', scope: 'readonly',
      enabled: true, expires_at: null, created_at: 1, created_by: 'synthetic-admin', last_used_at: null, last_used_ip: null};
    const secret = 'synthetic-browser-created-token-never-production';
    await page.route('**/api/tokens*', async route => {
      if (!sameOrigin(route)) return route.abort();
      if (route.request().method() === 'POST') {
        tokenWrites.push(route.request().postDataJSON());
        tokenCreation = heldRequest(page, route.request(), 'management token creation');
        held.push(tokenCreation); tokenCreateEntered.resolve();
        await tokenCreateRelease.promise;
        await fulfillHeld(route, tokenCreation, {json: {...row, token: secret}});
        return;
      }
      tokenReads++;
      if (tokenReads === 1 || tokenReads === 3) {
        const request = heldRequest(page, route.request(), 'failed management token list');
        held.push(request); expectedHttpFailures.set(route.request(), 503);
        if (tokenReads === 1) {
          failedTokenRead = request; tokenReadEntered.resolve(); await tokenReadRelease.promise;
        } else {
          failedTokenRefresh = request; tokenRefreshFailed.resolve();
        }
        await fulfillHeld(route, request, {status: 503, json: {detail: 'Synthetic token list unavailable'}});
      } else await route.fulfill({json: tokenReads >= 4 ? [row] : []});
    });
    await page.goto(origin + '/settings/tokens/'); await observed(tokenReadEntered); await rendered(page);
    assert.equal(await page.getByText(zh.settings.tokensEmpty, {exact: true}).count(), 0);
    tokenReadRelease.resolve(); await consumedHeld(page, failedTokenRead, result);
    assert.equal(await page.getByText(zh.state.loadFailed, {exact: true}).isVisible(), true);
    assert.equal(await page.getByText(zh.settings.tokensEmpty, {exact: true}).count(), 0);
    await readyResponses(page, origin, ['/api/tokens'], () => page.getByRole('button', {name: zh.state.retry, exact: true}).click());
    await page.getByText(zh.settings.tokensEmpty, {exact: true}).waitFor();
    const tokenName = page.getByLabel(zh.settings.tokensName, {exact: true});
    await tokenName.fill(row.name);
    const createToken = page.getByRole('button', {name: zh.keys.create, exact: true});
    await createToken.click(); await observed(tokenCreateEntered); await rendered(page);
    assert.equal(await createToken.isDisabled(), true);
    assert.equal(await tokenName.isDisabled(), true);
    assert.deepEqual(tokenWrites, [{name: row.name, scope: 'readonly', expires_at: null}]);
    tokenCreateRelease.resolve(); await observed(tokenRefreshFailed);
    await Promise.all([consumedHeld(page, tokenCreation, result), consumedHeld(page, failedTokenRefresh, result)]);
    await page.getByText(secret, {exact: true}).waitFor();
    assert.equal(await page.getByText(zh.state.loadFailed, {exact: true}).isVisible(), true);
    assert.equal(await page.getByText(zh.settings.tokensEmpty, {exact: true}).count(), 0);
    await assertEnabled(createToken);
    await readyResponses(page, origin, ['/api/tokens'], () => page.getByRole('button', {name: zh.state.retry, exact: true}).click());
    await page.getByRole('cell', {name: row.name, exact: true}).waitFor();
    assert.equal(await page.getByText(secret, {exact: true}).isVisible(), true);
    await page.screenshot({path: path.join(output, 'management-token-recovery.png'), fullPage: false});
    result.scenarios.push('token list failures stay unknown with retry; creation remains successful when its list refresh fails');
    const noteEntered = deferred(), noteRelease = deferred();
    let savedNote;
    const dialogAccounts = ['A', 'B'].map(suffix => ({file: `dialog-${suffix}.json`, uid: `dialog-${suffix}`,
      nickname: `dialog-${suffix}`, note: `stored-${suffix}`, realm: 'cn', enterprise_id: '',
      expires_at: 1900000000, is_expired: false, remain_seconds: 9999999, credits: 10,
      healthy: true, disabled: false, cooling: false, in_pool: true, success_count: 1, source: 'file'}));
    await page.route(/\/api\/accounts(?:\/|\?|$)/, async route => {
      if (!sameOrigin(route)) return route.abort();
      const url = new URL(route.request().url());
      if (url.pathname === '/api/accounts/dialog-A.json/note') {
        assert.equal(route.request().method(), 'PUT');
        assert.deepEqual(route.request().postDataJSON(), {note: 'saved-A'});
        savedNote = heldRequest(page, route.request(), 'account note from a closed dialog');
        held.push(savedNote); noteEntered.resolve(); await noteRelease.promise;
        await fulfillHeld(route, savedNote, {json: {ok: true, note: 'saved-A'}});
      } else if (url.pathname === '/api/accounts') {
        await route.fulfill({json: {accounts: dialogAccounts, total: 2, manageable: true,
          pool_available: true, upstream: {id: null, name: 'Synthetic local group', is_default: true}}});
      } else if (url.pathname === '/api/accounts/credits-cached') {
        await route.fulfill({json: {total: 2, succeeded: 2, credits: {'dialog-A': 10, 'dialog-B': 10},
          meta: {}, failed: [], provider_called: false}});
      } else await route.fallback();
    });
    await readyResponses(page, origin, ['/api/accounts'], () => page.goto(origin + '/accounts/'));
    const accountA = page.getByRole('row').filter({hasText: 'dialog-A'});
    const accountB = page.getByRole('row').filter({hasText: 'dialog-B'});
    await accountA.getByTitle(zh.accounts.noteEditTitle, {exact: true}).click();
    await page.getByRole('dialog').getByPlaceholder(zh.accounts.notePlaceholder, {exact: true}).fill('saved-A');
    await page.getByRole('dialog').getByRole('button', {name: zh.common.save, exact: true}).click();
    await observed(noteEntered);
    await page.keyboard.press('Escape'); await page.getByRole('dialog').waitFor({state: 'hidden'});
    await accountB.getByTitle(zh.accounts.noteEditTitle, {exact: true}).click();
    await page.getByRole('dialog').getByPlaceholder(zh.accounts.notePlaceholder, {exact: true}).fill('draft-B');
    noteRelease.resolve(); await consumedHeld(page, savedNote, result);
    assert.equal(await page.getByRole('dialog').getAttribute('data-state'), 'open');
    assert.equal(await page.getByRole('dialog').isVisible(), true);
    assert.equal(await page.getByRole('dialog').getByPlaceholder(zh.accounts.notePlaceholder, {exact: true}).inputValue(), 'draft-B');
    await assertEnabled(page.getByRole('dialog').getByRole('button', {name: zh.common.save, exact: true}));
    await page.screenshot({path: path.join(output, 'account-note-owned-dialog.png'), fullPage: false});
    await page.keyboard.press('Escape'); await page.getByRole('dialog').waitFor({state: 'hidden'});
    result.scenarios.push('a completed save from a closed account dialog cannot close a newer account dialog or discard its draft');
    const taskReadEntered = deferred(), taskReadRelease = deferred();
    const taskPollEntered = deferred(), taskPollRelease = deferred();
    let taskReads = 0, failedTaskRead, olderTaskPoll;
    let taskRunning = true;
    const taskSnapshot = running => ({running, available: true, mode: 'preview', target: 'ALL',
      started_at: 1, finished_at: running ? 0 : 2, exit_code: running ? null : 0,
      timed_out: false, error: '', lines: [], tasks: [], unavailable_reason: '', schedule: {enabled: false, hours: []}});
    await page.route(/\/api\/task-run(?:\/|\?|$)/, async route => {
      if (!sameOrigin(route)) return route.abort();
      const url = new URL(route.request().url());
      if (url.pathname.endsWith('/stop')) {
        assert.equal(route.request().method(), 'POST'); taskRunning = false;
        await route.fulfill({json: {ok: true, message: '已停止'}}); return;
      }
      assert.equal(route.request().method(), 'GET', 'acceptance must never start a real task');
      taskReads++;
      if (taskReads === 1) {
        failedTaskRead = heldRequest(page, route.request(), 'initial task status failure');
        held.push(failedTaskRead); expectedHttpFailures.set(route.request(), 503);
        taskReadEntered.resolve(); await taskReadRelease.promise;
        await fulfillHeld(route, failedTaskRead, {status: 503, json: {detail: 'Synthetic task status unavailable'}});
      } else if (taskReads === 3) {
        olderTaskPoll = heldRequest(page, route.request(), 'obsolete running task poll');
        held.push(olderTaskPoll); taskPollEntered.resolve(); await taskPollRelease.promise;
        await fulfillHeld(route, olderTaskPoll, {json: taskSnapshot(true)});
      } else await route.fulfill({json: taskSnapshot(taskRunning)});
    });
    await page.goto(origin + '/tasks/'); await observed(taskReadEntered); await rendered(page);
    const previewTask = page.getByRole('button', {name: zh.tasks.runPreview, exact: true});
    assert.equal(await previewTask.isDisabled(), true);
    taskReadRelease.resolve(); await consumedHeld(page, failedTaskRead, result);
    assert.equal(await page.getByText(zh.state.loadFailed, {exact: true}).isVisible(), true);
    assert.equal(await previewTask.isDisabled(), true);
    await readyResponses(page, origin, ['/api/task-run'], () => page.getByRole('button', {name: zh.state.retry, exact: true}).click());
    const stopTask = page.getByRole('button', {name: zh.tasks.runStop, exact: true});
    await assertEnabled(stopTask); await observed(taskPollEntered);
    const stopped = page.waitForResponse(response => response.request().method() === 'GET'
      && new URL(response.url()).pathname === '/api/task-run');
    await stopTask.click();
    const stoppedStatus = await stopped;
    assert.equal(stoppedStatus.status(), 200);
    assert.equal(await observed({promise: stoppedStatus.finished()}), null);
    await rendered(page); taskPollRelease.resolve();
    assert.equal(await consumedHeld(page, olderTaskPoll, result), 'cancelled');
    await assertEnabled(previewTask);
    assert.equal(await page.getByRole('button', {name: zh.tasks.runStop, exact: true}).count(), 0);
    assert.equal(await page.getByText(zh.state.loadFailed, {exact: true}).count(), 0);
    await page.screenshot({path: path.join(output, 'task-status-owned-read.png'), fullPage: false});
    result.scenarios.push('unknown task status blocks starts and supports retry; stopping cancels an older poll and keeps the stopped state');
    assertHealthy();
    result.ok = true;
    fs.writeFileSync(path.join(output, 'acceptance.json'), JSON.stringify(result, null, 2));
    console.log(JSON.stringify(result));
  } catch (error) {
    result.ok = false;
    result.failure = error.message;
    const failedPage = browser?.contexts()[0]?.pages()[0];
    if (failedPage) {
      result.failedPage = failedPage.url();
      try {await failedPage.screenshot({path: path.join(output, 'failure.png')});}
      catch { /* Keep the original failure if the browser itself has exited. */ }
    }
    fs.writeFileSync(path.join(output, 'acceptance.json'), JSON.stringify(result, null, 2));
    throw error;
  } finally {
    for (const request of held) request.cleanup();
    try {if (browser) await browser.close();}
    finally {server.kill('SIGTERM');}
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
