// 화면 문구는 한국어로 쓰고 보여줄 때 바꾼다 (languages.py 와 같은 규칙). languages.with_translations() 가 화면에 끼워 넣는다.
const TABLE = /*TABLE*/{};
const PATTERNS = Object.keys(TABLE).filter(k => k.includes("{}")).map(k => [new RegExp("^" + k.split("{}").map(x => x.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("(.*?)") + "$", "s"), k]);
const ORIGINAL = new Map();
let LANG = "ko";
function tr(text) {
  if (LANG === "ko" || !text) return text;
  const column = LANG === "en" ? 0 : 1;
  if (TABLE[text]) return TABLE[text][column];
  for (const [pattern, source] of PATTERNS) { const found = String(text).match(pattern); if (found) { let i = 1; return TABLE[source][column].replace(/\{\}/g, () => tr(found[i++])); } }
  return text;
}
// 처음부터 화면에 있던 글자와 이름표를 바꾼다. 그사이 다른 내용으로 바뀐 글자는 건드리지 않는다.
function setLanguage(code) {
  const wanted = String(code || "").slice(0, 2).toLowerCase(); LANG = ["ko", "ja"].includes(wanted) ? wanted : "en"; document.documentElement.lang = LANG;
  const change = (node, name) => {
    const key = name || "data", now = name ? node.getAttribute(name) : node.data; if (!now?.trim()) return;
    const known = ORIGINAL.get(node) || {}; if (known[key] && known[key].shown !== now) return;
    const first = known[key]?.first ?? now.trim(), shown = tr(first); known[key] = {first, shown}; ORIGINAL.set(node, known);
    if (shown !== now) name ? node.setAttribute(name, shown) : node.data = shown;
  };
  for (const walk = document.createTreeWalker(document.documentElement, NodeFilter.SHOW_TEXT); walk.nextNode();) if (!/^(SCRIPT|STYLE)$/.test(walk.currentNode.parentNode.nodeName)) change(walk.currentNode);
  for (const name of ["aria-label", "alt", "placeholder"]) for (const e of document.querySelectorAll(`[${name}]`)) change(e, name);
}
