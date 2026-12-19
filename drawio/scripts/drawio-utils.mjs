import { execFileSync } from 'node:child_process';
import { accessSync, constants, readFileSync, realpathSync, statSync, writeFileSync } from 'node:fs';
import { homedir, release } from 'node:os';
import { delimiter, extname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { deflateRawSync } from 'node:zlib';
import { repairXml, validateXml } from './drawio-xml.mjs';

export function diagramUrl(xml) {
  validateXml(xml);
  const data = deflateRawSync(encodeURIComponent(xml)).toString('base64');
  return 'https://app.diagrams.net/?grid=0&pv=0&border=10&edit=_blank#R' + encodeURIComponent(data);
}

export function shortcut(xml) {
  return '[InternetShortcut]\r\nURL=' + diagramUrl(xml) + '\r\n';
}

function probe(command, args) {
  try {
    return execFileSync(command, args, {
      encoding: 'utf8', windowsHide: true, timeout: 15000, stdio: ['ignore', 'pipe', 'ignore']
    }).trim();
  } catch {
    return '';
  }
}

function executable(file) {
  try {
    accessSync(file, constants.X_OK);
    return statSync(file).isFile();
  } catch {
    return false;
  }
}

export function findCli() {
  if (process.env.DRAWIO_PATH) {
    const path = resolve(process.env.DRAWIO_PATH);
    if (!executable(path)) throw new Error('Invalid DRAWIO_PATH: ' + path);
    return path;
  }
  const windows = process.platform === 'win32';
  const wsl = process.platform === 'linux' && /microsoft|wsl/i.test(release());
  if (windows || wsl) {
    const script = fileURLToPath(new URL('./drawio.ps1', import.meta.url));
    const psPath = wsl ? probe('wslpath', ['-w', script]) : script;
    const winPath = psPath && probe('powershell.exe', [
      '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned', '-File', psPath, '-Find'
    ]);
    const file = wsl && winPath ? probe('wslpath', ['-u', winPath]) : winPath;
    if (file && executable(file)) return file;
    if (windows) return null;
  }
  const paths = (process.env.PATH || '').split(delimiter).filter(Boolean);
  for (const dir of paths) {
    for (const name of ['drawio', 'draw.io']) {
      const file = resolve(dir, name);
      // Snap dispatches by symlink name. Only macOS needs the bundle path.
      if (executable(file)) return process.platform === 'darwin' ? realpathSync(file) : file;
    }
  }
  if (process.platform === 'darwin') {
    const binary = 'Contents/MacOS/draw.io';
    for (const dir of ['/Applications', join(homedir(), 'Applications')]) {
      const file = join(dir, 'draw.io.app', binary);
      if (executable(file)) return file;
    }
    const apps = probe('mdfind', ["kMDItemCFBundleIdentifier == 'com.jgraph.drawio.desktop'"]);
    return apps.split('\n').filter(Boolean).map(app => join(app, binary)).find(executable);
  }
  const defaults = ['/snap/bin/drawio', '/opt/drawio/drawio'];
  if (wsl) defaults.unshift('/mnt/c/Program Files/draw.io/draw.io.exe');
  return defaults.find(executable);
}

const usage = [
  'Usage: node drawio-utils.mjs find',
  '       node drawio-utils.mjs validate|repair|url FILE.drawio',
  '       node drawio-utils.mjs shortcut FILE.drawio OUTPUT.url'
].join('\n');

function main(args) {
  const [command, file, output] = args;
  if (args.length === 1 && ['-h', '--help'].includes(command)) return console.log(usage);
  if (command === 'find' && args.length === 1) {
    const path = findCli();
    if (!path) throw new Error('draw.io Desktop not found. Check installation or set DRAWIO_PATH.');
    return console.log(path);
  }
  const valid = command === 'shortcut'
    ? args.length === 3 && extname(output).toLowerCase() === '.url'
    : ['validate', 'repair', 'url'].includes(command) && args.length === 2;
  if (!valid || !file || file.startsWith('-')) {
    console.error(usage);
    process.exitCode = 2;
    return;
  }
  // Reject malformed UTF-8 instead of overwriting it with replacement characters.
  const xml = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(readFileSync(file));
  switch (command) {
    case 'repair': {
      const fixed = repairXml(xml);
      if (fixed !== xml) writeFileSync(file, fixed);
      console.log(fixed === xml ? 'Unchanged' : 'Repaired');
      break;
    }
    case 'validate':
      validateXml(xml);
      console.log('Valid');
      break;
    case 'url':
      console.log(diagramUrl(xml));
      break;
    case 'shortcut':
      writeFileSync(output, shortcut(xml), { flag: 'wx' });
      console.log(resolve(output));
      break;
  }
}

if (process.argv[1] && realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    main(process.argv.slice(2));
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
