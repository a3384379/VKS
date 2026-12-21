import assert from "node:assert/strict";
import test from "node:test";
import {build} from "esbuild";
import {fileURLToPath} from "node:url";

async function load(name) {
  const entry = fileURLToPath(new URL("../../studio/src/" + name + ".ts", import.meta.url));
  const result = await build({entryPoints: [entry], bundle: true, write: false, format: "esm", platform: "node"});
  return import("data:text/javascript;base64," + Buffer.from(result.outputFiles[0].text).toString("base64"));
}
const {nextScan, restoredScan, defaults, directoryProgress} = await load("syncFiles");
const {withUploadHeartbeat} = await load("uploadHeartbeat");
const at = (y,m,d,h=9,min=0) => new Date(y,m-1,d,h,min).getTime();

test("month-end clamps locally and returns to the chosen day, including leap years", () => {
  const cfg={...defaults,schedule:"monthly",monthday:31};
  for (const [y,m,d,yy,mm,dd] of [
    [2027,1,31,2027,2,28], [2028,1,31,2028,2,29], [2028,2,29,2028,3,31],
    [2027,3,31,2027,4,30], [2027,12,31,2028,1,31],
  ]) assert.equal(nextScan(cfg, at(y,m,d)),at(yy,mm,dd));
  assert.equal(nextScan(cfg,at(2028,2,29,8,59)),at(2028,2,29));
});

test("weekly Sunday and Monday roll over without an extra run on reopen", () => {
  const cfg={...defaults,schedule:"weekly",weekday:7};
  assert.equal(nextScan(cfg,at(2026,12,12)),at(2026,12,13));
  assert.equal(nextScan(cfg,at(2026,12,13)),at(2026,12,20));
  assert.equal(nextScan({...cfg,weekday:1},at(2026,12,13)),at(2026,12,14));
  assert.equal(restoredScan(cfg,new Date(at(2026,12,14)).toISOString()),at(2026,12,20));
  assert.equal(restoredScan(cfg,new Date(at(2026,12,14)).toISOString(),new Date(at(2026,12,21)).toISOString()),at(2026,12,27));
  assert.equal(restoredScan(cfg),0);
  assert.equal(restoredScan({...cfg,schedule:"daily"},"bad"),0);
});

test("an outstanding heartbeat cannot delay a successful transfer", async t => {
  const timers=[];
  t.mock.method(globalThis,"setTimeout",fn=>{timers.push(fn);return 10;});
  let heartbeat,finish;
  const p=withUploadHeartbeat(new AbortController().signal, signal=>{
    heartbeat=signal;
    return new Promise(resolve=>{finish=resolve;});
  },async()=>{void timers.shift()(); return "stored";});
  assert.equal(await p,"stored");
  assert.equal(heartbeat.aborted,true);
  finish({state:{source_wins:true}});
  await Promise.resolve();
  assert.equal(timers.length,0);
});

test("a remote pause aborts the transfer even mid-block", async t => {
  let run;
  t.mock.method(globalThis,"setTimeout",fn=>{run=fn;return 10;});
  const p=withUploadHeartbeat(new AbortController().signal, async()=>({state:{paused:true, source_wins:true}}),
    signal=>new Promise((_, reject)=>signal.addEventListener("abort",()=>reject(signal.reason))));
  await run();
  await assert.rejects(p,{name:"AbortError"});
});

test("directory status keeps the last sync result separate from the device schedule", () => {
  const checked = "2026-12-21T17:45:00Z";
  const applied = "2026-12-21T17:46:00Z";
  const next_check = "2026-12-22T09:00:00Z";
  const state = {checked, applied, next_check, pending: 0};
  const now = Date.parse(next_check);
  assert.equal(directoryProgress(state, false, now - 1), "资料已入库 · 尚未到检查时间");
  assert.equal(directoryProgress(state, false, now), "资料已入库 · 等待原设备重新连接后补查");
  assert.match(directoryProgress({...state, scan:true}, true, now - 1), /等待设备检查/);
  assert.match(directoryProgress({...state, pending:1}, false, now), /变更未应用/);
  assert.equal(directoryProgress({checked, pending:0}, true, now), "最近检查无待同步变更");
  assert.equal(directoryProgress({next_check:"invalid"}, false, now), "");
});
