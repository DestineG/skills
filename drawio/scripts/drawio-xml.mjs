// Focused checks for draw.io XML, not a general XML processor. Keep source
// formatting by recording edits only at the attribute values we understand.
import { inflateRawSync } from 'node:zlib';

const bareAmp = /&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[\da-fA-F]+);)/g;
const illegal = /[^\t\n\r\u0020-\uD7FF\uE000-\uFFFD\u{10000}-\u{10FFFF}]/u;
const declaration = /<\?xml\s+version\s*=\s*(?:"1\.0"|'1\.0')[^?]*\?>/;

function decode(value) {
  if (value.match(bareAmp) || illegal.test(value)) throw new Error('Invalid XML character or entity');
  const named = { amp: '&', lt: '<', gt: '>', apos: "'", quot: '"' };
  return value.replace(/&([^;]+);/g, (_, key) => {
    if (key in named) return named[key];
    const code = key.startsWith('#x') ? parseInt(key.slice(2), 16) : Number(key.slice(1));
    const char = String.fromCodePoint(code);
    if (illegal.test(char)) throw new Error('Invalid XML character reference');
    return char;
  });
}

function parse(xml, repair) {
  const document = { children: [] };
  const stack = [document];
  const edits = [];
  let pos = xml.startsWith('\uFEFF') ? 1 : 0;
  take(new RegExp(declaration.source, 'y'));

  function take(pattern) {
    pattern.lastIndex = pos;
    const match = pattern.exec(xml);
    if (match) pos = pattern.lastIndex;
    return match;
  }

  while (pos < xml.length) {
    const parent = stack.at(-1);
    if (take(/[ \t\r\n]+/y)) continue;
    const close = take(/<\/([\w:.-]+)\s*>/y);
    if (close) {
      if (parent.tag !== close[1]) throw new Error('Unexpected ' + close[0]);
      stack.pop();
      continue;
    }
    if (parent.tag === 'diagram' && xml[pos] !== '<') {
      parent.payload = take(/[^<]+/y)[0].trim();
      continue;
    }
    const start = take(/<([a-zA-Z_:][\w:.-]*)/y);
    if (!start) throw new Error('Unexpected XML at offset ' + pos);
    const tag = start[1];
    const attrs = Object.create(null);
    const node = { tag, attrs, children: [] };
    parent.children.push(node);
    let parentEdit;
    while (!take(/\s*\/?>/y)) {
      const attr = take(/\s+([a-zA-Z_:][\w:.-]*)\s*=\s*("[^"]*"|'[^']*')/y);
      if (!attr) throw new Error('Malformed <' + tag + '> at offset ' + pos);
      const [, key, quoted] = attr;
      if (key in attrs) throw new Error('Duplicate attribute ' + key);
      const raw = quoted.slice(1, -1);
      const value = repair ? raw.replace(/</g, '&lt;').replace(bareAmp, '&amp;') : raw;
      if (value.includes('<')) throw new Error('Unescaped < in ' + key);
      attrs[key] = decode(value);
      if (repair && (value !== raw || key === 'parent')) {
        const edit = { start: pos - quoted.length + 1, end: pos - 1, value };
        edits.push(edit);
        if (key === 'parent') parentEdit = edit;
      }
    }
    if (repair && tag === 'mxCell' && attrs.id === '1' && attrs.parent === '1') {
      attrs.parent = parentEdit.value = '0';
    }
    if (xml[pos - 2] !== '/') stack.push(node);
  }
  if (stack.length > 1) throw new Error('Unclosed <' + stack.at(-1).tag + '>');
  if (document.children.length !== 1) throw new Error('Expected one XML document');
  let result = '';
  let offset = 0;
  for (const edit of edits) {
    result += xml.slice(offset, edit.start) + edit.value;
    offset = edit.end;
  }
  return { root: document.children[0], xml: result + xml.slice(offset) };
}

function checkModel(model) {
  const roots = model.children.filter(child => child.tag === 'root');
  if (model.tag !== 'mxGraphModel' || roots.length !== 1) throw new Error('Expected mxGraphModel with one root');
  const cells = new Map();
  for (const node of roots[0].children) {
    const cell = node.tag === 'mxCell' ? node : node.children.find(child => child.tag === 'mxCell');
    if (!cell) throw new Error('Expected an mxCell in ' + node.tag);
    const id = node.attrs.id ?? cell.attrs.id;
    if (!id || cells.has(id)) throw new Error('Missing or duplicate cell id ' + (id ?? ''));
    if (cell.attrs.edge === '1' && !cell.children.some(child =>
      child.tag === 'mxGeometry' && child.attrs.relative === '1' && child.attrs.as === 'geometry')) {
      throw new Error('Edge ' + id + ' needs relative mxGeometry');
    }
    cells.set(id, cell.attrs);
  }
  if (!cells.has('0') || cells.get('0').parent != null || cells.get('1')?.parent !== '0') {
    throw new Error('Expected root cell 0 and layer 1 with parent 0');
  }
  const checked = new Set(['0']);
  for (const [id, attrs] of cells) {
    for (const key of ['source', 'target']) {
      if (key in attrs && !cells.has(attrs[key])) throw new Error('Unknown ' + key + ' on cell ' + id);
    }
    let current = id;
    const chain = new Set();
    while (!checked.has(current)) {
      if (chain.has(current)) throw new Error('Parent cycle at cell ' + current);
      if (!cells.has(current)) throw new Error('Unknown parent of cell ' + id);
      chain.add(current);
      current = cells.get(current).parent;
    }
    for (const key of chain) checked.add(key);
  }
}

function checkDocument(root) {
  if (root.tag === 'mxGraphModel') return checkModel(root);
  if (root.tag !== 'mxfile' || !root.children.length) throw new Error('Expected mxGraphModel or populated mxfile');
  for (const page of root.children) {
    if (page.tag !== 'diagram' || page.children.length + Number(!!page.payload) !== 1) {
      throw new Error('Expected one model per diagram');
    }
    if (page.payload) {
      const payload = page.payload.replace(/[ \t\r\n]/g, '');
      if (!/^[A-Za-z0-9+/]+={0,2}$/.test(payload)) throw new Error('Invalid compressed diagram');
      const bytes = Buffer.from(payload, 'base64');
      const text = inflateRawSync(bytes, { maxOutputLength: 64 * 1024 * 1024 }).toString();
      checkModel(parse(decodeURIComponent(text), false).root);
    } else {
      checkModel(page.children[0]);
    }
  }
}

export function validateXml(xml) {
  checkDocument(parse(xml, false).root);
}

export function repairXml(xml) {
  const start = xml.search(/<(?:mxfile|mxGraphModel)(?=[\s>])/);
  if (start < 0) throw new Error('No draw.io XML found');
  const tag = xml.startsWith('<mxfile', start) ? 'mxfile' : 'mxGraphModel';
  const close = new RegExp('</' + tag + '\\s*>', 'g');
  close.lastIndex = start;
  if (!close.test(xml)) throw new Error('Missing closing ' + tag);
  const after = close.lastIndex;
  const prefix = xml.slice(0, start);
  const suffix = xml.slice(after);
  // Discard fences and prose, never another document or an enclosing XML element.
  const before = prefix.replace(declaration, '');
  if (/<[a-zA-Z_!?]/.test(before + suffix)) {
    throw new Error('Refusing ambiguous XML input');
  }
  if (before.trim() || suffix.trim()) xml = xml.slice(start, after);
  const result = parse(xml, true);
  checkDocument(result.root);
  return result.xml;
}
