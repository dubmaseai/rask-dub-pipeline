/**
 * Offline smoke test for the Telegram worker (no Cloudflare, no network).
 *
 *   node test/smoke.mjs
 *
 * It stubs fetch for Telegram + GitHub, then walks a run through
 * dispatch -> dubbing -> review link -> final release, plus the failure path.
 */
import worker from "../src/index.js";

let failures = 0;
function check(name, cond, extra = "") {
  if (cond) console.log(`  ok  ${name}`);
  else {
    failures++;
    console.log(`  FAIL ${name} ${extra}`);
  }
}

// ---------------------------------------------------------------------------
// Mocks
// ---------------------------------------------------------------------------
const tgCalls = [];
const ghCalls = [];
const tgFiles = new Map();

const runs = new Map();
const jobs = new Map();
const statuses = new Map();
const releases = [];
let jobs404 = false;

const json = (data, status = 200) =>
  new Response(JSON.stringify(data), { status, headers: { "content-type": "application/json" } });

globalThis.fetch = async (url, init = {}) => {
  const u = new URL(url);
  const method = (init.method || "GET").toUpperCase();
  const body = init.body ? JSON.parse(init.body) : null;

  if (u.hostname === "api.telegram.org") {
    if (u.pathname.startsWith("/file/bot")) {
      const id = u.pathname.split("/").pop().replace(/\.[^.]+$/, "");
      return new Response(tgFiles.get(id) ?? "", { status: 200 });
    }
    const api = u.pathname.split("/").pop();
    tgCalls.push({ api, body });
    if (api === "getFile") {
      return json({ ok: true, result: { file_path: `documents/${body.file_id}.txt` } });
    }
    if (api === "sendMessage") return json({ ok: true, result: { message_id: 100 + tgCalls.length } });
    return json({ ok: true, result: true });
  }

  if (u.hostname === "www.aiwithmase.ir") {
    return json({ valid: true, reason: "ok", expires_at: "2027-03-10 07:55:41", seconds_left: 100 });
  }

  if (u.hostname !== "api.github.com") throw new Error(`unexpected fetch ${url}`);
  ghCalls.push({ method, path: u.pathname, body });

  let m;
  if (method === "POST" && u.pathname.endsWith("/dispatches")) return new Response(null, { status: 204 });
  if ((m = u.pathname.match(/\/workflows\/[\w.-]+\/runs$/))) {
    return json({ workflow_runs: [...runs.values()] });
  }
  if ((m = u.pathname.match(/\/actions\/runs\/(\d+)$/))) return json(runs.get(Number(m[1])));
  if ((m = u.pathname.match(/\/actions\/runs\/(\d+)\/jobs$/))) {
    if (jobs404) return json({ message: "Not Found" }, 404);
    return json({ jobs: jobs.get(Number(m[1])) || [] });
  }
  if ((m = u.pathname.match(/\/commits\/([^/]+)\/statuses$/))) return json(statuses.get(m[1]) || []);
  if (u.pathname.endsWith("/releases")) return json(releases);
  return json({ message: "not mocked" }, 404);
};

// Durable Object stub: same semantics as StateDO, backed by a Map.
const kv = new Map();
async function stateCall(body) {
  const { op, key, value, prefix = "", type } = body;
  if (op === "get") {
    const v = kv.get(key);
    if (v == null) return null;
    return type === "json" ? JSON.parse(v) : v;
  }
  if (op === "put") {
    kv.set(key, value);
    return true;
  }
  if (op === "delete") {
    kv.delete(key);
    return true;
  }
  if (op === "list") {
    const keys = [...kv.keys()].filter((k) => k.startsWith(prefix)).map((name) => ({ name }));
    return { keys, list_complete: true };
  }
  throw new Error(`bad op ${op}`);
}

const STATE = {
  idFromName: () => "global",
  get: () => ({
    async fetch(_url, init) {
      return new Response(JSON.stringify(await stateCall(JSON.parse(init.body))), {
        headers: { "content-type": "application/json" },
      });
    },
  }),
};

const env = {
  TELEGRAM_BOT_TOKEN: "test",
  GITHUB_TOKEN: "test",
  WEBHOOK_SECRET: "sekrit",
  ALLOWED_CHAT_IDS: "42",
  GITHUB_REPO: "o/r",
  WORKFLOW: "dub.yml",
  GITHUB_REF: "main",
  STATE,
};

let pending = [];
const ctx = {
  waitUntil(p) {
    pending.push(p);
  },
};

async function settle() {
  const jobs = pending;
  pending = [];
  await Promise.all(jobs);
}

async function sendUpdate(update) {
  const res = await worker.fetch(
    new Request("https://bot.example/telegram", {
      method: "POST",
      headers: { "content-type": "application/json", "x-telegram-bot-api-secret-token": "sekrit" },
      body: JSON.stringify(update),
    }),
    env,
    ctx,
  );
  if (res.status !== 200) throw new Error(`webhook returned ${res.status}`);
  await settle();
}

async function tick() {
  await worker.scheduled({}, env, ctx);
  await settle();
}

const message = (text) => ({ message: { chat: { id: 42 }, text, message_id: 1 } });
const lastTg = (api) => [...tgCalls].reverse().find((c) => c.api === api);
const lastMsg = () =>
  [...tgCalls].filter((c) => c.api === "sendMessage" || c.api === "editMessageText").slice(-1)[0];

function makeRun(id, over = {}) {
  const now = new Date().toISOString();
  const r = {
    id,
    status: "queued",
    conclusion: null,
    head_sha: `sha${id}`,
    run_started_at: now,
    created_at: now,
    html_url: `https://github.com/o/r/actions/runs/${id}`,
    ...over,
  };
  runs.set(id, r);
  return r;
}

// ---------------------------------------------------------------------------
// 1. webhook auth
// ---------------------------------------------------------------------------
{
  const res = await worker.fetch(
    new Request("https://bot.example/telegram", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: "{}",
    }),
    env,
    ctx,
  );
  check("rejects a webhook without the secret header", res.status === 403);
}

// ---------------------------------------------------------------------------
// 1b. /start asks for the link and installs the reply keyboard
// ---------------------------------------------------------------------------
{
  await sendUpdate(message("/start"));
  const msg = lastTg("sendMessage")?.body;
  check("start asks for a video link", (msg?.text || "").includes("لینک ویدیو را بفرست"), msg?.text?.slice(0, 60));
  check("start installs the reply keyboard", !!msg?.reply_markup?.keyboard);
}

// ---------------------------------------------------------------------------
// 2. a link dispatches a run with fast settings
// ---------------------------------------------------------------------------
{
  makeRun(123);
  await sendUpdate(message("https://example.com/video.mp4"));

  const dispatch = ghCalls.find((c) => c.method === "POST" && c.path.endsWith("/dispatches"));
  check("dispatched the workflow", !!dispatch);
  check("video_url forwarded", dispatch?.body.inputs.video_url === "https://example.com/video.mp4");
  check("up to 3 chunks per account", dispatch?.body.inputs.chunks_per_account === "3");
  check("2-minute budget per account", dispatch?.body.inputs.chunk_budget === "120");
  check("fast mode = 8 runners", dispatch?.body.inputs.max_parallel === "8");
  check("built-in prompt left empty (default comes from the repo)", dispatch?.body.inputs.prompt === "");
  check("review is on", dispatch?.body.inputs.review === "true");
  check("run record stored", !!kv.get("run:123"));

  const msg = lastMsg()?.body.text || "";
  check("user got the dispatch message", msg.includes("ران دوبله ثبت شد"), msg.slice(0, 80));
}

// ---------------------------------------------------------------------------
// 2b. /jobs 404s for a moment after dispatch: the confirmation must survive
// ---------------------------------------------------------------------------
{
  kv.clear();
  runs.clear();
  makeRun(300);
  jobs404 = true;
  await sendUpdate(message("https://example.com/early.mp4"));
  const msg = lastMsg()?.body.text || "";
  check("confirmation survives a 404 on /jobs", msg.includes("ران دوبله ثبت شد"), msg.slice(0, 90));
  check("run still tracked", !!kv.get("run:300"));
  jobs404 = false;
}

// ---------------------------------------------------------------------------
// 2c. media messages: a bare video is explained, a caption link is used
// ---------------------------------------------------------------------------
{
  kv.clear();
  runs.clear();
  const dispatches = () => ghCalls.filter((c) => c.method === "POST" && c.path.endsWith("/dispatches")).length;
  const before = dispatches();

  await sendUpdate({
    message: { message_id: 5, chat: { id: 42 }, video: { file_id: "v", duration: 10 } },
  });
  const hint = lastTg("sendMessage")?.body.text || "";
  check("bare video gets an explanation", hint.includes("لینک ویدیو"), hint.slice(0, 60));
  check("no dispatch for a bare video", dispatches() === before);

  makeRun(301);
  await sendUpdate({
    message: {
      message_id: 6,
      chat: { id: 42 },
      caption: "https://example.com/cap.mp4",
      document: { file_id: "d" },
    },
  });
  const msg = lastMsg()?.body.text || "";
  check("a link in the caption still dispatches", msg.includes("ران دوبله ثبت شد"), msg.slice(0, 60));
}

// ---------------------------------------------------------------------------
// 3. /prompt overrides the instruction for the next run
// ---------------------------------------------------------------------------
{
  kv.delete("run:123");
  runs.delete(123);
  makeRun(124);
  await sendUpdate(message("/prompt لحن صمیمی و خودی"));
  await sendUpdate(message("https://example.com/second.mp4"));
  const dispatch = [...ghCalls].reverse().find((c) => c.method === "POST" && c.path.endsWith("/dispatches"));
  check("custom prompt forwarded", dispatch?.body.inputs.prompt === "لحن صمیمی و خودی");
  kv.clear();
  runs.clear();
}

// ---------------------------------------------------------------------------
// 3b. cookies.txt upload -> a one-time link for the run -> cleanup
// ---------------------------------------------------------------------------
{
  const cookieTxt = [
    "# Netscape HTTP Cookie File",
    ".youtube.com\tTRUE\t/\tTRUE\t1999999999\tSID\tabc",
    ".youtube.com\tTRUE\t/\tTRUE\t1999999999\tHSID\tdef",
    ".google.com\tTRUE\t/\tTRUE\t1999999999\tNID\tghi",
  ].join("\n");
  tgFiles.set("doc1", cookieTxt);

  await sendUpdate({
    message: {
      message_id: 9,
      chat: { id: 42 },
      document: { file_id: "doc1", file_name: "cookies.txt", mime_type: "text/plain", file_size: 300 },
    },
  });
  check("cookies stored", kv.get("cookies:main") === cookieTxt, (kv.get("cookies:main") || "").slice(0, 20));
  check("cookies confirmation", (lastMsg()?.body.text || "").includes("کوکی یوتیوب ذخیره شد"));

  const r = makeRun(250);
  await sendUpdate(message("https://example.com/cookie-run.mp4"));
  const dispatch = [...ghCalls].reverse().find((c) => c.method === "POST" && c.path.endsWith("/dispatches"));
  const url = dispatch?.body.inputs.cookies_url || "";
  check("run carries a cookie url", /^https:\/\/bot\.example\/cookies\/[a-f0-9]{32}$/.test(url), url);
  const token = url.split("/").pop();

  const res = await worker.fetch(new Request(url), env, ctx);
  check("cookie endpoint serves the file", res.ok && (await res.text()) === cookieTxt);
  const missing = await worker.fetch(new Request("https://bot.example/cookies/deadbeefdeadbeef"), env, ctx);
  check("unknown token is a 404", missing.status === 404);

  r.status = "completed";
  r.conclusion = "failure";
  jobs.set(250, [
    { id: 9001, name: "Main runner: download + silence-aware chunking", status: "completed", conclusion: "failure" },
  ]);
  await tick();
  check("cookie token cleaned up", !kv.get(`cookies:tok:${token}`));
  check("cookie run cleaned up", !kv.get("run:250"));

  kv.clear();
  runs.clear();
  jobs.clear();
}

// ---------------------------------------------------------------------------
// 3c. awmvpn token -> a one-time link for the run -> cleanup
// ---------------------------------------------------------------------------
{
  const tok = "awm_0123456789abcdef0123456789abcdef01234567";
  await sendUpdate(message(tok));
  check("a bare token is stored as the vpn token", kv.get("vpn:token") === tok);
  check("vpn confirmation", (lastMsg()?.body.text || "").includes("توکن VPN ذخیره شد"));

  const r = makeRun(260);
  await sendUpdate(message("https://example.com/vpn-run.mp4"));
  const dispatch = [...ghCalls].reverse().find((c) => c.method === "POST" && c.path.endsWith("/dispatches"));
  const url = dispatch?.body.inputs.vpn_token_url || "";
  check("run carries a vpn url", /^https:\/\/bot\.example\/vpn\/[a-f0-9]{32}$/.test(url), url);
  const token = url.split("/").pop();

  const res = await worker.fetch(new Request(url), env, ctx);
  check("vpn endpoint serves the token", res.ok && (await res.text()) === tok);

  r.status = "completed";
  r.conclusion = "failure";
  jobs.set(260, [
    { id: 9002, name: "Main runner: download + silence-aware chunking", status: "completed", conclusion: "failure" },
  ]);
  await tick();
  check("vpn token cleaned up", !kv.get(`vpn:tok:${token}`));
  check("vpn run cleaned up", !kv.get("run:260"));

  await sendUpdate(message("/vpn off"));
  check("vpn token removed", !kv.get("vpn:token"));

  kv.clear();
  runs.clear();
  jobs.clear();
}

// ---------------------------------------------------------------------------
// 4. polling while dubbing, then the review link
// ---------------------------------------------------------------------------
{
  const r = makeRun(200);
  await sendUpdate(message("https://example.com/video.mp4"));

  r.status = "in_progress";
  jobs.set(200, [
    { name: "Main runner: download + silence-aware chunking", status: "completed", conclusion: "success" },
    { name: "Account runner 0", status: "completed", conclusion: "success" },
    { name: "Account runner 1", status: "in_progress", conclusion: null },
  ]);
  await tick();
  const edit = lastTg("editMessageText")?.body.text || "";
  check("progress shows finished accounts", edit.includes("1/2"), edit.slice(0, 120));

  const milestone = [...tgCalls].reverse().find(
    (c) => c.api === "sendMessage" && (c.body.text || "").includes("1 از 2 اکانت با موفقیت"),
  );
  check("account milestone is pushed as a notification", !!milestone, "no milestone message");

  statuses.set("sha200", [
    {
      context: "review-studio-200",
      state: "pending",
      target_url: "https://demo.trycloudflare.com/?k=abc",
      created_at: new Date().toISOString(),
    },
  ]);
  await tick();
  const review = lastTg("sendMessage")?.body;
  check("review link sent", review?.text.includes("استودیوی بازبینی"), review?.text?.slice(0, 60));
  check(
    "review button points at the tunnel",
    review?.reply_markup?.inline_keyboard?.[0]?.[0]?.url === "https://demo.trycloudflare.com/?k=abc",
  );
}

// ---------------------------------------------------------------------------
// 5. run finishes -> release + download link
// ---------------------------------------------------------------------------
{
  const r = runs.get(200);
  r.status = "completed";
  r.conclusion = "success";
  jobs.set(200, [
    { name: "Main runner: download + silence-aware chunking", status: "completed", conclusion: "success" },
    { name: "Account runner 0", status: "completed", conclusion: "success" },
    { name: "Account runner 1", status: "completed", conclusion: "success" },
    { name: "Review studio: listen, edit, re-voice, merge", status: "completed", conclusion: "success" },
  ]);
  statuses.set("sha200", [
    {
      context: "review-studio-200",
      state: "success",
      target_url: "https://github.com/o/r/releases/tag/review-200",
      created_at: new Date().toISOString(),
    },
  ]);
  releases.push({
    tag_name: "review-200",
    html_url: "https://github.com/o/r/releases/tag/review-200",
    assets: [
      {
        name: "dubbed_fa-ir_720p.mp4",
        size: 70 * 1024 * 1024,
        browser_download_url: "https://github.com/o/r/releases/download/review-200/dubbed_fa-ir_720p.mp4",
      },
    ],
  });

  await tick();
  const final = lastTg("sendMessage")?.body;
  check("final message sent", final?.text.includes("دوبله آماده شد"), final?.text?.slice(0, 60));
  const urls = (final?.reply_markup?.inline_keyboard || []).flat().map((b) => b.url);
  check("direct download button", urls.some((u) => u.includes("/releases/download/review-200/")));
  check("release button", urls.some((u) => u.endsWith("/releases/tag/review-200")));
  check("run record cleaned up", !kv.get("run:200"));
}

// ---------------------------------------------------------------------------
// 6. failure path
// ---------------------------------------------------------------------------
{
  kv.clear();
  const r = makeRun(456, { status: "completed", conclusion: "failure" });
  jobs.set(456, [
    { name: "Main runner: download + silence-aware chunking", status: "completed", conclusion: "failure" },
  ]);
  kv.set(
    "run:456",
    JSON.stringify({
      chat_id: 42,
      run_id: 456,
      head_sha: r.head_sha,
      url: "https://example.com/fail.mp4",
      quality: "720p",
      target_lang: "fa-ir",
      msg_id: 7,
      last_text: "",
    }),
  );
  kv.set("chat:42", JSON.stringify({ run_id: 456, url: "https://example.com/fail.mp4" }));

  await tick();
  const msg = lastTg("sendMessage")?.body;
  check("failure reported", msg?.text.includes("ناموفق"), msg?.text?.slice(0, 60));
  check("failed job named", msg?.text.includes("Main runner"), msg?.text);
  check("failed run cleaned up", !kv.get("run:456"));
}

// ---------------------------------------------------------------------------
// 6. without ALLOWED_CHAT_IDS the first chat claims the bot
// ---------------------------------------------------------------------------
{
  kv.clear();
  tgCalls.length = 0;
  env.ALLOWED_CHAT_IDS = "";
  await sendUpdate({ message: { message_id: 1, chat: { id: 7 }, text: "/start" } });
  check("first chat becomes the owner", kv.get("owner") === "7", kv.get("owner"));

  tgCalls.length = 0;
  await sendUpdate({ message: { message_id: 1, chat: { id: 8 }, text: "/start" } });
  const txt = lastMsg()?.body.text || "";
  check("a stranger is rejected", txt.includes("قفل است"), txt.slice(0, 60));
  env.ALLOWED_CHAT_IDS = "42";
}

console.log(failures ? `\n${failures} check(s) failed` : "\nsmoke OK");
process.exit(failures ? 1 : 0);
