# Campaign Studio — WhatsApp marketing, no code needed

Send WhatsApp marketing messages to your customers from a simple web dashboard. It uses Meta's **official WhatsApp Cloud API**, so your number stays safe from bans that unofficial tools cause.

**What it does**

- **Campaigns**: pick an approved template, personalise it with each customer's name, choose who receives it (everyone or a group), and send it now or schedule it. No limit on list size; sending runs in the background and survives restarts. You can pause, resume, cancel and retry failed messages.
- **Live results**: see sent, delivered, read and failed counts for each message, and download a report.
- **Contacts**: upload CSV or Excel lists. Local Bangladeshi numbers like `01712345678` are converted automatically. Use group tags (e.g. `dhaka`, `dermatologists`) and record consent for each contact.
- **Templates**: write a template, submit it to Meta for approval and track its status without leaving the app. A **Stop promotions** button is added automatically.
- **Automatic unsubscribe**: customers who reply STOP, tap *Stop promotions* or reply বন্ধ are never messaged again. START subscribes them back.
- **Inbox**: read customer replies and answer them within WhatsApp's 24-hour reply window.
- **Multiple companies**: each company (e.g. The Remedist, Aesthetic Hub) keeps its own contacts, templates, campaigns and team, on its own WhatsApp number or a shared one.
- **Team logins**: Owner, Admin and Staff roles.
- Works on phone and desktop.

---

## Setup (about 30 minutes, once)

### 1. Put it online (Render, ~5 minutes)

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/mdsoumikaswad-netizen/Whatsapp-Marketing)

Click the button, sign in to Render and press **Apply**.

> **Currently set to Render's free plan for testing.** The free app sleeps after about 15 minutes without visitors, so scheduled campaigns won't fire while it's asleep. Everything you enter (logins, contacts, campaigns) is erased whenever it restarts or redeploys. For real use, edit `render.yaml`: set `plan: starter` (about US$7/month) and uncomment the disk and `DATABASE_PATH` lines (about US$0.25/month for 1 GB).

You don't need to set any keys or passwords. When the deploy finishes, open the `https://campaign-studio-xxxx.onrender.com` address Render shows you.

### 2. Create your login

The first visit opens a welcome page. Enter your name, email, password and first company name.

### 3. Connect WhatsApp

Go to **Settings → Connect WhatsApp**. The app lists every click needed in Meta's dashboard. In short:

1. You need a **verified Meta Business portfolio** whose advertising access is not restricted, plus a phone number that is **not** already in use in the regular WhatsApp or WhatsApp Business app.
2. Create a Meta app of type *Business*, add *WhatsApp* to it, then register and verify your number.
3. Create a **System user** token that never expires, then paste three values into Settings: the Phone number ID, the WhatsApp Business Account ID and the token.

The app tests the connection right away and imports your templates.

### 4. Turn on delivery tracking (Settings → section 2)

Copy the Callback URL and Verify token shown in the app into Meta's Webhook settings, subscribe to **messages**, and paste your Meta **App secret** into the app. This gives you delivered/read ticks, the inbox and automatic STOP handling.

### 5. Send

Upload contacts, create or refresh templates, then go to **New campaign**. Use **Send test** to try the message on your own phone first.

---

## Rules to follow (Meta enforces these)

- Only message people who **agreed** to receive WhatsApp messages from you. Never use bought or scraped lists. The app records how and when each contact gave consent.
- Business-started conversations must use **approved templates**. Free text is only allowed within 24 hours of the customer's last message.
- Each message should make clear which brand it comes from, especially when several companies share one number.
- Meta charges per marketing message, separately from hosting. Add a payment method in WhatsApp Manager.
- New numbers start with a daily cap on business-started conversations, which rises automatically as your quality rating stays good.

## Updating

Every change pushed to this repository's `main` branch redeploys automatically on Render. Your data on the disk stays intact.

## For developers

```
pip install -r requirements.txt pytest
python -m pytest -q          # tests use a fake Meta API
COOKIE_SECURE=false flask --app wsgi run
```

Stack: Flask, SQLite (WAL) on a persistent disk, and one in-process background sender thread (gunicorn: 1 worker, 8 threads). Access tokens and the app secret are stored encrypted with a key derived from `SECRET_KEY`.

The `whatsapp-webapp-deploy/` folder is the earlier single-admin prototype. It is kept so nothing that already points at it breaks, and the new app doesn't use it.
