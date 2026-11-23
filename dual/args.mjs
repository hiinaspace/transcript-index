// Pure helpers for ip: turn a typed slash command into a tool call using the tool's JSON schema.
// No dependencies, so it is unit-testable with plain `node --test`.

/** Split on whitespace; '...' and "..." group; inside "..." backslash escapes \n \t \\ \" . */
export function tokenize(s) {
  const out = [];
  let i = 0;
  while (i < s.length) {
    while (i < s.length && /\s/.test(s[i])) i++;
    if (i >= s.length) break;
    let text = "";
    let quoted = false;
    let start = i;
    while (i < s.length && !/\s/.test(s[i])) {
      const c = s[i];
      if (c === "'" || c === '"') {
        quoted = true;
        i++;
        while (i < s.length && s[i] !== c) {
          if (c === '"' && s[i] === "\\" && i + 1 < s.length) {
            const n = s[i + 1];
            text += n === "n" ? "\n" : n === "t" ? "\t" : n;
            i += 2;
          } else text += s[i++];
        }
        i++; // closing quote
      } else text += s[i++];
    }
    out.push({ text, quoted, raw: s.slice(start, i) });
  }
  return out;
}

const props = (schema) => (schema && schema.properties) || {};
const required = (schema) => (schema && schema.required) || [];

export function typeOf(p) {
  if (!p) return "string";
  if (Array.isArray(p.type)) return p.type.find((t) => t !== "null") || "string";
  if (p.type) return p.type;
  if (p.anyOf) return typeOf(p.anyOf.find((x) => x.type && x.type !== "null"));
  return "string";
}

function coerce(name, p, v) {
  const t = typeOf(p);
  if (t === "integer" || t === "number") {
    const n = Number(v);
    if (v.trim() === "" || !Number.isFinite(n) || (t === "integer" && !Number.isInteger(n))) throw new Error(`${name}: expected ${t}, got "${v}"`);
    return n;
  }
  if (t === "boolean") {
    if (/^(true|yes|1)$/i.test(v)) return true;
    if (/^(false|no|0)$/i.test(v)) return false;
    throw new Error(`${name}: expected boolean, got "${v}"`);
  }
  if (t === "array" || t === "object") {
    try {
      return JSON.parse(v);
    } catch {
      throw new Error(`${name}: expected JSON ${t}`);
    }
  }
  return v;
}

/** The parameter a bare positional word fills: the first required string, else the first string. */
export function positionalKey(schema) {
  const ps = props(schema);
  const strs = Object.keys(ps).filter((k) => typeOf(ps[k]) === "string");
  return required(schema).find((k) => strs.includes(k)) || strs[0] || null;
}

export function usage(tool) {
  const schema = tool.parameters || {};
  const ps = props(schema);
  const pos = positionalKey(schema);
  const req = new Set(required(schema));
  const parts = [];
  if (pos) parts.push(`<${pos}>`);
  for (const k of Object.keys(ps)) {
    if (k === pos) continue;
    const t = typeOf(ps[k]);
    parts.push(req.has(k) ? `${k}=<${t}>` : `[${k}=<${t}>]`);
  }
  return `/${tool.name} ${parts.join(" ")}`.trim();
}

/**
 * `rest` is what follows `/name `. Returns {args} or {error}.
 *   {"path":"a"}                 raw JSON object
 *   notes.txt                    positional: fills the first required string
 *   notes.txt offset=10 limit=5  key=value for known keys (numbers, booleans, JSON by schema type)
 */
export function parseCall(tool, rest) {
  const schema = tool.parameters || {};
  const ps = props(schema);
  rest = rest.trim();
  let args;
  if (rest.startsWith("{")) {
    try {
      args = JSON.parse(rest);
    } catch (e) {
      return { error: `bad JSON: ${e.message}` };
    }
    if (typeof args !== "object" || Array.isArray(args)) return { error: "JSON arguments must be an object" };
  } else {
    args = {};
    const pos = [];
    try {
      for (const t of tokenize(rest)) {
        const m = !t.quoted || t.raw.includes("=") ? /^([A-Za-z_][\w-]*)=([\s\S]*)$/.exec(t.quoted ? t.raw : t.text) : null;
        if (m && Object.hasOwn(ps, m[1])) {
          // value may itself have been quoted: key="a b". Structured values keep their own JSON
          // quotes: try the raw text (minus one layer of outer single quotes) first.
          const vt = tokenize(m[2]);
          let val = vt.length === 1 && vt[0].raw === m[2] ? vt[0].text : m[2];
          const tt = typeOf(ps[m[1]]);
          if (tt === "array" || tt === "object") {
            const rawv = /^'[\s\S]*'$/.test(m[2]) ? m[2].slice(1, -1) : m[2];
            try { JSON.parse(rawv); val = rawv; } catch { /* fall back to the unquoted text */ }
          }
          args[m[1]] = coerce(m[1], ps[m[1]], val);
        } else pos.push(t.text);
      }
    } catch (e) {
      return { error: e.message };
    }
    if (pos.length) {
      const k = positionalKey(schema);
      if (!k || k in args) return { error: `no place for "${pos.join(" ")}": ${usage(tool)}` };
      args[k] = pos.join(" ");
    }
  }
  const missing = required(schema).filter((k) => !(k in args));
  if (missing.length) return { error: `missing ${missing.join(", ")}: ${usage(tool)}` };
  return { args };
}

/** The tool `!cmd` means: a bash-like tool with a required string parameter. */
export function bashTool(tools) {
  const cand = tools.filter((t) => /^(bash|shell|sh|exec|run_command|execute)(?:$|[^a-z0-9])/i.test(t.name) && positionalKey(t.parameters));
  return cand[0] || null;
}
