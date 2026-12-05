# ساخت APK اندروید با GitHub Actions

1. محتویات پوشه `1010-main` را در ریشه مخزن `1010` قرار دهید.
2. تغییرات را روی شاخه `main` ثبت کنید.
3. در GitHub وارد **Actions** شوید و اجرای **Build Android APK** را باز کنید.
4. پس از پایان موفق، فایل APK را از بخش **Artifacts** با نام `1010-Android-APK-v1.2` دریافت کنید.

## نصب روی نسخه قبلی
برای اینکه نسخه جدید روی برنامه قبلی نصب شود، امضای آن باید دقیقاً با امضای نسخه قبلی یکسان باشد. در GitHub از مسیر **Settings → Secrets and variables → Actions** این Secretها را بسازید:

- `ANDROID_KEYSTORE_BASE64` (یا نام قدیمی `KEYSTORE_BASE64`): محتوای فایل keystore به صورت Base64
- `KEYSTORE_PASSWORD`: رمز keystore
- `KEY_ALIAS`: نام alias
- `KEY_PASSWORD`: رمز کلید

در ویندوز PowerShell برای تبدیل فایل کلید به Base64:

```powershell
[Convert]::ToBase64String([IO.File]::ReadAllBytes('C:\path\to\your.keystore')) | Set-Clipboard
```

کلید خصوصی را در مخزن عمومی GitHub قرار ندهید. اگر Secretهای امضا تنظیم نشوند، workflow یک APK نوع Debug می‌سازد؛ این APK برای آزمایش نصب تازه مناسب است، اما ممکن است روی نسخه Release قبلی به‌روزرسانی نشود.

آدرس سرور در زمان ساخت روی `https://1010.gerdoo.app` تنظیم شده است.
