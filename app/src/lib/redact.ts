/* The daemon's redaction (brindle/redact.py `mask`, `mask_data`), for the doc reader: on the website, the
   same content the app shows a teammate is shown here, so the same secrets are masked in it. The
   daemon also masks the values of its own environment's secret variables; a browser has none, so
   that part has nothing to port. Keep the patterns in step with redact.py. */

export const REDACTED = "[redacted]";

const KEY_HOLD = 16 * 1024;
// A line end in text, or written as an escape (a key in JSON).
const SEP = String.raw`(?:\r?\n|\\r\\n|\\n)`;
// What may come before each line of a key shown as output: a line number or a log timestamp.
const GUTTER = String.raw`(?:[ \t]*(?:\d+[\t:|\u2192]|\[\d+\]|\d+(?=[ \t]))[ \t]*` +
  String.raw`|[ \t]*\[?(?:\d{4}-\d\d-\d\d[T ])?\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?\]?[ \t]*)`;
// The lines of a PEM body: base64, its Proc-Type/DEK-Info headers, blank lines.
const PEM_LINES = String.raw`(?:[ \t]*${SEP}${GUTTER}?[ \t]*(?:Proc-Type:[^\n\\]*|DEK-Info:[^\n\\]*|[A-Za-z0-9+/=]+|(?=${SEP}))` +
  String.raw`[ \t]*(?=\r?\n|\\[rn]|["']|$))*`;
const TOKEN = new RegExp(
  String.raw`-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----(?:.{0,${KEY_HOLD}}?-----END (?:[A-Z]+ )*PRIVATE KEY-----|${PEM_LINES})` +
  String.raw`|(?<![\w-])(?:` + [
    String.raw`gh[pousr]_[A-Za-z0-9]{30,}`,
    String.raw`github_pat_[A-Za-z0-9_]{30,}`,
    String.raw`glpat-[A-Za-z0-9_-]{20,}`,
    String.raw`xox[abprs]-[A-Za-z0-9-]{10,}`,
    String.raw`(?:AKIA|ASIA)[0-9A-Z]{16}`,
    String.raw`AIza[0-9A-Za-z_-]{35}`,
    String.raw`sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}`,
    String.raw`eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}`,
    String.raw`sq[pua]_[A-Za-z0-9]{30,}`,
    String.raw`ATATT[A-Za-z0-9_=-]{20,}`,
    String.raw`[sr]k_(?:live|test)_[A-Za-z0-9]{16,}`,
    String.raw`npm_[A-Za-z0-9]{36}`,
    String.raw`hf_[A-Za-z0-9]{30,}`,
    String.raw`pypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{50,}`,
    String.raw`https://hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9/_-]{20,}`,
  ].join("|") + String.raw`)(?![\w-])`, "gs");
const AUTH_PREFIX = String.raw`\b(?:proxy-)?authorization["']?\s*[:=]\s*["']?(?:(?:bearer|basic|token|digest)\s+)?`;
const AUTHORIZATION = new RegExp(String.raw`(${AUTH_PREFIX})([^\s'"${"`"}<>,;]+)`, "gi");
// Outside an Authorization header a credential has a digit in it: "basic functionality" is prose.
const AUTH_SCHEME = /\b(bearer|basic)(\s+)(?=[A-Za-z._~+/-]*\d)([A-Za-z0-9._~+/-]{8,}=*)/gi;
// A secret-style label, then its value, masked only when it looks like a secret (secretLike).
const LABEL_PREFIX = String.raw`\b[\w.-]*(?:api[_-]?key|access[_-]?key|private[_-]?key|secret|token|passw(?:or)?d|passphrase` +
  String.raw`|credential|(?<![a-z])key)[\w.-]*["']?\s*[:=]\s*["']?`;
const LABELLED = new RegExp(String.raw`(${LABEL_PREFIX})([^\s'"${"`"}<>,;]{8,})`, "gi");
const URL_PASSWORD = /\b([a-z][a-z0-9+.-]*:\/\/[^\s/:@]*:)([^\s/@]+)(@)/gi;

function entropy(value: string): number {
  const counts = new Map<string, number>();
  for (const ch of value) counts.set(ch, (counts.get(ch) ?? 0) + 1);
  const n = [...value].length;
  return -[...counts.values()].reduce((sum, c) => sum + (c / n) * Math.log2(c / n), 0);
}

/* A labelled value worth masking: no URL or path, and random-looking (redact._secret_like). */
function secretLike(value: string): boolean {
  if (value.includes("://") || /^[/~.]/.test(value)) return false;
  const letters = [...value].filter((c) => /\p{L}/u.test(c));
  if (!letters.length) return false;
  if (/\d/.test(value)) return entropy(value) >= 3.0;
  const upper = letters.filter((c) => /\p{Lu}/u.test(c)).length / letters.length;
  return [...value].length >= 16 && entropy(value) >= 3.5 && upper >= 0.2 && upper <= 0.8;
}

/* `text` with every secret it holds replaced by REDACTED. */
export function mask<T>(text: T): T {
  if (typeof text !== "string" || !text) return text;
  let out: string = text;
  out = out.replace(TOKEN, REDACTED);
  out = out.replace(URL_PASSWORD, (_m, head: string, _pw: string, at: string) => head + REDACTED + at);
  out = out.replace(AUTHORIZATION, (_m, head: string) => head + REDACTED);
  out = out.replace(AUTH_SCHEME, (_m, scheme: string, space: string) => scheme + space + REDACTED);
  out = out.replace(LABELLED, (m, head: string, value: string) => (secretLike(value) ? head + REDACTED : m));
  return out as T;
}

/* A field's value masked as `key: value` would be, so its key labels it. */
function maskField(key: string, value: string): string {
  if (!key || !value) return mask(value);
  const label = `${key}: `;
  const masked = mask(label + value);
  return masked.startsWith(label) ? masked.slice(label.length) : mask(value);
}

/* JSON-shaped `value` with every string in it masked, a field's value labelled by its key. */
export function maskData<T>(value: T): T {
  if (typeof value === "string") return mask(value);
  if (Array.isArray(value)) return value.map(maskData) as T;
  if (typeof value === "object" && value !== null) {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, typeof v === "string" ? maskField(k, v) : maskData(v)])) as T;
  }
  return value;
}
