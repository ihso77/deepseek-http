# DeepSeek HTTP-only (Vercel)

لا متصفح، لا Playwright — طلبات HTTP مباشرة إلى `chat.deepseek.com` باستخدام جلسة الويب.

## النشر على Vercel

1. سجّل الدخول: `vercel login`، ثم من مجلد المشروع شغّل `vercel` (أول نشر) وبعدها `vercel --prod`.
   أو ارفع المجلد إلى GitHub واستورد المشروع من لوحة Vercel.
2. قبل النشر شغّل محلياً `python env_values.py` — سيعطيك سطرين جاهزين للنسخ.
3. في لوحة Vercel: Project → Settings → Environment Variables، أضف:
   - `DEEPSEEK_USER_TOKEN` (إلزامي)
   - `DEEPSEEK_COOKIE` (موصى به)
4. أعد النشر بعد إضافة المتغيرات: `vercel --prod`.

### الجلسة المدمجة (تلقائية)

ترتيب قراءة الجلسة في `credentials()`:

1. متغيرات البيئة `DEEPSEEK_USER_TOKEN` / `DEEPSEEK_COOKIE` (الأولوية).
2. `session.json` — محلي فقط، غير مرفوع.
3. `session_default.json` — نسخة مدمجة تُرفع مع المشروع، وتعمل على Vercel تلقائياً بدون أي إعداد.

لتحديث الجلسة لاحقاً: استبدل محتوى `session_default.json` ثم `git commit` و`git push` (Vercel سيعيد النشر تلقائياً). أبقِ المستودع **خاصاً (Private)** لأنه يحتوي رمز الجلسة.

### الملفات المرفوعة فعلياً
```
index.html
session_default.json
api/app.py            ← نقطة الدخول WSGI (تخدم الواجهة و /api/chat)
api/chat.py           ← منطق DeepSeek
api/pow_solver.py
api/deepseek_pow.wasm
requirements.txt
.python-version
vercel.json
.vercelignore
```
`session.json` و `app.py` (تطبيق سطح المكتب) و `ask.py` و `env_values.py` مستبعدة عبر `.vercelignore` — لا ترفعها أبداً.

> `api/app.py` مطلوب لأن Vercel الحديث يكتشف إطار Python من `requirements.txt` ويتوقع نقطة دخول واحدة (`app`/`application`). الملف يوجّه `/` إلى `index.html` و`/api/chat` إلى منطق DeepSeek، فلا تعتمد على وضع `/api` القديم.

### سلوك يشبه المتصفح الحقيقي

يرسل الكود ترويسات Chrome كاملة (`sec-ch-ua`، `Sec-Fetch-*`, `Accept-Language`) plus ترويسات عميل DeepSeek نفسها (`x-client-version`، `x-client-platform`، `x-client-locale`، `x-client-bundle-id`، `x-client-timezone-offset`) — وهي مطلوبة فعلياً من الخادم. كما يقوم بزيارة أولى لصفحة المحادثة لالتقاط كوكيز جديدة، ويضيف تأخيرات عشوائية قصيرة بين الخطوات لمحاكاة زمن تصفّح الإنسان.

متغيرات اختيارية لضبط هذا السلوك:

| المتغير | الافتراضي | الغرض |
|---|---|---|
| `DEEPSEEK_CLIENT_VERSION` | `2.10.0` | إصدار العميل المرسل للخادم |
| `DEEPSEEK_CLIENT_LOCALE` | `en_US` | لغة العميل |
| `DEEPSEEK_TZ_OFFSET` | من timezone الجهاز | إزاحة التوقيت بالدقائق |
| `DEEPSEEK_ACCEPT_LANGUAGE` | `en-US,en;q=0.9` | ترويسة Accept-Language |
| `DEEPSEEK_HUMAN_DELAY` | `1` | اضبطه على `0` لتعطيل التأخيرات (للاختبارات) |
| `DEEPSEEK_CHALLENGE_RETRIES` | `2` | عدد محاولات إعادة الإرسال الصامتة عند ظهور تحقق بشري |
| `DEEPSEEK_CHALLENGE_WAIT` | `4` | أساس الانتظار بالثواني قبل إعادة المحاولة (يزيد تدريجياً) |
| `DEEPSEEK_MIN_GAP` | `2.5` | أقل فاصل بالثواني بين أي طلبين متتاليين |
| `DEEPSEEK_TOTAL_BUDGET` | `52` | أقصى زمن كلي بالثواني للطلب الواحد مع محاولاته |
| `DEEPSEEK_TIMEOUT` | `55` | مهلة اتصال HTTP بالثواني |

> **التحقق البشري (hCaptcha):** لا يمكن تجاوز hCaptcha شرعياً، لذلك يتعامل الكود معه بالتجنّب لا بالكسر. عند وصول `CHALLENGE_REQUIRED` أو `40303` أو `429`:
> 1. لا يُعرض الخطأ للمستخدم؛ يُعاد الطلب تلقائياً بعد انتظار عشوائي متزايد.
> 2. تُحدَّث كوكيز الجلسة بزيارة جديدة للصفحة، وتُعاد الجلسة إن لم يكن هناك `chatSessionId`.
> 3. الطلبات تُسلسل بقفل واحد مع فاصل زمني أدنى، فلا تتزاحم وتثير تقييم المخاطر.
> 4. إذا فشلت كل المحاولات يظهر زر **إعادة المحاولة** مع رسالة هادئة فقط.
>
> قلّل `DEEPSEEK_CHALLENGE_RETRIES` أو ارفع `DEEPSEEK_MIN_GAP` إذا كنت تستخدم الموقع بكثافة عالية.

## الواجهة

`index.html` واجهة عربية (RTL) بهوية **Hi**:

- ثيم داكن بتدرجات بنفسجية/ذهبية/سماوية، خلفية متحركة، وتوهّج يتبع المؤشر.
- عارض Markdown كامل: **عريض**، *مائل*، جداول، روابط، صور، أكواد مع زر نسخ، قوائم، اقتباسات وعناوين.
- يحفظ `chatSessionId` في `localStorage` لمتابعة المحادثة بعد التحديث.
- اقتراحات جاهزة في شاشة الترحيب، مؤشر كتابة، وزر نسخ لكل رد.
- عند فشل الطلب يظهر زر **إعادة المحاولة** بدل إجبارك على كتابة الرسالة مجدداً.

### الاستخدام

```
POST /api/chat
{"message": "قل مرحبا", "chatSessionId": "اختياري"}
```

الرد:
```
{"answer": "الرد الكامل...", "chatSessionId": "..."}
```

## محلياً

```
python ask.py "قل مرحبا"
```

يقرأ `session.json` تلقائياً. حدّث الملف عند انتهاء الجلسة.

## ملاحظات مهمة

- تعتمد الطريقة على جلسة ويب DeepSeek، وليس مفتاح API الرسمي. إذا انتهت الجلسة (`INVALID_TOKEN`) حدّث `session.json` أو المتغيرات.
- قد تحجب CloudFront/WAF عناوين IP الخاصة بـ Vercel (403). الخطة الموثوقة هي مفتاح API الرسمي من `api.deepseek.com`.
- `maxDuration` مضبوط على 60 ثانية؛ خطة Hobby قد تقيّد التنفيذ إلى ~10 ثوانٍ.
- حل PoW يستخدم ملف WASM الخاص بـ DeepSeek عبر `wasmtime` (موجود في `requirements.txt`)؛ لا يحتاج متصفحاً.
