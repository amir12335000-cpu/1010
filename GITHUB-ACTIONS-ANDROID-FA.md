# ساخت خودکار APK اندروید با GitHub Actions

## اجرا
1. فایل‌های این پروژه را در ریشه مخزن `1010` قرار دهید و تغییرات را روی شاخه `main` یا `master` ثبت کنید.
2. در GitHub وارد مخزن شوید و تب **Actions** را باز کنید.
3. اجرای **Build Android APK** را انتخاب کنید. با هر push روی `main` یا `master` نیز خودکار اجرا می‌شود.
4. پس از پایان موفق، از بخش **Artifacts** فایل `1010-release-apk` را دانلود کنید. فایل APK داخل آن است.

## امضای نسخه برای به‌روزرسانی نصب‌های قبلی
برای اینکه APK بتواند روی نسخه قبلی برنامه نصب و به‌روزرسانی شود، باید با همان کلید امضای قبلی ساخته شود. کلید امضا را داخل مخزن عمومی قرار ندهید. در مخزن GitHub به مسیر **Settings → Secrets and variables → Actions → New repository secret** بروید و این چهار Secret را بسازید:

- `ANDROID_KEYSTORE_BASE64`: محتوای فایل keystore به صورت Base64
- `KEYSTORE_PASSWORD`: رمز keystore
- `KEY_ALIAS`: نام alias کلید
- `KEY_PASSWORD`: رمز کلید

برای ساخت مقدار Base64 از فایل keystore روی ویندوز PowerShell اجرا کنید:

```powershell
[Convert]::ToBase64String([IO.File]::ReadAllBytes('C:\path\to\your.keystore')) | Set-Clipboard
```

مقدار کپی‌شده را به عنوان `ANDROID_KEYSTORE_BASE64` ذخیره کنید. سه مقدار دیگر را از اطلاعات کلید امضای قبلی وارد کنید. اگر این Secretها تنظیم نشوند، workflow یک APK بدون امضای release می‌سازد که برای نصب به‌روزرسانی روی نسخه قبلی مناسب نیست.

آدرس سرور هنگام ساخت روی `https://1010.gerdoo.app` تنظیم شده است.
