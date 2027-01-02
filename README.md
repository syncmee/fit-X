<div align="center">
  <img src="static/branding/runner.png" width="88" alt="">
  <h1>fiT-X</h1>
  <p><strong>Log a meal, check your weight or plan a workout in one sentence.</strong></p>
  <p>
    <a href="https://fitness-app-b0wl.onrender.com/login">Open fiT-X</a> ·
    <a href="#quick-start">Quick start</a> ·
    <a href="docs/PROJECT_ARCHITECTURE.md">Architecture</a> ·
    <a href="#deployment">Deployment</a> ·
    <a href="https://github.com/syncmee/fit-X/actions/workflows/tests.yml">CI</a>
  </p>
</div>

fiT-X (Fitness Inbuilt Technology) is a mobile-first fitness tracker built with Flask, SQLAlchemy and Jinja. Use the dashboard controls or tell the coach what happened. Both update the same food diary, workout history and progress charts.

| Today | Coach | Train |
| :---: | :---: | :---: |
| ![Today with calorie balance, macros and next workout](docs/screenshots/dashboard.png) | ![Coach with four shortcuts and a message field](docs/screenshots/coach-mobile.png) | ![Train with this week's activity and upcoming sessions](docs/screenshots/workouts.png) |

<details>
<summary>See Meals, Stats, Settings, Admin and the desktop coach</summary>

| Meals | Stats | Settings | Admin |
| :---: | :---: | :---: | :---: |
| ![Food diary and hydration](docs/screenshots/nutrition.png) | ![Weight trend and weekly activity](docs/screenshots/progress.png) | ![Editable profile and settings tabs](docs/screenshots/settings.png) | ![Mobile admin overview](docs/screenshots/admin.png) |

![Desktop coach alongside the dashboard](docs/screenshots/coach-desktop.png)

</details>

Screenshots use sample accounts and activity.

## How it works

1. **Set goals.** Sign in with email or Google, then complete *About you* and *Your goal* to see your starting targets.
2. **Log the day.** Add water in one tap, repeat a recent meal or review portions and estimates before saving. Tap the weight card for a check-in.
3. **Plan training.** Log a completed workout or schedule a session, change its time and mark it done. The plan accounts for where you train.
4. **Follow progress.** Check the weight trend and weekly active minutes in Stats. Tap Streak to find Quests and badges.

A fiT-X day starts at **4:30 AM local time**, so a snack logged at 1 AM counts toward the previous day.

### Coach

Try “I weigh 80.7 kg today”, “I completed a 30 minute run” or “Schedule yoga tomorrow at 7 am for 45 minutes”.

Try “2 ₹10 packets of Chocos Fills and 100 ml milk”. Coach looks up the product and price, shows the estimated grams and calories, and asks which meal to use. Reply “breakfast” or correct the estimate with “breakfast, 16 g each”. Include the meal in the first message to log in one step. For packs without a match, provide the grams per packet or the total eaten. Reply “cancel” to discard a pending meal.

Simple matching foods can go straight to the local catalogue. For other requests the coach can use Gemini, then Groq, with a built-in rules fallback. You can keep typing or switch views while a reply is pending. Review the confirmation, especially for estimated portions and scheduled times.

### Siri and MCP

Use **Settings → Apps → Siri & MCP** (Integrations on desktop) to create a personal key. [Set up the Fit-X shortcut](docs/voice-mcp.md) once, then say “Hey Siri, Fit-X” and choose **Log Food** or **Calories Left**. The same key works with Codex and Claude Code.

### Installed app

Open fiT-X in Safari on iPhone and choose **Share → Add to Home Screen**. On Android, use the browser’s install option. The installed app opens the dashboard and redirects to sign-in or setup if needed.

- The runner animation plays for 900ms on a fresh installed-app launch. It skips refreshes, resumes and reduced-motion sessions.
- Updates arrive through the service worker. Close and reopen the app online to load a new release.
- Offline mode shows a fallback page. Saving a log or sending a coach message requires a connection.

## Quick start

Use Python 3.11 or 3.12. Local development defaults to SQLite. The compiled CSS is included, so you only need Node.js when rebuilding styles.

```sh
git clone https://github.com/syncmee/fit-X.git
cd fit-X
python -m venv .venv
```

Activate the virtual environment. On the first run, copy the example configuration.

| Shell | Activate | Create `.env` |
| --- | --- | --- |
| PowerShell | `.\.venv\Scripts\Activate.ps1` | `Copy-Item .env.example .env` |
| macOS or Linux | `source .venv/bin/activate` | `cp .env.example .env` |

Set `SECRET_KEY` in `.env` to a private random value. Leave the provider and delivery keys empty for a local test. The Flask app creates missing tables on startup.

```sh
python -m pip install -r requirements.txt
python -m flask --app main seed-content
python -m flask --app main seed-challenges
python -m flask --app main run
```

Open [localhost](http://127.0.0.1:5000/login) and create an account. The seed commands populate the food and exercise catalogues and create draft challenges with badges.

### Admin

After creating a local account, replace `you@example.com` with its email address.

```sh
python -m flask --app main promote-user you@example.com
```

Open **Settings → Admin** or visit [/admin/](http://127.0.0.1:5000/admin/). Manage users, exercises, foods, challenges and announcements, or review coach activity. To remove access, run the same command with `--revoke`.

## Configuration

Start with [the example environment](.env.example). The application reads settings in [app/config.py](app/config.py).

| Purpose | Variables |
| --- | --- |
| Runtime and public origin | `FLASK_ENV`, `SECRET_KEY`, `SITE_URL` |
| Storage | `DATABASE_URL` for PostgreSQL, otherwise `instance/userdata.db`. Use `RATELIMIT_STORAGE_URI` for shared Redis counters. |
| Coach providers | `GEMINI_API_KEY`, `GEMINI_MODEL`, `GROQ_API_KEY`, `GROQ_MODEL` |
| Google sign-in | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`. Register the callback at `/auth/google/callback` on each origin. |
| Email | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_APP_PASSWORD`, `SMTP_FROM` |
| Web push | `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, `VAPID_CONTACT` |
| Scheduled jobs | `CRON_SECRET` on the server, `FITX_CRON_SECRET` and `FITX_APP_URL` in GitHub Actions |

## Development

```sh
python -m unittest discover -s tests -v
npm ci
npm run build:css
```

Commit the generated `static/css/app.css` alongside changes to Tailwind classes. CI runs the Python suite, checks that the stylesheet matches a fresh build and verifies that the food audit leaves the curated data intact.

- [Architecture and routes](docs/PROJECT_ARCHITECTURE.md) covers request handling, coach actions, data and the PWA.
- [Design system](docs/DESIGN_SYSTEM.md) covers shared controls, mobile layout and motion.
- [Food data audit](scripts/audit_foods.py) regenerates the local report with `python -I scripts/audit_foods.py`. Run `python -I scripts/apply_audit_fixes.py` to generate `food_data_fixes.candidate.json`. Review individual differences against [the curated catalogue](app/data/food_data_fixes.json) and rerun the food tests before accepting changes.

## Deployment

The [Procfile](Procfile) runs `main:app` with Gunicorn. The live Render service deploys from `master`.

1. Install `requirements.txt` and set `FLASK_ENV=production`, `SECRET_KEY`, `SITE_URL`, `DATABASE_URL` and `RATELIMIT_STORAGE_URI`. The app expects HTTPS behind a single trusted proxy.
2. Review [database migrations](migrations/versions) against the target database before upgrading. Seed content and challenges on a new installation.
3. For scheduled jobs, set `FITX_APP_URL` to the service origin and match `FITX_CRON_SECRET` to the server’s `CRON_SECRET`. The [reminder job](.github/workflows/workout-reminders.yml) runs every ten minutes and [challenge maintenance](.github/workflows/daily-challenges.yml) runs daily.
4. For static asset releases, bump the cache version in [sw.js](static/sw.js) and the fallback asset version in [config.py](app/config.py). Render uses the deployed commit for asset URLs.

## Contributing

Keep changes focused. Include the tests you ran and mobile screenshots for visible changes. Use sample accounts in screenshots and keep credentials, local databases and personal logs out of Git.
