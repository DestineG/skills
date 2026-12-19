import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { deflateRawSync, inflateRawSync } from 'node:zlib';
import { repairXml, validateXml } from '../scripts/drawio-xml.mjs';
import { diagramUrl, findCli, shortcut } from '../scripts/drawio-utils.mjs';
import shapes from '../scripts/find-shapes.js';

const scripts = fileURLToPath(new URL('../scripts/', import.meta.url));
const cells = '<mxCell id="0"/><mxCell parent="0" id="1"/>';
const model = (content = cells) => '<mxGraphModel><root>' + content + '</root></mxGraphModel>';
const vertex = '<mxCell id="a" parent="1" vertex="1" value="数据 &amp; R&amp;D 🚀"/>';
const xml = model(cells + vertex);
const encoded = deflateRawSync(encodeURIComponent(xml)).toString('base64');

test('repair removes surrounding prose and fixes only raw attribute characters and layer 1', () => {
  const label = "<mxCell id='a' parent='1' value='<b>R&D</b> &nbsp; &amp; &#38; &#x26; &quot;'/>";
  const broken = model(cells.replace('parent="0"', 'parent="1"') + label);
  const expected = model(cells + label.replaceAll('<b>', '&lt;b>').replace('</b>', '&lt;/b>')
    .replace('R&D', 'R&amp;D').replace('&nbsp;', '&amp;nbsp;'));
  assert.equal(repairXml('Diagram:\n~~~xml\n' + broken + '\n~~~\n'), expected);
  assert.equal(repairXml('~~~xml\n<?xml version="1.0"?>\n' + broken + '\n~~~'), expected);
  assert.equal(repairXml(expected), expected);
  assert.throws(() => repairXml(model(cells + vertex.replace('parent="1"', 'parent="a"'))), /cycle/);
});

test('valid UTF-8 XML and multi-page files are preserved, including compressed pages', () => {
  const file = '\uFEFF<?xml version="1.0"?>\r\n<mxfile><diagram>' + xml +
    '</diagram><diagram>' + encoded + '</diagram></mxfile>\r\n';
  validateXml(file);
  assert.equal(repairXml(file), file);
  assert.equal(repairXml('prefix<mxfile><diagram>' + xml + '</diagram></mxfile>suffix'),
    '<mxfile><diagram>' + xml + '</diagram></mxfile>');
});

test('validation rejects invalid XML, missing layers, duplicate IDs and dangling references', () => {
  for (const invalid of [
    '', '<mxfile/>', '<mxfile><diagram>broken</diagram></mxfile>', xml + xml,
    xml.replace('</root>', ''), xml.replace('R&amp;', 'R&'), xml.replace('数据', '<b>'),
    xml.replace('数据', '&#0;'), xml.replace('id="a"', 'id="a" id="b"'),
    model(''), model(cells + vertex + vertex), model(cells.replace('parent="0"', 'parent="1"')),
    model(cells + '<mxCell id="x" parent="missing"/>')
  ]) assert.throws(() => validateXml(invalid), Error, invalid);
  assert.throws(() => repairXml(xml + xml), /ambiguous/);
  assert.throws(() => repairXml('<other>' + xml + '</other>'), /ambiguous/);
});

test('edges require geometry and resolve references to wrapped cells', () => {
  const nodes = cells + vertex + '<UserObject id="b"><mxCell parent="1" vertex="1"/></UserObject>';
  const edge = '<mxCell parent="1" id="e" edge="1" source="b" target="a">';
  const geometry = '<mxGeometry relative="1" as="geometry"/></mxCell>';
  validateXml(model(nodes + edge + geometry));
  assert.throws(() => validateXml(model(nodes + edge + '</mxCell>')), /mxGeometry/);
  assert.throws(() => validateXml(model(nodes + edge.replace('target="a"', 'target="c"') + geometry)), /target/);
});

test('#R fragment round-trips Unicode XML via URI encoding, raw DEFLATE and base64', () => {
  const url = new URL(diagramUrl(xml));
  assert.equal(url.origin, 'https://app.diagrams.net');
  assert.equal(url.hash, '#R' + encodeURIComponent(encoded));
  const bytes = Buffer.from(decodeURIComponent(url.hash.slice(2)), 'base64');
  assert.equal(decodeURIComponent(inflateRawSync(bytes).toString()), xml);
  assert.throws(() => diagramUrl('<broken/>'));
});

test('InternetShortcut preserves query separators and the full fragment with CRLF', () => {
  assert.equal(shortcut(xml), '[InternetShortcut]\r\nURL=https://app.diagrams.net/' +
    '?grid=0&pv=0&border=10&edit=_blank#R' + encodeURIComponent(encoded) + '\r\n');
});

function cli(...args) {
  return spawnSync(process.execPath, [join(scripts, 'drawio-utils.mjs'), ...args], {
    encoding: 'utf8', env: { ...process.env, DRAWIO_PATH: process.execPath }
  });
}

test('CLI reports help, usage errors and an explicit executable path without discovery', () => {
  assert.match(cli('--help').stdout, /Usage:/);
  for (const args of [[], ['unknown'], ['find', 'extra'], ['validate'], ['url', 'a', 'b'],
    ['repair', '--oops'], ['shortcut', 'a'], ['shortcut', 'a', 'a.drawio']]) {
    const result = cli(...args);
    assert.equal(result.status, 2, result.stderr);
    assert.match(result.stderr, /Usage:/);
  }
  const result = cli('find');
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout.trim(), process.execPath);
});

test('Windows falls back to PATH and standard installs when PowerShell cannot start', () => {
  const commands = [];
  const options = {
    platform: 'win32',
    env: { PATH: 'X:\\empty;"X:\\test tools"', ProgramFiles: 'X:\\apps', LOCALAPPDATA: 'X:\\local' },
    execFile(command) {
      commands.push(command);
      throw new Error('ENOENT');
    }
  };
  const discover = (...files) => findCli({ ...options, isExecutable: file => files.includes(file) });
  const onPath = 'X:\\test tools\\draw.io.exe';
  const system = 'X:\\apps\\draw.io\\draw.io.exe';
  const user = 'X:\\local\\Programs\\draw.io\\draw.io.exe';
  assert.equal(discover(onPath, system), onPath);
  assert.deepEqual(commands, ['powershell.exe']);
  assert.equal(discover(system), system);
  assert.equal(discover(user), user);
  assert.equal(discover(), null);
});

test('WSL scans mounted drives in order and skips unreadable user folders', () => {
  const entries = names => names.map(name => ({ name, isDirectory: () => true }));
  const visited = [];
  const options = {
    platform: 'linux', wsl: true, env: {},
    execFile: () => { throw new Error('interop unavailable'); },
    readDir(root) {
      visited.push(root);
      if (root === '/mnt') return entries(['z', 'd', 'backup', 'c']);
      if (root === '/mnt/d/Users') return entries(['Test User']);
      throw new Error('EACCES');
    }
  };
  const system = '/mnt/d/Program Files/draw.io/draw.io.exe';
  const user = '/mnt/d/Users/Test User/AppData/Local/Programs/draw.io/draw.io.exe';
  assert.equal(findCli({ ...options, isExecutable: file => file === system }), system);
  assert.deepEqual(visited, ['/mnt', '/mnt/c/Users']);
  assert.equal(findCli({ ...options, isExecutable: file => file === user }), user);
  const snap = '/snap/bin/drawio';
  assert.equal(findCli({ ...options, isExecutable: file => file === snap }), snap);
});

test('CLI handles spaces, validates before writing and protects existing shortcuts', t => {
  const dir = mkdtempSync(join(tmpdir(), 'drawio test files-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const input = join(dir, '流程图 1.drawio');
  const output = join(dir, 'diagram 1.url');
  const invalidBytes = Buffer.concat([Buffer.from([0xff]), Buffer.from(xml)]);
  writeFileSync(input, invalidBytes);
  assert.equal(cli('repair', input).status, 1);
  assert.deepEqual(readFileSync(input), invalidBytes);
  writeFileSync(input, '<mxGraphModel><root/></mxGraphModel>');
  assert.equal(cli('repair', input).status, 1);
  assert.equal(readFileSync(input, 'utf8'), '<mxGraphModel><root/></mxGraphModel>');
  writeFileSync(input, 'prefix' + xml);
  assert.equal(cli('validate', input).status, 1);
  assert.equal(cli('repair', input).status, 0);
  assert.equal(readFileSync(input, 'utf8'), xml);
  assert.equal(cli('validate', input).status, 0);
  assert.equal(cli('url', input).stdout.trim(), diagramUrl(xml));
  assert.equal(cli('shortcut', input, output).status, 0);
  assert.equal(readFileSync(output, 'utf8'), shortcut(xml));
  assert.equal(cli('shortcut', input, output).status, 1);
});

test('shape lookup prefers HTTPS proxy, supports HTTP fallback and reports unsupported runtimes', () => {
  const http = { setGlobalProxyFromEnv: env => { http.env = env; } };
  shapes.configureProxy({ HTTPS_PROXY: 'https://one', HTTP_PROXY: 'http://two', NO_PROXY: 'local' }, http);
  assert.deepEqual(http.env, { HTTPS_PROXY: 'https://one', NO_PROXY: 'local' });
  shapes.configureProxy({ http_proxy: 'http://two' }, http);
  assert.equal(http.env.HTTPS_PROXY, 'http://two');
  assert.throws(() => shapes.configureProxy({ HTTPS_PROXY: 'https://one' }, {}), {
    message: 'Proxy detected. Use Node.js 24.14+ or a runtime with http.setGlobalProxyFromEnv for built-in proxy support.'
  });
});

test('shape lookup reports HTTP failures without a network request or stack trace', () => {
  const stub = 'data:text/javascript,globalThis.fetch = async () => ({ok: false, status: 503})';
  const result = spawnSync(process.execPath, ['--import', stub, 'find-shapes.js', 'aws4 lambda'], {
    cwd: scripts,
    encoding: 'utf8',
    env: { ...process.env, HTTPS_PROXY: '', HTTP_PROXY: '', https_proxy: '', http_proxy: '' }
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /HTTP 503.*HTTPS_PROXY/);
  assert.doesNotMatch(result.stderr, /at main/);
});

test('Windows launcher waits for completion and preserves paths and JSON', {
  skip: process.platform !== 'win32'
}, () => {
  // Use Node as a local Desktop stand-in. A delayed nonzero exit must reach PowerShell.
  const run = code => spawnSync('powershell.exe', [
    '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned', '-Command',
    "./drawio.ps1 -Arguments @('-e', '" + code + "', 'input file.drawio', '[{\"layout\":\"elkTree\"}]')"
  ], { cwd: scripts, env: { ...process.env, DRAWIO_PATH: process.execPath }, encoding: 'utf8' });
  const result = run('console.log(JSON.stringify(process.argv.slice(1)))');
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(JSON.parse(result.stdout), ['input file.drawio', '[{"layout":"elkTree"}]']);
  const failure = run('setTimeout(() => process.exit(7), 50)');
  assert.notEqual(failure.status, 0);
  assert.match(failure.stderr, /exited with code 7/);
});
