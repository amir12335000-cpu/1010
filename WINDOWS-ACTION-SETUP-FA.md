# راه‌اندازی اکشن مستقل ویندوز

- این پروژه فقط Workflow ویندوز را مستقل کرده است.
- فایل `.github/workflows/android-apk.yml` بدون تغییر نگه داشته شده است.
- Workflow قدیمی ویندوز حذف شده تا برای هر Push دو ساخت ویندوز هم‌زمان اجرا نشود.
- اکشن جدید با نام `Build Windows Student Package` در تب Actions دیده می‌شود.
- اجرای دستی: Actions → Build Windows Student Package → Run workflow.
- با Push به شاخه `main` فقط در صورت تغییر `windows-student/**` یا همین فایل Workflow ویندوز اجرا می‌شود.
- این Workflow فقط ZIP ویندوز را منتشر می‌کند؛ APK اندروید نمی‌سازد و به سرور 1010 دست نمی‌زند.

خروجی ZIP شامل `Alzahra-Student.exe`، پوشه `_internal` و `Install.bat` خواهد بود. Workflow قبل از انتشار، محتویات ZIP را باز می‌کند و وجود فایل‌های لازم را بررسی می‌کند.
