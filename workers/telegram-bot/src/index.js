/**
 * Telegram bot for the Rask dubbing pipeline, running on Cloudflare Workers.
 *
 * Flow
 * ----
 *   user sends a video link  ->  POST /repos/{repo}/actions/workflows/dub.yml/dispatches
 *   cron (every minute)      ->  poll the run
 *       review studio open   ->  send the tunnel URL (commit status review-studio-<run>)
 *       run finished         ->  send the release + direct download link
 *
 * The runner does not need to reach the bot: everything is read back from the
 * GitHub API, so no public callback endpoint or extra secret is required.
 */

const TG_API = "https://api.telegram.org";
const GH_API = "https://api.github.com";

const QUALITIES = ["720p", "1080p", "source"];
const LANGS = [
  ["fa-ir", "فارسی"],
  ["en-us", "English"],
  ["ar-ae", "العربية"],
  ["tr-tr", "Türkçe"],
  ["de-de", "Deutsch"],
  ["fr-fr", "Français"],
  ["es-es", "Español"],
  ["ru-ru", "Русский"],
  ["pt-br", "Português (BR)"],
  ["pt-pt", "Português (PT)"],
];

const DEFAULT_CFG = {
  quality: "720p",
  target_lang: "fa-ir",
  source_lang: "en",
  fast: true,              // one chunk per account -> all chunks in parallel
  prompt: "",              // empty = built-in Persian prompt from the repo
  no_prompt: false,
  background: "auto",
};

/**
 * Tiny key/value store on a single Durable Object (SQLite-backed).
 *
 * KV would be the obvious choice, but a token that can deploy Workers does not
 * necessarily have "Workers KV Storage:Edit"; Durable Objects need only the
 * Workers permission, and the bot's state is a handful of keys anyway.
 */
export class StateDO {
  constructor(ctx) {
    this.sql = ctx.storage.sql;
    this.sql.exec("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)");
  }

  async fetch(req) {
    const { op, key, value, prefix = "", type } = await req.json();
    if (op === "get") {
      const rows = [...this.sql.exec("SELECT v FROM kv WHERE k = ?", key)];
      if (!rows.length) return Response.json(null);
      return Response.json(type === "json" ? JSON.parse(rows[0].v) : rows[0].v);
    }
    if (op === "put") {
      this.sql.exec(
        "INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
        key,
        value,
      );
      return Response.json(true);
    }
    if (op === "delete") {
      this.sql.exec("DELETE FROM kv WHERE k = ?", key);
      return Response.json(true);
    }
    if (op === "list") {
      const rows = [
        ...this.sql.exec(
          "SELECT k FROM kv WHERE substr(k, 1, length(?)) = ? ORDER BY k",
          prefix,
          prefix,
        ),
      ];
      return Response.json({ keys: rows.map((r) => ({ name: r.k })), list_complete: true });
    }
    return new Response("bad op", { status: 400 });
  }
}

function store(env) {
  // A Durable Object stub is an I/O object: it belongs to the request that
  // created it. Caching it across requests (in a module-level map) fails with
  // "Cannot perform I/O on behalf of a different request", so a fresh stub is
  // created for every call. `idFromName` + `get` are cheap.
  const stub = env.STATE.get(env.STATE.idFromName("global"));
  const call = async (body) => {
    const r = await stub.fetch("https://state/", { method: "POST", body: JSON.stringify(body) });
    if (!r.ok) throw new Error(`state ${body.op} -> ${r.status}`);
    return r.json();
  };
  return {
    get: (key, type) => call({ op: "get", key, type }),
    put: (key, value) => call({ op: "put", key, value }),
    delete: (key) => call({ op: "delete", key }),
    list: (opts = {}) => call({ op: "list", prefix: opts.prefix || "" }),
  };
}

const BTN = {
  link: "📤 ارسال لینک",
  status: "📊 وضعیت",
  settings: "⚙️ تنظیمات",
  cancel: "❌ لغو",
};

const MAIN_KEYBOARD = {
  keyboard: [
    [{ text: BTN.link }, { text: BTN.status }],
    [{ text: BTN.settings }, { text: BTN.cancel }],
  ],
  resize_keyboard: true,
  is_persistent: true,
  input_field_placeholder: "لینک ویدیو را بفرست…",
};

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return new Response("rask-dub bot is up\n", { headers: { "content-type": "text/plain; charset=utf-8" } });
    }

    if (request.method === "POST" && url.pathname === "/telegram") {
      const secret = request.headers.get("x-telegram-bot-api-secret-token") || "";
      if (!env.WEBHOOK_SECRET || secret !== env.WEBHOOK_SECRET) {
        return new Response("forbidden", { status: 403 });
      }
      let update;
      try {
        update = await request.json();
      } catch {
        return new Response("bad request", { status: 400 });
      }
      const origin = new URL(request.url).origin;
      ctx.waitUntil(onUpdate(update, env, origin).catch((e) => console.error("update failed", e)));
      return new Response("ok");
    }

    // One-time secrets handoff: the runner fetches these during prepare.
    // /cookies/<token> serves a cookies.txt, /vpn/<token> the awmvpn token.
    if (request.method === "GET" && /^\/(cookies|vpn)\//.test(url.pathname)) {
      const [, kind, token] = url.pathname.split("/");
      const key = kind === "vpn" ? `vpn:tok:${token}` : `cookies:tok:${token}`;
      const rec = /^[a-f0-9]{16,64}$/.test(token) ? await store(env).get(key, "json") : null;
      if (!rec) return new Response("not found", { status: 404 });
      return new Response(rec.text, {
        headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store" },
      });
    }

    return new Response("not found", { status: 404 });
  },

  async scheduled(_event, env, ctx) {
    ctx.waitUntil(pollAll(env).catch((e) => console.error("poll failed", e)));
  },
};

// ---------------------------------------------------------------------------
// Telegram helpers
// ---------------------------------------------------------------------------
async function tg(env, method, payload) {
  const r = await fetch(`${TG_API}/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  const j = await r.json().catch(() => ({}));
  if (!j.ok) console.log("telegram:", method, r.status, JSON.stringify(j).slice(0, 400));
  return j;
}

const esc = (s) =>
  String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

async function allowed(env, chatId) {
  chatId = String(chatId);
  const list = String(env.ALLOWED_CHAT_IDS || "")
    .split(/[,\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  if (list.length) return list.includes(chatId);

  // No allowlist configured: lock the bot to the first chat that talks to it,
  // so a bot with a public username is not open to strangers. Setting
  // ALLOWED_CHAT_IDS always wins and can transfer ownership.
  const owner = await store(env).get("owner");
  if (!owner) {
    await store(env).put("owner", chatId);
    console.log("claimed owner", chatId);
    return true;
  }
  return String(owner) === chatId;
}

// ---------------------------------------------------------------------------
// GitHub helpers
// ---------------------------------------------------------------------------
async function gh(env, path, init = {}) {
  const r = await fetch(`${GH_API}${path}`, {
    ...init,
    headers: {
      accept: "application/vnd.github+json",
      authorization: `Bearer ${env.GITHUB_TOKEN}`,
      "user-agent": "rask-dub-telegram-bot",
      "x-github-api-version": "2022-11-28",
      ...(init.body ? { "content-type": "application/json" } : {}),
      ...(init.headers || {}),
    },
  });
  if (!r.ok) {
    const body = await r.text().catch(() => "");
    throw new Error(`GitHub ${init.method || "GET"} ${path} -> ${r.status} ${body.slice(0, 300)}`);
  }
  return r.status === 204 ? null : r.json();
}

// ---------------------------------------------------------------------------
// Settings (KV, per chat)
// ---------------------------------------------------------------------------
async function getCfg(env, chatId) {
  const v = await store(env).get(`cfg:${chatId}`, "json");
  const cfg = { ...DEFAULT_CFG, ...(v || {}) };
  // "demucs" is the name the bot stored before the engine existed; it now
  // means "auto" (best installed engine, i.e. MDX-Net).
  if (cfg.background === "demucs") cfg.background = "auto";
  return cfg;
}

async function setCfg(env, chatId, cfg) {
  await store(env).put(`cfg:${chatId}`, JSON.stringify(cfg));
}

function langLabel(code) {
  const hit = LANGS.find(([c]) => c === code);
  return hit ? hit[1] : code;
}

// ---------------------------------------------------------------------------
// Update handling
// ---------------------------------------------------------------------------
async function onUpdate(update, env, origin) {
  try {
    return await handleUpdate(update, env, origin);
  } catch (e) {
    console.error("update failed", e);
    const chatId =
      update?.message?.chat?.id ??
      update?.callback_query?.message?.chat?.id ??
      update?.callback_query?.from?.id;
    if (chatId) {
      await tg(env, "sendMessage", {
        chat_id: String(chatId),
        text: `⚠️ <b>خطای داخلی ربات</b>\n<code>${esc(e.message)}</code>\nدوباره بفرست؛ اگر تکرار شد بگو.`,
        parse_mode: "HTML",
        disable_web_page_preview: true,
      });
    }
  }
}

async function handleUpdate(update, env, origin) {
  if (update.callback_query) return onCallback(update.callback_query, env, origin);
  const msg = update.message;
  if (!msg) return;

  const chatId = String(msg.chat.id);
  if (!(await allowed(env, chatId))) {
    await tg(env, "sendMessage", {
      chat_id: chatId,
      text: `⛔️ این ربات به یک چت دیگر قفل است.\nشناسه‌ی چت تو: <code>${esc(chatId)}</code>\nبرای انتقال، این عدد را در <code>ALLOWED_CHAT_IDS</code> بگذار.`,
      parse_mode: "HTML",
    });
    return;
  }

  // text, or the caption of a media message
  const text = String(msg.text || msg.caption || "").trim();
  console.log("update", chatId, JSON.stringify(text.slice(0, 140)));
  // a cookies.txt exported from the browser (Telegram documents are small here)
  if (msg.document && (await maybeCookieUpload(env, chatId, msg.document))) return;

  if (!text) {
    if (msg.video || msg.document || msg.audio || msg.voice || msg.video_note || msg.photo) {
      await tg(env, "sendMessage", {
        chat_id: chatId,
        text:
          "📎 فایل مستقیم را نمی‌توانم بگیرم (سقف Bot API برای دریافت فایل ۲۰MB است و ورک‌فلو هم به لینک نیاز دارد).\n" +
          "لینک ویدیو را بفرست (YouTube / Vimeo / لینک مستقیم <code>.mp4</code>).",
        parse_mode: "HTML",
        disable_web_page_preview: true,
      });
    }
    return;
  }

  if (text === BTN.status) return sendStatus(env, chatId);
  if (text === BTN.settings) return sendSettings(env, chatId, await getCfg(env, chatId));
  if (text === BTN.cancel) return cancelRun(env, chatId);
  if (text === BTN.link) {
    return tg(env, "sendMessage", {
      chat_id: chatId,
      text: "📤 لینک ویدیو را بفرست (YouTube / Vimeo / لینک مستقیم <code>.mp4</code>):",
      parse_mode: "HTML",
      disable_web_page_preview: true,
      reply_markup: { force_reply: true, input_field_placeholder: "https://…" },
    });
  }

  if (text.startsWith("/")) return onCommand(env, chatId, text);
  // a token pasted on its own is the VPN subscription
  if (VPN_TOKEN_RE.test(text.split(/\s+/)[0])) return saveVpnToken(env, chatId, text.split(/\s+/)[0]);

  const url = (text.match(/https?:\/\/\S+/) || [])[0];
  if (!url) {
    await tg(env, "sendMessage", {
      chat_id: chatId,
      text: "یک لینک ویدیو بفرست (YouTube / Vimeo / لینک مستقیم <code>.mp4</code>).\nبرای تنظیمات: /settings",
      parse_mode: "HTML",
      disable_web_page_preview: true,
    });
    return;
  }
  await startRun(env, chatId, url, origin);
}

async function onCommand(env, chatId, text) {
  const [cmd, ...rest] = text.split(/\s+/);
  const arg = rest.join(" ").trim();
  const cfg = await getCfg(env, chatId);

  switch (cmd) {
    case "/start":
      return tg(env, "sendMessage", {
        chat_id: chatId,
        text: welcomeText(cfg),
        parse_mode: "HTML",
        disable_web_page_preview: true,
        reply_markup: MAIN_KEYBOARD,
      });
    case "/settings":
      return sendSettings(env, chatId, cfg);
    case "/help":
      return tg(env, "sendMessage", {
        chat_id: chatId,
        text: helpText(),
        parse_mode: "HTML",
        disable_web_page_preview: true,
      });
    case "/prompt": {
      if (!arg) {
        return tg(env, "sendMessage", {
          chat_id: chatId,
          text:
            `📝 پرامپت فعلی: ${cfg.no_prompt ? "<i>خاموش</i>" : cfg.prompt ? `<code>${esc(cfg.prompt)}</code>` : "<i>پیش‌فرض فارسی</i>"}\n\n` +
            "برای تغییر:\n<code>/prompt لحن صمیمی، اسمها را ترجمه نکن</code>\n" +
            "برای برگشت به پیش‌فرض: <code>/prompt default</code>\n" +
            "برای ارسال نکردن هیچ پرامپتی: <code>/prompt off</code>",
          parse_mode: "HTML",
        });
      }
      if (arg === "default") {
        cfg.prompt = "";
        cfg.no_prompt = false;
      } else if (arg === "off" || arg === "none") {
        cfg.prompt = "";
        cfg.no_prompt = true;
      } else {
        cfg.prompt = arg.slice(0, 900);
        cfg.no_prompt = false;
      }
      await setCfg(env, chatId, cfg);
      return tg(env, "sendMessage", {
        chat_id: chatId,
        text: "✅ پرامپت ذخیره شد. روی ران بعدی اعمال می‌شود.",
        reply_markup: menu(cfg),
      });
    }
    case "/quality": {
      if (!QUALITIES.includes(arg)) {
        return tg(env, "sendMessage", {
          chat_id: chatId,
          text: `کیفیت را از این‌ها انتخاب کن: <code>${QUALITIES.join("</code>، <code>")}</code>`,
          parse_mode: "HTML",
        });
      }
      cfg.quality = arg;
      await setCfg(env, chatId, cfg);
      return sendSettings(env, chatId, cfg, `✅ کیفیت: ${arg}`);
    }
    case "/lang": {
      if (!LANGS.some(([c]) => c === arg)) {
        return tg(env, "sendMessage", {
          chat_id: chatId,
          text: `زبان مقصد را از این‌ها انتخاب کن: <code>${LANGS.map(([c]) => c).join("</code>، <code>")}</code>`,
          parse_mode: "HTML",
        });
      }
      cfg.target_lang = arg;
      await setCfg(env, chatId, cfg);
      return sendSettings(env, chatId, cfg, `✅ زبان مقصد: ${langLabel(arg)}`);
    }
    case "/fast": {
      cfg.fast = arg !== "off" && arg !== "false" && arg !== "0";
      await setCfg(env, chatId, cfg);
      return sendSettings(env, chatId, cfg, cfg.fast ? "⚡️ حالت سریع روشن شد" : "🐢 حالت سریع خاموش شد");
    }
    case "/vpn": {
      if (["off", "خاموش", "none"].includes((arg || "").toLowerCase())) {
        await store(env).delete("vpn:token");
        return tg(env, "sendMessage", {
          chat_id: chatId,
          text: env.AWMVPN_TOKEN
            ? "🛡 توکن شخصی حذف شد؛ از توکن پیش‌فرض سرور استفاده می‌شود."
            : "🛡 توکن VPN حذف شد؛ دانلود از IP خود رانر انجام می‌شود.",
        });
      }
      if (arg) return saveVpnToken(env, chatId, arg.trim());
      const token = (await store(env).get("vpn:token")) || env.AWMVPN_TOKEN || "";
      if (!token) {
        return tg(env, "sendMessage", {
          chat_id: chatId,
          text: [
            "🛡 توکن VPN ذخیره نشده.",
            "",
            "توکن را از @awmvpn_bot بگیر (دستور /token) و همین‌جا بفرست:",
            "<code>/vpn awm_...</code>",
            "",
            "فقط هنگام دانلود ویدیو از تونل استفاده می‌شود.",
          ].join("\n"),
          parse_mode: "HTML",
        });
      }
      const info = await vpnInfo(env, token);
      const source = (await store(env).get("vpn:token")) ? "توکن شخصی" : "توکن پیش‌فرض سرور";
      return tg(env, "sendMessage", {
        chat_id: chatId,
        text: [
          "🛡 <b>تونل VPN فعال است</b>",
          `منبع: ${esc(source)}`,
          info?.valid ? `اعتبار تا: <b>${esc(info.expires_at || "?")}</b>` : "اعتبار: نامشخص (سرور جواب نداد)",
          "",
          "برای حذف: <code>/vpn off</code>",
        ].join("\n"),
        parse_mode: "HTML",
      });
    }
    case "/cookies": {
      const raw = await store(env).get("cookies:main");
      if (!raw) {
        return tg(env, "sendMessage", {
          chat_id: chatId,
          text: [
            "🍪 کوکی یوتیوب ذخیره نشده.",
            "",
            "یک <code>cookies.txt</code> از مرورگر export کن (افزونه‌ی «Get cookies.txt LOCALLY») و همین‌جا به‌صورت فایل بفرست.",
          ].join("\n"),
          parse_mode: "HTML",
        });
      }
      const at = Number(await store(env).get("cookies:main:at")) || 0;
      const p = parseCookies(raw);
      return tg(env, "sendMessage", {
        chat_id: chatId,
        text: [
          "🍪 <b>کوکی یوتیوب ذخیره شده</b>",
          `${p.yt} کوکی youtube.com · ${p.rows} خط`,
          `ذخیره‌شده: ${ageText(at)}`,
          "",
          "برای تازه‌کردن، یک cookies.txt جدید بفرست.",
        ].join("\n"),
        parse_mode: "HTML",
      });
    }
    case "/id":
      return tg(env, "sendMessage", {
        chat_id: chatId,
        text: `🆔 شناسه‌ی چت تو: <code>${esc(chatId)}</code>\nاین را در <code>ALLOWED_CHAT_IDS</code> بگذار تا ربات خصوصی شود.`,
        parse_mode: "HTML",
      });
    case "/status":
      return sendStatus(env, chatId);
    case "/cancel":
      return cancelRun(env, chatId);
    default:
      return tg(env, "sendMessage", {
        chat_id: chatId,
        text: "دستور ناشناخته. /help",
      });
  }
}

const randomToken = () => crypto.randomUUID().replace(/-/g, "");

/** Netscape cookies.txt: tab separated, comments start with #. */
function parseCookies(raw) {
  const rows = String(raw || "")
    .split(/\r?\n/)
    .filter((l) => l && !l.startsWith("#") && l.split("\t").length >= 6);
  const yt = rows.filter((l) => /youtube\.com/.test(l));
  return { ok: rows.length > 0 && yt.length > 0, rows: rows.length, yt: yt.length };
}

function ageText(ms) {
  const mins = Math.max(0, Math.round((Date.now() - ms) / 60000));
  if (mins < 60) return `${mins} دقیقه پیش`;
  const hours = Math.round(mins / 60);
  if (hours < 48) return `${hours} ساعت پیش`;
  return `${Math.round(hours / 24)} روز پیش`;
}

async function maybeCookieUpload(env, chatId, doc) {
  const name = String(doc.file_name || "").toLowerCase();
  const mime = String(doc.mime_type || "");
  const textish = name.endsWith(".txt") || name.endsWith(".json") || mime.startsWith("text/");
  if (!textish) return false;

  if ((doc.file_size || 0) > 2_000_000) {
    await tg(env, "sendMessage", {
      chat_id: chatId,
      text: "🍪 فایل کوکی باید کوچک باشد (cookies.txt معمولاً چند کیلوبایت است).",
    });
    return true;
  }

  const got = await tg(env, "getFile", { file_id: doc.file_id });
  if (!got.ok || !got.result?.file_path) {
    await tg(env, "sendMessage", {
      chat_id: chatId,
      text: "نتوانستم فایل را از تلگرام بگیرم. دوباره بفرست.",
    });
    return true;
  }

  const res = await fetch(`${TG_API}/file/bot${env.TELEGRAM_BOT_TOKEN}/${got.result.file_path}`);
  const raw = await res.text();
  const parsed = parseCookies(raw);
  if (!parsed.ok) {
    await tg(env, "sendMessage", {
      chat_id: chatId,
      text: [
        "این فایل، کوکی یوتیوب نبود.",
        "",
        "باید یک <code>cookies.txt</code> با فرمت Netscape باشد (خروجی افزونه‌ی «Get cookies.txt LOCALLY»).",
        "کوکی <code>youtube.com</code> لازم است؛ فایل فعلی کوکی یوتیوب نداشت.",
      ].join("\n"),
      parse_mode: "HTML",
    });
    return true;
  }

  await store(env).put("cookies:main", raw);
  await store(env).put("cookies:main:at", String(Date.now()));
  await tg(env, "sendMessage", {
    chat_id: chatId,
    text: [
      "✅ <b>کوکی یوتیوب ذخیره شد</b>",
      "",
      `${parsed.yt} کوکی برای <code>youtube.com</code> (از ${parsed.rows} خط).`,
      "از این به بعد هر ران، همین کوکی را تازه به رانر می‌دهد.",
      "",
      "⚠️ اگر در مرورگر همان اکانت را باز کنی، یوتیوب کوکی را می‌چرخاند و این فایل باطل می‌شود. اگر ران با خطای «Sign in to confirm you’re not a bot» خورد، یک cookies.txt تازه بفرست.",
    ].join("\n"),
    parse_mode: "HTML",
  });
  return true;
}

const VPN_TOKEN_RE = /^awm_[0-9a-f]{16,}$/i;

async function vpnInfo(env, token) {
  try {
    const r = await fetch("https://www.aiwithmase.ir/wp-json/awmvpn/v1/client/check", {
      method: "POST",
      headers: {
        "content-type": "application/json",
        accept: "application/json",
        "user-agent": "awmvpn-client/1.0",
      },
      body: JSON.stringify({ token }),
    });
    if (!r.ok) return null;
    return await r.json();
  } catch (e) {
    console.error("vpn check failed", e.message);
    return null;
  }
}

async function saveVpnToken(env, chatId, token) {
  if (!VPN_TOKEN_RE.test(token)) {
    return tg(env, "sendMessage", {
      chat_id: chatId,
      text: "این توکن VPN به‌نظر درست نیست؛ باید با <code>awm_</code> شروع شود.",
      parse_mode: "HTML",
    });
  }
  const info = await vpnInfo(env, token);
  if (info && info.valid === false) {
    return tg(env, "sendMessage", {
      chat_id: chatId,
      text: `❌ این توکن کار نمی‌کند (<code>${esc(info.reason || "نامشخص")}</code>). یک توکن تازه از @awmvpn_bot بگیر.`,
      parse_mode: "HTML",
    });
  }
  await store(env).put("vpn:token", token);
  await store(env).put("vpn:checked_at", String(Date.now()));
  return tg(env, "sendMessage", {
    chat_id: chatId,
    text: [
      "🛡 <b>توکن VPN ذخیره شد</b>",
      info?.expires_at ? `اعتبار تا: <b>${esc(info.expires_at)}</b>` : "",
      "",
      "از این به بعد فقط هنگام دانلود ویدیو از این تونل استفاده می‌شود؛ بقیه‌ی مراحل (دوبله، استودیو، مرج) بدون VPN.",
    ]
      .filter(Boolean)
      .join("\n"),
    parse_mode: "HTML",
  });
}

function welcomeText(cfg) {
  return [
    "👋 <b>ربات دوبله‌ی Rask</b>",
    "",
    "لینک ویدیو را بفرست تا دوبله شروع شود.",
    "بعد از هر مرحله گزارش می‌دهم: دانلود/برش، دوبله‌ی هر اکانت، استودیوی بازبینی و لینک دانلود.",
    "",
    `⚙️ تنظیم فعلی: <b>${esc(cfg.quality)}</b> · <b>${esc(langLabel(cfg.target_lang))}</b> · ${
      cfg.fast ? "⚡️ حالت سریع" : "🐢 حالت معمولی"
    } · پرامپت <b>${cfg.no_prompt ? "خاموش" : cfg.prompt ? "سفارشی" : "پیش‌فرض"}</b>`,
    "",
    "دکمه‌های پایین: 📤 ارسال لینک · 📊 وضعیت · ⚙️ تنظیمات · ❌ لغو",
    "",
    "🔒 این ربات روی همین چت قفل شد.",
  ].join("\n");
}

function helpText() {
  return [
    "<b>ربات دوبله‌ی Rask</b>",
    "",
    "کافی است یک لینک ویدیو بفرستی تا ران گیت‌هاب شروع شود.",
    "بعد از هر مرحله گزارش می‌فرستم؛ دکمه‌های پایین هم همیشه در دسترس‌اند.",
    "بعد از دوبله، لینک استودیوی بازبینی و در پایان لینک دانلود را می‌فرستم.",
    "",
    "<b>دستورها</b>",
    "/settings — تنظیمات (کیفیت، زبان، حالت سریع)",
    "/prompt &lt;متن&gt; — پرامپت سفارشی (یا <code>default</code> / <code>off</code>)",
    "/quality 720p|1080p|source",
    "/lang fa-ir|en-us|...",
    "/fast on|off — ۸ یا ۳ رانر هم‌زمان (هر اکانت تا ۲ دقیقه)",
    "/vpn — توکن awmvpn، فقط هنگام دانلود — /vpn awm_... یا /vpn off",
    "/cookies — وضعیت کوکی یوتیوب (فایل cookies.txt را بفرست)",
    "/id — شناسه‌ی چت (برای محدود کردن ربات)",
    "/status — وضعیت ران جاری",
    "/cancel — لغو ران جاری",
    "",
    "⚠️ محدودیت‌ها: ویدیوهای یوتیوب روی رانر به کوکی معتبر نیاز دارند؛ لینک مستقیم <code>.mp4</code> همیشه کار می‌کند.",
  ].join("\n");
}

// ---------------------------------------------------------------------------
// Settings UI
// ---------------------------------------------------------------------------
function menu(cfg) {
  const qrow = QUALITIES.map((q) => ({
    text: (cfg.quality === q ? "✅ " : "") + q,
    callback_data: `q:${q}`,
  }));
  return {
    inline_keyboard: [
      qrow,
      [{ text: cfg.fast ? "⚡️ حالت سریع: روشن" : "🐢 حالت سریع: خاموش", callback_data: "fast" }],
      [{ text: `🌐 زبان مقصد: ${langLabel(cfg.target_lang)}`, callback_data: "langs" }],
      [
        {
          text: cfg.no_prompt
            ? "📝 پرامپت: خاموش"
            : cfg.prompt
              ? "📝 پرامپت: سفارشی"
              : "📝 پرامپت: پیش‌فرض",
          callback_data: "prompt_help",
        },
      ],
      [
        { text: "📊 وضعیت", callback_data: "status" },
        { text: "🔁 اجرای مجدد", callback_data: "rerun" },
      ],
    ],
  };
}

const BG_LABEL = {
  auto: "خودکار (MDX-Net)",
  mdx: "MDX-Net",
  dbs: "DBS-TIGER (دقیق‌تر، کندتر)",
  roformer: "BS-RoFormer",
  source: "صدای اصلی (بدون جداسازی)",
  none: "بدون پس‌زمینه",
};

function settingsText(cfg) {
  return [
    "<b>⚙️ تنظیمات دوبله</b>",
    "",
    `کیفیت: <b>${esc(cfg.quality)}</b>`,
    `زبان مقصد: <b>${esc(langLabel(cfg.target_lang))}</b> (${esc(cfg.target_lang)}) · مبدأ: <b>${esc(cfg.source_lang)}</b>`,
    `هم‌زمانی: <b>${cfg.fast ? "⚡️ ۸ رانر" : "🐢 ۳ رانر"}</b> · هر اکانت: <b>تا ۲ دقیقه (۲–۳ تکه)</b>`,
    `پرامپت: <b>${cfg.no_prompt ? "خاموش" : cfg.prompt ? "سفارشی" : "پیش‌فرض فارسی"}</b>`,
    `پس‌زمینه: <b>${esc(BG_LABEL[cfg.background] || cfg.background)}</b> · بازبینی: <b>روشن</b>`,
    "",
    "لینک ویدیو را بفرست تا شروع شود.",
  ].join("\n");
}

async function sendSettings(env, chatId, cfg, note = "") {
  const text = (note ? `${note}\n\n` : "") + settingsText(cfg);
  return tg(env, "sendMessage", {
    chat_id: chatId,
    text,
    parse_mode: "HTML",
    reply_markup: menu(cfg),
    disable_web_page_preview: true,
  });
}

async function onCallback(cq, env, origin) {
  const chatId = String(cq.message?.chat?.id ?? cq.from?.id);
  if (!(await allowed(env, chatId))) {
    await tg(env, "answerCallbackQuery", { callback_query_id: cq.id, text: "⛔️ دسترسی نداری" });
    return;
  }
  const data = cq.data || "";
  const cfg = await getCfg(env, chatId);
  const msgId = cq.message?.message_id;
  let note = "";

  if (data.startsWith("q:")) {
    cfg.quality = data.slice(2);
    await setCfg(env, chatId, cfg);
    note = `✅ کیفیت: ${cfg.quality}`;
  } else if (data === "fast") {
    cfg.fast = !cfg.fast;
    await setCfg(env, chatId, cfg);
    note = cfg.fast ? "⚡️ حالت سریع روشن شد" : "🐢 حالت سریع خاموش شد";
  } else if (data === "langs") {
    await tg(env, "answerCallbackQuery", { callback_query_id: cq.id });
    const rows = [];
    for (let i = 0; i < LANGS.length; i += 3) {
      rows.push(
        LANGS.slice(i, i + 3).map(([c, label]) => ({
          text: (cfg.target_lang === c ? "✅ " : "") + label,
          callback_data: `lang:${c}`,
        })),
      );
    }
    rows.push([{ text: "↩️ برگشت", callback_data: "settings" }]);
    return tg(env, "editMessageText", {
      chat_id: chatId,
      message_id: msgId,
      text: "<b>🌐 زبان مقصد</b>\nیکی را انتخاب کن:",
      parse_mode: "HTML",
      reply_markup: { inline_keyboard: rows },
    });
  } else if (data.startsWith("lang:")) {
    cfg.target_lang = data.slice(5);
    await setCfg(env, chatId, cfg);
    note = `✅ زبان مقصد: ${langLabel(cfg.target_lang)}`;
  } else if (data === "prompt_help") {
    await tg(env, "answerCallbackQuery", {
      callback_query_id: cq.id,
      text: "برای پرامپت سفارشی: /prompt متن دلخواه",
      show_alert: true,
    });
    return;
  } else if (data === "settings") {
    await tg(env, "answerCallbackQuery", { callback_query_id: cq.id });
    return tg(env, "editMessageText", {
      chat_id: chatId,
      message_id: msgId,
      text: settingsText(cfg),
      parse_mode: "HTML",
      reply_markup: menu(cfg),
    });
  } else if (data === "cancel") {
    await tg(env, "answerCallbackQuery", { callback_query_id: cq.id });
    return cancelRun(env, chatId);
  } else if (data === "status") {
    await tg(env, "answerCallbackQuery", { callback_query_id: cq.id });
    return sendStatus(env, chatId);
  } else if (data === "rerun") {
    await tg(env, "answerCallbackQuery", { callback_query_id: cq.id });
    const last = await store(env).get(`chat:${chatId}`, "json");
    if (!last?.url) {
      return tg(env, "sendMessage", { chat_id: chatId, text: "لینکی برای اجرای مجدد ذخیره نشده؛ یک لینک بفرست." });
    }
    return startRun(env, chatId, last.url, origin);
  } else {
    await tg(env, "answerCallbackQuery", { callback_query_id: cq.id });
    return;
  }

  await tg(env, "answerCallbackQuery", { callback_query_id: cq.id, text: note });
  return tg(env, "editMessageText", {
    chat_id: chatId,
    message_id: msgId,
    text: settingsText(cfg),
    parse_mode: "HTML",
    reply_markup: menu(cfg),
  });
}

// ---------------------------------------------------------------------------
// Dispatch a run
// ---------------------------------------------------------------------------
async function startRun(env, chatId, videoUrl, origin) {
  const cfg = await getCfg(env, chatId);

  // Hand the runner a one-time link to the stored cookies.txt. They never go
  // into an input (public logs) and the token is deleted when the run ends.
  const cookieText = await store(env).get("cookies:main");
  const cookieAt = Number(await store(env).get("cookies:main:at")) || 0;
  let cookiesUrl = "";
  let cookiesToken = "";
  if (cookieText && origin) {
    cookiesToken = randomToken();
    await store(env).put(
      `cookies:tok:${cookiesToken}`,
      JSON.stringify({ at: Date.now(), text: cookieText }),
    );
    cookiesUrl = `${origin}/cookies/${cookiesToken}`;
  }

  // Same handoff for the VPN: only the download uses it, and the token is
  // deleted with the run.
  // A token sent with /vpn wins; otherwise fall back to the worker secret so
  // a run dispatched from GitHub or by a fresh chat still gets the tunnel.
  const vpnToken = (await store(env).get("vpn:token")) || env.AWMVPN_TOKEN || "";
  let vpnUrl = "";
  let vpnRunToken = "";
  if (vpnToken && origin) {
    vpnRunToken = randomToken();
    await store(env).put(
      `vpn:tok:${vpnRunToken}`,
      JSON.stringify({ at: Date.now(), text: vpnToken }),
    );
    vpnUrl = `${origin}/vpn/${vpnRunToken}`;
  }

  const inputs = {
    video_url: videoUrl,
    target_lang: cfg.target_lang,
    source_lang: cfg.source_lang || "en",
    quality: cfg.quality,
    parallel: "true",
    max_parallel: cfg.fast ? "8" : "3",
    auto_signup: "true",
    tag: "",
    stop_after_prepare: "false",
    review: "true",
    review_timeout: "180",
    max_chunk_seconds: "57.5",
    // Use each free account for as much as it allows: up to 2 minutes of
    // audio in 2-3 chunks (the tier cap is 180s; 120 leaves a margin).
    chunks_per_account: "3",
    chunk_budget: "120",
    prompt: cfg.prompt || "",
    no_prompt: cfg.no_prompt ? "true" : "false",
    background: cfg.background || "auto",
    cookies_url: cookiesUrl,
    vpn_token_url: vpnUrl,
  };

  // Always answer first: the dispatch + run lookup can take a few seconds and
  // silence is what makes the bot look broken.
  const ack = await tg(env, "sendMessage", {
    chat_id: chatId,
    text: [
      "⏳ <b>در حال ثبت ران…</b>",
      cookieText
        ? `🍪 کوکی یوتیوب پیوست شد (${ageText(cookieAt)}).`
        : "<i>بدون کوکی یوتیوب.</i>",
      vpnToken
        ? "🛡 تونل VPN فقط برای دانلود روشن می‌شود."
        : "<i>بدون VPN؛ دانلود از IP رانر.</i>",
    ].join("\n"),
    parse_mode: "HTML",
    disable_web_page_preview: true,
  });
  let msgId = ack.ok ? ack.result.message_id : null;

  const dispatchedAt = Date.now();
  try {
    await gh(env, `/repos/${env.GITHUB_REPO}/actions/workflows/${env.WORKFLOW}/dispatches`, {
      method: "POST",
      body: JSON.stringify({ ref: env.GITHUB_REF || "main", inputs }),
    });
  } catch (e) {
    console.error("dispatch failed", e);
    await editOrSend(
      env,
      chatId,
      msgId,
      `❌ <b>ارسال به گیت‌هاب ناموفق بود</b>\n<code>${esc(e.message)}</code>`,
      { inline_keyboard: [[{ text: "🔁 تلاش دوباره", callback_data: "rerun" }]] },
    );
    return;
  }

  const run = await findNewRun(env, dispatchedAt);
  if (!run) {
    await editOrSend(
      env,
      chatId,
      msgId,
      "⚠️ ران ثبت شد ولی شناسه‌اش پیدا نشد.\n" +
        `لیست اجراها: https://github.com/${env.GITHUB_REPO}/actions`,
      null,
    );
    return;
  }

  const rec = {
    chat_id: chatId,
    run_id: run.id,
    head_sha: run.head_sha,
    url: videoUrl,
    quality: cfg.quality,
    target_lang: cfg.target_lang,
    fast: cfg.fast,
    msg_id: null,
    last_text: "",
    review_sent: false,
    reported: {},
    cookies_token: cookiesToken,
    vpn_token: vpnRunToken,
    created_at: Date.now(),
  };

  let text;
  try {
    text = await reportText(env, rec, run, null);
  } catch (e) {
    console.error("initial report failed", e.message);
    text = [
      "🚀 <b>ران دوبله ثبت شد</b>",
      "",
      `کیفیت: <b>${esc(rec.quality)}</b> · زبان: <b>${esc(langLabel(rec.target_lang))}</b>`,
      "",
      `<a href="${esc(run.html_url)}">مشاهده در گیت‌هاب</a>`,
    ].join("\n");
  }

  const keyboard = {
    inline_keyboard: [
      [{ text: "📄 صفحه‌ی اجرا", url: run.html_url }],
      [
        { text: BTN.status, callback_data: "status" },
        { text: BTN.cancel, callback_data: "cancel" },
      ],
    ],
  };
  msgId = await editOrSend(env, chatId, msgId, text, keyboard);
  rec.msg_id = msgId;
  rec.last_text = text;

  await store(env).put(`run:${run.id}`, JSON.stringify(rec));
  await store(env).put(`chat:${chatId}`, JSON.stringify({ run_id: run.id, url: videoUrl }));
}

async function editOrSend(env, chatId, msgId, text, keyboard) {
  if (msgId) {
    const r = await tg(env, "editMessageText", {
      chat_id: chatId,
      message_id: msgId,
      text,
      parse_mode: "HTML",
      disable_web_page_preview: true,
      reply_markup: keyboard || undefined,
    });
    if (r.ok) return msgId;
  }
  const r = await tg(env, "sendMessage", {
    chat_id: chatId,
    text,
    parse_mode: "HTML",
    disable_web_page_preview: true,
    reply_markup: keyboard || undefined,
  });
  return r.ok ? r.result.message_id : null;
}

async function findNewRun(env, sinceMs) {
  for (let i = 0; i < 12; i++) {
    const list = await gh(
      env,
      `/repos/${env.GITHUB_REPO}/actions/workflows/${env.WORKFLOW}/runs?per_page=10`,
    );
    for (const r of list.workflow_runs || []) {
      if (new Date(r.created_at).getTime() < sinceMs - 15000) continue;
      // another chat may have dispatched at the same moment: never steal a
      // run that is already tracked by the bot
      // another chat may have dispatched at the same moment: never adopt a run
      // that is already tracked by the bot
      if (await store(env).get(`run:${r.id}`)) continue;
      return r;
    }
    await sleep(2000);
  }
  return null;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------------------------------------------------------------------------
// Polling
// ---------------------------------------------------------------------------
async function pollAll(env) {
  // a dispatch that never produced a run leaves its one-time token behind
  try {
    for (const prefix of ["cookies:tok:", "vpn:tok:"]) {
      const toks = await store(env).list({ prefix });
      for (const k of toks.keys) {
        const v = await store(env).get(k.name, "json");
        if (!v || Date.now() - (v.at || 0) > 6 * 3600 * 1000) await store(env).delete(k.name);
      }
    }
  } catch (e) {
    console.error("token sweep failed", e.message);
  }

  let cursor;
  do {
    const page = await store(env).list({ prefix: "run:", cursor });
    for (const k of page.keys) {
      try {
        await pollOne(env, k.name);
      } catch (e) {
        console.error("poll", k.name, e.message);
      }
    }
    cursor = page.list_complete ? null : page.cursor;
  } while (cursor);
}

async function pollOne(env, key) {
  const rec = await store(env).get(key, "json");
  if (!rec || rec.final_sent) return;

  const run = await gh(env, `/repos/${env.GITHUB_REPO}/actions/runs/${rec.run_id}`);
  const jobs = await fetchJobs(env, rec.run_id);

  if (run.status !== "completed") {
    const text = await reportText(env, rec, run, jobs);
    if (text !== rec.last_text) {
      rec.last_text = text;
      await store(env).put(key, JSON.stringify(rec));
      if (rec.msg_id) {
        await tg(env, "editMessageText", {
          chat_id: rec.chat_id,
          message_id: rec.msg_id,
          text,
          parse_mode: "HTML",
          disable_web_page_preview: true,
          reply_markup: {
            inline_keyboard: [[{ text: "📄 صفحه‌ی اجرا", url: run.html_url }]],
          },
        });
      }
    }
    await maybeMilestones(env, rec, run, jobs);
    await maybeSendReview(env, rec, run);
    return;
  }

  // completed
  await maybeSendReview(env, rec, run);

  const release = await findRelease(env, rec.run_id);
  if (!release && run.conclusion === "success") {
    // merge.json is written after the upload, but give the API a moment.
    const waited = Date.now() - (rec.completed_seen || 0);
    if (!rec.completed_seen) {
      rec.completed_seen = Date.now();
      await store(env).put(key, JSON.stringify(rec));
      return;
    }
    if (waited < 5 * 60 * 1000) return;
  }

  const ok = run.conclusion === "success";
  const assets = ((release && release.assets) || []).filter((a) => /^dubbed_/.test(a.name));
  const dl = assets.length ? assets[0].browser_download_url : null;

  const rows = [];
  if (dl) rows.push([{ text: "⬇️ دانلود ویدیو", url: dl }]);
  if (release) rows.push([{ text: "📦 صفحه‌ی Release", url: release.html_url }]);
  rows.push([{ text: "📄 جزئیات اجرا", url: run.html_url }]);

  let text;
  if (ok) {
    const size = assets.length ? `${Math.round(assets[0].size / 1048576)}MB` : "";
    text = [
      "🎬 <b>دوبله آماده شد</b>",
      "",
      `کیفیت: <b>${esc(rec.quality)}</b> · زبان: <b>${esc(langLabel(rec.target_lang))}</b>`,
      release ? `ریلیز: <code>${esc(release.tag_name)}</code>${size ? ` · ${size}` : ""}` : "فایل نهایی در آرتیفکت‌های اجرا است.",
      "",
      "برای دانلود روی دکمه بزن.",
    ].join("\n");
  } else {
    const failed = jobs ? failedJobs(jobs.jobs) : [];
    const hint = await diagnoseFailure(env, jobs);
    text = [
      "❌ <b>اجرا ناموفق بود</b>",
      "",
      `نتیجه: <code>${esc(run.conclusion)}</code>`,
      failed.length ? `جاب‌های ناموفق: ${failed.map((n) => `<code>${esc(n)}</code>`).join("، ")}` : "",
      hint ? `\n💡 ${hint}` : "",
      "",
      "لاگ را در صفحه‌ی اجرا ببین.",
    ]
      .filter(Boolean)
      .join("\n");
  }

  const sent = await tg(env, "sendMessage", {
    chat_id: rec.chat_id,
    text,
    parse_mode: "HTML",
    disable_web_page_preview: true,
    reply_markup: { inline_keyboard: rows },
  });

  if (!sent.ok && isFatalTg(sent)) {
    // e.g. "chat not found" or "bot was blocked": retrying every minute cannot
    // work, so drop the record instead of polling it until the end of time.
    console.error("final send is fatal, dropping", key, sent.description);
    await store(env).delete(key);
    if (rec.cookies_token) await store(env).delete(`cookies:tok:${rec.cookies_token}`);
    if (rec.vpn_token) await store(env).delete(`vpn:tok:${rec.vpn_token}`);
    return;
  }

  if (sent.ok) {
    rec.final_sent = true;
    if (rec.msg_id) {
      await tg(env, "editMessageText", {
        chat_id: rec.chat_id,
        message_id: rec.msg_id,
        text: ok ? "✅ دوبله تمام شد — جزئیات و لینک دانلود در پیام بعدی." : "❌ اجرا ناموفق شد — جزئیات در پیام بعدی.",
      });
    }
    await store(env).delete(key);
    if (rec.cookies_token) await store(env).delete(`cookies:tok:${rec.cookies_token}`);
    if (rec.vpn_token) await store(env).delete(`vpn:tok:${rec.vpn_token}`);
    const chat = await store(env).get(`chat:${rec.chat_id}`, "json");
    if (chat && String(chat.run_id) === String(rec.run_id)) {
      await store(env).put(
        `chat:${rec.chat_id}`,
        JSON.stringify({ ...chat, finished_at: Date.now(), conclusion: run.conclusion }),
      );
    }
  }
}

async function fetchJobs(env, runId) {
  // GitHub pages jobs 30 at a time by default; a long video has one job per
  // ~minute of audio, so 52 groups fit in one page only when we ask for 100.
  const all = [];
  try {
    for (let page = 1; page <= 10; page++) {
      const res = await gh(
        env,
        `/repos/${env.GITHUB_REPO}/actions/runs/${runId}/jobs?per_page=100&page=${page}`,
      );
      const batch = res.jobs || [];
      all.push(...batch);
      if (batch.length < 100) break;
    }
    return { jobs: all };
  } catch (e) {
    // GitHub answers 404 on /jobs for a few seconds after the dispatch
    if (!String(e.message).includes("-> 404")) throw e;
    return { jobs: all };
  }
}

const FATAL_TG = [
  "chat not found",
  "bot was blocked",
  "user is deactivated",
  "chat was deleted",
  "bot can't initiate conversation",
];

function isFatalTg(res) {
  const d = String(res?.description || "").toLowerCase();
  return res?.error_code === 403 || FATAL_TG.some((t) => d.includes(t));
}

const FAIL_HINTS = [
  [
    /sign in to confirm you.?re not a bot|cookies are no longer valid|failed to decrypt with dpapi/i,
    "یوتیوب رانر را به‌عنوان ربات شناخت. اگر توکن VPN را نداده‌ای، از @awmvpn_bot بگیر و با <code>/vpn awm_...</code> بفرست تا دانلود از تونل رد شود. وگرنه یک <code>cookies.txt</code> تازه export کن و به‌صورت فایل بفرست. (کوکی را در مرورگری که لاگین مانده نگه ندار.)",
  ],
  [
    /private video|video unavailable|removed by the uploader|has been removed/i,
    "ویدیو خصوصی/حذف شده یا در دسترس نیست؛ لینک دیگری بده.",
  ],
  [
    /not available in your country|geo.?restricted|blocked it in your country/i,
    "ویدیو برای محدوده‌ی رانر محدود شده (geo-block)؛ لینک مستقیم یا فایل بده.",
  ],
  [
    /http error 40[34]|forbidden|not found/i,
    "لینک مستقیم 403/404 داد؛ لینک منقضی شده یا دسترسی لازم دارد.",
  ],
  [/no space left on device/i, "فضای دیسک رانر تمام شد؛ ویدیوی کوتاه‌تر یا کیفیت پایین‌تر بده."],
];

async function jobLogTail(env, jobId) {
  const r = await fetch(`${GH_API}/repos/${env.GITHUB_REPO}/actions/jobs/${jobId}/logs`, {
    headers: {
      authorization: `Bearer ${env.GITHUB_TOKEN}`,
      accept: "application/vnd.github+json",
      "user-agent": "rask-dub-telegram-bot",
    },
    redirect: "follow",
  });
  if (!r.ok) return "";
  const body = await r.text();
  return body.slice(-40000);
}

async function diagnoseFailure(env, jobs) {
  const list = (jobs?.jobs || []).filter(
    (j) => j.conclusion && !["success", "skipped", "neutral"].includes(j.conclusion),
  );
  // the download step is where 90% of failures happen, so check it first
  const target =
    list.find((j) => /download|prepare/i.test(j.name)) ||
    list.find((j) => /review|merge/i.test(j.name)) ||
    list[0];
  if (!target) return "";
  let log = "";
  try {
    log = await jobLogTail(env, target.id);
  } catch (e) {
    console.error("log fetch failed", e.message);
    return "";
  }
  for (const [re, hint] of FAIL_HINTS) if (re.test(log)) return hint;
  return "";
}

function failedJobs(jobs) {
  return (jobs || [])
    .filter((j) => j.conclusion && !["success", "skipped", "neutral"].includes(j.conclusion))
    .map((j) => j.name);
}

async function maybeSendReview(env, rec, run) {
  if (rec.review_sent) return;
  const status = await findStatus(env, run.head_sha, `review-studio-${rec.run_id}`);
  if (!status || status.state !== "pending" || !status.target_url) return;

  rec.review_sent = true;
  rec.review_url = status.target_url;
  await store(env).put(`run:${rec.run_id}`, JSON.stringify(rec));

  await tg(env, "sendMessage", {
    chat_id: rec.chat_id,
    text: [
      "🎧 <b>استودیوی بازبینی باز شد</b>",
      "",
      "تکه‌ها را گوش بده، متن را ویرایش کن و هر تکه را تأیید کن.",
      "وقتی همه تأیید شدند، از داخل استودیو <b>Merge &amp; Produce</b> را بزن.",
      "",
      "<i>لینک تا وقتی جاب روی رانر است باز می‌ماند (پیش‌فرض ۱۸۰ دقیقه).</i>",
    ].join("\n"),
    parse_mode: "HTML",
    disable_web_page_preview: true,
    reply_markup: {
      inline_keyboard: [
        [{ text: "🎧 باز کردن استودیو", url: status.target_url }],
        [{ text: "📄 جزئیات اجرا", url: run.html_url }],
      ],
    },
  });
}

async function findStatus(env, sha, context) {
  if (!sha) return null;
  const list = await gh(env, `/repos/${env.GITHUB_REPO}/commits/${sha}/statuses?per_page=100`);
  return (list || [])
    .filter((s) => s.context === context)
    .sort((a, b) => new Date(b.created_at) - new Date(a.created_at))[0] || null;
}

async function findRelease(env, runId) {
  const list = await gh(env, `/repos/${env.GITHUB_REPO}/releases?per_page=30`);
  return (
    (list || []).find((r) => r.tag_name === `review-${runId}` || r.tag_name === `dub-${runId}`) || null
  );
}

async function reportText(env, rec, run, jobsPayload) {
  if (!run) run = await gh(env, `/repos/${env.GITHUB_REPO}/actions/runs/${rec.run_id}`);
  const jobs = jobsPayload ? jobsPayload.jobs || [] : (await fetchJobs(env, rec.run_id)).jobs || [];

  const accounts = jobs.filter((j) => j.name.startsWith("Account runner"));
  const total = accounts.length;
  // "completed" includes failures; progress is only the groups that succeeded.
  const done = accounts.filter((j) => j.conclusion === "success").length;
  const finished = accounts.filter((j) => j.status === "completed").length;
  const failed = accounts.filter(
    (j) => j.conclusion && !["success", "skipped", "neutral"].includes(j.conclusion),
  ).length;
  const prep = jobs.find((j) => j.name.startsWith("Main runner: download"));
  const review = jobs.find((j) => j.name.startsWith("Review studio"));
  const merge = jobs.find((j) => j.name.startsWith("Main runner: merge"));

  const prepDone = prep?.status === "completed";
  const prepActive = !!prep && prep.status === "in_progress";
  const dubbingActive = accounts.some((j) => j.status === "in_progress");
  const reviewActive = review?.status === "in_progress";
  const reviewDone = review?.status === "completed";
  const mergeActive = merge?.status === "in_progress";

  let stage;
  if (run.status === "queued") stage = "⏳ در صفِ رانر گیت‌هاب";
  else if (!prepDone) stage = "📥 دانلود و برش ویدیو";
  else if (total === 0 || dubbingActive || finished < total)
    stage = `🎙 دوبله — ${finished}/${total || "?"} اکانت${done !== finished ? ` · ${done} موفق` : ""}${failed ? ` · ${failed} ناموفق` : ""}`;
  else if (reviewActive) stage = "🎧 آماده‌سازی استودیو (Demucs روی رانر)";
  else if (reviewDone || mergeActive) stage = "🧩 ساخت خروجی نهایی";
  else stage = "🔄 در حال اجرا";

  const icon = (isDone, isActive) => (isDone ? "✅" : isActive ? "🔄" : "⬜️");
  const started = new Date(run.run_started_at || run.created_at).getTime();
  const mins = Math.max(0, Math.round((Date.now() - started) / 60000));

  const header = run.status === "queued" ? "🚀 <b>ران دوبله ثبت شد</b>" : "📊 <b>گزارش ران</b>";
  return [
    header,
    `<i>${stage}</i>`,
    "",
    `${icon(prepDone, prepActive)} دانلود و برش`,
    `${icon(total > 0 && done === total, dubbingActive)} دوبله — ${done}/${total || "?"} موفق${failed ? ` · ${failed} ناموفق` : ""}`,
    `${icon(reviewDone, reviewActive)} استودیوی بازبینی`,
    `${icon(false, mergeActive)} خروجی نهایی و دانلود`,
    "",
    `🎚 کیفیت <b>${esc(rec.quality)}</b> · 🌐 ${esc(langLabel(rec.target_lang))} · ⏱ <b>${mins}</b> دقیقه`,
    `<a href="${esc(run.html_url)}">جزئیات در گیت‌هاب</a>`,
  ].join("\n");
}

async function maybeMilestones(env, rec, run, jobsPayload) {
  const jobs = jobsPayload?.jobs || [];
  const accounts = jobs.filter((j) => j.name.startsWith("Account runner"));
  const total = accounts.length;
  const done = accounts.filter((j) => j.conclusion === "success").length;
  const prep = jobs.find((j) => j.name.startsWith("Main runner: download"));

  rec.reported = rec.reported || {};
  const lines = [];

  if (prep?.status === "completed" && !rec.reported.prep) {
    rec.reported.prep = true;
    lines.push("📥 دانلود و برش تمام شد — نوبت دوبله است.");
  }
  if (total > 0 && done > (rec.reported.accounts || 0)) {
    rec.reported.accounts = done;
    lines.push(`✅ ${done} از ${total} اکانت با موفقیت دوبله شد.`);
  }
  if (total > 0 && done === total && !rec.reported.dubbing) {
    rec.reported.dubbing = true;
    lines.push("🎙 دوبله‌ی همه‌ی تکه‌ها تمام شد — استودیو/خروجی در حال آماده‌سازی است.");
  }
  if (!lines.length) return;

  await store(env).put(`run:${rec.run_id}`, JSON.stringify(rec));
  await tg(env, "sendMessage", {
    chat_id: rec.chat_id,
    text: lines.join("\n") + `\n<a href="${esc(run.html_url)}">جزئیات ران</a>`,
    parse_mode: "HTML",
    disable_web_page_preview: true,
  });
}

// ---------------------------------------------------------------------------
// /status and /cancel
// ---------------------------------------------------------------------------
async function sendStatus(env, chatId) {
  const chat = await store(env).get(`chat:${chatId}`, "json");
  if (!chat?.run_id) {
    return tg(env, "sendMessage", {
      chat_id: chatId,
      text: "ران فعالی نداری. یک لینک ویدیو بفرست.",
      disable_web_page_preview: true,
    });
  }

  const rec = await store(env).get(`run:${chat.run_id}`, "json");
  if (!rec) {
    const link = `https://github.com/${env.GITHUB_REPO}/actions/runs/${chat.run_id}`;
    const verdict = chat.conclusion === "success" ? "✅ موفق" : chat.conclusion ? `❌ ${chat.conclusion}` : "";
    return tg(env, "sendMessage", {
      chat_id: chatId,
      text: `آخرین ران تمام شده است. ${verdict}\n${link}`,
      disable_web_page_preview: true,
    });
  }

  const run = await gh(env, `/repos/${env.GITHUB_REPO}/actions/runs/${rec.run_id}`);
  let text;
  try {
    text = await reportText(env, rec, run, null);
  } catch (e) {
    text = `وضعیت: <b>${esc(run.status)}</b>\n<a href="${esc(run.html_url)}">مشاهده در گیت‌هاب</a>`;
  }
  return tg(env, "sendMessage", {
    chat_id: chatId,
    text,
    parse_mode: "HTML",
    disable_web_page_preview: true,
    reply_markup: {
      inline_keyboard: [[{ text: "📄 صفحه‌ی اجرا", url: run.html_url }]],
    },
  });
}

async function cancelRun(env, chatId) {
  const chat = await store(env).get(`chat:${chatId}`, "json");
  if (!chat?.run_id) {
    return tg(env, "sendMessage", { chat_id: chatId, text: "ران فعالی برای لغو نیست." });
  }
  try {
    await gh(env, `/repos/${env.GITHUB_REPO}/actions/runs/${chat.run_id}/cancel`, { method: "POST" });
    await store(env).delete(`run:${chat.run_id}`);
    return tg(env, "sendMessage", { chat_id: chatId, text: `🛑 درخواست لغو ران <code>${chat.run_id}</code> ثبت شد.`, parse_mode: "HTML" });
  } catch (e) {
    return tg(env, "sendMessage", { chat_id: chatId, text: `❌ لغو ناموفق: <code>${esc(e.message)}</code>`, parse_mode: "HTML" });
  }
}

// Small hooks so the bot can be smoke-tested without Cloudflare (see test/).
export const __test = { onUpdate, pollAll, startRun, sendStatus, reportText, findNewRun };
