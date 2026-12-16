# راهنمای انتشار مشتی بات در گیت‌هاب

این فایل برای سازنده (طاها خسروی، [@Cratebots](https://t.me/Cratebots)) است.

**وضعیت فعلی:** منتشر شده است: https://github.com/mashti-bot/mashti-bot (ریپوی عمومی، پوش با SSH). نسخه 3.5.0 به‌صورت محلی آماده شده است (کامیت + تگ `v3.5.0` + زیپ `mashti-bot-3.5.0.zip`) ولی هنوز پوش نشده؛ وقتی آماده بودید کامیت و تگ را پوش کنید تا ریلیز خودکار ساخته شود. برای نسخه‌های بعدی: VERSION و CHANGELOG را بالا ببرید، کامیت و تگ `vX.Y.Z` بزنید و هر دو را پوش کنید.

## ۱) ساخت ریپوی خالی در گیت‌هاب

1. با اکانت `khosrogame` وارد [github.com](https://github.com) شوید و **New repository** را بزنید.
2. نام ریپو: `mashti-bot` — عمومی (Public). آدرس نهایی: `https://github.com/mashti-bot/mashti-bot`
3. **هیچ‌کدام** از گزینه‌های «Add a README file»، «Add .gitignore» و «Choose a license» را تیک نزنید (ریپو باید خالی باشد؛ همه این فایل‌ها در پروژه هست).
4. توضیح (Description) پیشنهادی:
   `ربات تلگرام فروش اشتراک متن‌باز — PasarGuard, Marzban, Redox و… | MashtiBot: open-source Persian Telegram VPN-subscription sales bot`
5. Topics پیشنهادی: `telegram-bot`, `vpn`, `persian`, `pasarguard`, `marzban`, `redox`, `python`, `open-source`

## ۲) احراز هویت و پوش کد

در پوشه پروژه:

```bash
git push -u origin main
git push origin v3.4.1
```

برای احراز هویت هنگام پوش، یکی از این دو راه:

- **مرورگر/کد دستگاه (پیشنهادی):** با GitHub CLI دستور `gh auth login` را بزنید و ورود را در مرورگر تأیید کنید؛ رمز یا توکنی در چت ردوبدل نمی‌شود.
- **توکن دسترسی شخصی (PAT):** در گیت‌هاب از Settings ← Developer settings ← Personal access tokens یک توکن با دسترسی `repo` بسازید و فقط در کارت امن (Secure Vault) واردش کنید؛ **هرگز توکن را در چت نفرستید.**

بعد از پوش، تب **Actions** را چک کنید: ورک‌فلوی CI باید روی پایتون 3.10 تا 3.13 سبز شود.

## ۳) اولین ریلیز (خودکار)

با پوش تگ `v3.4.1` در قدم قبل، ریلیز خودش ساخته می‌شود.

ورک‌فلوی Release خودش تست‌ها را اجرا، زیپ `mashti-bot-3.4.1.zip` را می‌سازد و با متن بخش 3.4.1 از `CHANGELOG.md` به‌عنوان GitHub Release منتشر می‌کند. برای نسخه‌های بعدی: نسخه را در `bot.py` (`VERSION`) بالا ببرید، بخش جدیدی در `CHANGELOG.md` بنویسید، کامیت و تگ `vX.Y.Z` بزنید.

## چک‌لیست تنظیمات ریپو

- [ ] Description و Topics (بالا) تنظیم شد
- [ ] Issues فعال است (Settings ← General ← Features)
- [ ] بج CI در README سبز است
- [ ] اسکرین‌شات واقعی به README اضافه شد (بدون توکن/لینک واقعی)
- [ ] اختیاری: محافظت از شاخه main (Settings ← Branches) و فعال‌کردن Dependabot alerts
- [ ] هیچ `.env`، دیتابیس، زیپ قدیمی یا رمزی در ریپو نیست (`git ls-files | grep -E '\.env$|\.db$|\.zip$'` باید خالی باشد)

## جایگزین: فقط زیپ، بدون گیت

اگر فعلاً نمی‌خواهید کد را در گیت بگذارید: در ریپو از **Releases ← Draft a new release** یک ریلیز بسازید و فایل `mashti-bot-3.4.1.zip` را دستی ضمیمه کنید. توجه: این روش سابقه تغییرات و CI ندارد و برای متن‌باز واقعی، پوش کد بهتر است.
