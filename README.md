# Rask Chunked Dubbing Pipeline

> دوبله‌ی ویدیوهای بلند با پلن رایگان RaskAI، به‌صورت تکه‌تکه و کاملاً خودکار روی GitHub Actions.

این ریپو یک ویدیوی بلند (مثلاً ۱۰ دقیقه) را می‌گیرد، آن را **روی سکوت‌ها** به تکه‌های **کمتر از ۵۸ ثانیه** تقسیم می‌کند، هر تکه را با یک اکانت رایگان Rask دوبله می‌کند، خروجی‌ها را برمی‌گرداند، به هم می‌چسباند و در **GitHub Release** آپلود می‌کند.

---

## وضعیت: تست‌شده ✅

یک اجرای واقعی روی GitHub Actions با همان ساختاری که خواستی انجام شد:

| مرحله | نتیجه |
|---|---|
| Main runner | ویدیوی تست ۷۶ ثانیه‌ای دانلود شد → ۲ تکه: `55.8 + 20.2` |
| ساخت اکانت | آدرس dot-Gmail از emailnator → Cognito → تأیید ایمیل → `space_id` — همه از IP رانر گیت‌هاب |
| Account runner 0 | هر ۲ تکه آپلود و با پلن رایگان دوبله شدند (`merging_done`) |
| Main runner (merge) | `loudnorm` + 720p → فایل ۷۶.۱ ثانیه‌ای |
| Release | [`e2e-1`](https://github.com/dubmaseai/rask-dub-pipeline/releases/tag/e2e-1) |

خروجی واقعاً فارسی است (نمونه‌ی زیرنویس تولیدشده):

```
1
00:00:00,040 --> 00:00:05,155
این جمله اول از فایل تست است. ما داریم بررسی می‌کنیم که پایپ‌لاین فقط در مکث‌های
```

و یک تست برش روی ویدیوی ۱۰ دقیقه‌ای (۶۳۴ ثانیه) → **۱۳ تکه** (همه <۵۸s) → **۵ گروه اکانت**.

---

## معماری (چه اتفاقی می‌افتد؟)

```
workflow_dispatch (لینک + زبان + کیفیت)
        │
        ▼
┌─────────────────────────────┐
│ Main runner — prepare       │  دانلود ویدیو → تشخیص سکوت → برش <۵۸s
│                             │  → bin-pack تکه‌ها در گروه‌های اکانت
└──────────────┬──────────────┘
               │ artifact: source (chunks + manifest)
               ▼
┌─────────────────────────────┐
│ Account runner 0            │  اکانت/توکن مخصوص خودش
│ Account runner 1            │  هر کدام ۲–۳ تکه (~۲ دقیقه) دوبله می‌کند
│ Account runner N            │  → artifact: dubbed-N
└──────────────┬──────────────┘
               │ artifacts: dubbed-*
               ▼
┌─────────────────────────────┐
│ Main runner — review        │  استودیوی وب روی همان رانر
│                             │  گوش دادن / ویرایش متن / TTS مجدد / تأیید
│                             │  → لینک عمومی (cloudflared)
└──────────────┬──────────────┘
               │ دکمه‌ی «مرج و تولید نهایی»
               ▼
┌─────────────────────────────┐
│ Main runner — render        │  پس‌زمینه‌ی Demucs + سگمنت‌های تأییدشده
│                             │  → GitHub Release
└─────────────────────────────┘
```

- **Main runner** = جاب `prepare` و `merge`.
- **رانرهای جدید** = جاب‌های matrix `dub` (هر اکانت یک رانر مستقل).
- **پاس دادن نتیجه** = artifactهای GitHub Actions.
- با `parallel=false` رانرها **دونه‌دونه** اجرا می‌شوند؛ با `parallel=true` همزمان (پیش‌فرض، سریع‌تر).

---

## ورودی‌ها (در صفحه‌ی Run workflow)

| ورودی | توضیح | پیش‌فرض |
|---|---|---|
| `video_url` | لینک YouTube/Vimeo یا لینک مستقیم `.mp4` | — |
| `target_lang` | زبان مقصد (`fa-ir`, `pt-pt`, ...) | `fa-ir` |
| `source_lang` | زبان مبدأ | `en` |
| `quality` | کیفیت خروجی: `source`, `2160p`, `1440p`, `1080p`, `720p`, `480p`, `360p` | `1080p` |
| `parallel` | اجرای همزمان اکانت‌ها (`false` = دونه‌دونه، همان جریان پیش‌فرض) | `false` |
| `max_parallel` | حداکثر رانر همزمان (اگر `parallel=true`) | `3` |
| `auto_signup` | ساخت خودکار اکانت با emailnator | `true` |
| `tag` | تگ ریلیز (خالی = `dub-<run_id>`) | — |
| `stop_after_prepare` | فقط تست برش، بدون مصرف اکانت | `false` |
| `review` | باز کردن استودیوی بازبینی قبل از خروجی نهایی | `true` |
| `review_timeout` | مهلت بازبینی به دقیقه (بعد از آن جاب ادامه می‌دهد) | `180` |
| `max_chunk_seconds` | سقف سخت طول هر تکه (پلن رایگان = ۶۰) | `57.5` |
| `background` | منبع پس‌زمینه: `demucs` / `source` / `none` | `demucs` |

خروجی نهایی در تب **Releases** با نام `dubbed_<lang>_<quality>.mp4` است.

---

## نحوه‌ی اجرا

1. به تب **Actions** برو → workflow **Rask chunked dubbing** → **Run workflow**.
2. لینک ویدیو را بده، زبان و کیفیت را انتخاب کن.
3. صبر کن؛ در پایان فایل از **Releases** قابل دانلود است.

---

## 🎧 استودیوی بازبینی (Review Studio)

قبل از تولید فایل نهایی، یک صفحه‌ی وب باز می‌شود که همه‌چیز را می‌بینی و می‌شنوی:

- لینک عمومی در **Summary** همان اجرا و در لاگ با `::notice` چاپ می‌شود
  (`https://…trycloudflare.com/?k=…`). صفحه با یک کلید کوتاه محافظت می‌شود.
- سمت چپ: **همه‌ی اکانت‌ها و همه‌ی تکه‌ها** با ایمیل اکانت، بازه‌ی زمانی و درصد تأیید.
- برای هر سگمنت: متن انگلیسی اصلی، **متن فارسی قابل ویرایش**، موج صوتی، و سه دکمه:
  - **▶ پخش** — همان صدای دوبله‌ی آن سگمنت
  - **⟳ بازتولید** — متن را ذخیره می‌کند و *فقط همان سگمنت* را با TTS خود Rask دوباره می‌سازد
  - **✓ تأیید** — قفل می‌شود؛ تا وقتی تأیید نشده، دکمه‌ی مرج فعال نیست
- **پیش‌نمایش چانک** = پس‌زمینه‌ی واقعی + همه‌ی سگمنت‌های همان تکه، برای شنیدن درستِ سینک.
- کلیدهای میان‌بر: `Space` پخش/توقف، `1` بازتولید، `2` تأیید، `Ctrl+Enter` بازتولید.
- در پایان **مرج و تولید نهایی** → رندر روی همان رانر → آپلود در Release (و دانلود مستقیم از صفحه).

### چرا ترتیب تکه‌ها دیگر مهم نیست؟
هر سگمنت با **زمان مطلق** (`chunk.start + segment.start`) ذخیره می‌شود. رندر نهایی:

```
صدای فیلم = بستر بدون گفتارِ ویدیوی اصلی (Demucs)
          + هر سگمنت تأییدشده، دقیقاً روی زمان مطلق خودش
```

یعنی تکه‌ها فقط «واحد حمل‌ونقل» هستند: می‌توان به هر ترتیبی، موازی، یا دوباره دوبله کرد.
پس‌زمینه هم یک‌بار از کل فیلم جدا می‌شود، بنابراین **در محل چسبیدن تکه‌ها پرش صدا ندارد**.
اگر Demucs نصب نباشد، به `source` (صدای اصلی با ولوم کم) و در نهایت `none` برمی‌گردد.

### اجرای محلی

```bash
pip install -r requirements.txt
python scripts/review_build.py --workdir work --background demucs
python scripts/review_server.py --workdir work --port 8000 --tunnel
```

`--tunnel` یک لینک عمومی cloudflared می‌سازد؛ بدون آن، صفحه فقط روی `127.0.0.1` است.
خروجی از `work/review/final.mp4` هم قابل دانلود است.

---

## تقسیم‌بندی هوشمند (مهم)

- هر تکه **حتماً کمتر از ۵۸ ثانیه** است (سقف رایگان ۶۰ ثانیه، با حاشیه‌ی امن).
- برش‌ها **وسط جمله نمی‌افتند**: کات روی مرکز یک سکوت واقعی (`silencedetect`) زده می‌شود.
- تکه‌ها تا حد امکان بلند و نزدیک به ۵۸ ثانیه‌اند.
- اگر تکه‌ی آخر کوتاه شود، دو تکه‌ی آخر بازتعادل می‌شوند.
- اگر گفتار بیش از ۵۸ ثانیه بدون مکث باشد، از کم‌انرژی‌ترین نقطه استفاده می‌شود (بهبود آینده: Whisper word-level).

مثال واقعی: ویدیوی ۱۵۷ ثانیه‌ای → `56.76 + 52.96 + 47.20`.

---

## ظرفیت اکانت و تعداد رانر

- پلن رایگان Rask: **۳ دقیقه دوبله** و **۵ اسلات ویدیو** برای هر اکانت.
- هر گروه حساب به‌طور پیش‌فرض حداکثر **۱۶۵ ثانیه** و **۳ تکه** می‌گیرد (زیر ۱۸۰ ثانیه با احتیاط).
- در نتیجه برای یک ویدیوی ۱۰ دقیقه‌ای معمولاً **۴ اکانت** لازم است (اکانت پنجم یدک).

---

## اکانت‌ها

### حالت ۱: ساخت خودکار (پیش‌فرض)
`auto_signup=true` → برای هر رانر یک آدرس dot-Gmail از emailnator گرفته می‌شود، در AWS Cognito ثبت‌نام و با کد ایمیل تایید می‌شود، سپس `space_id` ساخته/گرفته می‌شود.

### حالت ۲: اکانت‌های آماده (مطمئن‌تر)
یک Secret به نام `RASK_ACCOUNTS` بساز با JSON آرایه‌ای از اکانت‌ها:

```json
[
  {"email": "a@gmail.com", "password": "Passw0rd!"},
  {"email": "b@gmail.com", "password": "Passw0rd!"}
]
```

یا با توکن آماده:

```json
[
  {"id_token": "eyJ...", "space_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"}
]
```

اگر `RASK_ACCOUNTS` ست شود، ساخت خودکار غیرفعال می‌شود.

### Secretهای اختیاری
| Secret | کاربرد |
|---|---|
| `RASK_ACCOUNTS` | لیست اکانت‌های آماده (JSON) |
| `RASK_PASSWORD` | رمز ثابت برای ساخت اکانت‌های خودکار |

هیچ توکنی را داخل ریپو commit نکن؛ همه چیز از Secrets خوانده می‌شود.

---

## کیفیت خروجی

- `quality` هم برای دانلود منبع (سقف رزولوشن با `yt-dlp`) و هم برای خروجی نهایی اعمال می‌شود.
- اگر ویدیوی منبع از کیفیت درخواستی کوچک‌تر باشد، upscale نمی‌شود.
- خروجی با `libx264` (CRF 20) و `loudnorm` نهایی می‌شود تا پرش صدای بین تکه‌ها نداشته باشیم.

---

## محدودیت‌ها و نکات

- **حداکثر ۱ دقیقه در هر ویدیو** در پلن رایگان ترجمه می‌شود؛ به همین دلیل تکه‌ها <۵۸ ثانیه‌اند.
- لینک‌های presigned خروجی **۱ ساعت** اعتبار دارند؛ اسکریپت بلافاصله دانلود می‌کند.
- تحویل ایمیل emailnator نامطمئن است؛ اسکریپت چند بار با آدرس جدید تلاش می‌کند.
- ساخت اکانت از IP رانر گیت‌هاب ممکن است محدود شود؛ در این صورت از `RASK_ACCOUNTS` استفاده کن.
- **پس‌زمینه**: در حالت review، صدا از صفر بازسازی می‌شود؛ بستر موسیقی/افکت یک‌بار با Demucs از صدای ویدیوی اصلی جدا می‌شود و روی کل فیلم پیوسته می‌ماند. (مسیر قدیمی merge ساده هنوز هست و از پس‌زمینه‌ی هر تکه استفاده می‌کند.)
- فقط محتوایی را دوبله کن که حق استفاده از آن را داری و به شرایط استفاده‌ی Rask احترام بگذار.

---

## اجرای محلی (بدون Actions)

```bash
pip install -r requirements.txt
sudo apt-get install ffmpeg yt-dlp   # یا brew install ffmpeg yt-dlp

# 1) تقسیم + گروه‌بندی
python scripts/prepare.py --url "https://youtu.be/XXXX" --workdir work \
  --quality 1080p --src-lang en --dst-lang fa-ir

# 2) دوبله‌ی یک گروه (گروه ۰)
export RASK_ACCOUNTS='[{"email":"...","password":"..."}]'
python scripts/dub_group.py --workdir work --group 0

# 3) ادغام
python scripts/merge.py --workdir work --quality 1080p --out final.mp4
```

---

## ساختار ریپو

```
.github/workflows/dub.yml   orchestration (prepare → dub → review → render → release)
scripts/common.py           Cognito / emailnator / Rask API helpers
scripts/prepare.py          download + silence-aware chunking + bin-pack
scripts/chunk_video.py      chunking algorithm (tested)
scripts/dub_group.py        per-account runner
scripts/merge.py            concat + quality + loudness (legacy path)
scripts/review_build.py     transcripts + per-segment audio → review state
scripts/rask_voice.py       transcript read/patch, preview_voiceover, segment audio
scripts/render.py           Demucs background + absolute-timeline mix + mux
scripts/review_server.py    FastAPI review API + tunnel
ui/                         dependency-free RTL review page
docs/API.md                 discovered API reference
```

---

## مجوز

MIT. استفاده از این پروژه به عهده‌ی خودت است؛ مسئولیت رعایت قوانین سرویس‌دهنده و حق نشر محتوا با کاربر است.
