# ربات تلگرام دوبله (Cloudflare Workers)

یک ربات تلگرام که لینک ویدیو می‌گیرد، ورک‌فلوی `dub.yml` را روی GitHub Actions
اجرا می‌کند و در ادامه خودش:

1. وضعیت را هر دقیقه چک می‌کند و پیام «در حال دوبله» را به‌روز می‌کند،
2. وقتی استودیوی بازبینی باز شد، **لینک استودیو** را می‌فرستد،
3. بعد از مرج و آپلود Release، **لینک مستقیم دانلود** را می‌فرستد.

رانر به ربات وصل نمی‌شود؛ همه‌چیز از GitHub API خوانده می‌شود
(commit status با نام `review-studio-<run_id>` و Release با تگ
`review-<run_id>` یا `dub-<run_id>`). بنابراین نه تونل عمومی لازم است نه
secret اضافه.

```
Telegram ──webhook──► Worker (Cloudflare)
                        ├─ POST workflow_dispatch
                        ├─ Durable Object: chat → run + settings
                        └─ cron هر ۱ دقیقه → GitHub API
                              ├─ در حال دوبله → ویرایش پیام
                              ├─ استودیو باز → لینک + دکمه
                              └─ Release → لینک دانلود
```

## پیش‌نیازها

- اکانت Cloudflare (پلن رایگان کافی است)
- ربات تلگرام از [@BotFather](https://t.me/BotFather) و توکن آن
- توکن GitHub (classic) با اسکوپ `repo` و `workflow`
- توکن Cloudflare با دسترسی **Workers Scripts:Edit** (به‌همراه Account ID).
  state روی یک Durable Object می‌نشیند، پس به KV جداگانه یا دسترسی KV نیاز نیست.

## نصب سریع

```bash
cd workers/telegram-bot

TELEGRAM_BOT_TOKEN="123:abc" \
GITHUB_TOKEN="ghp_..." \
CLOUDFLARE_API_TOKEN="..." \
CLOUDFLARE_ACCOUNT_ID="..." \
ALLOWED_CHAT_IDS="123456789" \
./deploy.sh
```

اسکریپت این کارها را می‌کند:

- worker را deploy می‌کند (Durable Object با migration ساخته می‌شود)
- secretها را ست می‌کند (`TELEGRAM_BOT_TOKEN`, `GITHUB_TOKEN`,
  `WEBHOOK_SECRET` تصادفی, `ALLOWED_CHAT_IDS`)
- worker را deploy می‌کند
- webhook تلگرام را با `secret_token` ست می‌کند
- لیست دستورها را در تلگرام ثبت می‌کند

## نصب دستی

```bash
npm install
npx wrangler login
npx wrangler deploy
npx wrangler secret put TELEGRAM_BOT_TOKEN
npx wrangler secret put GITHUB_TOKEN
npx wrangler secret put WEBHOOK_SECRET
npx wrangler secret put ALLOWED_CHAT_IDS   # مثلاً 123456789
npx wrangler deploy

curl -F "url=https://<worker>.workers.dev/telegram" \
     -F "secret_token=<WEBHOOK_SECRET>" \
     -F "drop_pending_updates=true" \
     "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook"
```

> **قفل خودکار:** اگر `ALLOWED_CHAT_IDS` خالی باشد، اولین چتی که به ربات پیام
> بدهد مالک ربات می‌شود و بقیه رد می‌شوند. برای انتقال مالکیت (یا اگر قبلاً
> `/start` را از چت دیگری زده‌ای) `ALLOWED_CHAT_IDS` را ست کن؛ این مقدار همیشه
> بر قفل خودکار اولویت دارد. شناسه‌ی چت را با `/id` بگیر.

## استفاده

- لینک ویدیو را بفرست (YouTube / Vimeo / لینک مستقیم `.mp4`)
- `/settings` یا دکمه‌ها: کیفیت (`720p` / `1080p` / `source`)، زبان مقصد،
  حالت سریع، پرامپت
- `/prompt متن دلخواه` — پرامپت سفارشی برای ران بعدی
- `/prompt default` — برگشت به پرامپت پیش‌فرض فارسی مخزن
- `/prompt off` — ارسال نکردن هیچ پرامپتی
- `/vpn` — وضعیت تونل دانلود؛ `/vpn awm_...` ذخیره‌ی توکن؛ `/vpn off` خاموش
- `/cookies` — وضعیت کوکی یوتیوب
- `/id` — شناسه‌ی چت (برای `ALLOWED_CHAT_IDS`)
- `/status`، `/cancel`، `/help`

**استفاده‌ی کامل از هر اکانت** (پیش‌فرض): هر اکانت تا **۲ دقیقه** دوبله
می‌گیرد (`chunk_budget=120` و `chunks_per_account=3`)، یعنی ۲ تا ۳ تکه در هر
اکانت. سقف رایگان Rask ۱۸۰ ثانیه است و ۱۲۰ ثانیه حاشیه‌ی امن دارد.

**حالت سریع** (پیش‌فرض روشن) فقط تعداد رانر هم‌زمان را تعیین می‌کند:
`max_parallel=8` در حالت روشن و `3` در حالت خاموش.

## کوکی یوتیوب (رفع «not a bot»)

رانر از IP دیتاسنتر اجرا می‌شود و یوتیوب بدون کوکی معتبر آن را بلاک می‌کند.

1. در مرورگر لاگین کن، افزونه‌ی «Get cookies.txt LOCALLY» را بزن و
   `cookies.txt` را export کن.
2. همان فایل را در تلگرام برای ربات **به‌صورت فایل** بفرست (سقف دریافت
   ۲۰MB است، ولی این فایل چند کیلوبایت است).
3. ربات کوکی را در Durable Object نگه می‌دارد و برای هر ران یک **لینک
   یک‌بارمصرف** (`/cookies/<token>`) می‌سازد. ورک‌فلو همان را با `curl`
   می‌گیرد، از secret قدیمی (`YT_COOKIES_B64`) هم تازه‌تر است، و بعد از
   پایان ران توکن پاک می‌شود.

کوکی هرگز در ورودی‌های `workflow_dispatch` (که در لاگ عمومی دیده می‌شوند)
نمی‌رود؛ فقط URL توکن‌دار و موقت رد و بدل می‌شود.

نکته: اگر با همان اکانت در مرورگر فعال بمانی، یوتیوب کوکی را می‌چرخاند و
فایل زود باطل می‌شود. برای عمر بیشتر، از پروفایل جدا یا حالت ناشناس لاگین‌شده
استفاده کن. اگر ران با «Sign in to confirm you're not a bot» خورد، ربات
همین را در پیام خطا می‌گوید؛ فقط یک `cookies.txt` تازه بفرست.

## تونل VPN فقط برای دانلود

یوتیوب IP دیتاسنتر رانر را بلاک می‌کند؛ کوکی هم روی رانر زود باطل می‌شود.
راه مطمئن‌تر: توکن اشتراک [awmvpn](https://github.com/aiwithMase/awmvpn) که از
ربات `@awmvpn_bot` با `/token` گرفته می‌شود.

1. توکن (`awm_...`) را برای ربات بفرست، یا `/vpn awm_...`.
2. ربات اعتبار توکن را با سرور لایسنس چک می‌کند و ذخیره‌اش می‌کند.
3. هر ران، یک لینک یک‌بارمصرف (`/vpn/<token>`) برای رانر می‌سازد؛
   `scripts/vpn_tunnel.py` هسته‌ی `awmvpn-core` را دانلود می‌کند (نسخه‌ی
   پین‌شده با SHA-256)، اکانت را import می‌کند و یک پروکسی HTTP روی
   `127.0.0.1:10810` بالا می‌آورد.
4. **فقط `prepare.py` هنگام دانلود ویدیو** از `--proxy` استفاده می‌کند؛
   بلافاصله بعد از دانلود تونل kill می‌شود و دوبله/استودیو/مرج از IP
   خود رانر انجام می‌شود.

اگر توکن نباشد یا تونل بالا نیاید، دانلود به مسیر قبلی (کوکی/مستقیم) برمی‌گردد
و دلیلش در لاگ رانر (`[vpn] ...`) می‌آید.

## محدودیت‌ها

| موضوع | مقدار |
|---|---|
| ارسال فایل توسط ربات | ۵۰MB (ویدیوی ۷۲۰p بلند معمولاً بیشتر است → لینک می‌فرستیم) |
| دریافت فایل از کاربر | ۲۰MB (پس ورودی ربات فقط لینک است) |
| یوتیوب | تونل awmvpn (توکن از `@awmvpn_bot`) یا کوکی تازه؛ توکن VPN را با `/vpn` بده |
| دریافت فایل از ربات | فقط `cookies.txt` (کوچک) پذیرفته می‌شود؛ ویدیو باید لینک باشد |
| Cron | حداقل هر ۱ دقیقه (پلن رایگان) |
| مهلت استودیو | `review_timeout=180` دقیقه؛ بعد از آن لینک بسته می‌شود |

## تست

```bash
node test/smoke.mjs
```

بدون شبکه و بدون Cloudflare: dispatch، پیام‌های وضعیت، لینک استودیو،
لینک دانلود و مسیر خطا را با mock گیت‌هاب/تلگرام چک می‌کند.

## عیب‌یابی

```bash
npx wrangler tail          # لاگ زنده
npx wrangler deployments   # تاریخچه
```

- «⛔️ این ربات به یک چت دیگر قفل است» → شناسه‌ی چتت را (`/id`) در
  `ALLOWED_CHAT_IDS` بگذار و secret را به‌روز کن.
- webhook 403 → مقدار `WEBHOOK_SECRET` با `secret_token` تلگرام یکی نیست
- dispatch 404/422 → نام ورک‌فلو یا مقدار یکی از ورودی‌ها (مثلاً `quality`)
  با `dub.yml` نمی‌خواند
- «bot cookies unavailable» در لاگ رانر → توکن کوکی منقضی شده یا ران بیش از
  ۶ ساعت بعد از ساخت توکن شروع شده؛ لینک را دوباره بفرست
