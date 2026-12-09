const $ = (selector, root = document) => root.querySelector(selector);
const dialog = $("#detail");
const states = {
  paused:"已暂停",registered:"已登记",submitted:"已提交",running:"运行中",waiting:"等待资源",blocked:"有阻塞",
  failed:"有失败",computed:"计算结束",verified:"已核验",delivered:"已交付",unknown:"待确认",
  planned:"在计划中",done:"已产出",started:"已启动",live:"实时运行中",stalled:"疑似已停"
};
const finished = new Set(["computed","verified","delivered"]);
const number = new Intl.NumberFormat("zh-CN");
const clock = new Intl.DateTimeFormat("zh-CN",{timeZone:"Asia/Shanghai",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false});
const stateOrder = ["active","attention","pinned","resolved","complete","all","trash"];
let report;
let rows = [];
let loading = false;
let pendingReload = false;
let selectedId = "";
let serial = 0;
let restoreTo = null;
let inputIsKeyboard = false;
let toastTimer = 0;
const initial = new URL(location.href);
let filter = stateOrder.includes(initial.searchParams.get("view")) ? initial.searchParams.get("view") : "active";
let liveOnly = initial.searchParams.get("live") === "1";
$("#search").value = initial.searchParams.get("q") || "";
$("#category").value = initial.searchParams.get("category") || "";
$("#group").checked = initial.searchParams.has("group");
const historical = () => ["complete","resolved","trash"].includes(filter);
const defaultSort = () => historical() ? "recent" : filter === "active" ? "live" : "priority";
$("#sort").value = initial.searchParams.get("sort") || defaultSort();
const resolutionLabels = {fixed:"修复与重试",superseded:"已被替代",confirmed:"核对并结案",dismissed:"无需处理"};
const actionLabels = {resolve:"标为已解决",reopen:"重新打开",archive:"归档",trash:"移入回收站",restore:"恢复"};

function node(tag, classes, content) {
  const result = document.createElement(tag);
  if (classes) result.className = classes;
  if (content != null) result.textContent = content;
  return result;
}
function date(value) {
  if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value)) return value.slice(5);
  const valueAsDate = new Date(value || "");
  return Number.isFinite(valueAsDate.valueOf()) ? clock.format(valueAsDate) : "—";
}
function amount(value) {
  return Number.isInteger(value.done) && Number.isInteger(value.total)
    ? number.format(value.done) + " / " + number.format(value.total) : "—";
}
function delta(value) {
  if (value?.kind === "scope") return "口径变化";
  if (value?.kind !== "delta") return "—";
  return (value.value > 0 ? "+" : "") + number.format(value.value);
}
function pill(value) {
  const key = Object.hasOwn(states,value) ? value : "unknown";
  const label = node("span","state " + key);
  label.append(node("i","dot"),node("span","",states[key]));
  return label;
}
function notice(text) {
  $("#notice").textContent = text;
  $("#notice").hidden = !text;
}
function toast(text) {
  const box = $("#toast");
  box.textContent = text;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; },2400);
}
function batchLink(id) {
  const url = new URL(location.href);
  url.search = "";
  url.hash = "";
  url.searchParams.set("batch",id);
  return url.href;
}
async function copy(value, message) {
  try {
    await navigator.clipboard.writeText(value);
    toast(message);
  } catch {
    toast("复制失败。可从页面上选取文本。");
  }
}
function button(label, action, classes = "button") {
  const result = node("button",classes,label);
  result.type = "button";
  result.addEventListener("click",action);
  return result;
}
function urlFilters() {
  const url = new URL(location.href);
  const filters = {view:filter === "active" ? "" : filter, project:$("#project").value,
                   host:$("#host").value, q:appliedSearch.trim(), live:filter === "active" && liveOnly ? "1" : "",
                   sort:$("#sort").value === defaultSort() ? "" : $("#sort").value,
                   category:$("#category").value, group:$("#group").checked ? "project" : ""};
  for (const [key,value] of Object.entries(filters)) {
    if (value) url.searchParams.set(key,value);
    else url.searchParams.delete(key);
  }
  history.replaceState(history.state,"",url);
}
function populateSelect(id, label, values, preferred) {
  const select = $(id);
  const selected = select.options.length === 1 ? (select.value || preferred) : select.value;
  const options = [...new Set(values)].sort((a,b) => a.localeCompare(b,"zh-CN",{numeric:true}));
  if (String(options) !== String([...select.options].slice(1).map(option => option.value))) {
    select.replaceChildren(new Option(label,""),...options.map(value => new Option(value,value)));
  }
  if (options.includes(selected)) select.value = selected;
}

function openDetails(container, selector) {
  return new Set([...container.querySelectorAll(selector + "[open]")].map(details => details.dataset.key));
}
function resourceFresh(source, generatedAt) {
  const age = Date.parse(generatedAt) - Date.parse(source.resources?.observed_at);
  return Number.isFinite(age) && age < 300000 && source.freshness === "live";
}
function batchHosts(item) {
  return [...new Set([...item.hosts, ...(item.status_hosts || [])])];
}
function gpuCapacity(gpu) {
  const free = Number.isFinite(gpu.total_mib) && Number.isFinite(gpu.used_mib)
    ? Math.max(0, gpu.total_mib - gpu.used_mib) : 0;
  const idle = gpu.processes?.length === 0 && Number.isFinite(gpu.percent) && gpu.percent < 5;
  return {free, idle, usable:free >= 16384};
}
function capacityLabel(idle, count, usable) {
  return `空闲 ${idle}/${count} 张 · ≥16 GiB 可用 ${usable} 张`;
}
function updateServerFilter() {
  for (const card of document.querySelectorAll(".server-card")) {
    const active = card.dataset.host === $("#host").value;
    card.classList.toggle("selected", active);
    $(".host-filter",card).setAttribute("aria-pressed",String(active));
  }
}
function drawServers() {
  const container = $("#server-cards");
  const opened = openDetails(container,".gpu-processes");
  container.replaceChildren();
  let gpuCount = 0, freeMiB = 0, idleCount = 0, usableCount = 0;
  const percent = value => Number.isFinite(value) ? value.toFixed(1) + "%" : "—";
  const gib = value => Number.isFinite(value) ? (value / 1073741824).toFixed(1) : "—";
  function meter(parent, label, value, text) {
    const row = node("div", "resource-line");
    row.append(node("span", "", label), node("strong", "", text));
    const bar = document.createElement("progress");
    bar.max = 100;
    bar.value = Number.isFinite(value) ? Math.max(0,Math.min(100,value)) : 0;
    bar.setAttribute("aria-label",label + " " + text);
    if (!Number.isFinite(value)) bar.classList.add("unavailable");
    if (Number.isFinite(value) && value >= 90) bar.classList.add("high-use");
    parent.append(row,bar);
  }
  for (const source of [...report.sources].sort((a,b) => Number(a.host)-Number(b.host))) {
    const r = source.resources, card = node("article", "server-card");
    const fresh = resourceFresh(source, report.generated_at);
    const head = node("div", "server-head");
    const heading = node("h3");
    function toggleHost() {
      const select = $("#host");
      select.value = select.value === source.host ? "" : source.host;
      applyFilter();
    }
    const hostButton = button("服务器 " + source.host, toggleHost, "host-filter");
    hostButton.title = "筛选这台机器的批次";
    heading.append(hostButton);
    head.append(heading,node("span",fresh ? "resource-live" : "resource-stale",fresh ? "实时" : "暂无新数据"));
    card.dataset.host = source.host;
    card.addEventListener("click", event => {
      if (!event.target.closest("button,details,a") && !window.getSelection()?.toString()) toggleHost();
    });
    card.append(head);
    if (!r) { card.append(node("p","","等待首次资源采集")); container.append(card); continue; }
    const warnings = [];
    const gpus = Array.isArray(r.gpus) ? r.gpus.filter(gpu => gpu && typeof gpu === "object") : null;
    if (gpus?.some(gpu => gpu.temperature >= 80)) warnings.push("高温 GPU");
    if (r.memory?.percent >= 90) warnings.push("高内存");
    if (r.cpu?.cores > 0 && r.cpu.load?.[0] > r.cpu.cores) warnings.push("高 CPU 负载");
    if (warnings.length) {
      const group = node("p","resource-warnings");
      group.append(...warnings.map(label => node("span","warning-pill",label)));
      card.append(group);
    }
    meter(card,"CPU · " + (r.cpu?.cores ?? "—") + " 核",r.cpu?.percent,percent(r.cpu?.percent));
    meter(card,"内存",r.memory?.percent,gib(r.memory?.used_bytes) + " / " + gib(r.memory?.total_bytes) + " GiB");
    if (Array.isArray(r.cpu?.load) && r.cpu.load.every(Number.isFinite)) card.append(node("p","resource-muted","负载 1 / 5 / 15 分钟：" + r.cpu.load.map(v=>v.toFixed(1)).join(" / ")));
    if (gpus) {
      if (!gpus.length) card.append(node("p","resource-muted","未检测到 GPU"));
      let idle = 0, usable = 0;
      for (const gpu of gpus) {
        const capacity = gpuCapacity(gpu);
        idle += Number(capacity.idle);
        usable += Number(capacity.usable);
        if (fresh) freeMiB += capacity.free;
        const block = node("div","gpu-resource");
        block.append(node("h4","","GPU " + gpu.index + " · " + gpu.name));
        const used = Number.isFinite(gpu.used_mib) ? (gpu.used_mib/1024).toFixed(1) : "—";
        const total = Number.isFinite(gpu.total_mib) ? (gpu.total_mib/1024).toFixed(1) : "—";
        meter(block,"显存",Number.isFinite(gpu.used_mib) && gpu.total_mib>0 ? 100*gpu.used_mib/gpu.total_mib : null,used+" / "+total+" GiB");
        block.append(node("p","resource-muted","GPU 利用率 "+percent(gpu.percent)+" · "+(gpu.temperature ?? "—")+" °C"));
        if (Array.isArray(gpu.processes)) {
          if (!gpu.processes.length) block.append(node("p","resource-muted","未发现计算进程（可能仍有图形或驱动占用）"));
          else {
            const owners = [...new Set(gpu.processes.map(p=>p.user || "归属未知"))];
            block.append(node("p","gpu-owners",owners.join("、") + " · " + gpu.processes.length + " 个计算进程"));
            const details = node("details","gpu-processes");
            details.dataset.key = source.host + ":" + gpu.index;
            details.open = opened.has(details.dataset.key);
            const summary = node("summary","","查看占用进程");
            details.append(summary);
            for (const process of gpu.processes) {
              const entry=node("div","gpu-process");
              const line=node("div","resource-line");
              line.append(node("strong","",process.user || "归属未知"),node("span","",Number.isFinite(process.used_mib) ? (process.used_mib/1024).toFixed(2)+" GiB" : "显存未知"));
              entry.append(line,node("p","resource-muted","PID "+process.pid+" · "+process.program));
              if (process.owner_status) entry.append(node("p","resource-muted",process.owner_status));
              details.append(entry);
            }
            block.append(details);
          }
        } else block.append(node("p","resource-stale","计算进程明细暂不可用"));
        card.append(block);
      }
      if (fresh) {
        gpuCount += gpus.length;
        idleCount += idle;
        usableCount += usable;
      }
      if (gpus.length) {
        const capacity = node("p","gpu-capacity",(fresh ? "" : "上次采样 · ") + capacityLabel(idle,gpus.length,usable));
        capacity.title = "空闲表示无计算进程且利用率低于 5%。可用张数按剩余显存计。";
        head.after(capacity);
      }
    } else card.append(node("p","resource-stale","GPU 数据暂不可用"));
    if (Array.isArray(r.errors) && r.errors.length) card.append(node("p","resource-stale",r.errors.join(" · ")));
    card.append(node("p","resource-time",(fresh ? "采样 " : "最后采样 ")+date(r.observed_at)));
    container.append(card);
  }
  updateServerFilter();
  $("#resource-summary").textContent = capacityLabel(idleCount,gpuCount,usableCount) + " · 剩余显存 " + (freeMiB/1024).toFixed(1) + " GiB（实时合计）";
}

function markupReport() {
  const counts = report.counts;
  document.title = (counts.attention > 0 ? `(${counts.attention}) ` : "") + "实验台账";
  $("#scope-line").textContent = number.format(counts.root_count) + " 个研究批次 · " +
    number.format(new Set(report.batches.filter(b => !b.execution_of && b.disposition.visibility !== "trash")
      .map(b => b.project)).size) + " 个项目";
  const stat = $("#headline-stats");
  stat.replaceChildren();
  for (const [key,label] of [["attention","待处置"],["active","进行中"],["complete","历史结果"]]) {
    const tile = button("",() => { switchView(key); $("#batch-title").scrollIntoView({block:"nearest"}); },"metric " + key);
    tile.append(node("span","",label),node("strong","",number.format(counts[key])));
    stat.append(tile);
  }
  $("#connection").textContent = counts.unhealthy_sources ? counts.unhealthy_sources + " 台采集异常" : report.sources.length + " 台采集在线";
  $("#connection-dot").className = "dot " + (counts.unhealthy_sources ? "warn" : "good");
  $("#updated").textContent = "更新于 " + date(report.generated_at) + " · 北京时间";
  drawRows();
  drawRail();
  drawServers();
}

function recordState(item) {
  const d = item.disposition;
  if (d.visibility === "trash") return "在回收站";
  if (d.resolved) return "已解决";
  if (d.visibility === "archived" || item.archived) return "已归档";
  if (["live","stalled"].includes(item.liveness)) return states[item.liveness];
  if (item.summary.status === "running" && item.summary.running === 0 && item.summary.waiting > 0)
    return "等待调度或依赖";
  return states[item.summary.status] || "待核对";
}
function stateBadge(item) {
  const label = recordState(item);
  if (label === states[item.liveness]) return pill(item.liveness);
  return label === states[item.summary.status] ? pill(item.summary.status) : node("strong","closure-label",label);
}
function heartbeatLabel(minutes) {
  if (!Number.isFinite(minutes)) return "";
  const age = minutes >= 1440 ? Math.floor(minutes / 1440) + " 天" :
    minutes >= 60 ? Math.floor(minutes / 60) + " 小时" : minutes + " 分钟";
  return age + "前最后心跳";
}
function shownByView(item, category) {
  const d = item.disposition;
  if (filter === "trash") return d.visibility === "trash";
  if (d.visibility === "trash") return false;
  if (filter === "resolved") return d.resolved;
  if (item.execution_of && category !== "attempt" && !Object.hasOwn(resolutionLabels,category)) return false;
  if (filter === "complete") return finished.has(item.summary.status) || d.resolved || item.archived || d.visibility === "archived";
  if (d.visibility === "archived" && filter !== "all") return false;
  if (filter === "attention") return item.attention.open;
  if (filter === "pinned") return item.review.pinned;
  if (filter === "active") return !d.resolved && !item.archived && (!finished.has(item.summary.status) || item.live_execution > 0);
  return true;
}
function selectRows() {
  const search = appliedSearch.toLocaleLowerCase().trim();
  const project = $("#project").value;
  const host = $("#host").value;
  const category = $("#category").value;
  const selection = report.batches.filter(item => {
    if (!shownByView(item,category)) return false;
    if ((project && item.project !== project) || (host && !batchHosts(item).includes(host))) return false;
    if (category === "research" && item.execution_of) return false;
    if (category === "attempt" && !item.execution_of) return false;
    if (category === "archived" && item.disposition.visibility !== "archived") return false;
    if (Object.hasOwn(resolutionLabels,category) && item.disposition.resolution_type !== category) return false;
    if (finished.has(category) && item.summary.status !== category) return false;
    if (!search) return true;
    return [item.title,item.project,item.id,item.research.question,item.research.progress,item.research.next,
      item.disposition.reason,item.review.next_action,item.review.note,...batchHosts(item),
      ...item.parts.flatMap(part => [part.detail,...(part.signals || [])])]
      .join(" ").toLocaleLowerCase().includes(search);
  });
  $("#live-filter").hidden = filter !== "active";
  if (filter === "active") {
    const live = selection.filter(item => item.liveness === "live");
    $("#only-live").textContent = "仅看实时在跑 (" + live.length + ")";
    $("#only-live").setAttribute("aria-pressed",String(liveOnly));
    $("#all-active").setAttribute("aria-pressed",String(!liveOnly));
    if (liveOnly) return sortSelection(live);
  }
  return sortSelection(selection);
}
function sortSelection(selection) {
  const sort = $("#sort").value;
  if (sort === "live") {
    const rank = {live:0,waiting:1,stalled:2,ended:3};
    selection.sort((a,b) => (rank[a.liveness] ?? 1) - (rank[b.liveness] ?? 1) ||
      b.last_change.localeCompare(a.last_change));
  }
  if (sort === "title") selection.sort((a,b) => a.title.localeCompare(b.title,"zh-CN",{numeric:true}));
  if (sort === "recent" || sort === "oldest") selection.sort((a,b) =>
    (sort === "recent" ? b.history_time.localeCompare(a.history_time) : a.history_time.localeCompare(b.history_time))
    || a.title.localeCompare(b.title,"zh-CN",{numeric:true}));
  if (sort === "priority") selection.sort((a,b) =>
    Number(b.attention.open) - Number(a.attention.open) ||
    (b.attention.open ? Math.max(0,...b.attention.reasons.map(x => x.level)) -
                       Math.max(0,...a.attention.reasons.map(x => x.level)) : 0));
  return selection;
}
function internalBatchLink(id, label, className = "") {
  const link = node("a",className,label);
  link.href = batchLink(id);
  link.dataset.batch = id;
  link.addEventListener("click",event => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button) return;
    event.preventDefault();
    openBatch(id,link,event.detail === 0);
  });
  return link;
}
function rowActions(item) {
  const bar = node("div","row-actions");
  function add(label, payload) {
    bar.append(button(label,async event => {
      event.stopPropagation();
      for (const control of bar.children) control.disabled = true;
      try {
        await postDisposition({id:item.id, revision:item.disposition.revision, cascade_children:true, ...payload});
        toast("已保存，可在历史结果中恢复");
      } catch (failure) {
        toast(failure.message);
      } finally {
        await load();
        for (const control of bar.children) control.disabled = false;
      }
    },"row-action"));
  }
  add("归档",{action:"archive"});
  if (!item.disposition.resolved && (item.liveness === "stalled" || ["registered","blocked"].includes(item.summary.status)))
    add("已停",{action:"resolve",resolution_type:"confirmed",reason:"确认已停止运行，移出进行中"});
  if (item.duplicate_of)
    add("归档旧项",{action:"resolve",resolution_type:"superseded",successor:item.duplicate_of.id,reason:"已被更新同名批次替代"});
  return bar;
}
function drawRows() {
  if (!report) return;
  for (const tab of document.querySelectorAll("[data-filter]"))
    tab.setAttribute("aria-pressed",String(tab.dataset.filter === filter));
  rows = selectRows();
  const grouped = $("#group").checked;
  const bands = grouped && $("#sort").value === "live" ? Map.groupBy(rows,item => item.liveness).values() : [rows];
  const groups = grouped ? [...bands].flatMap(band => [...Map.groupBy(band,item => item.project)]) : [["",rows]];
  rows = groups.flatMap(([,entries]) => entries);
  $("#batch-caption").textContent = rows.length + " 条" + (filter === "resolved" ? "已解决记录" :
    filter === "trash" ? "回收站记录" : filter === "complete" ? "历史记录" : "记录");
  const currentFocus = document.activeElement;
  const lastFocus = currentFocus?.dataset.batch;
  const result = $("#results");
  result.replaceChildren();
  if (!rows.length) {
    const message = {pinned:"在批次详情中可以添加关注。",trash:"回收站为空。",resolved:"当前筛选下暂无已解决记录。"};
    result.append(node("p","empty",message[filter] || "没有符合当前条件的批次。"));
    return;
  }
  const table = node("table","runs research-runs");
  table.setAttribute("aria-label","研究批次与进展");
  const heading = table.createTHead().insertRow();
  for (const [label,klass] of [["研究批次","title-col"],["做到哪一步","state-col"],["完成口径","progress-col"],
                               ["机器","host-col"],[historical() ? "记录时间" : "最近变化","time-col"]]) {
    const cell = node("th",klass,label);
    cell.scope = "col";
    heading.append(cell);
  }
  let toFocus;
  for (const [group, entries] of groups) {
    const body = table.createTBody();
    if (group) {
      const divider = body.insertRow();
      const groupCell = node("th","project-divider",group + " · " + entries.length + " 条");
      groupCell.colSpan = 5;
      groupCell.scope = "rowgroup";
      divider.append(groupCell);
    }
    for (const item of entries) {
      const row = body.insertRow();
      if (item.attention.open) row.classList.add("flagged");
      const title = row.insertCell();
      title.className = "title-col";
      const link = internalBatchLink(item.id,item.title,"row-link");
      if (lastFocus === item.id) toFocus = link;
      const tag = item.execution_of ? " · 执行回合" : "";
      title.append(link,node("span","row-meta",item.project + tag + (item.review.pinned ? " · 已关注" : "")));
      if (!item.execution_of) title.append(node("span","question",item.research.question));
      if (item.duplicate_of) title.append(node("span","duplicate-badge","已有更新同名批次"));
      if (item.disposition.visibility === "visible" && !item.archived) title.append(rowActions(item));
      const indicator = row.insertCell();
      indicator.className = "state-col";
      indicator.append(stateBadge(item));
      if (item.liveness === "stalled") indicator.append(node("span","row-meta",heartbeatLabel(item.heartbeat_age_minutes)));
      if (item.liveness === "live" && !["running","submitted"].includes(item.summary.status))
        indicator.append(node("span","row-meta",states[item.summary.status]));
      const progressText = item.liveness === "stalled" && item.research.progress
        ? "末次回报 · " + item.research.progress : item.research.progress;
      indicator.append(node("p","row-context",item.disposition.reason || progressText));
      if (item.disposition.resolved && item.disposition.resolution_type)
        indicator.append(node("p","next-line",resolutionLabels[item.disposition.resolution_type]));
      if (item.live_execution && finished.has(item.summary.status))
        indicator.append(node("p","row-meta",item.live_execution + " 个执行回合实时运行中"));
      const next = item.review.next_action || item.research.next;
      if (next && !item.disposition.resolved && item.disposition.visibility === "visible" &&
          (!finished.has(item.summary.status) || item.attention.open))
        indicator.append(node("p","next-line","下一步 · " + next));
      if (item.attention.open && !item.attention.reasons[0].code.startsWith("research:") &&
          !["failed","blocked","stalled"].includes(item.attention.reasons[0].code)) {
        const reason = item.attention.reasons[0];
        const brief = {feedback:"等待执行回报",quiet:"长时间无变化，待核对",source:"采集异常",unknown:"状态待核对"};
        indicator.append(node("p","reason",brief[reason.code] || reason.label));
      }
      const progress = row.insertCell();
      progress.className = "progress-col";
      if (item.research.decision) {
        progress.append(node("span","scope-unit",item.research.decision));
      } else {
        progress.append(node("span","counter",amount(item.summary)));
        if (item.research.unit) progress.append(node("span","scope-unit",item.research.unit));
      }
      if (item.summary.total > 0 && Number.isInteger(item.summary.done)) {
        const bar = node("progress");
        bar.max = item.summary.total;
        bar.value = item.summary.done;
        bar.setAttribute("aria-label",item.title + "已完成量");
        progress.append(bar);
      }
      const host = row.insertCell();
      host.className = "host-col mono";
      host.textContent = batchHosts(item).join(" / ");
      const time = row.insertCell();
      time.className = "time-col mono";
      time.textContent = date(historical() ? item.history_time : item.last_change);
    }
  }
  result.append(table);
  toFocus?.focus({preventScroll:true});
}
function drawRail() {
  const activity = $("#activity");
  activity.replaceChildren();
  const recent = report.activity.slice(0,6);
  for (const entry of recent) {
    const link = node("a","activity-link");
    link.href = batchLink(entry.id);
    link.append(node("time","mono",date(entry.at)),node("strong","",entry.title),
      node("span","muted",[entry.host,entry.stage,amount(entry) === "—" ? "" : amount(entry)].filter(Boolean).join(" · ")));
    link.addEventListener("click",event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button) return;
      event.preventDefault();
      openBatch(entry.id,link,event.detail === 0);
    });
    activity.append(link);
  }
  if (!activity.children.length) activity.append(node("p","muted","过去 24 小时暂无变化。"));
  $("#source-caption").textContent = report.sources.length + " 台自动上报";
  const sources = $("#sources");
  const opened = openDetails(sources,".source-problem");
  const openedReports = openDetails(sources,".unregistered-reports");
  sources.replaceChildren();
  for (const source of report.sources) {
    const row = node("div","source-row");
    row.append(node("i","dot " + (source.freshness === "live" ? "good" : "warn")),
               node("strong","mono",source.host),
               node("time","muted mono",source.freshness === "live" ? date(source.checked) : "上报异常"));
    if (source.error || source.freshness !== "live") {
      const problem = node("details","source-problem");
      problem.dataset.key = source.host;
      problem.open = opened.has(source.host);
      problem.append(node("summary","","查看原因"),node("p","muted",source.error || "最近收到数据 " + date(source.checked)));
      row.append(problem);
    }
    if (source.unregistered?.length) {
      const files = node("details","unregistered-reports muted");
      files.dataset.key = source.host;
      files.open = openedReports.has(source.host);
      files.append(node("summary","","未登记的报告文件 (" + source.unregistered.length + ")"),
        node("p","mono",source.unregistered.join("、")));
      row.append(files);
    }
    sources.append(row);
  }
  const c = report.coverage || {};
  $("#coverage").textContent = [c.manual?.length && "仅盘点 " + c.manual.join("、"),
    c.unreachable?.length && "无 SSH 快照 " + c.unreachable.join("、")].filter(Boolean).join(" · ");
  $("#discoveries-count").textContent = report.counts.discovered + " 项";
  const discoveries = $("#discoveries");
  discoveries.replaceChildren();
  for (const source of report.sources) for (const job of source.discoveries.slice(0,12)) {
    if (!job || typeof job.cwd !== "string" || typeof job.program !== "string") continue;
    const row = node("div","discovery");
    row.append(node("strong","",source.host + " · " + job.program),
      node("p","mono muted","PID " + job.pid + " · " + (job.processes || 1) + " 进程"),
      node("p","mono muted",job.cwd),button("复制运行目录",() => copy(job.cwd,"运行目录已复制"),"text-button"));
    discoveries.append(row);
  }
  if (!discoveries.children.length) discoveries.append(node("p","muted","扫描范围内暂无未登记作业。"));
}
async function readResponse(response, fallback) {
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) throw new Error(typeof data?.error === "string" ? data.error : fallback);
  return data;
}
async function fetchReport(batch) {
  const result = await fetch("/api/report" + (batch ? "?batch=" + encodeURIComponent(batch) : ""));
  return readResponse(result,"无法读取台账，请稍后重试。");
}
async function postDisposition(payload) {
  const response = await fetch("/api/disposition",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify(payload)});
  return readResponse(response,"无法保存处置，请稍后重试。");
}
async function load() {
  if (loading) { pendingReload = true; return; }
  loading = true;
  $("#refresh").disabled = true;
  try {
    report = await fetchReport();
    populateSelect("#project","所有项目",report.batches.map(item => item.project),initial.searchParams.get("project"));
    populateSelect("#host","所有机器",[...report.sources.map(source => source.host), ...report.batches.flatMap(batchHosts)],initial.searchParams.get("host"));
    markupReport();
    notice("");
  } catch {
    notice("暂时无法读取台账。可重试刷新。");
    $("#connection").textContent = "连接异常";
    $("#connection-dot").className = "dot warn";
  } finally {
    loading = false;
    $("#refresh").disabled = false;
    if (pendingReload) { pendingReload = false; load(); }
  }
}
function addResources(parent, values) {
  const grid = node("ul","resources");
  for (const [label,value] of Object.entries(values || {})) {
    if (typeof value !== "string" || !value) continue;
    const li = node("li");
    li.append(node("strong","",label));
    if (/^(https?:\/\/|codex:\/\/threads\/)/i.test(value)) {
      const link = node("a","","打开");
      link.href = value;
      if (/^https?:/i.test(value)) {
        link.target = "_blank";
        link.rel = "noopener noreferrer";
      }
      li.append(link);
    } else {
      li.append(button("复制",() => copy(value,"已复制 " + label),"text-button"),node("span","mono path",value));
    }
    grid.append(li);
  }
  if (grid.children.length) parent.append(grid);
}
function section(title) {
  const element = node("section","detail-section");
  element.append(node("h3","",title));
  return element;
}
function taskList(tasks) {
  const block = node("details","tasks");
  const input = node("input","task-search");
  input.type = "search";
  input.placeholder = "筛选任务 ID、配置或状态";
  input.setAttribute("aria-label","筛选任务");
  const visible = node("div","task-list");
  const summary = node("p","muted");
  let limit = 100;
  const more = button("加载更多",() => { limit += 100; draw(); });
  function draw() {
    const q = input.value.trim().toLocaleLowerCase();
    const matches = tasks.filter(task => [task.id,task.label,task.status,states[task.status]]
      .join(" ").toLocaleLowerCase().includes(q));
    visible.replaceChildren(...matches.slice(0,limit).map(task => {
      const row = node("div","task");
      row.append(node("span","mono",task.label || task.id),pill(task.status || "planned"));
      return row;
    }));
    summary.textContent = "显示 " + number.format(Math.min(matches.length,limit)) + " / " + number.format(matches.length);
    more.hidden = matches.length <= limit;
  }
  input.addEventListener("input",() => { limit = 100; draw(); });
  block.addEventListener("toggle",() => { if (block.open && !summary.textContent) draw(); });
  block.append(node("summary","",number.format(tasks.length) + " 项任务"),input,summary,visible,more);
  return block;
}
function reviewForm(item) {
  const wrapper = section("个人跟进");
  const form = node("form","review-form");
  const pinLabel = node("label","pin-label");
  const pin = node("input");
  pin.type = "checkbox";
  pin.checked = item.review.pinned;
  pinLabel.append(pin,node("span","","关注此批次"));
  const nextLabel = node("label","field");
  const next = node("input");
  next.maxLength = 240;
  next.value = item.review.next_action;
  nextLabel.append(node("span","","下一步"),next);
  const noteLabel = node("label","field");
  const note = node("textarea");
  note.maxLength = 1800;
  note.rows = 3;
  note.value = item.review.note;
  noteLabel.append(node("span","","备注"),note);
  const actions = node("div","detail-actions");
  const save = node("button","button primary","保存");
  save.type = "submit";
  actions.append(save);
  let ack;
  const error = node("p","form-error");
  error.setAttribute("role","status");
  if (item.attention.signature) {
    const acknowledged = item.attention.acknowledged;
    ack = button(acknowledged ? "重新标为待处理" : "标为已查看",
                 () => submit(acknowledged ? "reopen" : "seen"));
    actions.append(ack);
  }
  form.append(pinLabel,nextLabel,noteLabel,actions,error);
  wrapper.append(form);
  if (item.review.updated) wrapper.append(node("p","muted review-time","修改于 " + date(item.review.updated)));
  form.addEventListener("submit",event => { event.preventDefault(); submit(null); });
  async function submit(action) {
    const id = item.id;
    save.disabled = true;
    if (ack) ack.disabled = true;
    error.textContent = "";
    try {
      const result = await fetch("/api/review",{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({id,revision:item.review.revision,pinned:pin.checked,next_action:next.value,
          note:note.value,ack:action,signature:item.attention.signature})});
      await readResponse(result,"无法保存备注，请稍后重试。");
      load();
      const updated = (await fetchReport(id)).batches[0];
      if (dialog.open && selectedId === id) {
        const focus = document.activeElement;
        const replacement = reviewForm(updated);
        wrapper.replaceWith(replacement);
        if (wrapper.contains(focus)) $(".primary",replacement)?.focus({preventScroll:true});
        paintReasons(updated);
      }
      toast("已保存");
    } catch (failure) {
      error.textContent = failure.message;
    } finally {
      save.disabled = false;
      if (ack) ack.disabled = false;
    }
  }
  return wrapper;
}
function paintReasons(item) {
  const area = $("#detail-alert");
  area.replaceChildren();
  area.hidden = !item.attention.reasons.length;
  for (const reason of item.attention.reasons) {
    const line = (item.disposition.resolved ? "历史 · " : "") + reason.label + " · " + reason.hosts.join(" / ");
    area.append(node("p","",line));
  }
  if (item.attention.acknowledged) area.append(node("p","muted","已查看 · 出现新原因时会再次提醒。"));
}

function dispositionControl(item, scope, record, label) {
  const wrap = node("details","disposition-control");
  wrap.append(node("summary","",label));
  if (record.resolved) {
    wrap.append(node("p","closure-label","已解决 · " + date(record.updated)),node("p","",(resolutionLabels[record.resolution_type] || "") + " · " + record.reason));
    if (record.successor) wrap.append(internalBatchLink(record.successor,"打开替代或重试批次"));
  }
  if (record.visibility !== "visible") wrap.append(node("p","muted",record.visibility === "trash" ? "在回收站" : "已归档"));
  const options = node("div","detail-actions disposition-actions");
  const editor = node("div","disposition-editor");
  const error = node("p","form-error");
  error.setAttribute("role","status");
  const operations = [];
  if (record.visibility !== "trash") {
    operations.push(record.resolved ? "reopen" : "resolve");
    if (!scope && record.visibility !== "archived") operations.push("archive");
    if (!scope) operations.push("trash");
  }
  if (!scope && record.visibility !== "visible") operations.push("restore");
  for (const action of operations) options.append(button(actionLabels[action],(event) => edit(action,event.currentTarget)));
  wrap.append(options,editor,error);
  function edit(action, trigger) {
    editor.replaceChildren();
    error.textContent = "";
    const form = node("form","disposition-form");
    let reason = null, successor = null, resolution = null;
    if (action === "resolve") {
      const typeLabel = node("label","field");
      resolution = node("select");
      resolution.append(...Object.entries(resolutionLabels).map(([key,text]) => new Option(text,key)));
      resolution.value = "confirmed";
      typeLabel.append(node("span","","处置分类"),resolution);
      const reasonLabel = node("label","field");
      reason = node("textarea");
      reason.rows = 3;
      reason.maxLength = 1000;
      reason.required = true;
      reasonLabel.append(node("span","","解决依据或处置结果"),reason);
      const linkLabel = node("label","field");
      successor = node("input");
      successor.maxLength = 96;
      linkLabel.append(node("span","","替代批次 ID（可选）"),successor);
      form.append(typeLabel,reasonLabel,linkLabel);
    } else {
      const explain = {
        trash:"此条台账将移入回收站，可从回收站恢复。",
        archive:"此条台账将收录到历史结果。",
        restore:"恢复到移出前的视图。",
        reopen:"重新纳入待处置检查。"
      };
      form.append(node("p","muted",explain[action]));
    }
    const actions = node("div","detail-actions");
    const submit = node("button","button primary",action === "resolve" ? "保存解决记录" : "确认" + actionLabels[action]);
    submit.type = "submit";
    actions.append(submit,button("取消",() => { editor.replaceChildren(); trigger.focus({preventScroll:true}); }));
    form.append(actions);
    editor.append(form);
    (reason || submit).focus({preventScroll:true});
    form.addEventListener("submit",async event => {
      event.preventDefault();
      submit.disabled = true;
      error.textContent = "";
      try {
        await postDisposition({id:item.id,scope,action,revision:record.revision,
          reason:reason?.value || "",successor:successor?.value.trim() || "",resolution_type:resolution?.value});
        load();
        if (dialog.open && selectedId === item.id) {
          const position = dialog.scrollTop;
          const updated = (await fetchReport(item.id)).batches[0];
          if (dialog.open && selectedId === item.id) {
            drawDetail(updated);
            dialog.scrollTop = position;
          }
        }
        toast("处置已保存");
      } catch (failure) {
        error.textContent = failure.message;
      } finally {
        submit.disabled = false;
      }
    });
  }
  return wrap;
}
function researchDetails(item) {
  const research = item.research;
  const part = section("研究进展");
  const summary = node("dl","research-summary");
  for (const [label,text] of [["研究问题",research.question],["目前进展",research.progress],
                              ["下一步",research.next],["交付物",research.deliverable]]) {
    if (text) summary.append(node("dt","",label),node("dd","",text));
  }
  part.append(summary);
  if (item.execution_of) part.append(internalBatchLink(item.execution_of.campaign,"返回所属研究批次"));
  if (item.execution_of?.result) part.append(node("p","row-context",item.execution_of.result));
  const taskList = node("div","research-tasks");
  for (const task of research.tasks) {
    const card = node("details","research-task");
    const heading = node("summary");
    heading.append(node("strong","",task.title),
      node("span","task-state",task.disposition.resolved ? "处置已解决" : task.state));
    card.append(heading);
    card.open = Boolean(research.scientific_groups || (task.issue && !task.disposition.resolved));
    const fields = research.scientific_groups ?
      [["已完成",task.completed],["当前",task.current],["下一步",task.next]] :
      [["问题",task.question],["结果",task.progress],["下一步",task.next]];
    for (const [label,value] of fields) {
      if (!value) continue;
      const line = node("p");
      line.append(node("strong","",label + "　"),node("span","",value));
      card.append(line);
    }
    addResources(card,task.resources);
    if (task.issue || task.disposition.resolved)
      card.append(dispositionControl(item,task.id,task.disposition,"处置此问题"));
    if (task.attempts?.length) {
      const runs = node("details","attempt-list");
      runs.append(node("summary","",task.attempts.length + " 条执行回合"));
      for (const attempt of task.attempts) {
        const line = node("div","attempt-row");
        const label = recordState({summary:attempt, disposition:attempt.disposition, liveness:attempt.liveness});
        const description = attempt.disposition.resolved ? "已处置 · 原状态 " + states[attempt.status] :
          label + " · " + attempt.host.join(" / ");
        line.append(internalBatchLink(attempt.id,research.scientific_groups ? (attempt.stage || attempt.title) : attempt.title),
          node("span","muted",description));
        if (attempt.result) line.append(node("p","",attempt.result));
        runs.append(line);
      }
      card.append(runs);
    }
    taskList.append(card);
  }
  part.append(taskList);
  return part;
}
function drawDetail(item) {
  const content = $("#detail-content");
  const heading = node("h2","detail-title",item.title);
  heading.id = "detail-title";
  dialog.setAttribute("aria-labelledby",heading.id);
  const alert = node("div","detail-alert");
  alert.id = "detail-alert";
  content.replaceChildren(heading,node("p","lede",item.purpose),alert);
  paintReasons(item);
  const meta = node("div","detail-meta");
  meta.append(stateBadge(item),node("span","mono",item.hosts.join(" / ")),
    node("span","mono","近 1 小时 " + delta(item.velocity.hour)),
    node("span","mono","近 24 小时 " + delta(item.velocity.day)));
  content.append(meta,researchDetails(item));
  const controls = section("记录处置");
  const menu = dispositionControl(item,"",item.disposition,"解决、归档或移入回收站");
  menu.id = "batch-disposition";
  controls.append(menu);
  content.append(controls);
  const execution = section("执行记录");
  if (!item.parts.length) execution.append(node("p","muted",item.summary_source === "children" ? "执行记录已归入上方各研究组，展开组内执行回合可查看。" : "等待执行端上报。"));
  for (const part of item.parts) {
    const block = node("details","host-detail");
    block.open = item.parts.length <= 2;
    block.append(node("summary","",part.host + " · " + (part.stage || states[part.status]) + " · " + amount(part)),
      node("p","muted mono","采集 " + date(part.collected_at) + " · 源记录 " + date(part.observed_at) + " · 最近变化 " + date(part.change_at)));
    const counts = [["running","运行中"],["waiting","待调度"],["failed","失败"]]
      .filter(([key]) => Number.isInteger(part[key])).map(([key,label]) => label + " " + number.format(part[key]));
    if (counts.length) block.append(node("p","mono",counts.join(" · ")));
    if (part.progress_summary) block.append(node("p","",part.progress_summary));
    if (part.detail) block.append(node("p","",part.detail));
    if (part.signals?.length) {
      const ul = node("ul","signals");
      for (const signal of part.signals) ul.append(node("li","",signal));
      block.append(ul);
    }
    addResources(block,part.resources);
    if (part.tasks?.length) block.append(taskList(part.tasks));
    execution.append(block);
  }
  content.append(execution,reviewForm(item));
  const evidence = section("计划与证据");
  evidence.append(node("p","",item.task_plan));
  addResources(evidence,item.resources);
  content.append(evidence);
  const history = section("变化记录");
  const events = [...(item.history || []).map(event => ({at:event.at,text:[event.host,event.stage || states[event.status],
                  amount(event) === "—" ? "" : amount(event)].filter(Boolean).join(" · ")})),
    ...(item.review_history || []).map(event => ({at:event.at,text:event.summary})),
    ...(item.disposition_history || []).map(event => ({at:event.at,
      text:[event.scope,actionLabels[event.action],event.reason].filter(Boolean).join(" · ")}))];
  const list = node("ol","events");
  for (const event of events.sort((a,b) => b.at.localeCompare(a.at)).slice(0,24)) {
    const row = node("li"); row.append(node("time","mono muted",date(event.at)),node("span","",event.text)); list.append(row);
  }
  history.append(list.children.length ? list : node("p","muted","暂无变化记录。"));
  content.append(history);
}
async function openBatch(id, source, instant, write = true) {
  const request = ++serial;
  selectedId = id;
  if (!dialog.open) restoreTo = source;
  $("#detail-id").textContent = id;
  $("#detail-content").replaceChildren(node("p","empty","正在读取批次…"));
  dialog.removeAttribute("aria-labelledby");
  dialog.dataset.motion = instant ? "instant" : "pointer";
  if (write) {
    const url = new URL(location.href);
    url.searchParams.set("batch",id);
    if (dialog.open) history.replaceState(history.state,"",url);
    else history.pushState({ledgerDrawer:true},"",url);
  }
  if (!dialog.open) dialog.showModal();
  try {
    const next = (await fetchReport(id)).batches[0];
    if (serial === request && dialog.open) {
      drawDetail(next);
    }
  } catch {
    if (serial === request && dialog.open)
      $("#detail-content").replaceChildren(node("p","empty","无法读取该批次。它可能已经移动，或台账服务暂不可用。"));
  }
}
dialog.addEventListener("cancel",() => { dialog.dataset.motion = "instant"; });
dialog.addEventListener("submit",event => {
  if (event.target.getAttribute("method") === "dialog" && inputIsKeyboard) dialog.dataset.motion = "instant";
});
dialog.addEventListener("click",event => {
  if (event.target === dialog && event.clientX < dialog.getBoundingClientRect().left) dialog.close();
});
dialog.addEventListener("close",() => {
  serial++;
  selectedId = "";
  const url = new URL(location.href);
  if (url.searchParams.has("batch")) {
    if (history.state?.ledgerDrawer) history.back();
    else { url.searchParams.delete("batch"); history.replaceState(null,"",url); }
  }
  if (restoreTo?.isConnected) restoreTo.focus({preventScroll:true});
  else if (restoreTo?.dataset.batch) [...document.querySelectorAll("[data-batch]")]
    .find(link => link.dataset.batch === restoreTo.dataset.batch)?.focus({preventScroll:true});
});
window.addEventListener("popstate",() => {
  const id = new URL(location.href).searchParams.get("batch");
  if (id && id !== selectedId) openBatch(id,null,true,false);
  if (!id && dialog.open) { dialog.dataset.motion = "instant"; dialog.close(); }
});
$("#actions-shortcut").addEventListener("click",() => {
  const menu = $("#batch-disposition");
  if (!menu) return;
  menu.open = true;
  menu.scrollIntoView({block:"center"});
  $("summary",menu).focus({preventScroll:true});
});
$("#share").addEventListener("click",() => { if (selectedId) copy(batchLink(selectedId),"批次链接已复制"); });
$("#refresh").addEventListener("click",load);
const applyFilter = () => { drawRows(); updateServerFilter(); urlFilters(); };
$("#only-live").addEventListener("click",() => { liveOnly = true; applyFilter(); });
$("#all-active").addEventListener("click",() => { liveOnly = false; applyFilter(); });
const searchBox = $("#search");
let appliedSearch = searchBox.value;
let composing = false;
let searchTimer;
function queueSearch() {
  clearTimeout(searchTimer);
  if (!composing) searchTimer = setTimeout(() => {
    appliedSearch = searchBox.value;
    applyFilter();
  },150);
}
searchBox.addEventListener("compositionstart",() => { composing = true; clearTimeout(searchTimer); });
searchBox.addEventListener("compositionend",() => { composing = false; queueSearch(); });
searchBox.addEventListener("input",queueSearch);
for (const id of ["#project","#host","#sort","#category","#group"]) $(id).addEventListener("change",applyFilter);
function switchView(view) {
  if (filter !== view) {
    filter = view;
    $("#sort").value = defaultSort();
    $("#category").value = "";
  }
  applyFilter();
}
for (const tab of document.querySelectorAll("[data-filter]"))
  tab.addEventListener("click",() => switchView(tab.dataset.filter));
document.addEventListener("pointerdown",() => { inputIsKeyboard = false; },{capture:true});
document.addEventListener("keydown",event => {
  inputIsKeyboard = true;
  if (event.key === "/" && !event.metaKey && !event.ctrlKey && !event.altKey && !dialog.open &&
      !/INPUT|TEXTAREA|SELECT/.test(document.activeElement?.tagName || "")) {
    event.preventDefault();
    $("#search").focus();
  }
});
function csvCell(value) {
  let text = String(value ?? "");
  if (/^[\s]*[=+@-]/.test(text) || /^[\t\r\n]/.test(text)) text = "'" + text;
  return '"' + text.replaceAll('"','""') + '"';
}
function download(format) {
  if (!report) return;
  const cols = ["ID","项目","批次","处置","执行状态","阶段","已完成","总数","机器","最近变化","下一步"];
  const values = rows.map(b => [b.id,b.project,b.title,recordState(b),states[b.summary.status],b.summary.stage,b.summary.done,
    b.summary.total,b.hosts.join(" / "),b.last_change,b.review.next_action]);
  const content = format === "csv" ? "\ufeff" + [cols,...values].map(row => row.map(csvCell).join(",")).join("\r\n")
    : JSON.stringify({generated_at:report.generated_at,batches:rows},null,2);
  const uri = URL.createObjectURL(new Blob([content],{type:format === "csv" ? "text/csv;charset=utf-8" : "application/json"}));
  const link = node("a");
  link.download = "实验台账." + format;
  link.href = uri;
  link.click();
  setTimeout(() => URL.revokeObjectURL(uri),1500);
  $("#export-menu").open = false;
}
$("#csv").addEventListener("click",() => download("csv"));
$("#json").addEventListener("click",() => download("json"));
load();
const incoming = initial.searchParams.get("batch");
if (incoming) openBatch(incoming,null,true,false);
setInterval(() => { if (!document.hidden && !dialog.open) load(); },45000);
