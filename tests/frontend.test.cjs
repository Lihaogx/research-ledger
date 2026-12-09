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
    fetch(url) { return new Promise(resolve => requests.push({url,resolve})); },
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
    {host:"59", freshness:"live", discoveries:[], resources:{observed_at:"2025-01-01T00:00:00Z",
      cpu:{cores:4,load:[5,3,2],percent:100}, memory:{percent:91}, gpus:[
        {index:0,name:"A",temperature:82,percent:20,total_mib:40000,used_mib:20000,
         processes:[{pid:10,user:"test",program:"python"}]}]}},
    {host:"60", freshness:"error", discoveries:[], error:"timeout"}]};
    drawRows = () => {}; markupReport();`);
  get("#server-cards").querySelector(".gpu-processes").open = true;
  get("#sources").querySelector(".source-problem").open = true;
  run("markupReport()");
  assert.equal(get("#server-cards").querySelector(".gpu-processes").open,true);
  assert.equal(get("#sources").querySelector(".source-problem").open,true);
  const card = get("#server-cards").querySelector(".server-card");
  assert.deepEqual(Array.from(card.querySelectorAll(".warning-pill"), el => el.textContent),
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
