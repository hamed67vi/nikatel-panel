/* Persian texts of the Log box of the Dashboard (logbox.js) and of the rows the panel writes to the log itself (services/oplog.py, logcapture.py, api requests, jobs, start / stop).
   Same rules as i18n.js. Words that the other dictionaries already translate (Log, History, All, Problems, Today, Copy ...) are not repeated here. */
I18N.add({
/* ---- the box */
"Everything the panel does, and everything that goes wrong. Nothing in it is ever deleted.": "هر کاری که پنل می‌کند و هر چیزی که خراب می‌شود. هیچ چیزِ این‌جا هرگز پاک نمی‌شود.",
"Live": "زنده", "Pause": "توقف", "Failed": "ناموفق", "Not finished": "ناقص", "Succeeded": "موفق", "Yesterday": "دیروز", "Warning": "هشدار",
"Search the log: a name, a word, an error…": "جستجو در لاگ: یک اسم، یک کلمه، یک خطا…", "Clear the search": "پاک کردن جستجو",
"Every row of the log": "همهٔ ردیف‌های لاگ",
"Everything that went wrong or was left half done: warnings, errors, failed and unfinished operations": "هر چیزی که خراب شده یا نیمه‌کاره مانده: هشدارها، خطاها، عملیات ناموفق و ناقص",
"Operations, requests and jobs that did not work": "عملیات، درخواست‌ها و jobهایی که کار نکردند",
"Operations that started and never ended: a restart cut them, or they hang": "عملیاتی که شروع شدند و هیچ‌وقت تمام نشدند: ری‌استارت قطعشان کرد یا گیر کرده‌اند",
"What worked, was repaired or came back": "آنچه درست کار کرد، تعمیر شد یا برگشت",
"All categories": "همهٔ دسته‌ها", "Last hour": "ساعت گذشته", "Last 24 hours": "۲۴ ساعت گذشته", "Last 7 days": "۷ روز گذشته", "Last 30 days": "۳۰ روز گذشته", "All time": "از اول تا حالا", "Choose dates": "انتخاب تاریخ",
"From": "از", "Until": "تا", "Back to the last 24 hours": "برگشت به ۲۴ ساعت گذشته", "Around {} ✕": "حوالی {} ✕",
"Hold the list still while you read": "لیست را نگه دار تا بخوانم", "New rows are held back: press to show them": "ردیف‌های تازه نگه داشته شده‌اند: برای نمایش بزنید",
"Download what is shown, all of it, as a CSV file (opens in Excel)": "هرچه نشان داده می‌شود، همه‌اش، به شکل فایل CSV دانلود می‌شود (در Excel باز می‌شود)",
"Preparing the file - every row that matches goes into it": "فایل در حال آماده شدن است - همهٔ ردیف‌هایی که جور هستند داخلش می‌روند",
"Loading the log": "در حال خواندن لاگ", "The log could not be read": "لاگ خوانده نشد", "Nothing in the log matches": "هیچ چیزی در لاگ جور نیست", "The log is empty": "لاگ خالی است",
"Change the words, the category or the time.": "کلمه‌ها، دسته یا زمان را عوض کنید.", "Everything the panel does from now on is written here.": "هر کاری که پنل از این به بعد بکند این‌جا نوشته می‌شود.",
"Technical details": "جزئیات فنی", "Only this name": "فقط همین اسم", "Search the log for this name": "جستجوی همین اسم در لاگ", "What happened around it": "اطرافش چه شد",
"Every row of the 15 minutes before and after this one": "همهٔ ردیف‌های ۱۵ دقیقهٔ قبل و بعد از این یکی", "Open the tunnel": "باز کردن تانل", "Open the server": "باز کردن سرور",
"Happened": "اتفاق افتاد", "Entry": "شماره", "Produced by": "ثبت‌شده توسط", "You": "شما",
"The same line, {} times in a row": "همین خط، {} بار پشت سر هم",
"Showing {}–{} of {}": "نمایش {}–{} از {}", "Page": "صفحه", "of {}": "از {}", "{} per page": "{} در هر صفحه", "Newer rows": "ردیف‌های تازه‌تر", "Older rows": "ردیف‌های قدیمی‌تر", "Rows on a page": "تعداد ردیف در هر صفحه",
"{} rows in the log since {} · none is ever deleted": "{} ردیف در لاگ از {} · هیچ‌کدام هرگز پاک نمی‌شود", "{} rows in the log · none is ever deleted": "{} ردیف در لاگ · هیچ‌کدام هرگز پاک نمی‌شود",
"Nothing in the log is ever deleted": "هیچ چیزِ لاگ هرگز پاک نمی‌شود",
/* the names of the categories that no other dictionary has */
"Cores": "هسته‌ها", "Backup": "بکاپ", "Requests": "درخواست‌ها", "Your actions": "کارهای شما", "DNS": "DNS", "Reports": "گزارش‌ها", "L2TP": "L2TP",

/* ---- what the owner has to do (needs.js) and the closed bar of the log */
"Disconnected": "قطع", "Checking": "در حال بررسی", "No tunnels yet": "هنوز تانلی نیست",
"What you need to do": "کارهایی که باید انجام بدهید", "{n} thing{s} to do": "{} کار مانده", "Nothing needs you right now": "الان کاری برای شما نیست", "Some of it could not be read": "بخشی از آن خوانده نشد", "Not read": "خوانده نشد", "{n} with the Doctor": "{} تا با دکتر", "Fine": "خوب",
"IP addresses": "آی‌پی‌ها", "Panels and nodes": "پنل‌ها و نودها",
"Its address is bad from Iran. It needs a new IP.": "آدرسش از ایران خوب نیست. آی‌پی تازه لازم دارد.", "Its address is open only inside Iran. Ask its provider, or give it a new IP.": "آدرسش فقط داخل ایران باز است. به شرکتش بگویید یا آی‌پی تازه بدهید.",
"It is off or does not answer. Switch it on at its provider.": "خاموش است یا جواب نمی‌دهد. از پنل شرکتش روشنش کنید.", "The panel cannot log in. Give it the SSH password once.": "پنل نمی‌تواند وارد شود. یک بار رمز SSH را بدهید.",
"Its SSH port is blocked. Move SSH to another port.": "پورت SSH بسته است. SSH را روی پورت دیگری ببرید.", "It has no internet. Tell its provider.": "اینترنت ندارد. به شرکتش بگویید.", "Its disk is full. Free some space.": "دیسکش پر است. کمی جا باز کنید.", "Its emergency DNS tunnel does not work.": "تانل DNS اضطراری آن کار نمی‌کند.",
"It is cut and the Doctor could not repair it.": "قطع است و دکتر نتوانست درستش کند.", "It is cut and the repair takes long.": "قطع است و تعمیرش طول کشیده.", "It is unstable and the Doctor could not settle it.": "ناپایدار است و دکتر نتوانست درستش کند.", "The Doctor asks for your yes to a move.": "دکتر برای یک جابه‌جایی اجازه می‌خواهد.",
"The panel does not answer.": "پنل جواب نمی‌دهد.", "The node is not connected.": "نود وصل نیست.", "The config is down and the Doctor could not bring it back.": "کانفیگ قطع است و دکتر نتوانست برش گرداند.", "It does not work and the Doctor could not repair it.": "کار نمی‌کند و دکتر نتوانست درستش کند.",
"Everything the panel did": "هر کاری که پنل کرده", "Close the log": "بستن لاگ",

/* ---- the runs (services/oplog.py): "Started: Repair of de1-ir1", "Failed: Building de2-ir1. Reason: ..." */
"Started: {}": "شروع شد: {}", "Finished: {}": "تمام شد: {}", "Failed: {}. Reason: {}": "ناموفق: {}. دلیل: {}", "Failed: {}": "ناموفق: {}", "Not finished: {}. {}": "ناقص ماند: {}. {}",
"{} (dry run, nothing is changed)": "{} (اجرای آزمایشی، چیزی تغییر نمی‌کند)", "{} (dry run)": "{} (اجرای آزمایشی)",
"The panel was restarted while it was running.": "وقتی این کار در جریان بود، پنل ری‌استارت شد.", "It has been running for hours and never reported an end.": "چند ساعت است در حال اجراست و هیچ‌وقت پایانش اعلام نشده.",
"Repair of {}": "تعمیر {}", "Restart of {}": "ری‌استارت {}", "CPU balancing: {}": "متعادل‌کردن CPU: {}", "Standby tunnel {}": "تانل یدک {}", "Removing {}": "حذف {}", "Creating {}": "ساخت {}", "Building {}": "ساخت {}",
"Bringing {} back": "برگرداندن {}", "Doctor's move: {}": "اقدام Doctor: {}", "Installing on {}": "نصب روی {}", "Outbound pool: {}": "استخر Outbound: {}", "PasarGuard node: {}": "نود PasarGuard: {}",
"PasarGuard update: {}": "آپدیت PasarGuard: {}", "Re-tuning {}": "تنظیم دوبارهٔ {}", "Test of {}": "تست {}", "Using spare capacity: {}": "استفاده از ظرفیت خالی: {}", "Speed test of {}": "تست سرعت {}",
"Quality test of {}": "تست کیفیت {}", "Health check of {}": "بررسی سلامت {}", "Smart repair watching {}": "تعمیر هوشمند در حال دیدن {}", "Smart repair of {}": "تعمیر هوشمند {}", "Checking every server {}": "بررسی همهٔ سرورها {}",

/* ---- the requests (every change asked through the API, every request that failed) */
"Request {} {} done in {} ms": "درخواست {} {} انجام شد ({} میلی‌ثانیه)", "Request {} {} failed with {}: {}": "درخواست {} {} ناموفق بود، کد {}: {}",
"Bad Request": "درخواست نادرست", "Unauthorized": "وارد نشده‌اید", "Forbidden": "اجازه ندارید", "Method Not Allowed": "این روش مجاز نیست", "Conflict": "تداخل پیش آمد", "Unprocessable Entity": "درخواست قابل پردازش نبود",
"Unprocessable Content": "درخواست قابل پردازش نبود", "Too Many Requests": "درخواست‌ها زیاد است", "Internal Server Error": "خطای داخلی", "Bad Gateway": "جواب بد از سرور مقابل", "Service Unavailable": "سرویس در دسترس نیست",

/* ---- the panel itself, the jobs, the code's own errors */
"The panel started (version {})": "پنل شروع به کار کرد (نسخهٔ {})", "The panel stopped": "پنل متوقف شد",
"The panel did not stop cleanly last time (a crash, a power cut or a forced kill): what it was doing then did not finish": "دفعهٔ قبل پنل درست بسته نشد (کرش، قطع برق یا kill اجباری): کاری که آن لحظه می‌کرد تمام نشد",
"Job {} was cut off by a restart in the middle of its run": "job {} وسط اجرا با ری‌استارت قطع شد", "job {} failed": "job {} خطا داد",
"{} warnings and errors could not be written to the log (the queue was full); they are in the text file": "{} هشدار و خطا در لاگ ثبت نشد (صف پر بود)؛ در فایل متنی هستند",
/* ---- an open page learns that the panel was updated (web/verwatch.js) */
"The panel was updated - loading the new version": "پنل به‌روز شد - نسخهٔ جدید در حال بارگذاری است",
"The panel was updated. Reload this page to use the new version.": "پنل به‌روز شد. برای استفاده از نسخهٔ جدید این صفحه را دوباره بارگذاری کنید.",
"The panel was updated, but this page still looks old. Reload it again.": "پنل به‌روز شد ولی این صفحه هنوز قدیمی است. یک بار دیگر بارگذاری کنید.",
"Reload now": "همین حالا بارگذاری کن",
});
