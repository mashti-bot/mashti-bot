# مشارکت در مشتی بات (MashtiBot)

ممنون که به بهترشدن مشتی بات کمک می‌کنید! / Thanks for helping improve MashtiBot!

## فارسی
- فقط کتابخانه استاندارد پایتون (3.10+)؛ وابستگی جدید اضافه نکنید.
- قبل از ارسال تغییر، تست‌ها را اجرا کنید:
  ```bash
  python3 -m unittest discover -s tests
  bash -n install.sh
  ```
- برای هر درایور پنل یا منطق پولی/تحویل جدید، تست ماک بنویسید؛ تست نباید به شبکه یا پنل واقعی وصل شود.
- **هیچ رمز، توکن، کلید API، شماره کارت یا داده شخصی واقعی** در کد/تست/مثال/Issue نیاورید؛ از `example.com` و توکن‌های واضحاً فیک (`FAKE-TOKEN-NOT-REAL`) استفاده کنید.
- متن‌های مشتری فارسی و اصل باشند؛ از پروژه‌های دیگر متن یا کد کپی نکنید.
- تغییر کاربرمحور را در `CHANGELOG.md` ثبت کنید.
- با ارسال مشارکت، موافقت می‌کنید که تحت مجوز GPL-3.0 منتشر شود.
- آیین‌نامه رفتار: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## English
- Python 3.10+ standard library only; do not add dependencies.
- Run the tests before submitting: `python3 -m unittest discover -s tests` and `bash -n install.sh`.
- Add mocked tests for any new panel driver or money/delivery logic; tests must not touch the network or a real panel.
- **Never commit real secrets, tokens, API keys, card numbers, or personal data**; use `example.com` and obviously fake tokens.
- Note user-facing changes in `CHANGELOG.md`. Contributions are licensed under GPL-3.0.
