import { execFileSync } from 'node:child_process';
import { accessSync, constants, readdirSync, readFileSync, realpathSync, statSync, writeFileSync } from 'node:fs';
import { homedir, release } from 'node:os';
import { extname, join, posix, resolve, win32 } from 'node:path';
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

function probe(execFile, command, args) {
  try {
    return execFile(command, args, {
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

function findWslInstall(readDir, isExecutable) {
  function directories(root) {
    try {
      return readDir(root, { withFileTypes: true })
        .filter(entry => entry.isDirectory()).map(entry => entry.name).sort();
    } catch {
      // An inaccessible mount or Users folder should not hide other drives.
      return [];
    }
  }

  for (const drive of directories('/mnt')) {
    if (!/^[a-z]$/i.test(drive)) continue;
    const root = '/mnt/' + drive;
    for (const dir of ['Program Files', 'Program Files (x86)']) {
      const file = posix.join(root, dir, 'draw.io', 'draw.io.exe');
      if (isExecutable(file)) return file;
    }
    const users = posix.join(root, 'Users');
    for (const user of directories(users)) {
      const file = posix.join(users, user, 'AppData/Local/Programs/draw.io/draw.io.exe');
      if (isExecutable(file)) return file;
    }
  }
}

export function findCli({
  platform = process.platform, env = process.env,
  wsl = platform === 'linux' && /microsoft|wsl/i.test(release()),
  execFile = execFileSync, readDir = readdirSync, isExecutable = executable
} = {}) {
  const windows = platform === 'win32';
  const paths = windows ? win32 : posix;
  if (env.DRAWIO_PATH) {
    const path = paths.resolve(env.DRAWIO_PATH);
    if (!isExecutable(path)) throw new Error('Invalid DRAWIO_PATH: ' + path);
    return path;
  }
  if (windows || wsl) {
    const script = fileURLToPath(new URL('./drawio.ps1', import.meta.url));
    const psPath = wsl ? probe(execFile, 'wslpath', ['-w', script]) : script;
    const winPath = psPath && probe(execFile, 'powershell.exe', [
      '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned', '-File', psPath, '-Find'
    ]);
    const file = wsl && winPath ? probe(execFile, 'wslpath', ['-u', winPath]) : winPath;
    if (file && isExecutable(file)) return file;
  }
  const names = windows ? ['draw.io.exe', 'drawio.exe'] : ['drawio', 'draw.io'];
  for (const entry of (env.PATH || '').split(paths.delimiter)) {
    const dir = windows ? entry.replace(/^"(.*)"$/, '$1') : entry;
    if (!dir) continue;
    for (const name of names) {
      const file = paths.resolve(dir, name);
      // Snap dispatches by symlink name. Only macOS needs the bundle path.
      if (isExecutable(file)) return platform === 'darwin' ? realpathSync(file) : file;
    }
  }
  if (windows) {
    const programs = env.LOCALAPPDATA && win32.join(env.LOCALAPPDATA, 'Programs');
    for (const dir of [env.ProgramFiles, env.ProgramW6432, programs, env['ProgramFiles(x86)']]) {
      if (!dir) continue;
      const file = win32.join(dir, 'draw.io', 'draw.io.exe');
      if (isExecutable(file)) return file;
    }
    return null;
  }
  if (platform === 'darwin') {
    const binary = 'Contents/MacOS/draw.io';
    for (const dir of ['/Applications', join(homedir(), 'Applications')]) {
      const file = join(dir, 'draw.io.app', binary);
      if (isExecutable(file)) return file;
    }
    const apps = probe(execFile, 'mdfind', ["kMDItemCFBundleIdentifier == 'com.jgraph.drawio.desktop'"]);
    return apps.split('\n').filter(Boolean).map(app => join(app, binary)).find(isExecutable);
  }
  if (wsl) {
    const file = findWslInstall(readDir, isExecutable);
    if (file) return file;
  }
  return ['/snap/bin/drawio', '/opt/drawio/drawio'].find(isExecutable);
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
