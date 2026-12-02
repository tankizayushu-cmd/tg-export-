"use strict";
const $ = id => document.getElementById(id);
const meta = JSON.parse($("meta").textContent);
const kinds = {text:"Текст",photo:"Фото",video:"Видео",round:"Видеосообщение",voice:"Голосовое",
  audio:"Аудио",document:"Документ",pdf:"PDF",sticker:"Стикер",gif:"GIF",protected:"Защищено",other:"Иное"};
const cache = new Map(), pending = new Map();
function node(tag, text, cls) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}
function link(text, href, cls) {
  const a = node("a", text, cls);
  a.href = href;
  return a;
}
window.receiveChunk = (url, rows) => pending.get(url)?.(rows);
function load(file) {
  if (cache.has(file)) return cache.get(file);
  const script = node("script");
  script.src = file;
  const url = script.src;
  const task = new Promise((resolve, reject) => {
    pending.set(url, resolve);
    script.onerror = () => {cache.delete(file); reject(Error("Файл страницы недоступен."));};
    script.onload = () => reject(Error("Не удалось прочитать страницу."));
    document.head.append(script);
  }).finally(() => {pending.delete(url); script.remove();});
  cache.set(file, task);
  if (cache.size > 12) cache.delete(cache.keys().next().value);
  return task;
}
// Copy only known presentation tags and links from the upstream entity formatter.
function formatted(html) {
  const fragment = document.createDocumentFragment(), template = node("template");
  template.innerHTML = html;
  const allowed = new Set("STRONG EM CODE PRE U S BLOCKQUOTE BR SPAN A".split(" "));
  function copy(parent, child) {
    if (child.nodeType === Node.TEXT_NODE) {parent.append(child.data); return;}
    if (!allowed.has(child.tagName)) return;
    const dest = node(child.tagName.toLowerCase());
    if (child.tagName === "A") {
      const url = child.getAttribute("href") || "";
      if (/^(https?:\/\/|mailto:|tel:|tg:\/\/user\?id=\d+$)/i.test(url)) {
        dest.href = url; dest.rel = "noopener noreferrer"; dest.target = "_blank";
      }
    }
    child.childNodes.forEach(part => copy(dest, part));
    parent.append(dest);
  }
  template.content.childNodes.forEach(child => copy(fragment, child));
  return fragment;
}
function address(id, peer) {
  return (peer ? "g"+peer+"m" : "m")+id;
}
function bubble(r) {
  const el = node("article", null, "bubble");
  el.id = r.peer ? address(r.id,r.peer) : "msg"+r.id;
  const top = node("div", null, "topline");
  top.append(node("strong", r.author || kinds[r.kind], "author"),
    link("#" + r.id + " · " + r.date.slice(11,19) + " UTC", "#" + address(r.id,r.peer), "meta"));
  el.append(top);
  if (r.signature) el.append(node("span",r.signature,"meta"));
  if (r.post) el.append(link("К публикации #"+r.post, "#m"+r.post,"meta"));
  if (r.comments_link) el.append(link("Открыть обсуждение",r.comments_link,"reply"));
  if (r.comments_reason) el.append(node("p","Обсуждение · "+r.comments_reason,"muted"));
  if (r.reply) {
    const label = "Ответ на #" + r.reply;
    el.append(r.external_reply ? node("span", label + " в другом чате", "reply") : link(label,r.reply_post ? "#m"+r.reply_post : "#"+address(r.reply,r.peer),"reply"));
  }
  if (r.topic || r.thread) el.append(link((r.topic ? "Тема " : "Ветка ") +
    (r.topic_title || "#" + (r.topic || r.thread)), "#" + address(r.topic || r.thread,r.peer), "meta"));
  if (r.html) {
    const body = node("div", null, "body");
    body.append(formatted(r.html)); el.append(body);
  }
  if (r.file) {
    const path = r.file;
    if (/\.(jpg|jpeg|png|gif|webp)$/i.test(path)) {
      const img = node("img", null, "photo");
      img.src = path; img.loading = "lazy"; img.alt = r.name || "Фото";
      const full = link("", path); full.append(img);
      full.onclick = e => {e.preventDefault(); $("large").src = path; $("zoom").showModal();};
      el.append(full);
    } else if (["video","round","gif","audio","voice"].includes(r.kind) || path.endsWith(".webm")) {
      const media = node(["voice","audio"].includes(r.kind) ? "audio" : "video");
      media.controls = true; media.preload = "none"; media.src = path; el.append(media);
    }
    const files = node("div");
    const open = link(r.name || kinds[r.kind], path);
    open.target = "_blank"; open.rel = "noopener";
    const download = link("Скачать", path); download.download = "";
    files.append(open, " · ", download); el.append(files);
  }
  if (r.original_kind) el.append(node("span","Сохранены метаданные · "+(kinds[r.original_kind] || "Иное"),"meta"));
  if (r.reason) el.append(node("p", "Пропущено · " + r.reason, "muted"));
  if (r.reactions?.length) el.append(node("div",r.reactions.map(([emoji,n]) => emoji+" "+n).join("   "), "meta"));
  return el;
}
let page = 0, renderId = 0;
async function navigate() {
  const ticket = ++renderId;
  const match = /^#(m|p)(\d+)$/.exec(location.hash);
  const comment = /^#g(-\d+)m(\d+)$/.exec(location.hash);
  const peer = comment ? comment[1] : "";
  let target = null;
  let next = 0;
  if (match && match[1] === "p") next = Number(match[2]) - 1;
  if (comment || (match && match[1] === "m")) {
    target = Number((comment || match)[2]);
    next = -1;
    for (const [low,high,index] of meta.ranges[peer] || []) {
      if (target < low || target > high) continue;
      const candidates = await load(meta.pages[index][2]);
      if (candidates.some(r => String(r.peer || "") === peer && r.id === target)) {
        next = index; break;
      }
    }
    if (ticket !== renderId) return;
  }
  $("notice").textContent = "";
  if (!meta.pages.length) {$("notice").textContent = "В выбранном периоде сообщений нет."; return;}
  if (next < 0 || next >= meta.pages.length) {$("notice").textContent = "Сообщение или страница отсутствует в архиве."; return;}
  const rows = await load(meta.pages[next][2]);
  if (ticket !== renderId) return;
  page = next;
  $("page").textContent = "Страница " + (page+1) + " из " + meta.pages.length;
  $("prev").disabled = page === 0; $("next").disabled = page+1 >= meta.pages.length;
  const fragment = document.createDocumentFragment();
  let day = "";
  for (const r of rows) {
    if (r.date.slice(0,10) !== day) {
      day = r.date.slice(0,10); fragment.append(node("div",day,"day"));
    }
    fragment.append(bubble(r));
  }
  $("messages").replaceChildren(fragment);
  if (target !== null) {
    const el = $(peer ? address(target,peer) : "msg"+target);
    if (el) {el.classList.add("selected"); el.scrollIntoView({block:"center"});}
    else $("notice").textContent = "Сообщение #" + target + " отсутствует в архиве.";
  } else window.scrollTo(0,0);
}
function show() {navigate().catch(e => $("notice").textContent = e.message);}
function go(hash) {if (location.hash === hash) show(); else location.hash = hash;}
let searchId = 0, iterator;
async function* search(query, author, from, to, kind, ticket) {
  for (const part of meta.pages) {
    if (ticket !== searchId) return;
    for (const r of await load(part[3])) {
      if ((!kind || r[3] === kind || r[6] === kind) && (!from || r[1] >= from) && (!to || r[1] <= to)
          && r[2].toLocaleLowerCase("ru").includes(author) && r[4].toLocaleLowerCase("ru").includes(query)) yield r;
    }
  }
}
async function more() {
  const ticket = searchId, active = iterator;
  $("more").hidden = true; $("info").textContent = "Поиск…";
  for (let i=0; i<50; i++) {
    const result = await active.next();
    if (ticket !== searchId) return;
    if (result.done) {
      $("info").textContent = "Найдено: " + $("results").childElementCount;
      return;
    }
    const [id,date,author,,text,peer] = result.value;
    const a = link(author || "#" + id, "#" + address(id,peer), "result");
    a.append(node("small",date+" · #"+id),node("span",text.slice(0,110)));
    $("results").append(a);
  }
  $("info").textContent = "Показано: " + $("results").childElementCount;
  $("more").hidden = false;
}
function searchError(e) {$("info").textContent = e.message;}
$("filters").onsubmit = e => {
  e.preventDefault();
  $("results").replaceChildren();
  iterator = search($("query").value.trim().toLocaleLowerCase("ru"), $("author").value.trim().toLocaleLowerCase("ru"),
    $("from").value, $("to").value, $("kind").value, ++searchId);
  more().catch(searchError);
};
$("filters").onreset = () => {searchId++; $("results").replaceChildren(); $("info").textContent=""; $("more").hidden=true;};
$("more").onclick = () => more().catch(searchError);
$("jump").onsubmit = e => {e.preventDefault(); go("#m"+$("mid").value);};
$("prev").onclick = () => go("#p"+page);
$("next").onclick = () => go("#p"+(page+2));
$("close").onclick = () => $("zoom").close();
try {document.documentElement.dataset.theme = localStorage.getItem("tg-theme") || "";} catch {}
$("theme").onclick = () => {
  const dark = getComputedStyle(document.documentElement).colorScheme === "dark";
  document.documentElement.dataset.theme = dark ? "light":"dark";
  try {localStorage.setItem("tg-theme",document.documentElement.dataset.theme);} catch {}
};
$("kind").add(new Option("Все типы",""));
for (const [k,v] of Object.entries(kinds)) $("kind").add(new Option(v,k));
$("title").textContent = meta.title;
$("count").textContent = meta.count.toLocaleString("ru") + " сообщений";
$("prev").disabled = $("next").disabled = true;
document.title = meta.title+" · Архив Telegram";
window.addEventListener("hashchange", show);
show();
