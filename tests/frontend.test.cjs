// Run the actual event handlers with a small, in-memory browser interface.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const vm = require("node:vm");
const source = readFileSync(join(__dirname,"../app.js"),"utf8");

function browser() {
  const elements = new Map(), requests = [], timers = new Map(), historyCalls = [];
  let timerId = 0;
  function element() {
    const el = {
      value:"", dataset:{}, handlers:{}, options:[{value:""}], children:[], attributes:{}, className:"",
      addEventListener(type, fn) { this.handlers[type] = fn; },
      replaceChildren(...nodes) { this.children = []; this.append(...nodes); },
      append(...nodes) { for (const child of nodes) { child.parent = this; this.children.push(child); } },
      insertRow() { const row = element(); this.append(row); return row; },
      insertCell() { const cell = element(); this.append(cell); return cell; },
      createTHead() { const head = element(); this.append(head); return head; },
      createTBody() { const body = element(); this.append(body); return body; },
      after(child) { child.parent = this.parent; this.parent.children.splice(this.parent.children.indexOf(this)+1,0,child); },
      removeAttribute(key) { delete this.attributes[key]; },
      setAttribute(key, value) { this.attributes[key] = value; },
      querySelectorAll(selector) {
        const match = /^\.([\w-]+)(\[open\])?$/.exec(selector);
        if (!match) return [];
        return this.children.flatMap(child => {
          const matches = child.className.split(" ").includes(match[1]) && (!match[2] || child.open);
          return [...(matches ? [child] : []), ...child.querySelectorAll(selector)];
        });
      },
      querySelector(selector) { return this.querySelectorAll(selector)[0]; },
      showModal() { this.open = true; },
    };
    el.classList = {
      toggle(name, enabled) {
        const names = new Set(el.className.split(" ").filter(Boolean));
        if (enabled) names.add(name); else names.delete(name);
        el.className = [...names].join(" ");
      },
      add(name) { this.toggle(name,true); }
    };
    return el;
  }
  function get(id) {
    if (!elements.has(id)) elements.set(id,element());
    return elements.get(id);
  }
  const document = {querySelector:get, querySelectorAll:sel => [...elements.values()].flatMap(el => el.querySelectorAll(sel)), createElement:element, addEventListener() {}};
  const location = {href:"http://127.0.0.1:18429/"};
  const history = {state:null,
    pushState(state, _, url) { this.state = state; location.href = url.href; historyCalls.push("push"); },
    replaceState(state, _, url) { this.state = state; location.href = url.href; historyCalls.push("replace"); },
    back() { historyCalls.push("back"); },
  };
  const context = vm.createContext({document, window:{addEventListener() {}}, location, history, URL, Intl,
    fetch(url, options) { return new Promise(resolve => requests.push({url,options,resolve})); },
    setInterval() {}, setTimeout(fn) { timers.set(++timerId,fn); return timerId; }, clearTimeout(id) { timers.delete(id); }
  });
  const run = code => vm.runInContext(code,context);
  run(source);
  return {run,get,requests,timers,historyCalls};
}

test("server time, stale boundary, unknown GPU metrics and single-card free memory", () => {
  const {run} = browser();
  assert.equal(run(`resourceFresh({freshness:"live",resources:{observed_at:"2020-01-01T00:00:01Z"}}, "2020-01-01T00:05:00Z")`),true);
  assert.equal(run(`resourceFresh({freshness:"live",resources:{observed_at:"2020-01-01T00:00:00Z"}}, "2020-01-01T00:05:00Z")`),false);
  assert.deepEqual(JSON.parse(run("JSON.stringify(gpuCapacity({processes:[], percent:4, total_mib:18000, used_mib:1616}))")),
    {free:16384,idle:true,usable:true});
  assert.equal(run("gpuCapacity({percent:0,used_mib:null,total_mib:24000}).usable"),false);
  assert.equal(run("gpuCapacity({percent:null,processes:[]}).idle"),false);
});

test("IME search commits once and matches notes, details, signals and status hosts", () => {
  const {run,get,timers} = browser();
  run(`report = {batches:[{id:"a", project:"p", hosts:["209"], status_hosts:["59"], disposition:{visibility:"visible"},
      attention:{open:false}, summary:{status:"running"}, research:{}, review:{note:"review evidence"},
      parts:[{detail:"重新计算",signals:["signal text"]}]}]};
      drawRows = () => {}; $("#host").value = "59";`);
  const search = get("#search");
  search.handlers.compositionstart();
  search.value = "重";
  search.handlers.input();
  assert.equal(timers.size,0);
  search.value = "重新";
  search.handlers.compositionend();
  search.handlers.input();
  assert.equal(timers.size,1);
  [...timers.values()][0]();
  assert.equal(run("selectRows().length"),1);
  for (const term of ["review evidence","signal text","59","absent"]) {
    assert.equal(run("appliedSearch = "+JSON.stringify(term)+"; selectRows().length"),term === "absent" ? 0 : 1);
  }
  assert.equal(run('appliedSearch = ""; $("#host").value = "58"; selectRows().length'),0);
});

test("a save during a poll queues one fresh request, including when the poll fails", async () => {
  const {run,requests} = browser();
  run("load(); load()");
  assert.equal(requests.length,1);
  requests[0].resolve({ok:false,json:async () => { throw Error("HTML error page"); }});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests.length,2);
  await assert.rejects(run('readResponse({ok:false,json:async () => {throw Error("bad")}}, "保存失败")'),/保存失败/);
});

test("opening a sibling in the drawer replaces the entry and close goes back once", () => {
  const {run,get,historyCalls} = browser();
  run('openBatch("a",null,true); openBatch("b",null,true);');
  get("#detail").handlers.close();
  assert.deepEqual(historyCalls,["push","replace","back"]);
});


test("redrawing server and source cards preserves the expanded details and host filter", () => {
  const {run,get} = browser();
  run(`report = {generated_at:"2025-01-01T00:00:00Z", activity:[], batches:[],
    counts:{attention:2, root_count:0, unhealthy_sources:1, discovered:0}, sources:[
    {host:"59", freshness:"live", discoveries:[], unregistered:["old"], resources:{observed_at:"2025-01-01T00:00:00Z",
      cpu:{cores:4,load:[5,3,2],percent:100}, memory:{percent:91}, gpus:[
        {index:0,name:"A",temperature:82,percent:20,total_mib:40000,used_mib:20000,
         processes:[{pid:10,user:"test",program:"python"}]}]}},
    {host:"60", freshness:"error", discoveries:[], error:"timeout"}]};
    drawRows = () => {}; markupReport();`);
  get("#server-cards").querySelector(".gpu-processes").open = true;
  get("#sources").querySelector(".source-problem").open = true;
  const files = get("#sources").querySelector(".unregistered-reports");
  assert.match(files.children[0].textContent, /未登记的报告文件/);
  assert.equal(files.children[1].textContent,"old");
  assert.equal(files.parent.querySelector(".source-problem"),undefined);
  files.open = true;
  run("markupReport()");
  assert.equal(get("#server-cards").querySelector(".gpu-processes").open,true);
  assert.equal(get("#sources").querySelector(".source-problem").open,true);
  assert.equal(get("#sources").querySelector(".unregistered-reports").open,true);
  const card = get("#server-cards").querySelector(".server-card");
  assert.deepEqual(card.querySelector(".resource-warnings").textContent.split(" · "),
    ["高温 GPU","高内存","高 CPU 负载"]);
  assert.match(get("#resource-summary").textContent,/空闲 0\/1 张 · ≥16 GiB 可用 1 张/);
  assert.equal(run("document.title"),"(2) 实验台账");
  const header = card.querySelector(".host-filter");
  header.handlers.click();
  assert.equal(get("#host").value,"59");
  assert.equal(header.attributes["aria-pressed"],"true");
  header.handlers.click();
  assert.equal(get("#host").value,"");
});

test("resource meters distinguish missing samples from zero and clear stale capacity", () => {
  const {run,get} = browser();
  run(`report = {generated_at:"2026-01-01T00:00:00Z", sources:[
    {host:"59", freshness:"live", resources:{observed_at:"2026-01-01T00:00:00Z",
      gpus:[{index:0, percent:null, used_mib:null, total_mib:24000, processes:[]}]}}]};
    drawServers();`);
  const matrix = get("#server-cards");
  assert.deepEqual(matrix.querySelectorAll(".unavailable").map(el => el.textContent),["—","—"]);
  assert.match(get("#resource-summary").textContent,/剩余显存 —/);
  assert.equal(run('meter("GPU",0).value'),0);
  matrix.querySelector(".host-toggle").handlers.click();
  run("drawServers()");
  assert.equal(matrix.querySelector(".resource-detail").hidden,false);
  run("report.sources = []; drawServers()");
  assert.equal(matrix.children.length,0);
  assert.equal(get("#resource-summary").textContent,"暂无实时 GPU 数据");
});

function batch(id, liveness, status, extra = {}) {
  return {id, title:id, project:"p", liveness, summary:{status}, hosts:["59"], parts:[], research:{},
    review:{}, disposition:{visibility:"visible",revision:4}, attention:{open:false, reasons:[]},
    last_change:"2026-01-01", history_time:"2026-01-01", ...extra};
}
function setBatches(run, batches) {
  run("report = {batches:" + JSON.stringify(batches) + "}; drawRows()");
}
test("active defaults to fresh runs, filters matching live count, and keeps finished issues in history", () => {
  const {run,get} = browser();
  const issue = {open:true,reasons:[{code:"research:check",level:2}]};
  setBatches(run, [
    batch("stale","stalled","running",{heartbeat_age_minutes:5760}), batch("waiting","waiting","blocked"),
    batch("ended","ended","delivered",{attention:issue,active_execution:1}),
    batch("also-live","live","computed",{live_execution:1,project:"q"}),
    batch("fresh","live","submitted",{last_change:"2026-02-01"}),
  ]);
  const ids = () => Array.from(run("rows.map(x=>x.id)"));
  assert.equal(get("#sort").value,"live");
  assert.deepEqual(ids(),["fresh","also-live","waiting","stale"]);
  assert.equal(get("#only-live").textContent, "仅看实时在跑 (2)");
  assert.equal(get("#results").querySelector(".stalled").children[1].textContent,"疑似已停");
  assert.ok(get("#results").querySelectorAll(".row-meta").some(el => el.textContent === "4 天前最后心跳"));
  assert.equal(get("#results").querySelector(".live").children[1].textContent,"实时运行中");
  get("#group").checked = true;
  run("drawRows()");
  assert.deepEqual(ids(),["fresh","also-live","waiting","stale"]);
  get("#only-live").handlers.click();
  assert.deepEqual(ids(),["fresh","also-live"]);
  assert.equal(get("#only-live").attributes["aria-pressed"],"true");
  assert.match(run("location.href"), /live=1/);
  get("#project").value = "q";
  run("applyFilter()");
  assert.equal(get("#only-live").textContent, "仅看实时在跑 (1)");
  get("#project").value = "";
  get("#all-active").handlers.click();
  assert.equal(ids().length,4);
  run('switchView("attention")');
  assert.equal(get("#live-filter").hidden,true);
  assert.deepEqual(ids(),["ended"]);
  run('switchView("complete")');
  assert.deepEqual(ids().sort(),["also-live","ended"]);
  run('switchView("active"); report.batches[0].attention={open:true,reasons:[{code:"stalled",level:2}]}; $("#sort").value="priority"; drawRows()');
  assert.equal(ids()[0],"stale");
});

test("inline archive, stop and supersede post once without opening the drawer", async () => {
  for (const [label,fields] of [
    ["归档",{action:"archive"}],
    ["已停",{action:"resolve",resolution_type:"confirmed",reason:"确认已停止运行，移出进行中"}],
    ["归档旧项",{action:"resolve",resolution_type:"superseded",reason:"已被更新同名批次替代",successor:"new"}],
  ]) {
    const {run,get,requests} = browser();
    setBatches(run,[batch("old","stalled","running",{duplicate_of:{id:"new"}})]);
    assert.equal(get("#results").querySelector(".duplicate-badge").textContent,"已有更新同名批次");
    const buttons = get("#results").querySelectorAll(".row-action");
    let stopped = false;
    const done = buttons.find(el => el.textContent === label).handlers.click({stopPropagation() { stopped = true; }});
    assert.equal(stopped,true);
    assert.ok(buttons.every(el => el.disabled));
    assert.equal(requests.length,2);
    const post = requests[1];
    assert.equal(post.url,"/api/disposition");
    assert.equal(post.options.method,"POST");
    assert.deepEqual(JSON.parse(post.options.body),{id:"old",revision:4,cascade_children:true,...fields});
    post.resolve({ok:true,json:async () => ({disposition:{}})});
    await done;
    assert.match(get("#toast").textContent,/历史结果中恢复/);
    assert.ok(!get("#detail").open);
    assert.equal(run("pendingReload"),true);
  }
});

test("stop availability follows state and failed edits show the server message", async () => {
  const {run,get,requests} = browser();
  for (const [status,canStop] of [["running",false],["registered",true],["blocked",true],["waiting",false]]) {
    setBatches(run,[batch("study",status === "running" ? "live" : "waiting",status)]);
    assert.equal(get("#results").querySelectorAll(".row-action").some(el => el.textContent === "已停"),canStop);
  }
  const archive = get("#results").querySelector(".row-action");
  const done = archive.handlers.click({stopPropagation() {}});
  requests[1].resolve({ok:false,json:async () => ({error:"处置记录已有更新"})});
  await done;
  assert.equal(get("#toast").textContent,"处置记录已有更新");
  assert.equal(archive.disabled,false);
  run('filter = "complete"');
  setBatches(run,[batch("study","ended","running",{disposition:{visibility:"archived"}})]);
  assert.equal(get("#results").querySelectorAll(".row-action").length,0);
});
