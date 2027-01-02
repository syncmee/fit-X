# fiT-X architecture

[Project overview](../README.md) · [Design system](DESIGN_SYSTEM.md) · [Deployment](../README.md#deployment)

[main.py](../main.py) exports `app` for Gunicorn and starts the development server when run directly. [The application factory](../app/__init__.py) configures SQLAlchemy, Flask-Login, OAuth, request limits and template helpers. Importing the application initializes the configured database. Use a separate database for local tests and maintenance scripts.

## Request flow

| Area | Entry points | Responsibilities |
| --- | --- | --- |
| Accounts | [routes.py](../app/routes.py), [validation.py](../app/validation.py) | Email and Google sign-in, onboarding, public pages and the root-scoped service worker |
| Dashboard | [dashboard.py](../app/dashboard.py), [responses.py](../app/responses.py) | Authenticated views, coach messages, profile changes, meal and workout actions |
| Coach | [coach/](../app/coach) | Prompt construction, provider requests, rule-based parsing and applying structured actions |
| Nutrition | [foods.py](../app/foods.py), [meal_preview.py](../app/meal_preview.py) | Catalogue matching, portions, meal review and validation |
| Training | [activities.py](../app/activities.py), [plans.py](../app/plans.py) | Activity matching and session plans |
| Progress | [health.py](../app/health.py), [challenges.py](../app/challenges.py) | Health estimates, challenge progress and badge awards |
| Reminders | [cron.py](../app/cron.py), [emails.py](../app/emails.py), [push.py](../app/push.py) | Scheduled delivery and maintenance |
| Administration | [admin.py](../app/admin.py), [admin.js](../static/admin.js) | Role checks, account actions, content management, analytics and announcements |

### Browser and server

Flask renders [dashboard.html](../templates/dashboard.html) with [view partials](../templates/_dashboard_views.html) and [chart configuration](../templates/_dashboard_charts.html). Tab changes happen locally. Dashboard mutations use [dashboard-actions.js](../static/dashboard-actions.js) and [dashboard-coach.js](../static/dashboard-coach.js). After a save, `refreshDashboardData()` fetches new server-rendered sections and updates the chart data. It leaves the live chat and draft in place. [Dashboard section tests](../tests/test_dashboard_sections.py) check the agreement between the template and the refresh list.

Admin navigation fetches server-rendered HTML and replaces the navigation and main region. CSV exports and announcement previews use normal browser navigation.

## Route reference

The browser uses a session cookie. [CSRF validation](../app/security.py) checks the `csrf_token` form field or `X-CSRFToken` header on writes. Enhanced forms use `X-Requested-With: fetch`. Response formats vary by route.

[Siri and MCP](voice-mcp.md) use a separate [bearer-only blueprint](../app/voice.py). Key management stays in the signed-in dashboard with CSRF protection. Both clients share the same daily targets, meal validation and per-user duplicate checks. Neither client can run general Coach actions.

| Method | Route | Result |
| --- | --- | --- |
| GET, POST | `/login`, `/onboarding` | Render or submit a form. Successful enhanced submissions return `ok` and `destination`. |
| GET | `/auth/google`, `/auth/google/callback`, `/logout` | OAuth and session redirects |
| GET | `/dashboard` | Redirect to sign-in or onboarding if needed, otherwise render the app |
| POST | `/settings/voice-key` | Generate, replace or revoke the signed-in user's key |
| POST | `/api/v1/food` | Add a whole meal once using an `Idempotency-Key` header |
| GET | `/api/v1/today` | Return calories and macros eaten and remaining |
| POST | `/mcp` | Discover and call `log_food` and `get_today` |
| POST | `/coach/message` | Accept `message` and return `ok`, `reply` and `action` to enhanced clients |
| GET | `/meals/search` | Query the catalogue or retrieve previous meals |
| POST | `/meals/preview`, `/meals/confirm` | Preview a description, then validate and save the reviewed items |
| POST | `/meals/add`, `/meals/<id>/delete`, `/water/add` | Add a manual meal, remove an entry or log water |
| POST | `/workouts/<id>/edit`, `/workouts/<id>/done`, `/workouts/<id>/delete` | Reschedule, complete or remove a session |
| POST | `/settings/profile`, `/settings/reminders`, `/settings/nudges`, `/profile/timezone` | Update profile, preferences or local offset |
| POST | `/push/subscribe`, `/push/unsubscribe` | Manage device subscriptions |
| POST | `/challenges/<id>/join`, `/challenges/<id>/leave` | Change challenge participation |
| GET, POST | `/admin/` and subroutes | Manage users, exercises, food, challenges, coach monitoring and announcements |

### Coach actions

The server first checks for a training-environment reply or a confident catalogue match. Available AI providers share a deadline. Gemini is tried first, then Groq. The rules parser handles supported requests when provider calls are unavailable.

[Meal parsing](../app/meal_preview.py) groups foods by meal and checks every portion before a Coach write. A pending question stores the original foods and missing field in the latest assistant message for that user. A short reply can complete it for 15 minutes within the same fiT-X day. Another request, cancellation or expiry ends that exchange. The meal editor provides its own slot and uses the same product conversion.

[Portion checks](../app/portions.py) choose a method for each food. A packaged item takes precedence over a delivery source. The local catalogue provides estimates for home recipes and whole foods. Drinks need a measured volume, processed foods may need preparation details, and restaurant or takeaway items need a size. For measured items outside the catalogue, provider estimates must preserve the requested measure. Restaurant menus and delivery services have no live integration.

Packaged foods and supplements use total grams. With a known size, multiply the count by grams per unit, then scale the label nutrients by grams eaten divided by label grams. An explicit total skips multiplication. A product's unit_grams can hold separate piece, serving, scoop and price-specific weights such as “packet ₹10”. Only populate a price key for a verified product and size. A missing label can be supplied in chat as kcal, protein, carbohydrate and fat per 100 g. Cooked noodle values cannot price a dry packet.

[Indian packet lookup](../app/packet_lookup.py) checks the exact product alias and MRP in the [pack catalogue](../app/data/indian_packets.json). User-supplied weights take priority, followed by configured product weights. Retailer matches are estimates because sizes can vary by region and batch. The quote is saved in the pending meal so a refresh cannot change it between replies. Different flavours need separate aliases. Verify the net weight, MRP and per-100-g nutrition before adding a product.

For the two Kellogg’s listings, a background request rechecks the selected product title, MRP and weight on first use, then at most daily per worker after success. Only the fixed public listing URLs are requested. No chat data is sent. The first request uses the bundled estimate. Failures keep the previous estimate and allow retry after 15 minutes. A changed MRP blocks that match. Other products use the sourced catalogue only.

The provider response is internal. For example, a request to schedule a run can produce the following structure.

```json
{
  "reply": "I scheduled a 30-minute run for tomorrow at 7 AM.",
  "actions": [
    {
      "type": "schedule_workout",
      "title": "Run",
      "days_ahead": 1,
      "time_24h": "07:00",
      "duration_minutes": 30
    }
  ]
}
```

[actions.py](../app/coach/actions.py) handles `log_weight`, `log_meal`, `log_water`, `schedule_workout`, `complete_workout` and `join_challenge`. The browser queues messages to preserve conversation order. For forms that supply `idempotency_key`, reuse the same token when retrying the same request. A user-scoped database constraint prevents a second application of a claimed token across workers.

## Storage and jobs

[models.py](../app/models.py) defines the account, activity records, coach history, catalogue, challenges, subscriptions and administrative audit log. The default development database is SQLite. Production uses PostgreSQL through `DATABASE_URL`.

- **Time.** [timeutil.py](../app/timeutil.py) uses the browser-reported offset for activity timestamps. Use `effective_date` and `day_bounds` for the 04:30 local rollover.
- **Schema.** Startup creates missing tables and applies compatibility changes. Check the target database and the [migration history](../migrations/versions) before applying `python -m flask --app main db upgrade`. Creating tables and recording an Alembic revision are separate operations.
- **Jobs.** GitHub Actions calls `GET /cron/send-reminders` and `GET /cron/daily-challenges` with the `X-Cron-Secret` header. The first checks workouts, challenge reminders and engagement nudges. The second handles challenge state transitions and expired windows.

## Installed app

[The manifest](../static/manifest.json) opens `/dashboard`. [The registration script](../templates/_pwa.html) checks for updates on return to the foreground. [The launch overlay](../templates/_launch.html) runs once per eligible standalone window. [The service worker](../static/sw.js) fetches navigations from the server and falls back to the public offline page. Its caches hold static assets and selected font and chart resources. Dashboard HTML and personal records are excluded.

## Historical reports

- [Mobile Lighthouse measurements](lighthouse/phase-d-results.md)
- [SEO audit from September 2026](audits/seo-2026-09-29/FULL-AUDIT-REPORT.md)

These reports describe the builds measured at the time.
