// Text only: follow page contents and their fonts. Never render the PDF or read attachments as text.
const paste = 'Paste your resume text or choose a TXT file.';
const maxBytes = 5_000_000;
const winAnsi = new TextDecoder('windows-1252');
const utf16 = new TextDecoder('utf-16be');

function check(ok) {
  if (!ok) throw new Error(`This PDF uses a format the local reader cannot interpret. ${paste}`);
}

function limit(ok) {
  if (!ok) throw new Error(`This PDF is too large or complex to read locally. ${paste}`);
}

// Keep byte offsets and character codes intact, including 0x80-0x9f (not Latin-1 in TextDecoder).
function binary(bytes) {
  let text = '';
  for (let i = 0; i < bytes.length; i += 8192) text += String.fromCharCode(...bytes.subarray(i, i + 8192));
  return text;
}

function ascii85(bytes, remaining) {
  const out = new Uint8Array(Math.min(remaining, bytes.length * 4));
  let count = 0, value = 0, length = 0;
  function write(n) {
    check(value <= 0xffffffff);
    limit(length + n <= out.length);
    for (let i = 0; i < n; i++) out[length++] = value >>> (24 - i * 8);
    count = value = 0;
  }
  for (let i = 0; i < bytes.length; i++) {
    const c = bytes[i];
    if (c === 0 || c === 32 || (c >= 9 && c <= 13)) continue;
    if (!length && !count && c === 60 && bytes[i + 1] === 126) { i++; continue; } // optional <~
    if (c === 126) { // ~> ends the stream. Pad the last group with 'u'.
      check(bytes[i + 1] === 62 && count !== 1);
      if (count) {
        for (let j = count; j < 5; j++) value = value * 85 + 84;
        write(count - 1);
      }
      return out.subarray(0, length);
    }
    if (c === 122) { // z stands for four zero bytes.
      check(!count);
      write(4);
    } else {
      check(c >= 33 && c <= 117);
      value = value * 85 + c - 33;
      if (++count === 5) write(4);
    }
  }
  check(false);
}

async function inflate(bytes, remaining) {
  check(typeof DecompressionStream !== 'undefined');
  // PDF uses zlib. Keep support for older exports with a bare DEFLATE stream.
  const wrapped = (bytes[0] & 15) === 8 && (bytes[0] * 256 + bytes[1]) % 31 === 0;
  try {
    const decoder = new DecompressionStream(wrapped ? 'deflate' : 'deflate-raw');
    const bounded = new Blob([bytes]).stream().pipeThrough(decoder).pipeThrough(new TransformStream({
      transform(chunk, controller) {
        remaining -= chunk.length;
        limit(remaining >= 0);
        controller.enqueue(chunk);
      },
    }));
    return new Uint8Array(await new Response(bounded).arrayBuffer());
  } catch (error) {
    limit(remaining >= 0);
    throw new Error(`Could not decode the compressed PDF. ${paste}`, {cause: error});
  }
}

class Reference {
  constructor(key) { this.key = key; }
}

// One lexer for object dictionaries, text operands and ToUnicode maps. Strings stay
// as bytes until the current font is known; names and operators are JS strings.
class Reader {
  constructor(source, budget, offset = 0) {
    this.source = source;
    this.budget = budget;
    this.pos = offset;
  }

  take(pattern) {
    pattern.lastIndex = this.pos;
    const match = pattern.exec(this.source);
    if (match) this.pos = pattern.lastIndex;
    return match;
  }

  literal() {
    const bytes = [];
    const escapes = {n: 10, r: 13, t: 9, b: 8, f: 12};
    let depth = 1;
    while (this.pos < this.source.length) {
      limit(bytes.length <= 200_000);
      const c = this.source[this.pos++];
      if (c === '(') depth++;
      if (c === ')' && --depth === 0) return Uint8Array.from(bytes);
      if (c !== '\\') {
        bytes.push(c.charCodeAt(0));
      } else if (!this.take(/\r\n?|\n/y)) {
        const octal = this.take(/[0-7]{1,3}/y);
        if (octal) bytes.push(parseInt(octal[0], 8));
        else {
          const escaped = this.source[this.pos++];
          check(escaped !== undefined);
          bytes.push(escapes[escaped] ?? escaped.charCodeAt(0));
        }
      }
    }
    check(false);
  }

  next(depth = 0) {
    limit(--this.budget.tokens >= 0 && depth <= 32);
    this.take(/(?:[\x00\t\n\f\r ]|%[^\r\n]*)*/y);
    if (this.pos === this.source.length) return undefined;
    const match = this.take(/<<|>>|[<>()\[\]]|\/?[^\x00\t\n\f\r ()<>\[\]\/%]+|\//y);
    check(match);
    const token = match[0];
    limit(token.length <= 1024);
    if (token === '(') return this.literal();
    if (token === '<') {
      const hex = this.take(/([0-9a-fA-F\x00\t\n\f\r ]*)>/y);
      check(hex);
      const digits = hex[1].replace(/[\x00\t\n\f\r ]/g, '');
      limit(digits.length <= 400_000);
      const bytes = new Uint8Array(Math.ceil(digits.length / 2));
      for (let i = 0; i < bytes.length; i++) bytes[i] = parseInt(digits.slice(2 * i, 2 * i + 2).padEnd(2, '0'), 16);
      return bytes;
    }
    if (token === '<<') {
      const dict = Object.create(null);
      for (let name = this.next(depth + 1); name !== '>>'; name = this.next(depth + 1)) {
        check(typeof name === 'string' && name.startsWith('/'));
        dict[name.slice(1)] = this.next(depth + 1);
      }
      return dict;
    }
    if (token === '[') {
      const values = [];
      for (let value = this.next(depth + 1); value !== ']'; value = this.next(depth + 1)) {
        check(value !== undefined);
        values.push(value);
      }
      return values;
    }
    if (token.startsWith('/')) return token.replace(/#([\da-f]{2})/gi, (_, hex) => String.fromCharCode(parseInt(hex, 16)));
    if (Number.isFinite(Number(token))) {
      const ref = this.take(/\s+(\d+)\s+R\b/y);
      return ref ? new Reference(`${token} ${ref[1]}`) : Number(token);
    }
    return token;
  }
}

function unicodeMap(source, budget) {
  const reader = new Reader(source, budget);
  const map = new Map();
  let width, count;
  function code(bytes) {
    check(bytes instanceof Uint8Array && bytes.length >= 1 && bytes.length <= 4);
    width ??= bytes.length;
    check(bytes.length === width);
    return bytes.reduce((n, byte) => 256 * n + byte, 0);
  }
  for (let op; (op = reader.next()) !== undefined; count = op) {
    if (op !== 'beginbfchar' && op !== 'beginbfrange') continue;
    check(Number.isInteger(count) && count >= 0);
    for (let i = 0; i < count; i++) {
      const start = code(reader.next());
      const end = op === 'beginbfrange' ? code(reader.next()) : start;
      const dest = reader.next();
      check(end >= start);
      budget.mappings -= end - start + 1;
      limit(budget.mappings >= 0);
      for (let cid = start; cid <= end; cid++) {
        const bytes = Array.isArray(dest) ? dest[cid - start] : dest;
        check(bytes instanceof Uint8Array && bytes.length > 0 && bytes.length <= 64);
        if (cid > start && !Array.isArray(dest)) {
          // A range with one destination increments a big-endian byte string.
          for (let j = bytes.length - 1; j >= 0; j--) {
            bytes[j]++;
            if (bytes[j]) break;
            check(j > 0);
          }
        }
        const glyph = utf16.decode(bytes);
        check(!glyph.includes('\uFFFD'));
        map.set(cid, glyph);
      }
    }
  }
  check(map.size);
  return bytes => {
    check(bytes.length % width === 0);
    let text = '';
    for (let i = 0; i < bytes.length; i += width) {
      const glyph = map.get(code(bytes.subarray(i, i + width)));
      check(glyph !== undefined);
      text += glyph;
      limit(text.length <= budget.chars);
    }
    return text;
  };
}

class Pdf {
  objects = new Map();
  streams = new Map();
  decoders = new Map();
  budget = {tokens: 400_000, bytes: 8_000_000, mappings: 65_536, streams: 128, nodes: 128, chars: 100_000};
  output = [];

  resolve(value) {
    if (!(value instanceof Reference)) return value;
    check(this.objects.has(value.key));
    return this.objects.get(value.key);
  }

  // Index indirect objects in file order, skipping binary streams. Only decode the
  // object tables, content and character maps we need, never embedded font programs.
  async index(bytes) {
    const source = binary(bytes);
    check(source.startsWith('%PDF-'));
    const header = /(?:^|\s)(?:(\d{1,10})\s+(\d{1,5})\s+obj\b|trailer\b)/g;
    let match, root;
    while ((match = header.exec(source))) {
      const reader = new Reader(source, this.budget, header.lastIndex);
      const obj = reader.next();
      check(obj !== undefined);
      if (!match[1] || obj.Type === '/XRef') {
        if (obj.Encrypt) throw new Error(`Encrypted PDFs cannot be read here. ${paste}`);
        root = obj.Root ?? root;
      }
      if (match[1]) {
        limit(this.objects.size < 5000);
        this.objects.set(`${match[1]} ${match[2]}`, obj);
        let end = reader.next();
        if (end === 'stream') {
          check(reader.take(/[ \t]*(?:\r\n?|\n)/y));
          const start = reader.pos;
          // An indirect length may be declared later. Resolve it before decoding
          // so the delimiter's newline is never passed to the decompressor.
          const stop = obj.Length instanceof Reference ? source.indexOf('endstream', start) : start + obj.Length;
          check(Number.isInteger(stop) && stop >= start && stop <= bytes.length);
          this.streams.set(obj, bytes.subarray(start, stop));
          reader.pos = stop;
          check(reader.next() === 'endstream');
          end = reader.next();
        }
        check(end === 'endobj');
      }
      header.lastIndex = reader.pos;
    }
    // PDF 1.5 can put page and font dictionaries inside compressed object streams.
    for (const obj of this.streams.keys()) {
      if (obj.Type !== '/ObjStm') continue;
      const reader = new Reader(await this.stream(obj), this.budget);
      check(Number.isInteger(obj.N) && obj.N >= 0 && Number.isInteger(obj.First));
      limit(this.objects.size + obj.N <= 5000);
      const ids = [];
      for (let i = 0; i < obj.N; i++) ids.push([reader.next(), reader.next()]);
      for (const [id, offset] of ids) {
        check(Number.isInteger(id) && Number.isInteger(offset) && obj.First + offset >= reader.pos &&
          obj.First + offset < reader.source.length);
        reader.pos = obj.First + offset;
        this.objects.set(`${id} 0`, reader.next());
      }
    }
    const catalog = this.resolve(root);
    check(catalog?.Pages);
    return catalog.Pages;
  }

  async stream(obj) {
    limit(--this.budget.streams >= 0);
    const length = this.resolve(obj?.Length);
    const data = this.streams.get(obj);
    check(data && Number.isInteger(length) && length >= 0 && length <= data.length);
    this.budget.bytes -= length;
    limit(this.budget.bytes >= 0);
    let bytes = data.subarray(0, length);
    const filters = this.resolve(obj.Filter) ?? [];
    const chain = Array.isArray(filters) ? filters : [filters];
    limit(chain.length <= 2);
    for (const filter of chain) {
      if (filter === '/ASCII85Decode' || filter === '/A85') bytes = ascii85(bytes, this.budget.bytes);
      else if (filter === '/FlateDecode' || filter === '/Fl') bytes = await inflate(bytes, this.budget.bytes);
      else check(false);
      this.budget.bytes -= bytes.length;
      limit(this.budget.bytes >= 0);
    }
    return binary(bytes);
  }

  async prepareFont(font) {
    check(font);
    const cmap = this.resolve(font.ToUnicode);
    check(cmap || font.Subtype !== '/Type0');
    const decode = cmap ? unicodeMap(await this.stream(cmap), this.budget) : bytes => winAnsi.decode(bytes);
    this.decoders.set(font, decode);
    return decode;
  }

  append(text) {
    this.budget.chars -= text.length;
    limit(this.budget.chars >= 0);
    if (text) this.output.push(text);
  }

  async content(contents, resources, depth = 0) {
    limit(depth <= 8);
    const fonts = this.resolve(resources?.Font);
    const xObjects = this.resolve(resources?.XObject);
    const args = [], stack = [];
    let inText = false, font, lastY, newLine = false;
    for (const ref of Array.isArray(contents) ? contents : [contents]) {
      const reader = new Reader(await this.stream(this.resolve(ref)), this.budget);
      for (let op; (op = reader.next()) !== undefined;) {
        if (typeof op !== 'string' || op.startsWith('/')) {
          args.push(op);
          continue;
        }
        if (op === 'q') stack.push(font);
        if (op === 'Q') font = stack.pop();
        if (op === 'Tf' || op === 'Do') check(typeof args[0] === 'string' && args[0].startsWith('/'));
        if (op === 'Tf') font = this.resolve(fonts?.[args[0].slice(1)]);
        if (op === 'cm') lastY = undefined;
        if (op === 'BT') inText = true;
        if (op === 'ET') { inText = false; newLine = true; }
        if (op === 'BI') check(false); // Do not tokenize inline image bytes.
        if (op === 'Do') {
          const xObject = this.resolve(xObjects?.[args[0].slice(1)]);
          if (xObject?.Subtype === '/Form') {
            await this.content(xObject, this.resolve(xObject.Resources) ?? resources, depth + 1);
          }
        }
        if (inText) {
          // Chromium can change fonts mid-word, starting a new text object on
          // the same baseline. Horizontal Td advances can also be per-glyph.
          if (op === 'Tm') {
            newLine = lastY !== args[5];
            lastY = args[5];
          }
          if (op === 'T*' || op === "'" || op === '"' || ((op === 'Td' || op === 'TD') && args[1])) {
            newLine = true;
            lastY = undefined;
          }
          if (['Tj', 'TJ', "'", '"'].includes(op)) {
            if (newLine) this.append('\n');
            newLine = false;
            const decode = this.decoders.get(font) ?? await this.prepareFont(font);
            const parts = op === 'TJ' ? args[0] : [args.at(-1)];
            check(Array.isArray(parts));
            for (const part of parts) {
              if (typeof part === 'number') {
                if (part <= -200) this.append(' '); // TJ spacing in thousandths of an em.
              } else {
                check(part instanceof Uint8Array);
                this.append(decode(part));
              }
            }
          }
        }
        args.length = 0;
      }
    }
    this.append('\n');
  }

  async pages(ref, inherited, depth = 0) {
    limit(depth <= 16 && --this.budget.nodes >= 0);
    const page = this.resolve(ref);
    check(page);
    const resources = this.resolve(page.Resources) ?? inherited;
    if (page.Type === '/Pages') {
      const kids = this.resolve(page.Kids);
      check(Array.isArray(kids));
      for (const kid of kids) await this.pages(kid, resources, depth + 1);
    } else {
      check(page.Type === '/Page');
      if (page.Contents) await this.content(this.resolve(page.Contents), resources);
    }
  }
}

export async function readResumePdf(file) {
  if (file.size > maxBytes) throw new Error(`Choose a PDF up to 5 MB. ${paste}`);
  const pdf = new Pdf();
  const root = await pdf.index(new Uint8Array(await file.arrayBuffer()));
  await pdf.pages(root);
  const text = pdf.output.join('').replace(/[^\S\n]+/g, ' ').replace(/\n+/g, '\n').trim();
  if (!/\p{L}/u.test(text)) throw new Error(`No readable text found. Scanned images need text recognition. ${paste}`);
  return text;
}
