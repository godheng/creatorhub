// Run from the repository root with node tests/douyin_dm_progress.mjs.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const src = readFileSync("frontend/app/08-douyin-dm-batch.js", "utf8");
for (const file of ["app/web/app.js", "app/web/index.html", "frontend/html/07-records-watches-hub.html"]) {
  assert.doesNotMatch(readFileSync(file, "utf8"), /dm-batch-history|DouyinDmBatchHistory|发送批次/);
}
const nodes = new Map();
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, { value: "", querySelector: () => null,
    querySelectorAll: () => [{value: "fixture", dataset: {nickname: "demo"}}], replaceChildren() {} });
  return nodes.get(id);
};
Object.assign($("dm-batch-panel"), { open: true, getClientRects: () => [1] });
let response = [], url, delay;
const ctx = vm.createContext({ $, PLATFORM: "douyin", HUB_ACC: 1, HUB_TAB: "dm", ACCOUNTS: [],
  api: async path => { url = path; return response; }, esc: String,
  setHtmlIfChanged: (el, html) => { el.html = html; },
  setTimeout: (_, ms) => { delay = ms; }, clearTimeout: () => { delay = null; } });
vm.runInContext(src, ctx);
const flush = () => new Promise(resolve => setImmediate(resolve));
ctx.refreshDouyinDmBatchPanel();
await flush();
assert.match(url, /account_id=1&latest_only=true/);
const progress = $("dm-batch-progress");
assert.equal(progress.html, "");
$("dm-batch-content").value = "fixture";
const task = { id: 5, target_nick: "demo", status: "doing", progress: {stage: "navigation"} };
Object.assign(task.progress, {list_checks: 4, peak_rows: 2, mismatch_checks: 1, route: "list_first_name"});
response = [{id: 2, status: "running", counts: {pending: 1}, tasks: [task]}];
await ctx.refreshDouyinDmProgress();
assert.match(progress.html, /进入目标主页/);
assert.match(progress.html, /取消待发送/);
assert.doesNotMatch(progress.html, /每秒刷新|检查列表|列表最多|切换期间|匹配方式/);
assert.equal(delay, 1000);
assert.equal($("dm-batch-submit").disabled, true);
response[0].status = "paused";
task.status = "uncertain";
task.error = "write_uncertain:请在抖音会话核对";
await ctx.refreshDouyinDmProgress();
assert.match(progress.html, /确认已发送/);
assert.equal(delay, 5000);
assert.match(progress.html, /请在抖音会话核对/);
assert.doesNotMatch(progress.html, /旧版|retryUnsubmittedDm|write_uncertain/);
task.error = "peer_review:收件人待核对";
await ctx.refreshDouyinDmProgress();
assert.match(progress.html, /旧版任务尚未提交/);
assert.match(progress.html, /retryUnsubmittedDm\(2,5\)/);
assert.match(progress.html, /resolveDouyinDmBatchTask\(2,5,false\)/);
assert.doesNotMatch(progress.html, /确认已发送|peer_review/);
response[0].status = "completed";
response[0].counts = {failed: 1};
task.status = "failed";
task.progress.stage = "before_submit";
for (const suffix of ["state=changed", "opened_entry=True list_checks=4", "stage=navigation state=timeout"]) {
  task.error = "会话变化，未发送。" + suffix;
  await ctx.refreshDouyinDmProgress();
  assert.match(progress.html, /停止于提交前检查/);
  assert.match(progress.html, /<small>会话变化，未发送。<\/small>/);
  assert.ok(progress.html.includes(`<details><summary>诊断详情</summary><small>${suffix}</small></details>`));
}
task.error = "";
response[0].counts = {done: 1};
task.status = "done";
await ctx.refreshDouyinDmProgress();
assert.equal(delay, null);
assert.equal($("dm-batch-submit").disabled, false);
ctx.HUB_ACC = 2;
response = [];
ctx.refreshDouyinDmBatchPanel();
await flush();
assert.equal(progress.html, "");
assert.match(url, /account_id=2&latest_only=true/);
console.log("DM progress checks passed");
