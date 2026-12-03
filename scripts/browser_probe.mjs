import {spawn} from 'node:child_process';
import {mkdtemp, rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';

if (typeof WebSocket !== 'function') throw new Error('Browser checks require Node.js 22 or later');
const url = process.argv[2];
if (!url) throw new Error('Expected the browser probe URL');

const profile = await mkdtemp(join(tmpdir(), 'meeting-browser-'));
let browser;
let closed;
let socket;
let timer;

async function inspect() {
  browser = spawn(process.env.CHROME_BIN || 'google-chrome', [
    '--headless', '--disable-gpu', '--remote-debugging-port=0',
    `--user-data-dir=${profile}`, '--no-first-run', '--no-default-browser-check', 'about:blank',
  ], {stdio: ['ignore', 'ignore', 'pipe']});
  closed = new Promise(resolve => browser.once('close', resolve));
  const endpoint = await new Promise((resolve, reject) => {
    let output = '';
    browser.once('error', reject);
    browser.once('exit', (code, signal) => reject(new Error(`Chrome exited before inspection: ${code ?? signal}`)));
    browser.stderr.on('data', chunk => {
      output += chunk.toString();
      const match = output.match(/DevTools listening on (ws:\/\/\S+)/);
      if (match) resolve(match[1]);
    });
  });

  socket = new WebSocket(endpoint);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, {once: true});
    socket.addEventListener('error', () => reject(new Error('Cannot connect to Chrome DevTools')), {once: true});
  });
  let nextId = 0;
  const commands = new Map();
  const events = new Map();
  socket.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    if (message.id) {
      const command = commands.get(message.id);
      if (!command) return;
      commands.delete(message.id);
      if (message.error) command.reject(new Error(JSON.stringify(message.error)));
      else command.resolve(message.result);
    } else {
      const key = `${message.sessionId}:${message.method}`;
      const listener = events.get(key);
      if (listener) {
        events.delete(key);
        listener(message.params);
      }
    }
  });
  socket.addEventListener('close', () => {
    for (const command of commands.values()) command.reject(new Error('Chrome DevTools connection closed'));
    commands.clear();
  });
  const send = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
    const id = ++nextId;
    commands.set(id, {resolve, reject});
    socket.send(JSON.stringify({id, method, params, sessionId}));
  });
  const {targetId} = await send('Target.createTarget', {url: 'about:blank'});
  const {sessionId} = await send('Target.attachToTarget', {targetId, flatten: true});
  await send('Page.enable', {}, sessionId);
  await send('Runtime.enable', {}, sessionId);
  await send('Runtime.addBinding', {name: 'meetingProbeComplete'}, sessionId);
  await send('Page.addScriptToEvaluateOnNewDocument', {
    source: `window.addEventListener('meeting-probe-complete', () => {
      window.meetingProbeComplete(document.documentElement.outerHTML);
    }, {once: true});`,
  }, sessionId);
  const completed = new Promise(resolve => {
    events.set(`${sessionId}:Runtime.bindingCalled`, result => resolve(result.payload));
  });
  const navigation = await send('Page.navigate', {url}, sessionId);
  if (navigation.errorText) throw new Error(navigation.errorText);
  const document = await completed;
  if (typeof document !== 'string') throw new Error('Chrome returned no completed probe document');
  return document;
}

try {
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error('Browser probes did not complete within 35 seconds')), 35000);
  });
  process.stdout.write(await Promise.race([inspect(), deadline]));
} catch (error) {
  console.error(error.stack || String(error));
  process.exitCode = 1;
} finally {
  clearTimeout(timer);
  socket?.close();
  browser?.kill();
  if (closed) await closed;
  await rm(profile, {recursive: true, force: true});
}
