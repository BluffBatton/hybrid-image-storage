import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, dirname, join, resolve } from 'node:path';
import { connectBrowser, until } from '../frontend/test/live-browser.js';

const [kind, phase, run] = process.argv.slice(2);
assert.match(run ?? '', /^e13-[a-zA-Z0-9-]+$/);
const web = 'http://127.0.0.1:5294';
const api = 'http://127.0.0.1:8224';
const rpc = 'http://127.0.0.1:8664';
const scopePath = /-(?:resumed|retry)-r[1-5]$/.test(run)
  ? 'materials/lab4-checkpoint/health-after.json'
  : 'runtime/lab4/lab402-scope.json';
const scope = JSON.parse((await readFile(scopePath, 'utf8')).replace(/^\uFEFF/, ''));
const health = await fetch(api + '/api/health').then(r => r.json());
assert.equal(health.deployment_id, scope.deployment_id);
const out = await mkdir(resolve('runtime/lab4/browser', run, phase), { recursive: true })
  .then(() => resolve('runtime/lab4/browser', run, phase));
const browserPath = process.env.LAB3_BROWSER_EXECUTABLE ||
  join(process.env['ProgramFiles(x86)'] ?? 'C:/Program Files (x86)', 'Microsoft', 'Edge', 'Application', 'msedge.exe');
const profile = await mkdtemp(join(tmpdir(), 'lab4-e13-'));
const child = spawn(browserPath, ['--headless=new', '--disable-gpu', '--disable-background-networking',
  '--no-first-run', '--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1',
  '--user-data-dir=' + profile, 'about:blank'], { windowsHide: true, stdio: 'ignore' });

async function readRpc(method, params = []) {
  assert.ok(['eth_blockNumber', 'eth_getTransactionReceipt'].includes(method));
  const reply = await fetch(rpc, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ jsonrpc: '2.0', method, params, id: 1 }) }).then(r => r.json());
  assert.equal(reply.error, undefined);
  return reply.result;
}

function localWallet(url) {
  async function send(method, params) {
    const reply = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', method, params, id: 1 }) }).then(r => r.json());
    if (reply.error) throw Object.assign(new Error(reply.error.message), { code: reply.error.code });
    return reply.result;
  }
  let reject = true;
  window.ethereum = {
    async request({ method, params }) {
      if (['eth_accounts', 'eth_requestAccounts'].includes(method)) return [(await send('eth_accounts'))[4]];
      if (method === 'eth_sendTransaction' && reject) {
        reject = false;
        throw Object.assign(new Error('User rejected'), { code: 4001 });
      }
      return send(method, params);
    },
    on() {},
    removeListener() {},
  };
}

let page;
let outcome = { run, phase, kind, deployment: scope.deployment_id, timestamp_utc: new Date().toISOString(),
  browser: 'Edge headless, local EIP-1193 fixture for the wallet case', status: 'error' };
child.on('error', () => {});
try {
  const port = await until(async () => {
    try { return (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0]; } catch { return null; }
  }, 'browser DevTools');
  const pages = await fetch(`http://127.0.0.1:${port}/json/list`).then(r => r.json());
  page = await connectBrowser(pages.find(t => t.type === 'page').webSocketDebuggerUrl);
  for (const domain of ['Page', 'DOM', 'Network', 'Runtime']) await page.command(`${domain}.enable`);
  await page.command('Emulation.setDeviceMetricsOverride', { width: 1280, height: 960, deviceScaleFactor: 1, mobile: false });
  async function navigate(path) { await page.command('Page.navigate', { url: web + path }); }
  async function capture(name, message) {
    if (message) {
      await page.evaluate(`(() => {
        const text = ${JSON.stringify(message)};
        const candidates = Array.from(document.querySelectorAll('main *, [role="alert"]'));
        const visible = candidates.find(node => node.getClientRects().length &&
          Array.from(node.childNodes).some(child => child.nodeType === Node.TEXT_NODE &&
            child.textContent.trim() === text));
        visible?.scrollIntoView({ block: 'center', behavior: 'instant' });
      })()`);
    }
    const { data } = await page.command('Page.captureScreenshot', { format: 'png' });
    await writeFile(join(out, name + '.png'), Buffer.from(data, 'base64'), { flag: 'wx' });
  }
  if (kind === 'wallet') {
    await page.command('Page.addScriptToEvaluateOnNewDocument', { source: `(${localWallet.toString()})(${JSON.stringify(rpc)})` });
    await navigate('/#/my-images');
    await page.click('#sign-in');
    await until(() => page.evaluate(`Boolean(document.querySelector('#profile-roles .role-tag'))`), 'signed owner');
    await page.click('button', 'Upload Image');
    const data = await page.evaluate(`(() => { const canvas=document.createElement('canvas');canvas.width=64;canvas.height=48;
      const ctx=canvas.getContext('2d');ctx.fillStyle='#2484e0';ctx.fillRect(0,0,64,48);return canvas.toDataURL().split(',')[1] })()`);
    const png = join(out, 'input.png');
    await writeFile(png, Buffer.from(data, 'base64'), { flag: 'wx' });
    await page.fill('#upload-title', 'LAB4-02 ' + run);
    await page.file('#upload-file', png);
    const before = await readRpc('eth_blockNumber');
    await page.click('button', 'Prepare Upload');
    await page.text('You declined the wallet transaction.');
    assert.equal(await readRpc('eth_blockNumber'), before);
    await capture('wallet-rejected', 'You declined the wallet transaction.');
    await page.click('button', 'Prepare Upload');
    await page.text('Image registration and upload confirmed');
    const hash = await until(() => page.evaluate(`document.querySelector('.upload-progress')?.innerText.match(/0x[0-9a-f]{64}/i)?.[0]`), 'new receipt');
    assert.equal((await readRpc('eth_getTransactionReceipt', [hash])).status, '0x1');
    await capture('wallet-recovered', 'Image registration and upload confirmed');
    outcome = { ...outcome, rejected_message: 'You declined the wallet transaction.', unchanged_block: before, confirmed_tx: hash };
  } else if (phase === 'during' && kind === 'postgres') {
    await navigate('/#/library');
    await page.text('The service is temporarily unavailable.');
    outcome.message = 'The service is temporarily unavailable.';
  } else if (phase === 'during' && kind === 'oracle') {
    await navigate('/#/');
    await page.text('Contract paused');
    outcome.message = 'Contract paused';
  } else {
    await navigate('/#/audit?audit=1');
    await page.click('button', 'Verify IPFS Report SHA-256');
    const message = phase === 'during' ? 'Report verification is unavailable. Check RPC and IPFS connectivity.' : 'MATCH';
    await page.text(message);
    outcome.message = message;
  }
  if (kind !== 'wallet') await capture(kind + '-' + phase, outcome.message);
  assert.deepEqual(page.errors, []);
  outcome.status = 'ok';
} catch (error) {
  outcome.error_kind = error.name;
  outcome.error = error.message;
  throw error;
} finally {
  await writeFile(join(out, 'evidence.json'), JSON.stringify(outcome, null, 2), { flag: 'wx' });
  try { await page?.command('Browser.close'); } catch {}
  page?.close();
  if (child.exitCode === null) child.kill();
  if (dirname(await realpath(profile)) === await realpath(tmpdir()) && basename(profile).startsWith('lab4-e13-')) {
    await rm(profile, { recursive: true, force: true, maxRetries: 7, retryDelay: 150 });
  }
}
