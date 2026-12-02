const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

// Execute the production components. The deterministic hook scheduler lets us
// settle real event handlers in hostile order without a browser or a provider.
const root = path.resolve(__dirname, '..');
const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
}
function hooks() {
  const slots = [];
  let cursor = 0, pending = [];
  const same = (a, b) => a && b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  const react = {
    useState(initial) {
      const index = cursor++;
      slots[index] ??= {value: typeof initial === 'function' ? initial() : initial};
      return [slots[index].value, value => { slots[index].value = typeof value === 'function' ? value(slots[index].value) : value; }];
    },
    useRef(initial) { const index = cursor++; slots[index] ??= {current: initial}; return slots[index]; },
    useId() { const index = cursor++; return `fixture-${index}`; },
    useCallback(callback, deps) {
      const index = cursor++;
      if (!same(slots[index]?.deps, deps)) slots[index] = {value: callback, deps};
      return slots[index].value;
    },
    useMemo(factory, deps) {
      const index = cursor++;
      if (!same(slots[index]?.deps, deps)) slots[index] = {value: factory(), deps};
      return slots[index].value;
    },
    useEffect(effect, deps) {
      const index = cursor++;
      if (!same(slots[index]?.deps, deps)) pending.push(() => {
        slots[index]?.cleanup?.(); slots[index] = {deps, effect, cleanup: effect()};
      });
    },
  };
  react.useLayoutEffect = react.useEffect;
  return {
    react,
    render(fn) { cursor = 0; return fn(); },
    effects() { const work = pending; pending = []; work.forEach(fn => fn()); },
    unmount() { slots.forEach(slot => slot?.cleanup?.()); },
    snapshot() { return slots.map(slot => slot?.value); },
  };
}
const jsx = (type, props) => ({type, props});
const components = new Proxy({}, {get: (_target, key) => key});
function load(relative, mocks = {}) {
  const source = fs.readFileSync(path.join(root, relative), 'utf8');
  const code = ts.transpileModule(source, {fileName: relative, compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
  }}).outputText;
  const compiled = {exports: {}};
  const context = {module: compiled, exports: compiled.exports, console, Promise, Error, AbortController,
    require(name) {
      if (name in mocks) return mocks[name];
      if (name.startsWith('@/components/') || name === 'lucide-react') return components;
      throw new Error(`Unmocked dependency: ${name}`);
    }, ...mocks.globals};
  vm.runInNewContext(code, context, {filename: relative});
  return {...compiled.exports, inspect: name => vm.runInNewContext(name, context)};
}
function nodes(tree) {
  if (Array.isArray(tree)) return tree.flatMap(nodes);
  if (!tree || typeof tree !== 'object') return [];
  return [tree, ...['children', 'actions', 'content', 'trigger'].flatMap(key => nodes(tree.props?.[key]))];
}
function common(h, overrides = {}) {
  const t = key => key;
  return {
    react: h.react, 'react/jsx-runtime': {jsx, jsxs: jsx},
    '@/lib/i18n/provider': {useT: () => t, useI18n: () => ({t, tp: t, locale: 'en'})},
    '@/lib/i18n/rich-text': {RichText: 'RichText'},
    '@/lib/toast': {notify: {ok() {}, err() {}, warn() {}}},
    '@/lib/auth-context': {useAuth: () => ({isAdmin: true, role: 'admin', me: {username: 'admin'}})},
    '@/lib/utils': {cn: (...values) => values.filter(Boolean).join(' ')},
    '@/lib/format': {fmtDateTime: String, fmtNumber: String, fmtAgo: String},
    '@/lib/use-now': {useNow: () => Date.now()},
    '@/lib/base-path': {BASE_PATH: '/fixture'},
    ...overrides,
  };
}
const find = (tree, type, predicate = () => true) => {
  const node = nodes(tree).find(node => node.type === type && predicate(node.props));
  assert.ok(node, `Expected ${type}`);
  return node.props;
};
const button = (tree, text) => find(tree, 'Button', props => JSON.stringify(props.children)?.includes(text));

test('readonly task status retry remains outside the disabled command fieldset', async () => {
  const h = hooks(); let reads = 0;
  const {TaskRunnerPanel} = load('components/common/tasks/TaskRunnerPanel.tsx', common(h, {
    '@/lib/auth-context': {useAuth: () => ({isAdmin: false})},
    '@/lib/i18n/taskrun': {translateRunLine: String},
    '@/lib/use-task-run': {useTaskRun: () => ({status: null, busy: false, ready: false,
      canStop: false, error: true, loading: false, confirmFull: false, setConfirmFull() {}, run() {}, stop() {},
      retry: async () => {reads++;}})},
  }));
  const tree = h.render(TaskRunnerPanel);
  const fieldset = nodes(tree).find(node => node.type === 'fieldset');
  const error = nodes(tree).find(node => node.type === 'LoadError');
  assert.equal(fieldset.props.disabled, true); assert.ok(error);
  assert.equal(nodes(fieldset).includes(error), false);
  await error.props.onRetry(); assert.equal(reads, 1); h.unmount();
});

function accountDialogFixture(kind) {
  const h = hooks(), requests = [], notices = [], closes = [], saved = [], formats = [];
  let username = 'admin-one', admin = true, platform = 'workbuddy', realm = 'cn';
  let clock = new Date(2026, 11, 1, 1, 0, 0).getTime();
  class DialogDate extends Date {
    constructor(...args) {super(...(args.length ? args : [clock]));}
    static now() {return clock;}
  }
  const row = suffix => ({file: suffix + '.json', uid: suffix, nickname: suffix,
    note: 'stored ' + suffix, weight: 1, cooling: false});
  const group = id => ({id, name: 'group-' + id, base_url: 'http://127.0.0.1:17863',
    auth_dir: '/synthetic/group-' + id, enabled: true, api_key: '', note: ''});
  const props = {open: true, account: row('A'), upstreamId: null, fromGroupId: 1,
    groups: [group(1), group(9)], editing: group(1), defaultUpstream: group(0),
    onOpenChange: value => {closes.push(value); props.open = value;},
    onSaved: value => saved.push(value ?? kind), onSuccess: () => saved.push(kind), onMoved: () => saved.push(kind)};
  const request = (method, args) => {const work = {...deferred(), method, args}; requests.push(work); return work.promise;};
  const mocks = common(h, {
    '@/lib/auth-context': {useAuth: () => ({isAdmin: admin, me: {username, role: admin ? 'admin' : 'viewer'}})},
    '@/lib/platform-context': {usePlatform: () => ({platform})},
    '@/lib/realm-context': {useRealm: () => ({realm})},
    '@/lib/format': {fmtDateTime: value => {formats.push(value); return String(value);}, fmtRemain: String},
    '@/lib/use-now': {useNow: () => clock},
    '@/lib/toast': {notify: {ok: value => notices.push(value), err: value => notices.push(value), info: value => notices.push(value)}},
    '@/lib/api': {errText: String,
      accountApi: Object.fromEntries(['setNote', 'setWeight', 'forceCooling', 'move'].map(method =>
        [method, (...args) => request(method, args)])),
      upstreamsApi: Object.fromEntries(['create', 'update'].map(method => [method, (...args) => request(method, args)]))},
    globals: {Date: DialogDate},
  });
  let dialogHook;
  mocks['@/lib/use-dialog-form'] = {useDialogForm: options => {
    dialogHook ??= load('lib/use-dialog-form.ts', mocks).useDialogForm;
    return dialogHook(options);
  }};
  const relative = kind === 'upstream' ? 'common/upstreams/UpstreamFormDialog'
    : 'common/accounts/' + {note: 'AccountNoteDialog', weight: 'AccountWeightDialog',
      cooling: 'AccountCoolingDialog', move: 'MoveAccountDialog'}[kind];
  const exported = load('components/' + relative + '.tsx', mocks);
  const component = exported[relative.split('/').at(-1)];
  const render = () => h.render(() => component(props));
  const settle = async () => {render(); h.effects(); await flush(); const tree = render(); h.effects(); return tree;};
  const prepare = () => {
    const tree = render();
    if (kind === 'move') find(tree, 'Select').onValueChange('9');
    else if (kind === 'cooling') find(tree, 'Input', p => p.placeholder === 'accounts.forceCoolingReasonPlaceholder')
      .onChange({target: {value: 'synthetic reason'}});
    else find(tree, 'Input').onChange({target: {value: kind === 'weight' ? '2.5' : 'local draft'}});
  };
  const action = () => nodes(render()).filter(node => node.type === 'Button' && node.props.onClick).at(-1).props;
  const result = () => ({note: 'saved note', weight: 2.5, ok: true, to: {name: 'group-9'}, id: 9, name: 'saved group'});
  return {h, props, requests, notices, closes, saved, formats, row, group, render, settle, prepare, action, result,
    setUsername: value => {username = value;}, setAdmin: value => {admin = value;},
    setPlatform: value => {platform = value;}, setRealm: value => {realm = value;}, setClock: value => {clock = value;}};
}

for (const kind of ['note', 'weight', 'cooling', 'move', 'upstream']) {
test(`${kind} dialog ignores a previous save after closing and opening a different target`, async () => {
  const f = accountDialogFixture(kind); await f.settle(); f.prepare();
  const old = f.action().onClick();
  f.props.open = false; await f.settle();
  f.props.open = true; f.props.account = f.row('B'); f.props.editing = f.group(2); await f.settle(); f.prepare();
  const current = f.action().onClick();
  assert.equal(f.requests.length, 2);
  f.requests[0].resolve(f.result()); await old; await f.settle();
  assert.deepEqual(f.closes, []); assert.deepEqual(f.saved, []); assert.deepEqual(f.notices, []);
  assert.equal(f.props.open, true); assert.equal(f.action().disabled, true);
  f.requests[1].resolve(f.result()); await current; await f.settle();
  assert.deepEqual(f.closes, [false]); assert.equal(f.saved.length, 1);
  f.h.unmount();
});

test(`${kind} dialog rejects duplicate submissions before another render`, async () => {
  const f = accountDialogFixture(kind); await f.settle(); f.prepare();
  const submit = f.action().onClick, first = submit(), second = submit();
  assert.equal(f.requests.length, 1);
  f.requests[0].resolve(f.result()); await Promise.all([first, second]);
  f.h.unmount();
});

test(`${kind} dialog failures after unmount do not notify or close anything`, async () => {
  const f = accountDialogFixture(kind); await f.settle(); f.prepare();
  const pending = f.action().onClick(); f.h.unmount();
  f.requests[0].reject(new Error('synthetic obsolete dialog failure')); await pending;
  assert.deepEqual(f.notices, []); assert.deepEqual(f.closes, []); assert.deepEqual(f.saved, []);
});

test(`${kind} dialog rejects an old submit handler after closing`, async () => {
  const f = accountDialogFixture(kind); await f.settle(); f.prepare();
  const submit = f.action().onClick;
  f.props.open = false; await f.settle(); await submit();
  assert.equal(f.requests.length, 0); assert.deepEqual(f.notices, []);
  f.h.unmount();
});

test(`${kind} dialog current failure retains the draft and permits an explicit retry`, async () => {
  const f = accountDialogFixture(kind); await f.settle(); f.prepare();
  const first = f.action().onClick();
  f.requests[0].reject(new Error('synthetic current dialog failure')); await first; await f.settle();
  assert.equal(f.props.open, true); assert.equal(f.action().disabled, false);
  const second = f.action().onClick(); assert.equal(f.requests.length, 2);
  assert.deepEqual(JSON.parse(JSON.stringify(f.requests[1].args)), JSON.parse(JSON.stringify(f.requests[0].args)));
  f.requests[1].resolve(f.result()); await second;
  assert.deepEqual(f.closes, [false]); assert.equal(f.saved.length, 1);
  f.h.unmount();
});
}

for (const kind of ['note', 'weight', 'cooling', 'move']) {
test(`${kind} dialog distinguishes pools even when their account filenames match`, async () => {
  const f = accountDialogFixture(kind); await f.settle(); f.prepare();
  const old = f.action().onClick();
  f.props.upstreamId = 2; f.props.fromGroupId = 2; await f.settle(); f.prepare();
  const current = f.action().onClick(); assert.equal(f.requests.length, 2);
  assert.equal(f.requests[1].args.at(-1), 2);
  f.requests[0].resolve(f.result()); await old; await f.settle();
  assert.deepEqual(f.closes, []); assert.deepEqual(f.notices, []); assert.equal(f.action().disabled, true);
  f.requests[1].resolve(f.result()); await current;
  assert.deepEqual(f.closes, [false]); f.h.unmount();
});
}

for (const kind of ['note', 'weight', 'upstream']) {
test(`${kind} dialog metadata refresh preserves editing and reopening uses the latest values`, async () => {
  const f = accountDialogFixture(kind); await f.settle(); f.prepare();
  if (kind === 'upstream') find(f.render(), 'Input', p => p.placeholder === 'upstreams.fieldKeyPlaceholder')
    .onChange({target: {value: 'synthetic-draft-key'}});
  f.props.account = {...f.props.account, note: 'server refreshed note', weight: 8};
  f.props.editing = {...f.props.editing, name: 'server refreshed group'};
  await f.settle();
  assert.equal(find(f.render(), 'Input').value, kind === 'weight' ? '2.5' : 'local draft');
  if (kind === 'upstream') assert.equal(find(f.render(), 'Input', p => p.placeholder === 'upstreams.fieldKeyPlaceholder').value,
    'synthetic-draft-key');
  f.props.open = false; await f.settle(); f.props.open = true; await f.settle();
  assert.equal(find(f.render(), 'Input').value, {note: 'server refreshed note', weight: '8', upstream: 'server refreshed group'}[kind]);
  f.h.unmount();
});
}

for (const change of ['identity', 'permission', 'platform', 'realm']) {
test(`dialog writes from an obsolete ${change} cannot close or notify the current context`, async () => {
  const f = accountDialogFixture('note'); await f.settle(); f.prepare();
  const old = f.action().onClick();
  ({identity: () => f.setUsername('admin-two'), permission: () => f.setAdmin(false),
    platform: () => f.setPlatform('doubaowork'), realm: () => f.setRealm('global')})[change]();
  await f.settle();
  f.requests[0].resolve(f.result()); await old; await f.settle();
  assert.deepEqual(f.closes, []); assert.deepEqual(f.notices, []); assert.deepEqual(f.saved, []);
  if (change === 'permission') {
    assert.equal(f.action().disabled, true); await f.action().onClick(); assert.equal(f.requests.length, 1);
  }
  f.h.unmount();
});
}

test('upstream creation follows late defaults while retaining the name and credential draft', async () => {
  const f = accountDialogFixture('upstream'); f.props.editing = null; f.props.defaultUpstream = null;
  await f.settle(); f.prepare();
  find(f.render(), 'Input', p => p.placeholder === 'upstreams.fieldKeyPlaceholder')
    .onChange({target: {value: 'synthetic-new-group-key'}});
  f.props.defaultUpstream = f.group(0); await f.settle();
  assert.equal(find(f.render(), 'Input').value, 'local draft');
  assert.equal(find(f.render(), 'Input', p => p.placeholder === 'http://127.0.0.1:7863').value, f.group(0).base_url);
  const pending = f.action().onClick();
  const body = f.requests[0].args[0];
  assert.equal(f.requests[0].method, 'create'); assert.equal(body.api_key, 'synthetic-new-group-key');
  assert.equal(body.base_url, f.group(0).base_url); assert.match(body.auth_dir, /^\/synthetic\//);
  assert.equal('baseTouched' in body, false); assert.equal('dirTouched' in body, false);
  f.requests[0].resolve(f.result()); await pending; f.h.unmount();
});

test('upstream default refresh never overwrites a manually entered URL or account directory', async () => {
  const f = accountDialogFixture('upstream'); f.props.editing = null; await f.settle(); f.prepare();
  find(f.render(), 'Input', p => p.placeholder === 'http://127.0.0.1:7863')
    .onChange({target: {value: 'http://127.0.0.1:17999'}});
  find(f.render(), 'Input', p => p.placeholder === 'upstreams.fieldDirPlaceholder')
    .onChange({target: {value: '/synthetic/manual-directory'}});
  f.props.defaultUpstream = {...f.group(0), base_url: 'http://127.0.0.1:17888', auth_dir: '/different/root/auths'};
  await f.settle(); const pending = f.action().onClick();
  assert.equal(f.requests[0].args[0].base_url, 'http://127.0.0.1:17999');
  assert.equal(f.requests[0].args[0].auth_dir, '/synthetic/manual-directory');
  f.requests[0].resolve(f.result()); await pending; f.h.unmount();
});

test('closing an upstream form purges its credential draft before effects', async () => {
  const f = accountDialogFixture('upstream'); await f.settle();
  find(f.render(), 'Input', p => p.placeholder === 'upstreams.fieldKeyPlaceholder')
    .onChange({target: {value: 'synthetic-private-upstream-draft'}});
  assert.match(JSON.stringify(f.h.snapshot()), /synthetic-private-upstream-draft/);
  f.props.open = false; f.render();
  assert.doesNotMatch(JSON.stringify(f.h.snapshot()), /synthetic-private-upstream-draft/);
  f.h.effects(); f.h.unmount();
});

test('weight validation failure releases the dialog without sending an invalid mutation', async () => {
  const f = accountDialogFixture('weight'); await f.settle();
  find(f.render(), 'Input').onChange({target: {value: '101'}}); await f.action().onClick(); await f.settle();
  assert.equal(f.requests.length, 0); assert.equal(f.action().disabled, false); assert.equal(f.props.open, true);
  f.prepare(); const retry = f.action().onClick();
  assert.equal(f.requests[0].args[1], 2.5); f.requests[0].resolve(f.result()); await retry; f.h.unmount();
});

test('a rejected cooling response stays open and releases the current dialog for retry', async () => {
  const f = accountDialogFixture('cooling'); await f.settle(); f.prepare();
  const pending = f.action().onClick();
  f.requests[0].resolve({ok: false, message: 'synthetic cooling rejected'}); await pending; await f.settle();
  assert.equal(f.props.open, true); assert.equal(f.action().disabled, false); assert.deepEqual(f.closes, []);
  assert.deepEqual(f.notices, ['synthetic cooling rejected']); f.h.unmount();
});

test('next-four cooling computes its duration when submitted, including between clock ticks', async () => {
  const f = accountDialogFixture('cooling'); await f.settle();
  button(f.render(), 'accounts.forceCoolingNext4AM').onClick(); await f.settle();
  const submit = f.action().onClick;
  f.setClock(new Date(2026, 11, 1, 2, 0, 0).getTime());
  const pending = submit();
  assert.equal(f.requests[0].args[1].duration_seconds, 2 * 3600);
  f.requests[0].resolve(f.result()); await pending; f.h.unmount();
});

test('an existing cooling deadline stays anchored while the visible clock advances', async () => {
  const f = accountDialogFixture('cooling');
  f.props.account = {...f.props.account, cooling: true, cool_remaining_sec: 7200};
  f.props.observedAt = new Date(2026, 11, 1, 1, 0, 0).getTime();
  await f.settle(); f.formats.length = 0;
  f.setClock(new Date(2026, 11, 1, 2, 0, 0).getTime()); f.render();
  assert.ok(f.formats.includes(new Date(2026, 11, 1, 3, 0, 0).getTime()));
  f.h.unmount();
});

function tokensFixture() {
  const h = hooks(), reads = [], creates = [], changes = [], removals = [], notices = [];
  let username = 'admin-one', admin = true;
  const enqueue = (queue, body) => {const work = {...deferred(), body}; queue.push(work); return work.promise;};
  const {TokensPanel} = load('components/common/settings/TokensPanel.tsx', common(h, {
    '@/lib/auth-context': {useAuth: () => ({isAdmin: admin, me: {username, role: admin ? 'admin' : 'viewer'}})},
    '@/lib/use-async-data': liveAsyncHook(h),
    '@/lib/toast': {notify: {ok: value => notices.push(value), err: value => notices.push(value)}},
    '@/lib/api': {errText: String, tokenApi: {
      list: () => enqueue(reads), create: body => enqueue(creates, body),
      update: (id, body) => enqueue(changes, {id, ...body}), remove: id => enqueue(removals, {id}),
    }},
  }));
  const render = () => h.render(TokensPanel);
  const settle = async () => {render(); h.effects(); await flush(); const tree = render(); h.effects(); return tree;};
  const ready = async (rows = []) => {await settle(); reads[0].resolve(rows); await settle();};
  const name = value => find(render(), 'Input', props => props.className === 'bg-background')
    .onChange({target: {value}});
  return {h, reads, creates, changes, removals, notices, render, settle, ready, name,
    setUsername: value => {username = value;}, setAdmin: value => {admin = value;}};
}
const tokenRow = (id, name = 'synthetic-token') => ({id, name, prefix: 'wb_test_', scope: 'readonly',
  enabled: true, expires_at: null, created_at: 1, created_by: 'admin-one', last_used_at: null, last_used_ip: null});

test('management token loading and failed reads never claim a successful empty list', async () => {
  const f = tokensFixture(); const pending = await f.settle();
  assert.equal(nodes(pending).some(node => node.type === 'EmptyState'), false);
  f.reads[0].reject(new Error('synthetic list failure')); const failed = await f.settle();
  assert.equal(nodes(failed).some(node => node.type === 'LoadError'), true);
  assert.equal(nodes(failed).some(node => node.type === 'EmptyState'), false);
  f.h.unmount();
});

test('management token creation rejects duplicate clicks before another render', async () => {
  const f = tokensFixture(); await f.ready(); f.name('one real creation');
  const create = button(f.render(), 'keys.create').onClick;
  const first = create(), second = create();
  assert.equal(f.creates.length, 1);
  f.creates[0].resolve({...tokenRow(1), token: 'synthetic-created-once'}); await flush();
  f.reads.at(-1).resolve([]); await Promise.all([first, second]);
  f.h.unmount();
});

test('a late management token creation cannot expose its secret or erase a new identity draft', async () => {
  const f = tokensFixture(); await f.ready(); f.name('old identity token');
  const saving = button(f.render(), 'keys.create').onClick();
  f.setUsername('admin-two'); await f.settle(); f.name('new identity draft');
  f.creates[0].resolve({...tokenRow(1), token: 'synthetic-old-identity-secret'}); await saving; await f.settle();
  assert.doesNotMatch(JSON.stringify(f.render()), /synthetic-old-identity-secret/);
  assert.equal(find(f.render(), 'Input', props => props.className === 'bg-background').value, 'new identity draft');
  assert.equal(f.notices.length, 0);
  f.h.unmount();
});

test('management token reads expose retry and only show empty after a successful read', async () => {
  const f = tokensFixture(); await f.settle();
  f.reads[0].reject(new Error('synthetic list failure')); await f.settle();
  const retry = find(f.render(), 'LoadError').onRetry(); await flush();
  assert.equal(f.reads.length, 2);
  f.reads[1].resolve([]); await retry; await f.settle();
  assert.equal(nodes(f.render()).some(node => node.type === 'EmptyState'), true);
  assert.equal(nodes(f.render()).some(node => node.type === 'LoadError'), false);
  f.h.unmount();
});

test('an older management token list cannot overwrite a new identity read', async () => {
  const f = tokensFixture(); await f.settle();
  f.setUsername('admin-two'); await f.settle();
  assert.equal(f.reads.length, 2);
  f.reads[1].resolve([tokenRow(2, 'current-identity-row')]); await f.settle();
  f.reads[0].resolve([tokenRow(1, 'obsolete-identity-row')]); await f.settle();
  assert.match(JSON.stringify(f.render()), /current-identity-row/);
  assert.doesNotMatch(JSON.stringify(f.render()), /obsolete-identity-row/);
  f.h.unmount();
});

for (const change of ['identity', 'privilege']) {
test(`a management token secret is purged during a ${change} render before effects`, async () => {
  const f = tokensFixture(); await f.ready(); f.name('current token');
  const saving = button(f.render(), 'keys.create').onClick();
  f.creates[0].resolve({...tokenRow(1), token: 'synthetic-secret-to-purge'}); await flush();
  f.reads.at(-1).resolve([tokenRow(1)]); await saving; await f.settle();
  assert.match(JSON.stringify(f.render()), /synthetic-secret-to-purge/);
  if (change === 'identity') f.setUsername('admin-two'); else f.setAdmin(false);
  assert.doesNotMatch(JSON.stringify(f.render()), /synthetic-secret-to-purge/);
  assert.doesNotMatch(JSON.stringify(f.h.snapshot()), /synthetic-secret-to-purge/);
  f.h.effects(); f.h.unmount();
});
}

test('restoring admin privileges never revives an older pending token secret', async () => {
  const f = tokensFixture(); await f.ready(); f.name('obsolete privilege token');
  const saving = button(f.render(), 'keys.create').onClick();
  f.setAdmin(false); await f.settle(); f.setAdmin(true); await f.settle();
  f.creates[0].resolve({...tokenRow(1), token: 'synthetic-obsolete-privilege-secret'}); await saving; await f.settle();
  assert.doesNotMatch(JSON.stringify(f.render()), /synthetic-obsolete-privilege-secret/);
  assert.equal(f.notices.length, 0);
  f.h.unmount();
});

test('an old token finalizer cannot unlock or overwrite a new identity creation', async () => {
  const f = tokensFixture(); await f.ready(); f.name('old creation');
  const old = button(f.render(), 'keys.create').onClick();
  f.setUsername('admin-two'); await f.settle(); f.reads.at(-1).resolve([]); await f.settle();
  f.name('new creation'); const current = button(f.render(), 'keys.create').onClick();
  f.creates[0].resolve({...tokenRow(1), token: 'synthetic-obsolete-secret'}); await old; await f.settle();
  assert.equal(button(f.render(), 'keys.create').disabled, true);
  assert.equal(find(f.render(), 'Input', props => props.className === 'bg-background').value, 'new creation');
  assert.doesNotMatch(JSON.stringify(f.render()), /synthetic-obsolete-secret/);
  f.creates[1].resolve({...tokenRow(2), token: 'synthetic-current-secret'}); await flush();
  f.reads.at(-1).resolve([tokenRow(2)]); await current; await f.settle();
  assert.match(JSON.stringify(f.render()), /synthetic-current-secret/);
  assert.equal(button(f.render(), 'keys.create').disabled, false);
  f.h.unmount();
});

test('management token failures after unmount cannot notify or restore state', async () => {
  const f = tokensFixture(); await f.settle(); f.name('pending creation');
  const saving = button(f.render(), 'keys.create').onClick(); f.h.unmount();
  f.reads[0].reject(new Error('synthetic obsolete read failure'));
  f.creates[0].reject(new Error('synthetic obsolete write failure')); await saving; await flush();
  assert.equal(f.notices.length, 0);
});

for (const operation of ['toggle', 'delete']) {
test(`management token ${operation} is serialized and stale handlers cannot dispatch in another scope`, async () => {
  const f = tokensFixture(); await f.ready([tokenRow(1)]);
  const action = operation === 'toggle' ? button(f.render(), 'settings.tokensDisable').onClick
    : find(f.render(), 'ConfirmDialog').onConfirm;
  const queue = operation === 'toggle' ? f.changes : f.removals;
  const first = action(), duplicate = action();
  assert.equal(queue.length, 1);
  f.setUsername('admin-two'); await f.settle();
  await action(); assert.equal(queue.length, 1);
  queue[0].resolve(operation === 'toggle' ? {...tokenRow(1), enabled: false} : {ok: true});
  await Promise.all([first, duplicate]); await f.settle();
  assert.equal(f.notices.length, 0);
  assert.equal(button(f.render(), 'keys.create').disabled, false);
  f.h.unmount();
});
}

test('a token creation remains successful with its secret available when list refresh fails', async () => {
  const f = tokensFixture(); await f.ready(); f.name('saved token');
  const saving = button(f.render(), 'keys.create').onClick();
  f.creates[0].resolve({...tokenRow(1), token: 'synthetic-saved-secret'}); await flush();
  f.reads.at(-1).reject(new Error('synthetic post-save list failure')); await saving; await f.settle();
  assert.match(JSON.stringify(f.render()), /synthetic-saved-secret/);
  assert.deepEqual(f.notices, ['settings.tokensCreated']);
  assert.equal(nodes(f.render()).some(node => node.type === 'LoadError'), true);
  assert.equal(nodes(f.render()).some(node => node.type === 'EmptyState'), false);
  assert.equal(button(f.render(), 'keys.create').disabled, false);
  f.h.unmount();
});

test('a current token creation failure releases the mutation for an explicit retry', async () => {
  const f = tokensFixture(); await f.ready(); f.name('retry token');
  const first = button(f.render(), 'keys.create').onClick();
  f.creates[0].reject(new Error('synthetic create failure')); await first; await f.settle();
  assert.equal(button(f.render(), 'keys.create').disabled, false);
  assert.equal(find(f.render(), 'Input', props => props.className === 'bg-background').value, 'retry token');
  const second = button(f.render(), 'keys.create').onClick();
  assert.equal(f.creates.length, 2);
  f.creates[1].resolve({...tokenRow(2), token: 'synthetic-retry-secret'}); await flush();
  f.reads.at(-1).resolve([tokenRow(2)]); await second; await f.settle();
  assert.match(JSON.stringify(f.render()), /synthetic-retry-secret/);
  f.h.unmount();
});

function liveAsyncHook(h) {
  return load('lib/use-async-data.ts', {
    react: h.react, '@/lib/async-state': load('lib/async-state.ts'),
  });
}

function trafficFixture() {
  const h = hooks(), reads = {status: [], listing: [], detail: [], writes: []};
  const timers = new Map(); let timerId = 0;
  const request = (kind, extra = {}) => {
    const entry = {...deferred(), ...extra}; reads[kind].push(entry); return entry.promise;
  };
  const loaded = load('app/(main)/traffic/page.tsx', common(h, {
    '@/lib/use-async-data': liveAsyncHook(h),
    '@/lib/format': {fmtDateTime: String, fmtNumber: String, fmtLatency: String},
    '@/lib/api': {trafficApi: {
      status: () => request('status'),
      list: (limit, filters) => request('listing', {limit, filters}),
      read: (id, signal) => request('detail', {id, signal}),
      setEnabled: enabled => request('writes', {enabled}),
      exportUrl: id => '/export/' + id,
    }},
    globals: {AbortController, setInterval: fn => {timers.set(++timerId, fn); return timerId;},
      clearInterval: id => timers.delete(id), document: {hidden: false, addEventListener() {}, removeEventListener() {}}},
  }));
  const render = () => h.render(loaded.default);
  const settle = async () => { await flush(); const tree = render(); h.effects(); await flush(); return tree; };
  const start = async () => {render(); h.effects(); await flush();};
  const ready = async (status = {enabled: true, desired: true, effective: true}) => {
    await start(); reads.status[0].resolve(status);
    reads.listing[0].resolve({records: ['A', 'B'].map(request_id => ({request_id, status: 200, ts: 1, size: 1}))});
    await settle();
  };
  const row = index => nodes(render()).filter(node => node.type === 'TableRow' && node.props.onClick)[index].props;
  return {h, reads, timers, render, settle, start, ready, row};
}

test('traffic detail ownership survives out-of-order replies and closing a pending drawer', async () => {
  const f = trafficFixture(); await f.ready();
  f.row(0).onClick(); f.row(1).onClick();
  assert.equal(f.reads.detail[0].signal.aborted, true);
  assert.equal(find(f.render(), 'Drawer').open, true);
  const detail = id => ({request_id: id, status: 200, latency_ms: 1, client: {marker: 'detail-' + id}});
  f.reads.detail[1].resolve(detail('B')); await f.settle();
  f.reads.detail[0].resolve(detail('A')); await f.settle();
  assert.match(JSON.stringify(find(f.render(), 'Drawer')), /detail-B/);
  assert.doesNotMatch(JSON.stringify(find(f.render(), 'Drawer')), /detail-A/);
  f.row(0).onClick();
  find(f.render(), 'Drawer').onOpenChange(false);
  assert.equal(f.reads.detail[2].signal.aborted, true);
  f.reads.detail[2].resolve(detail('A')); await f.settle();
  assert.equal(find(f.render(), 'Drawer').open, false);
  f.h.unmount();
});

test('traffic renders independent status, rejects obsolete filters and joins slow background reads', async () => {
  const f = trafficFixture(); await f.start();
  f.reads.status[0].resolve({enabled: true}); await f.settle();
  assert.equal(button(f.render(), 'traffic.disable').disabled, false);
  for (const tick of f.timers.values()) tick();
  await flush();
  assert.equal(f.reads.listing.length, 1, 'polling must join the still-pending list');
  button(f.render(), 'traffic.filterError').onClick(); await f.settle();
  assert.equal(f.reads.listing[1].filters.status, 'error');
  button(f.render(), 'traffic.filterOk').onClick(); await f.settle();
  assert.equal(f.reads.listing[2].filters.status, 'ok');
  f.reads.listing[2].resolve({records: [{request_id: 'current', ts: 2, status: 200}]}); await f.settle();
  f.reads.listing[0].resolve({records: [{request_id: 'obsolete', ts: 1, status: 500}]});
  f.reads.listing[1].reject(new Error('obsolete error')); await f.settle();
  assert.doesNotMatch(JSON.stringify(f.render()), /obsolete/);
  f.row(0).onClick();
  assert.equal(f.reads.detail[0].id, 'current');
  f.h.unmount();
  assert.equal(f.reads.detail[0].signal.aborted, true);
});

test('traffic setting follows saved intent and serializes duplicate mutations without arbitrary delays', async () => {
  const f = trafficFixture();
  await f.ready({enabled: false, effective: false, desired: true, setting: true});
  const toggle = button(f.render(), 'traffic.disable').onClick;
  toggle(); toggle();
  assert.equal(f.reads.writes.length, 1);
  assert.equal(f.reads.writes[0].enabled, false);
  f.reads.writes[0].resolve({desired: false, effective: false}); await flush();
  const newest = f.reads.status.at(-1);
  assert.notEqual(newest, f.reads.status[0]);
  newest.resolve({enabled: false, effective: false, desired: false, setting: false}); await f.settle();
  assert.equal(button(f.render(), 'traffic.enable').disabled, false);
  f.h.unmount();
});

function settingsIsolationFixture(initialTab) {
  const h = hooks(), reads = {cfg: [], modelMap: [], users: [], catalog: []}, writes = [], notices = [];
  const mutations = {cfg: [], addUser: [], updateUser: [], removeUser: []};
  const location = {href: ''};
  let tab = initialTab, admin = true, username = 'admin';
  const request = kind => {const entry = deferred(); reads[kind].push(entry); return entry.promise;};
  const mutate = (kind, extra) => {
    const entry = {...deferred(), ...extra}; mutations[kind].push(entry); return entry.promise;
  };
  const loaded = load('app/(main)/settings/layout.tsx', common(h, {
    'next/dynamic': {default: () => 'DynamicPanel'},
    'next/navigation': {usePathname: () => '/settings/' + tab},
    '@/lib/i18n': {t: String, tp: String},
    '@/lib/display-prefs': load('lib/display-prefs.ts'),
    '@/lib/use-expiry-daily-group': {useExpiryDailyGroup: () => false},
    '@/lib/settings-tabs': load('lib/settings-tabs.ts'),
    '@/lib/platform-context': {usePlatform: () => ({platform: 'workbuddy'})},
    '@/lib/schedule-validation': {scheduleDelayError: () => ''},
    '@/lib/managed-user-password': load('lib/managed-user-password.ts'),
    '@/lib/use-async-data': liveAsyncHook(h),
    '@/lib/auth-context': {useAuth: () => ({isAdmin: admin, me: {username, role: admin ? 'admin' : 'viewer'}})},
    '@/lib/toast': {notify: {ok: value => notices.push(value), err: value => notices.push(value),
      warn: value => notices.push(value), info: value => notices.push(value)}},
    '@/lib/api': {errText: String, upstreamApi: {models: () => request('catalog')}, settingsApi: {
      upstream: () => request('cfg'), modelMap: () => request('modelMap'), users: () => request('users'),
      saveModelMap(body) {const entry = {...deferred(), body}; writes.push(entry); return entry.promise;},
      saveUpstream: body => mutate('cfg', {body}),
      addUser: body => mutate('addUser', {body}),
      updateUser: (name, body) => mutate('updateUser', {name, body}),
      removeUser: name => mutate('removeUser', {name}),
    }},
    globals: {window: {location}},
  }));
  const render = () => h.render(() => loaded.default({children: null}));
  const settle = async () => {render(); h.effects(); await flush(); const tree = render(); h.effects(); return tree;};
  return {h, reads, writes, mutations, notices, location, render, settle,
    setTab: value => {tab = value;}, setAdmin: value => {admin = value;}, setUsername: value => {username = value;}};
}

test('settings independent tools render without upstream, model-map or user-list requests', async () => {
  for (const tab of ['proxy', 'tokens', 'system', 'backup', 'changelog', 'about', 'steward', 'alerts']) {
    const f = settingsIsolationFixture(tab); const tree = await f.settle();
    assert.deepEqual(Object.fromEntries(Object.entries(f.reads).map(([key, value]) => [key, value.length])),
      {cfg: 0, modelMap: 0, users: 0, catalog: 0}, tab);
    assert.ok(nodes(tree).some(node => node.type === 'SectionTabs'), tab);
    assert.equal(nodes(tree).some(node => node.type === 'LoadError' && node.props.variant === 'page'), false, tab);
    f.h.unmount();
  }
});

test('settings users and model mappings load independently of a stalled or failed upstream', async () => {
  const f = settingsIsolationFixture('upstream'); await f.settle();
  assert.equal(f.reads.cfg.length, 1);
  f.setTab('users'); await f.settle();
  assert.equal(f.reads.users.length, 1);
  f.reads.users[0].resolve([]); await f.settle();
  assert.equal(find(f.render(), 'Tabs').value, 'users');
  f.reads.cfg[0].reject(new Error('obsolete upstream failure')); await f.settle();
  assert.equal(find(f.render(), 'Tabs').value, 'users');
  f.setTab('models'); await f.settle();
  assert.equal(f.reads.modelMap.length, 1);
  f.reads.modelMap[0].resolve({'existing-alias': 'existing-target'}); await f.settle();
  assert.equal(find(f.render(), 'Tabs').value, 'models');
  assert.match(JSON.stringify(find(f.render(), 'TabsContent', props => props.value === 'models')), /existing-alias/);
  assert.equal(f.reads.cfg.length, 1);
  f.h.unmount();
});

const initialUpstream = clear => ({available: true, schedule: {checkin_enabled: true},
  upstash: {url: clear ? 'https://previous.upstash.io' : ''}});
test('saving one upstream card preserves a draft in another card', async () => {
  const f = settingsIsolationFixture('upstream'); await f.settle();
  f.reads.cfg[0].resolve(initialUpstream(false)); await f.settle();
  find(f.render(), 'Switch', props => props['aria-label'] === '出站请求指纹脱敏').onCheckedChange(false);
  const saving = startUpstreamWrite(f, 'group');
  f.mutations.cfg[0].resolve({}); await flush();
  f.reads.cfg[1].resolve({available: true, schedule: {checkin_enabled: false}});
  await saving; await f.settle();
  assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === '自动签到').checked, false);
  assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === '出站请求指纹脱敏').checked, false);
  f.h.unmount();
});

for (const editDuring of ['write', 'refresh']) {
test(`an edit made during upstream ${editDuring} survives even when it returns to the old baseline`, async () => {
  const f = settingsIsolationFixture('upstream'); await f.settle();
  f.reads.cfg[0].resolve(initialUpstream(false)); await f.settle();
  const saving = startUpstreamWrite(f, 'group');
  if (editDuring === 'refresh') {
    f.mutations.cfg[0].resolve({}); await flush();
  }
  find(f.render(), 'Switch', props => props['aria-label'] === '自动签到').onCheckedChange(true);
  if (editDuring === 'write') {
    f.mutations.cfg[0].resolve({}); await flush();
  }
  f.reads.cfg[1].resolve({available: true, schedule: {checkin_enabled: false}});
  await saving; await f.settle();
  assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === '自动签到').checked, true);
  assert.equal(nodes(scheduleCard(f)).some(node => node.type === 'Button'
    && JSON.stringify(node.props.children).includes('settings.revert')), true);
  const nextSave = button(scheduleCard(f), 'common.save').onClick();
  assert.deepEqual(JSON.parse(JSON.stringify(f.mutations.cfg[1].body)), {schedule: {checkin_enabled: true}});
  f.mutations.cfg[1].resolve({}); await flush();
  f.reads.cfg[2].resolve(initialUpstream(false)); await nextSave; await f.settle();
  assert.equal(nodes(scheduleCard(f)).some(node => node.type === 'Button'
    && JSON.stringify(node.props.children).includes('settings.revert')), false);
  f.h.unmount();
});
}

function enableAdvanced(f) {
  find(f.render(), 'button', props => JSON.stringify(props.children).includes('settings.advanced')).onClick();
}
const accessToken = f => find(f.render(), 'Input', props =>
  props.type === 'password' && props.className === 'bg-background font-mono text-xs');

test('a visual card save preserves unsubmitted JSON, URL and token drafts', async () => {
  const f = settingsIsolationFixture('upstream'); await f.settle();
  f.reads.cfg[0].resolve(initialUpstream(false)); await f.settle(); enableAdvanced(f);
  const text = '{ "checkin_enabled": unfinished';
  find(f.render(), 'Textarea', props => props.value.includes('checkin_enabled')).onChange({target: {value: text}});
  find(f.render(), 'Input', props => props.placeholder === 'https://xxx-12345.upstash.io')
    .onChange({target: {value: 'https://draft.upstash.io'}});
  accessToken(f).onChange({target: {value: 'synthetic-unsubmitted-token'}});
  const saving = startUpstreamWrite(f, 'group');
  assert.deepEqual(JSON.parse(JSON.stringify(f.mutations.cfg[0].body)), {schedule: {checkin_enabled: false}});
  f.mutations.cfg[0].resolve({}); await flush();
  f.reads.cfg[1].resolve({available: true, schedule: {checkin_enabled: false}}); await saving; await f.settle();
  assert.equal(find(f.render(), 'Textarea', props => props.value.includes('checkin_enabled')).value, text);
  assert.equal(find(f.render(), 'Input', props => props.placeholder === 'https://xxx-12345.upstash.io').value,
    'https://draft.upstash.io');
  assert.equal(accessToken(f).value, 'synthetic-unsubmitted-token');
  f.h.unmount();
});

test('a JSON save preserves later JSON typing and unrelated visual changes', async () => {
  const f = settingsIsolationFixture('upstream'); await f.settle();
  f.reads.cfg[0].resolve(initialUpstream(false)); await f.settle();
  find(f.render(), 'Switch', props => props['aria-label'] === '出站请求指纹脱敏').onCheckedChange(false);
  const saving = startUpstreamWrite(f, 'json');
  const next = '{"checkin_enabled": true}';
  find(f.render(), 'Textarea', props => props.value.includes('checkin_enabled')).onChange({target: {value: next}});
  f.mutations.cfg[0].resolve({}); await flush();
  f.reads.cfg[1].resolve({available: true, schedule: {checkin_enabled: false}}); await saving; await f.settle();
  assert.equal(find(f.render(), 'Textarea', props => props.value.includes('checkin_enabled')).value, next);
  assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === '出站请求指纹脱敏').checked, false);
  assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === '自动签到').checked, false);
  f.h.unmount();
});

for (const kind of ['upstash', 'clear']) {
test(`an Upstash ${kind} acknowledgement preserves newer URL and token typing`, async () => {
  const f = settingsIsolationFixture('upstream'); await f.settle();
  f.reads.cfg[0].resolve(initialUpstream(kind === 'clear')); await f.settle();
  const saving = startUpstreamWrite(f, kind);
  find(f.render(), 'Input', props => props.placeholder === 'https://xxx-12345.upstash.io')
    .onChange({target: {value: 'https://newer.upstash.io'}});
  accessToken(f).onChange({target: {value: 'synthetic-newer-token'}});
  f.mutations.cfg[0].resolve({}); await flush();
  f.reads.cfg[1].resolve({available: true, upstash: {url: kind === 'clear' ? '' : 'https://confirmed.upstash.io'}});
  await saving; await f.settle();
  assert.equal(find(f.render(), 'Input', props => props.placeholder === 'https://xxx-12345.upstash.io').value,
    'https://newer.upstash.io');
  assert.equal(accessToken(f).value, 'synthetic-newer-token');
  f.h.unmount();
});
}

test('changing management identity discards every draft and never echoes a server token', async () => {
  const f = settingsIsolationFixture('upstream'); await f.settle();
  f.reads.cfg[0].resolve(initialUpstream(false)); await f.settle(); enableAdvanced(f);
  find(f.render(), 'Switch', props => props['aria-label'] === '出站请求指纹脱敏').onCheckedChange(false);
  find(f.render(), 'Textarea', props => props.value.includes('checkin_enabled'))
    .onChange({target: {value: '{"checkin_enabled": invalid-draft'}});
  find(f.render(), 'Input', props => props.placeholder === 'https://xxx-12345.upstash.io')
    .onChange({target: {value: 'https://old-draft.upstash.io'}});
  accessToken(f).onChange({target: {value: 'synthetic-old-secret'}});
  f.setUsername('different-admin'); await f.settle();
  f.reads.cfg.at(-1).resolve({available: true, schedule: {checkin_enabled: true},
    upstash: {url: 'https://fresh.upstash.io', token: 'synthetic-server-only-secret'}}); await f.settle();
  assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === '出站请求指纹脱敏').checked, true);
  assert.equal(find(f.render(), 'Textarea', props => props.value.includes('checkin_enabled')).value,
    JSON.stringify({checkin_enabled: true}, null, 2));
  assert.equal(find(f.render(), 'Input', props => props.placeholder === 'https://xxx-12345.upstash.io').value,
    'https://fresh.upstash.io');
  assert.equal(accessToken(f).value, '');
  f.h.unmount();
});

for (const previousUnavailable of [false, true]) {
for (const readFails of [false, true]) {
test(`changing management identity purges private input before a new configuration ${readFails ? 'fails' : 'arrives'} (previous unavailable: ${previousUnavailable})`, async () => {
  const f = settingsIsolationFixture('upstream'); await f.settle();
  f.reads.cfg[0].resolve(initialUpstream(false)); await f.settle();
  accessToken(f).onChange({target: {value: 'synthetic-private-draft-to-purge'}});
  assert.match(JSON.stringify(f.h.snapshot()), /synthetic-private-draft-to-purge/);
  if (previousUnavailable) {
    const saving = startUpstreamWrite(f, 'group');
    f.mutations.cfg[0].resolve({}); await flush();
    f.reads.cfg[1].resolve({available: false, error: 'synthetic upstream unavailable'});
    await saving; await f.settle();
  }
  f.setUsername('different-admin'); await f.settle();
  if (readFails) {
    f.reads.cfg.at(-1).reject(new Error('synthetic new-scope read failure')); await f.settle();
  }
  assert.doesNotMatch(JSON.stringify(f.h.snapshot()), /synthetic-private-draft-to-purge/);
  f.h.unmount();
});
}
}

test('reverting a retained card draft uses the latest read baseline and releases its edit marker', async () => {
  const f = settingsIsolationFixture('upstream'); await f.settle();
  f.reads.cfg[0].resolve(initialUpstream(false)); await f.settle();
  find(f.render(), 'Switch', props => props['aria-label'] === '出站请求指纹脱敏').onCheckedChange(false);
  const saving = startUpstreamWrite(f, 'group');
  f.mutations.cfg[0].resolve({}); await flush();
  f.reads.cfg[1].resolve({available: true, schedule: {checkin_enabled: false}}); await saving; await f.settle();
  const card = {type: 'div', props: find(f.render(), 'div', props =>
    props.className === 'rounded-[20px] bg-muted px-3.5 py-3'
    && JSON.stringify(props.children).includes('出站请求指纹脱敏'))};
  button(card, 'settings.revert').onClick();
  assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === '出站请求指纹脱敏').checked, true);
  find(f.render(), 'Switch', props => props['aria-label'] === '自动签到').onCheckedChange(true);
  const secondSave = button(scheduleCard(f), 'common.save').onClick();
  f.mutations.cfg[1].resolve({}); await flush();
  f.reads.cfg[2].resolve({available: true, schedule: {checkin_enabled: true}, features: {sanitize_blacklist_fingerprints: false}});
  await secondSave; await f.settle();
  assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === '出站请求指纹脱敏').checked, false);
  f.h.unmount();
});

test('a failed read after saving leaves unsubmitted draft fields intact', async () => {
  const f = settingsIsolationFixture('upstream'); await f.settle();
  f.reads.cfg[0].resolve(initialUpstream(false)); await f.settle();
  find(f.render(), 'Switch', props => props['aria-label'] === '出站请求指纹脱敏').onCheckedChange(false);
  const saving = startUpstreamWrite(f, 'group');
  f.mutations.cfg[0].resolve({}); await flush();
  f.reads.cfg[1].reject(new Error('synthetic post-save read failure')); await saving; await f.settle();
  assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === '出站请求指纹脱敏').checked, false);
  assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === '自动签到').checked, false);
  f.h.unmount();
});

function scheduleCard(f) {
  return {type: 'div', props: find(f.render(), 'div', props =>
    props.className === 'rounded-[20px] bg-muted px-3.5 py-3'
      && JSON.stringify(props.children).includes('定时任务'))};
}
function startUpstreamWrite(f, kind) {
  if (kind === 'group') {
    find(f.render(), 'Switch', props => props['aria-label'] === '自动签到').onCheckedChange(false);
    return button(scheduleCard(f), 'common.save').onClick();
  }
  if (kind === 'json') {
    find(f.render(), 'button', props => JSON.stringify(props.children).includes('settings.advanced')).onClick();
    find(f.render(), 'Textarea', props => props.value.includes('checkin_enabled')).onChange({target: {value: '{"checkin_enabled": false}'}});
    const card = find(f.render(), 'div', props => props.className === 'space-y-2'
      && JSON.stringify(props.children).includes('"schedule"'));
    return button({type: 'div', props: card}, 'common.save').onClick();
  }
  if (kind === 'clear') return find(f.render(), 'ConfirmDialog', props => props.title === 'settings.upstashClearTitle').onConfirm();
  find(f.render(), 'Input', props => props.placeholder === 'https://xxx-12345.upstash.io')
    .onChange({target: {value: 'https://confirmed.upstash.io'}});
  find(f.render(), 'Input', props => props.placeholder === 'settings.upstashTokenPlaceholder')
    .onChange({target: {value: 'synthetic-new-token'}});
  return find(f.render(), 'Button', props => props.onClick?.name === 'saveUpstash').onClick();
}
for (const kind of ['group', 'json', 'upstash', 'clear']) {
  test(`upstream ${kind} success in a paused tab refreshes its own configuration on return`, async () => {
    const f = settingsIsolationFixture('upstream'); await f.settle();
    f.reads.cfg[0].resolve(initialUpstream(kind === 'clear')); await f.settle();
    const saving = startUpstreamWrite(f, kind);
    assert.equal(f.mutations.cfg.length, 1);
    f.setTab('proxy'); await f.settle();
    f.mutations.cfg[0].resolve({available: true}); await saving; await f.settle();
    assert.equal(f.reads.cfg.length, 1, 'hidden success must wait for the actual configuration tab');
    assert.equal(f.reads.users.length, 0);
    assert.equal(f.reads.modelMap.length, 0);
    f.setTab('upstream'); await f.settle();
    assert.equal(f.reads.cfg.length, 2, 'returning must issue or join a real GET');
    const confirmed = {available: true, schedule: {checkin_enabled: false},
      upstash: {url: kind === 'upstash' ? 'https://confirmed.upstash.io' : ''}};
    f.reads.cfg[1].resolve(confirmed); await f.settle();
    assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === '自动签到').checked, false);
    assert.equal(find(f.render(), 'Input', props => props.placeholder === 'https://xxx-12345.upstash.io').value,
      confirmed.upstash.url);
    assert.equal(nodes(scheduleCard(f)).some(node => node.type === 'Button'
      && JSON.stringify(node.props.children).includes('settings.revert')), false, 'the saved baseline must be refreshed');
    if (kind === 'json') {
      assert.equal(JSON.parse(find(f.render(), 'Textarea', props => props.value.includes('checkin_enabled')).value).checkin_enabled, false);
    }
    f.h.unmount();
  });
}

function fillNewUser(f, username = 'new-operator') {
  find(f.render(), 'Input', props => props.id === 'new-user-username').onChange({target: {value: username}});
  find(f.render(), 'Input', props => props.id === 'new-user-password').onChange({target: {value: 'synthetic-long-password'}});
}
function startUserWrite(f, kind) {
  if (kind === 'addUser') { fillNewUser(f); return button(f.render(), 'keys.create').onClick(); }
  const row = {type: 'TableRow', props: find(f.render(), 'TableRow', props =>
    JSON.stringify(props.children).includes('existing-operator'))};
  if (kind === 'updateUser') return find(row, 'Select').onValueChange('admin');
  return find(row, 'ConfirmDialog').onConfirm();
}
for (const kind of ['addUser', 'updateUser', 'removeUser']) {
  test(`user ${kind} success in a paused tab refreshes its own list on return`, async () => {
    const f = settingsIsolationFixture('users'); await f.settle();
    f.reads.users[0].resolve([{username: 'existing-operator', role: 'account_admin'}]); await f.settle();
    const saving = startUserWrite(f, kind);
    assert.equal(f.mutations[kind].length, 1);
    f.setTab('proxy'); await f.settle();
    f.mutations[kind][0].resolve({}); await saving; await f.settle();
    assert.equal(f.reads.users.length, 1);
    assert.equal(f.reads.cfg.length, 0);
    assert.equal(f.reads.modelMap.length, 0);
    f.setTab('users'); await f.settle();
    assert.equal(f.reads.users.length, 2, 'a completed paused scope must still refresh after a write');
    const confirmed = kind === 'addUser'
      ? [{username: 'existing-operator', role: 'account_admin'}, {username: 'new-operator', role: 'account_admin'}]
      : kind === 'updateUser' ? [{username: 'existing-operator', role: 'admin'}] : [];
    f.reads.users[1].resolve(confirmed); await f.settle();
    const content = {type: 'TabsContent', props: find(f.render(), 'TabsContent', props => props.value === 'users')};
    const rows = nodes(content).filter(node => node.type === 'TableRow');
    assert.equal(rows.length, confirmed.length + 1);
    if (kind === 'addUser') assert.match(JSON.stringify(rows), /new-operator/);
    if (kind === 'updateUser') assert.equal(find(rows[1], 'Select').value, 'admin');
    f.h.unmount();
  });
}

test('a late upstream save cannot clear a new user scope token draft or unlock its mutation', async () => {
  const f = settingsIsolationFixture('upstream'); await f.settle();
  f.reads.cfg[0].resolve(initialUpstream(false)); await f.settle();
  const staleSave = startUpstreamWrite(f, 'upstash');
  f.setUsername('another-admin'); await f.settle();
  f.reads.cfg[1].resolve(initialUpstream(false)); await f.settle();
  const currentSave = startUpstreamWrite(f, 'upstash');
  assert.equal(f.mutations.cfg.length, 2);
  f.mutations.cfg[0].resolve({}); await staleSave; await f.settle();
  assert.equal(f.notices.length, 0);
  assert.equal(f.reads.cfg.length, 2, 'obsolete write must not supersede the current read');
  assert.equal(find(f.render(), 'Input', props => props.placeholder === 'settings.upstashTokenPlaceholder').value, 'synthetic-new-token');
  assert.equal(find(f.render(), 'Button', props => props.onClick?.name === 'saveUpstash').disabled, true);
  f.mutations.cfg[1].resolve({}); await flush();
  assert.equal(f.reads.cfg.length, 3);
  f.reads.cfg[2].resolve(initialUpstream(false)); await currentSave;
  f.h.unmount();
});

test('a late user create cannot clear the new auth scope draft or unlock its pending create', async () => {
  const f = settingsIsolationFixture('users'); await f.settle();
  f.reads.users[0].resolve([]); await f.settle();
  const staleSave = startUserWrite(f, 'addUser');
  f.setUsername('another-admin'); await f.settle();
  f.reads.users[1].resolve([]); await f.settle();
  fillNewUser(f, 'current-scope-user');
  const currentSave = button(f.render(), 'keys.create').onClick();
  f.mutations.addUser[0].resolve({}); await staleSave; await f.settle();
  assert.equal(f.notices.length, 0);
  assert.equal(f.reads.users.length, 2);
  assert.equal(find(f.render(), 'Input', props => props.id === 'new-user-username').value, 'current-scope-user');
  assert.equal(button(f.render(), 'keys.create').disabled, true);
  f.mutations.addUser[1].resolve({}); await flush();
  f.reads.users[2].resolve([{username: 'current-scope-user', role: 'account_admin'}]); await currentSave;
  f.h.unmount();
});

for (const kind of ['updateUser', 'removeUser']) {
  test(`an obsolete ${kind} result cannot refresh, notify or redirect a new permission scope`, async () => {
    const f = settingsIsolationFixture('users'); await f.settle();
    f.reads.users[0].resolve([{username: 'existing-operator', role: 'account_admin'}]); await f.settle();
    const saving = startUserWrite(f, kind);
    f.setTab('proxy'); f.setAdmin(false); await f.settle();
    f.mutations[kind][0].resolve({relogin_required: true}); await saving; await f.settle();
    assert.equal(f.notices.length, 0);
    assert.equal(f.location.href, '');
    assert.equal(f.reads.users.length, 1);
    f.setTab('users'); await f.settle();
    assert.equal(f.reads.users.length, 2, 'only the new scope may own the resume read');
    f.reads.users[1].resolve([{username: 'current-scope', role: 'account_admin'}]); await f.settle();
    const content = JSON.stringify(find(f.render(), 'TabsContent', props => props.value === 'users'));
    assert.match(content, /current-scope/);
    assert.doesNotMatch(content, /existing-operator/);
    f.h.unmount();
  });
}

for (const pauseDuring of ['write', 'refresh']) {
  test(`model map saved during a tab change (${pauseDuring}) remains the base of the next replacement`, async () => {
    const f = settingsIsolationFixture('models'); await f.settle();
    f.reads.modelMap[0].resolve({'existing-alias': 'existing-target'});
    f.reads.catalog[0].resolve({models: [{id: 'known-model'}]}); await f.settle();
    const fill = alias => {
      find(f.render(), 'Input', props => props.placeholder === 'gpt-4o-mini').onChange({target: {value: alias}});
      find(f.render(), 'Select', props => props.value === '').onValueChange('known-model');
    };
    fill('confirmed-alias');
    const saving = button(f.render(), 'settings.mapAdd').onClick();
    if (pauseDuring === 'refresh') {
      f.writes[0].resolve(f.writes[0].body); await flush();
      assert.equal(f.reads.modelMap.length, 2);
    }
    f.setTab('users'); await f.settle();
    f.reads.users[0].resolve([]); await f.settle();
    if (pauseDuring === 'write') f.writes[0].resolve(f.writes[0].body);
    else f.reads.modelMap[1].resolve({'obsolete-read': 'old-target'});
    await saving; await f.settle();
    const beforeReturn = f.reads.modelMap.length;
    f.setTab('models'); await f.settle();
    assert.equal(f.reads.modelMap.length, beforeReturn + 1,
      'returning must issue or join one real read, not treat a paused no-op as confirmation');
    const pendingView = JSON.stringify(find(f.render(), 'TabsContent', props => props.value === 'models'));
    assert.match(pendingView, /confirmed-alias/);
    assert.doesNotMatch(pendingView, /obsolete-read/);
    f.reads.modelMap.at(-1).resolve(f.writes[0].body); await f.settle();
    fill('next-alias');
    const nextSave = button(f.render(), 'settings.mapAdd').onClick();
    assert.equal(f.writes.length, 2);
    assert.equal(f.writes[1].body['existing-alias'], 'existing-target');
    assert.equal(f.writes[1].body['confirmed-alias'], 'known-model');
    assert.equal(f.writes[1].body['next-alias'], 'known-model');
    f.writes[1].resolve(f.writes[1].body); await flush();
    f.reads.modelMap.at(-1).resolve(f.writes[1].body); await nextSave;
    f.h.unmount();
  });
}

test('a model map write completed in a paused, obsolete permission scope cannot restore its snapshot', async () => {
  const f = settingsIsolationFixture('models'); await f.settle();
  f.reads.modelMap[0].resolve({}); f.reads.catalog[0].resolve({models: [{id: 'known-model'}]}); await f.settle();
  find(f.render(), 'Input', props => props.placeholder === 'gpt-4o-mini').onChange({target: {value: 'old-scope-alias'}});
  find(f.render(), 'Select', props => props.value === '').onValueChange('known-model');
  const saving = button(f.render(), 'settings.mapAdd').onClick();
  f.setTab('proxy'); f.setAdmin(false); await f.settle();
  f.writes[0].resolve(f.writes[0].body); await saving;
  f.setTab('models'); await f.settle();
  f.reads.modelMap.at(-1).resolve({'read-only-scope': 'current-target'}); await f.settle();
  const content = JSON.stringify(find(f.render(), 'TabsContent', props => props.value === 'models'));
  assert.doesNotMatch(content, /old-scope-alias/);
  assert.match(content, /read-only-scope/);
  assert.equal(button(f.render(), 'settings.mapAdd').disabled, true);
  assert.equal(f.notices.length, 0);
  f.h.unmount();
});

test('successful confirmation clears the real password dialog and rejects same-turn duplicate clicks', async () => {
  const owner = hooks(), dialog = hooks(), saved = deferred(), calls = [];
  const api = {errText: String, settingsApi: {updateUser(name, body) { calls.push({name, body}); return saved.promise; }}};
  const {ResetPasswordDialog} = load('components/common/settings/ResetPasswordDialog.tsx', common(owner, {
    '@/lib/api': api,
    '@/lib/managed-user-password': load('lib/managed-user-password.ts'),
  }));
  const {ConfirmDialog} = load('components/common/layout/ConfirmDialog.tsx', common(dialog, {'@/lib/api': api}));
  const renderOwner = () => owner.render(() => ResetPasswordDialog({username: 'operator', trigger: 'reset'}));
  const renderDialog = () => dialog.render(() => ConfirmDialog(renderOwner().props));
  find(renderOwner(), 'Input').onChange({target: {value: 'synthetic-secret-password'}});
  find(renderDialog(), 'AlertDialog').onOpenChange(true);
  const confirm = find(renderDialog(), 'AlertDialogAction').onClick;
  const first = confirm({preventDefault() {}}), second = confirm({preventDefault() {}});
  assert.equal(calls.length, 1);
  assert.equal(find(renderOwner(), 'Input').value, 'synthetic-secret-password');
  saved.resolve({sessions_revoked: true}); await Promise.all([first, second]);
  assert.equal(find(renderOwner(), 'Input').value, '');
  assert.equal(find(renderDialog(), 'AlertDialog').open, false);
});

function modelMapFixture() {
  const h = hooks(), writes = [], notices = [];
  let admin = true;
  const state = {values: {cfg: {available: true}, users: []}, errors: {modelMap: new Error('offline')},
    isRefreshing: false, reload: async () => false};
  const loaded = load('app/(main)/settings/layout.tsx', common(h, {
    'next/dynamic': {default: () => 'DynamicPanel'}, 'next/navigation': {usePathname: () => '/settings/models'},
    '@/lib/i18n': {t: String, tp: String},
    '@/lib/display-prefs': load('lib/display-prefs.ts'),
    '@/lib/use-expiry-daily-group': {useExpiryDailyGroup: () => false},
    '@/lib/settings-tabs': load('lib/settings-tabs.ts'),
    '@/lib/platform-context': {usePlatform: () => ({platform: 'workbuddy'})},
    '@/lib/schedule-validation': {scheduleDelayError: () => ''},
    '@/lib/managed-user-password': load('lib/managed-user-password.ts'),
    '@/lib/use-async-data': {useAsyncAll: () => state},
    '@/lib/auth-context': {useAuth: () => ({isAdmin: admin, me: {username: 'admin'}})},
    '@/lib/toast': {notify: {ok: value => notices.push(value), err: value => notices.push(value)}},
    '@/lib/api': {errText: String, upstreamApi: {models: async () => ({models: [{id: 'known-model'}]})}, settingsApi: {
      saveModelMap(body) { const request = {...deferred(), body}; writes.push(request); return request.promise; },
    }},
  }));
  const render = () => h.render(() => loaded.default({children: null}));
  const fill = () => {
    find(render(), 'Input', props => props.placeholder === 'gpt-4o-mini').onChange({target: {value: 'new-alias'}});
    find(render(), 'Select', props => props.value === '').onValueChange('known-model');
  };
  return {h, state, writes, notices, render, fill, loaded, setAdmin: value => { admin = value; }};
}

test('an unknown model map cannot be displayed as empty or sent as a destructive replacement', async () => {
  const f = modelMapFixture(); f.render(); f.h.effects(); await flush();
  f.fill();
  const tree = f.render();
  assert.ok(nodes(tree).some(node => node.type === 'LoadError'));
  assert.doesNotMatch(JSON.stringify(tree), /settings\.mapEmpty/);
  const add = button(tree, 'settings.mapAdd');
  assert.equal(add.disabled, true);
  await add.onClick();
  assert.equal(f.writes.length, 0);
  f.h.unmount();
});

test('model map writes preserve existing aliases, serialize replacement and retain a failed draft', async () => {
  const f = modelMapFixture();
  f.state.values.modelMap = {'existing-alias': 'existing-model'}; f.state.errors = {};
  f.render(); f.h.effects(); await flush(); f.fill();
  const add = button(f.render(), 'settings.mapAdd').onClick;
  const first = add(), duplicate = add();
  assert.equal(f.writes.length, 1);
  assert.equal(f.writes[0].body['existing-alias'], 'existing-model');
  assert.equal(f.writes[0].body['new-alias'], 'known-model');
  f.writes[0].reject(new Error('write unavailable')); await Promise.all([first, duplicate]);
  assert.equal(find(f.render(), 'Input', props => props.placeholder === 'gpt-4o-mini').value, 'new-alias');
  assert.equal(button(f.render(), 'settings.mapAdd').disabled, false);
  const retry = button(f.render(), 'settings.mapAdd').onClick();
  f.writes[1].resolve(f.writes[1].body); await retry;
  assert.equal(find(f.render(), 'Input', props => props.placeholder === 'gpt-4o-mini').value, '');
  assert.match(JSON.stringify(f.render()), /existing-alias/);
  f.state.values.modelMap = {'server-newer': 'new-model'};
  assert.match(JSON.stringify(f.render()), /server-newer/);
  assert.doesNotMatch(JSON.stringify(f.render()), /existing-alias/);
  f.h.unmount();
});

test('model map results from an obsolete permission scope cannot restore optimistic data', async () => {
  const f = modelMapFixture(); f.state.values.modelMap = {}; f.state.errors = {};
  f.render(); f.h.effects(); await flush(); f.fill();
  const saving = button(f.render(), 'settings.mapAdd').onClick();
  f.setAdmin(false); f.render(); f.h.effects();
  f.writes[0].resolve({'secret-old-alias': 'old-target'}); await saving;
  assert.doesNotMatch(JSON.stringify(f.render()), /secret-old-alias/);
  assert.equal(f.notices.length, 0);
  f.h.unmount();
});

test('duration input normalization uses empty values without inventing undefined or null strings', () => {
  const {loaded} = modelMapFixture();
  const pick = loaded.inspect('pickValues');
  for (const property of ['allowEmpty', 'offWhenZero']) {
    const fields = [{key: 'delay', kind: 'duration', def: '5m', [property]: true}];
    for (const source of [undefined, {}, {delay: null}]) assert.equal(pick(fields, source).delay, '');
    assert.equal(pick(fields, {delay: ' 30s '}).delay, '30s');
    assert.equal(pick(fields, {delay: 'broken'}).delay, '5m');
  }
});

function securityFixture() {
  const h = hooks(), writes = [], notices = [];
  let admin = true;
  const state = {values: {config: {enabled: false, mode: 'blacklist'}, rules: [], logs: [], audit: {items: []}},
    errors: {}, reload: async () => false};
  const {default: Security} = load('app/(main)/security/page.tsx', common(h, {
    // D-41 的来源状态只影响提示行，不影响本文件断言的开关/保存行为。
    '@/lib/origin-check': {needsOriginNotice: () => false, originStateKey: () => ''},
    '@/lib/use-heartbeat': {useHeartbeat() {}}, '@/lib/use-async-data': {useAsyncAll: () => state},
    '@/lib/auth-context': {useAuth: () => ({isAdmin: admin, role: admin ? 'admin' : 'viewer', me: {username: 'admin'}})},
    '@/lib/toast': {notify: {ok: value => notices.push(value), err: value => notices.push(value)}},
    '@/lib/api': {errText: String, settingsApi: {}, securityApi: {
      saveConfig(body) {const request = {...deferred(), body}; writes.push(request); return request.promise;},
    }},
  }));
  return {h, state, writes, notices, render: () => h.render(Security), setAdmin: value => {admin = value;}};
}

test('security switch and mode cannot concurrently replace the same whole policy', async () => {
  const f = securityFixture(); f.render(); f.h.effects();
  const tree = f.render();
  const first = find(tree, 'Switch', props => props['aria-label'] === 'security.enableControl').onCheckedChange(true);
  const second = find(tree, 'Select', props => props.value === 'blacklist').onValueChange('whitelist');
  assert.equal(f.writes.length, 1);
  assert.equal(find(f.render(), 'Select', props => props.value === 'blacklist').disabled, true);
  f.writes[0].resolve({enabled: true, mode: 'blacklist'}); await Promise.all([first, second]);
  assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === 'security.enableControl').checked, true);
  f.state.values.config = {enabled: true, mode: 'whitelist'};
  assert.equal(find(f.render(), 'Select', props => props.value === 'whitelist').disabled, false);
  f.h.unmount();
});

test('a late security save cannot alter a new read-only scope', async () => {
  const f = securityFixture(); f.render(); f.h.effects();
  const first = find(f.render(), 'Switch', props => props['aria-label'] === 'security.enableControl').onCheckedChange(true);
  f.setAdmin(false); f.render(); f.h.effects();
  f.writes[0].resolve({enabled: true, mode: 'blacklist'}); await first;
  assert.equal(find(f.render(), 'Switch', props => props['aria-label'] === 'security.enableControl').checked, false);
  assert.equal(f.notices.length, 0);
  f.h.unmount();
});

const proxySettings = {http_configured: true, http_proxy: 'http://user:***@saved.invalid',
  update_configured: true, update_proxy: 'http://user:***@updates.invalid', global_proxy_enabled: false,
  source: 'off', effective: '', env_update_proxy: ''};
const proxyRoutes = {routes: [{name: 'route-a', masked: 'socks5://route.invalid', weight: 100, enabled: true, bound: 0}],
  pool: {enabled: true, strategy: 'priority', strategies: ['priority'], interval_seconds: 60, routes_total: 1, routes_enabled: 1}};
function proxyFixture() {
  const h = hooks(), routes = [], settings = [], writes = [];
  const {ProxyPanel} = load('components/common/settings/ProxyPanel.tsx', common(h, {
    '@/lib/api': {errText: String, accountApi: {}, proxyApi: {
      routes() {const read = deferred(); routes.push(read); return read.promise;},
      settings() {const read = deferred(); settings.push(read); return read.promise;},
      saveSettings(body) {const request = {...deferred(), body}; writes.push(request); return request.promise;},
      probe: async () => ({ok: true, ms: 1}),
    }},
  }));
  const render = () => h.render(ProxyPanel);
  const settle = async (cfg = proxySettings) => {
    routes.at(-1).resolve(proxyRoutes); settings.at(-1).resolve(cfg); await flush();
  };
  return {h, render, routes, settings, writes, settle};
}

test('proxy partial initial failure exposes retry, never a writable blank fallback config', async () => {
  const f = proxyFixture(); f.render(); f.h.effects();
  f.routes[0].resolve(proxyRoutes); f.settings[0].reject(new Error('settings offline')); await flush();
  const error = find(f.render(), 'LoadError');
  assert.equal(nodes(f.render()).filter(node => node.type === 'Input').length, 0);
  const retry = error.onRetry(); await f.settle(); await retry;
  const tree = f.render();
  assert.equal(find(tree, 'Input', props => props.placeholder === 'settings.proxyGlobalPlaceholder').value, proxySettings.http_proxy);
  assert.equal(find(tree, 'Switch', props => props['aria-label'] === 'settings.proxyGlobalTitle').checked, false);
  const click = button(tree, 'common.save').onClick;
  click(); click();
  assert.equal(f.writes.length, 1);
  assert.equal(f.writes[0].body.update_proxy, proxySettings.update_proxy);
  assert.equal(f.writes[0].body.global_proxy_enabled, false);
  f.writes[0].resolve(proxySettings); await flush(); f.h.unmount();
});

test('proxy probing cannot erase an unsaved global draft or turn a read failure into a writable state', async () => {
  const f = proxyFixture(); f.render(); f.h.effects(); await f.settle();
  find(f.render(), 'Input', props => props.placeholder === 'settings.proxyGlobalPlaceholder')
    .onChange({target: {value: 'http://edited.invalid'}});
  find(f.render(), 'Button', props => props.title === 'settings.proxyTest').onClick(); await flush();
  await f.settle();
  assert.equal(find(f.render(), 'Input', props => props.placeholder === 'settings.proxyGlobalPlaceholder').value, 'http://edited.invalid');
  find(f.render(), 'Button', props => props.title === 'settings.proxyTest').onClick(); await flush();
  f.routes.at(-1).reject(new Error('route refresh offline')); f.settings.at(-1).resolve(proxySettings); await flush();
  assert.ok(nodes(f.render()).some(node => node.type === 'LoadError'));
  const save = button(f.render(), 'common.save');
  assert.equal(save.disabled, true); save.onClick(); assert.equal(f.writes.length, 0);
  f.h.unmount();
});

test('proxy save ignores completion after unmount', async () => {
  const f = proxyFixture(); f.render(); f.h.effects(); await f.settle();
  button(f.render(), 'common.save').onClick(); f.h.unmount();
  f.writes[0].resolve({...proxySettings, http_proxy: 'http://obsolete.invalid'}); await flush();
  assert.doesNotMatch(JSON.stringify(f.render()), /obsolete\.invalid/);
});

test('a proxy save callback captured before refresh cannot invalidate the refresh and strand loading', async () => {
  const f = proxyFixture(); f.render(); f.h.effects(); await f.settle();
  const staleSave = button(f.render(), 'common.save').onClick;
  find(f.render(), 'Button', props => props.title === 'settings.proxyTest').onClick(); await flush();
  staleSave(); assert.equal(f.writes.length, 0);
  assert.equal(find(f.render(), 'ConfirmDialog').confirmDisabled, true);
  await f.settle();
  assert.equal(button(f.render(), 'common.save').disabled, false);
  assert.equal(find(f.render(), 'ConfirmDialog').confirmDisabled, false);
  button(f.render(), 'common.save').onClick(); assert.equal(f.writes.length, 1);
  f.writes[0].resolve(proxySettings); await flush(); f.h.unmount();
});

test('a disabled shared clock owns no timer and resumes with the current time', () => {
  const h = hooks(), clock = clockFixture(h);
  const render = enabled => h.render(() => clock.useNow(60_000, enabled));
  render(false); h.effects(); assert.equal(clock.timers.size, 0);
  clock.advance(120_000); render(true); h.effects();
  assert.equal(clock.timers.size, 1); assert.equal(render(true), clock.now);
  render(false); h.effects(); assert.equal(clock.timers.size, 0);
  h.unmount();
});

function clockFixture(h) {
  const timers = new Map(); let next = 0;
  const clock = {now: Date.now(), timers};
  const window = {setInterval(fn, ms) {timers.set(++next, {fn, ms, nextAt: clock.now + ms}); return next;}, clearInterval(id) {timers.delete(id);}};
  const {useNow} = load('lib/use-now.ts', {react: h.react, globals: {window,
    document: {hidden: false, addEventListener() {}, removeEventListener() {}}, Date: {now: () => clock.now}}});
  return {get now() {return clock.now;}, timers, advance(ms) {
    clock.now += ms;
    for (const timer of timers.values()) if (timer.nextAt <= clock.now) {
      timer.nextAt = clock.now + timer.ms; timer.fn();
    }
  }, useNow};
}

function keysFixture(liveClock = false) {
  const h = hooks(), exports = [], imports = [], statuses = [], creates = [];
  const clock = liveClock ? clockFixture(h) : null;
  const state = {values: {keys: [], users: [], upstreams: {items: []}}, errors: {}, reload: async () => true, refresh: async () => true};
  const {default: Keys} = load('app/(main)/keys/page.tsx', common(h, {
    ...(clock ? {'@/lib/use-now': {useNow: clock.useNow}} : {}),
    '@/lib/use-async-data': {useAsyncAll: () => state}, '@/lib/use-heartbeat': {useHeartbeat() {}},
    '@/lib/realm-context': {useRealm: () => ({realm: 'cn'})},
    '@/lib/platform-context': {usePlatform: () => ({platform: 'workbuddy'})},
    '@/lib/key-limit-form': load('lib/key-limit-form.ts'),
    '@/lib/api': {errText: String, settingsApi: {}, upstreamsApi: {}, keyApi: {
      async create(body) {creates.push(body); return {key: `synthetic-key-${creates.length}`};},
      exportConfig(body) {const request = {...deferred(), body}; exports.push(request); return request.promise;},
      importLocal(body) {const request = {...deferred(), body}; imports.push(request); return request.promise;},
      importLocalStatus() {const request = deferred(); statuses.push(request); return request.promise;},
    }},
    globals: {window: {location: {origin: 'https://panel.invalid'}}},
  }));
  const render = () => h.render(Keys);
  const issue = async () => {
    button(render(), 'keys.newKey').onClick();
    find(render(), 'Input', props => props.id === 'key-name').onChange({target: {value: 'fixture key'}});
    await button(render(), 'keys.create').onClick();
    render(); h.effects(); await flush();
  };
  const selectTarget = target => {
    find(render(), 'Select', props => ['ccswitch-claude', 'ccswitch-codex', 'zcode'].includes(props.value)).onValueChange(target);
    render(); h.effects();
  };
  return {h, clock, state, render, issue, selectTarget, exports, imports, statuses, creates};
}

test('key expiry labels advance on the shared clock without a list refresh', () => {
  const f = keysFixture(true);
  f.state.values.keys = [{id: 1, name: 'synthetic key', prefix: 'synthetic', enabled: true,
    expires_at: Math.floor(f.clock.now / 1000) + 5, models: [], ip_allowlist: [],
    used_tokens: 0, used_credit: 0, quota: 0, quota_credit: 0, realm: 'cn'}];
  f.render(); f.h.effects();
  const expired = () => nodes(f.render()).some(node => node.type === 'Badge' && node.props.children === 'keys.badgeExpired');
  assert.equal(expired(), false);
  assert.equal(f.clock.timers.size, 1);
  f.clock.advance(6000);
  assert.equal(expired(), true);
  f.h.unmount();
  assert.equal(f.clock.timers.size, 0);
});

test('invitation expiry disables revoke using clock ticks without another API read', async () => {
  const h = hooks(), clock = clockFixture(h); let reads = 0;
  const t = key => key;
  const {default: Invites} = load('app/(main)/members/RegistrationInvites.tsx', common(h, {
    '@/lib/use-now': {useNow: clock.useNow}, '@/lib/i18n/provider': {useT: () => t},
    '@/lib/portal-api': {portalTime: String, async portalFetch() {reads++; return {items: [
      {id: 'synthetic-invite', expires_at: Math.floor(clock.now / 1000) + 5, used_at: null, revoked: 0},
    ]};}},
  }));
  const render = () => h.render(Invites);
  render(); h.effects(); await flush();
  const revoke = () => find(render(), 'button', props => props.children === 'portal.invites.revoke');
  assert.equal(revoke().disabled, false);
  assert.equal(clock.timers.size, 1);
  clock.advance(6000);
  assert.equal(revoke().disabled, true);
  assert.equal(reads, 1);
  h.unmount(); assert.equal(clock.timers.size, 0);
});

test('failed upstream directory blocks both creating and submitting a default-bound key', async () => {
  const f = keysFixture();
  delete f.state.values.upstreams; f.state.errors.upstreams = new Error('directory offline');
  f.render(); f.h.effects();
  const create = button(f.render(), 'keys.newKey'); assert.equal(create.disabled, true); create.onClick();
  find(f.render(), 'Input', props => props.id === 'key-name').onChange({target: {value: 'fixture'}});
  const submit = button(f.render(), 'keys.create'); assert.equal(submit.disabled, true); await submit.onClick();
  assert.equal(f.creates.length, 0); f.h.unmount();
});

test('export target changes drop old payloads and old finalizers cannot unlock a newer export', async () => {
  const f = keysFixture(); f.render(); f.h.effects(); await f.issue();
  const old = button(f.render(), 'keys.exportBtn').onClick();
  assert.equal(f.exports[0].body.app, 'claude');
  f.selectTarget('ccswitch-codex');
  const current = button(f.render(), 'keys.exportBtn').onClick();
  f.exports[0].resolve({client: 'ccswitch', settings_config: {wrong: 'obsolete-claude'}}); await old;
  assert.doesNotMatch(JSON.stringify(f.render()), /obsolete-claude/);
  assert.equal(nodes(f.render()).find(node => node.type === 'Button' && node.props.onClick && node.props.disabled
    && node.props.children === 'common.loading')?.props.disabled, true);
  f.exports[1].resolve({client: 'ccswitch', settings_config: {correct: 'current-codex'}}); await current;
  assert.match(JSON.stringify(f.render()), /current-codex/); f.h.unmount();
});

test('closing a one-time key dialog removes results and rejects late secret material in a new dialog', async () => {
  const f = keysFixture(); f.render(); f.h.effects(); await f.issue();
  const old = button(f.render(), 'keys.exportBtn').onClick();
  button(f.render(), 'keys.savedIt').onClick(); await f.issue();
  assert.equal(f.creates.length, 2);
  f.exports[0].resolve({client: 'ccswitch', settings_config: {token: 'synthetic-key-1'}}); await old;
  assert.doesNotMatch(JSON.stringify(f.render()), /synthetic-key-1/);
  assert.match(JSON.stringify(f.render()), /synthetic-key-2/); f.h.unmount();
});

test('local import keeps one real mutation in flight and never attributes its result to another target', async () => {
  const f = keysFixture(); f.render(); f.h.effects(); await f.issue();
  const ready = {enabled: true, local_caller: true, clients: [{client: 'ccswitch', importable: true}, {client: 'zcode', importable: true}]};
  f.statuses.at(-1).resolve(ready); await flush();
  const first = button(f.render(), 'keys.importBtn').onClick();
  f.selectTarget('zcode'); f.statuses.at(-1).resolve(ready); await flush();
  // Force the event even while disabled to verify the synchronous write gate.
  await button(f.render(), 'common.loading').onClick();
  assert.equal(f.imports.length, 1);
  f.imports[0].resolve({method: 'direct', client: 'ccswitch', backup: 'obsolete-backup'}); await first;
  assert.doesNotMatch(JSON.stringify(f.render()), /obsolete-backup/);
  assert.equal(button(f.render(), 'keys.importBtn').disabled, false);
  f.h.unmount();
});

const pgConfig = {enabled: true, host: 'db.invalid', port: 5432, dbname: 'fixture', user: 'fixture', password: '***',
  sslmode: 'prefer', interval_minutes: 15, keep_local_backup: true, last_export_at: 0, last_import_at: 0};
const pgStatus = (running, step = '') => ({running, kind: 'export', ok: running ? null : true, logs: [], step,
  started_at: 0, percent: 1, tables_done: 0, tables_total: 1, rows: 0});
function pgFixture() {
  const h = hooks(), configs = [], statuses = [], runs = [], timers = new Map(), listeners = new Map();
  let now = 0, timerId = 0;
  const document = {hidden: false, addEventListener(name, callback) {listeners.set(name, callback);},
    removeEventListener(name, callback) {if (listeners.get(name) === callback) listeners.delete(name);}};
  const window = {setTimeout(callback, delay) {const id = ++timerId; timers.set(id, {callback, at: now + delay, delay}); return id;},
    clearTimeout(id) {timers.delete(id);}};
  const {PgSyncPanel} = load('components/common/settings/PgSyncPanel.tsx', common(h, {
    '@/lib/api': {errText: String, pgSyncApi: {
      config(signal) {const read = {...deferred(), signal}; configs.push(read); return read.promise;},
      status(signal) {const read = {...deferred(), signal}; statuses.push(read); return read.promise;},
      exportData() {const run = deferred(); runs.push(run); return run.promise;},
    }}, globals: {window, document},
  }));
  const render = () => h.render(PgSyncPanel);
  const settleConfig = async (running = false) => {
    configs.at(-1).resolve({config: pgConfig, status: pgStatus(running)}); await flush(); render(); h.effects();
  };
  const advance = async ms => {
    const target = now + ms;
    for (;;) {
      const next = [...timers].filter(([, timer]) => timer.at <= target).sort((a, b) => a[1].at - b[1].at)[0];
      if (!next) break;
      now = next[1].at; timers.delete(next[0]); next[1].callback(); await flush();
    }
    now = target;
  };
  const hide = hidden => {document.hidden = hidden; listeners.get('visibilitychange')?.();};
  return {h, render, configs, statuses, runs, timers, listeners, settleConfig, advance, hide};
}

test('backup polling has one in-flight read, pauses hidden tabs and rejects canceled late progress', async () => {
  const f = pgFixture(); f.render(); f.h.effects(); await f.settleConfig(true);
  await f.advance(1500); assert.equal(f.statuses.length, 1);
  await f.advance(60000); assert.equal(f.statuses.length, 1);
  assert.equal(f.timers.size, 0);
  f.hide(true); assert.equal(f.statuses[0].signal.aborted, true);
  f.statuses[0].resolve(pgStatus(false, 'obsolete-hidden-complete')); await flush();
  assert.doesNotMatch(JSON.stringify(f.render()), /obsolete-hidden-complete/);
  assert.equal(f.timers.size, 0);
  f.hide(false); assert.equal(f.statuses.length, 2);
  f.statuses[1].resolve(pgStatus(true, 'current-running')); await flush();
  assert.match(JSON.stringify(f.render()), /current-running/);
  assert.deepEqual([...f.timers.values()].map(timer => timer.delay), [1500]);
  f.h.unmount(); assert.equal(f.timers.size, 0); assert.equal(f.listeners.size, 0);
});

test('starting backup invalidates an earlier idle poll without allowing duplicate actions', async () => {
  const f = pgFixture(); f.render(); f.h.effects(); await f.settleConfig();
  await f.advance(15000); assert.equal(f.statuses.length, 1);
  const run = find(f.render(), 'ConfirmDialog', props => props.title === 'pgSync.exportConfirmTitle').onConfirm;
  const first = run(), duplicate = run(); assert.equal(f.runs.length, 1);
  assert.equal(f.statuses[0].signal.aborted, true);
  f.runs[0].resolve({ok: true, status: pgStatus(true, 'accepted-new-run')}); await Promise.all([first, duplicate]);
  f.render(); f.h.effects();
  f.statuses[0].resolve(pgStatus(false, 'obsolete-idle')); await flush();
  const tree = JSON.stringify(f.render());
  assert.match(tree, /accepted-new-run/); assert.doesNotMatch(tree, /obsolete-idle/);
  assert.equal([...f.timers.values()][0].delay, 1500);
  f.h.unmount();
});

test('backup unmount aborts configuration and progress reads and never schedules retries', async () => {
  const f = pgFixture(); f.render(); f.h.effects();
  f.h.unmount(); assert.equal(f.configs[0].signal.aborted, true);
  f.configs[0].resolve({config: {...pgConfig, host: 'obsolete-db.invalid'}, status: pgStatus(true)}); await flush();
  assert.doesNotMatch(JSON.stringify(f.render()), /obsolete-db/); assert.equal(f.timers.size, 0);
  const ready = pgFixture(); ready.render(); ready.h.effects(); await ready.settleConfig();
  await ready.advance(15000); ready.h.unmount(); assert.equal(ready.statuses[0].signal.aborted, true);
  ready.statuses[0].resolve(pgStatus(true, 'obsolete-after-unmount')); await flush();
  assert.equal(ready.timers.size, 0);
  assert.doesNotMatch(JSON.stringify(ready.render()), /obsolete-after-unmount/);
});

test('backup does not treat a status invalidated while hidden as proof of an idle job', async () => {
  const f = pgFixture(); f.render(); f.h.effects(); f.hide(true);
  await f.settleConfig(true);
  const beforeResume = find(f.render(), 'ConfirmDialog', props => props.title === 'pgSync.exportConfirmTitle');
  assert.equal(beforeResume.confirmDisabled, true);
  await beforeResume.onConfirm(); assert.equal(f.runs.length, 0);
  f.hide(false); assert.equal(f.statuses.length, 1);
  await find(f.render(), 'ConfirmDialog', props => props.title === 'pgSync.exportConfirmTitle').onConfirm();
  assert.equal(f.runs.length, 0);
  f.statuses[0].resolve(pgStatus(true, 'confirmed-running')); await flush(); f.render(); f.h.effects();
  assert.equal(find(f.render(), 'ConfirmDialog', props => props.title === 'pgSync.exportConfirmTitle').confirmDisabled, true);
  f.h.unmount();
});
