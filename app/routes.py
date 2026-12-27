from flask import Blueprint, Response, current_app, flash, redirect, render_template, request, send_from_directory, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from secrets import token_urlsafe
from sqlalchemy import func, or_, select

from .extensions import db, limiter, oauth
from .models import GoogleIdentity, User, WeightLog
from .seo import LLMS_TXT, ROBOTS_TXT, SITEMAP_LASTMOD, SITEMAP_PAGES, SITE_URL
from .security import clear_login_failures, login_blocked_for_email, record_login_failure
from .validation import validate_login_form, validate_onboarding_form, validate_signup_form

main_bp = Blueprint("main", __name__)


@main_bp.route("/robots.txt")
def robots_txt():
    # Plain text on purpose: crawlers expect text/plain at the root.
    return Response(ROBOTS_TXT, mimetype="text/plain")


@main_bp.route("/sitemap.xml")
def sitemap_xml():
    urls = "\n".join(
        f"    <url>\n        <loc>{SITE_URL}{path}</loc>\n"
        f"        <lastmod>{SITEMAP_LASTMOD}</lastmod>\n    </url>"
        for path in SITEMAP_PAGES
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}\n</urlset>\n"
    )
    return Response(xml, mimetype="application/xml")


@main_bp.route("/llms.txt")
def llms_txt():
    # Optional AI-discovery file (no Google Search effect; may help other agents).
    return Response(LLMS_TXT, mimetype="text/plain")


def _flash_errors(errors: list[str]) -> None:
    for error in errors:
        flash(error, "error")


@main_bp.route("/")
def homepage():
    return render_template("homepage.html")


@main_bp.route("/sw.js")
def service_worker():
    # Served from the site root so the worker's scope is "/" — from /static/
    # it would only ever control /static/ and never the app pages. no-cache
    # so SW updates land immediately instead of waiting out the 24h cap.
    response = send_from_directory(current_app.static_folder, "sw.js")
    response.headers["Content-Type"] = "application/javascript"
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@main_bp.route("/google841e75738b84838b.html")
def google_site_verification():
    # Search Console ownership-proof file — must stay at the site root,
    # served verbatim, forever (removing it un-verifies the domain).
    return send_from_directory(current_app.static_folder, "google841e75738b84838b.html")


@main_bp.route("/privacy-policy")
def privacy_policy():
    return render_template("policy.html")


@main_bp.route("/terms-and-conditions")
def terms_and_conditions():
    return render_template("terms-condition.html")


@main_bp.route("/test")
def legacy_test_page():
    return redirect(url_for("main.homepage"))


def _entry_destination(endpoint: str):
    """Let enhanced forms navigate once, without fetching the next page first."""
    destination = url_for(endpoint)
    if request.method == "POST" and request.headers.get("X-Requested-With") == "fetch":
        return {"ok": True, "destination": destination}
    return redirect(destination)


@main_bp.route("/login", methods=["GET", "POST"])
# POST only: rendering the form should not consume an IP's attempt budget.
@limiter.limit("10 per minute", methods=["POST"]) if limiter is not None else (lambda view: view)
def login():
    if current_user.is_authenticated:
        # A remembered/restored session must not skip onboarding — finishing it
        # is the only thing standing between the user and a null profile.
        if not current_user.onboarding:
            return _entry_destination("main.onboarding")
        return _entry_destination("dashboard.dashboard")

    active_section = "signin"

    if request.method == "POST":
        # Unified auth UI: action=login|signup (legacy form_type=signin|signup also supported)
        action = request.form.get("action")
        form_type = request.form.get("form_type", "signin")

        if action in {"login", "signin"}:
            form_type = "signin"
        elif action == "signup":
            form_type = "signup"

        if form_type == "signup":
            active_section = "signup"
            cleaned_data, errors = validate_signup_form(request.form)
            if errors:
                _flash_errors(errors)
                return render_template("login.html", active_section=active_section), 400

            existing_user = db.session.execute(
                select(User).where(
                    or_(
                        func.lower(User.email) == cleaned_data["email"],
                        func.lower(User.name) == cleaned_data["name"].lower(),
                    )
                ).limit(1)
            ).scalar_one_or_none()

            if existing_user is not None:
                flash("That email or username is already registered.", "error")
                return render_template("login.html", active_section=active_section), 409

            new_user = User(
                name=cleaned_data["name"],
                email=cleaned_data["email"],
                onboarding=False,
            )
            new_user.set_password(cleaned_data["password"])
            db.session.add(new_user)
            db.session.commit()

            login_user(new_user, remember=True)
            session.permanent = True
            return _entry_destination("main.onboarding")

        cleaned_data, errors = validate_login_form(request.form)
        if errors:
            _flash_errors(errors)
            return render_template("login.html", active_section=active_section), 400

        user = db.session.execute(
            select(User).where(func.lower(User.email) == cleaned_data["email"])
        ).scalar_one_or_none()

        # Per-email failed-attempt counter: an attacker cycling IPs still hits
        # this, while one user's typos do not lock a shared office IP.
        if login_blocked_for_email(cleaned_data["email"]):
            flash("Too many failed sign-in attempts for this account. Please try again in 15 minutes.", "error")
            return render_template("login.html", active_section=active_section), 429

        if user is None or not user.check_password(cleaned_data["password"]):
            record_login_failure(cleaned_data["email"])
            flash("Invalid email or password.", "error")
            return render_template("login.html", active_section=active_section), 401

        # Admin-imposed account state (app/admin.py): suspended and banned
        # accounts cannot sign in. load_user also ends their existing sessions.
        if user.status != "active":
            flash(f"Your account is {user.status}. Contact support if this is a mistake.", "error")
            return render_template("login.html", active_section=active_section), 403

        # Persistent by default fixes standalone iOS PWA launches after an
        # inactive period; the checkbox remains accepted for old clients.
        login_user(user, remember=True)
        session.permanent = True
        clear_login_failures(cleaned_data["email"])

        if not user.onboarding:
            return _entry_destination("main.onboarding")

        return _entry_destination("dashboard.dashboard")

    return render_template("login.html", active_section=active_section)


@main_bp.route("/auth/google")
def google_login():
    if current_user.is_authenticated:
        if not current_user.onboarding:
            return redirect(url_for("main.onboarding"))
        return redirect(url_for("dashboard.dashboard"))
    if oauth is None or not current_app.config.get("GOOGLE_CLIENT_ID"):
        flash("Google sign-in isn't configured yet.", "error")
        return redirect(url_for("main.login"))
    redirect_uri = url_for("main.google_callback", _external=True)
    return oauth.google.authorize_redirect(redirect_uri)


@main_bp.route("/auth/google/callback")
def google_callback():
    if oauth is None or not current_app.config.get("GOOGLE_CLIENT_ID"):
        return redirect(url_for("main.login"))
    try:
        token = oauth.google.authorize_access_token()
    except Exception:
        flash("Google sign-in was cancelled or failed. Try again.", "error")
        return redirect(url_for("main.login"))

    profile = token.get("userinfo") or {}
    user = _find_or_create_google_user(profile)
    if user is None:
        flash("Your Google account's email isn't verified, so it can't be linked.", "error")
        return redirect(url_for("main.login"))
    if user.status != "active":
        flash(f"Your account is {user.status}. Contact support if this is a mistake.", "error")
        return redirect(url_for("main.login"))

    login_user(user, remember=True)
    session.permanent = True
    if not user.onboarding:
        return redirect(url_for("main.onboarding"))
    return redirect(url_for("dashboard.dashboard"))


def _find_or_create_google_user(profile: dict) -> User | None:
    """Match a verified Google profile to a fiT-X account.

    Known Google identity -> that user. Known email (password account) -> link
    the identity to it, so existing users keep all their data. Otherwise a new
    account is created and goes through onboarding like everyone else.
    """
    google_id = str(profile.get("sub") or "")
    if not google_id:
        return None

    identity = db.session.execute(
        select(GoogleIdentity).where(GoogleIdentity.google_id == google_id)
    ).scalar_one_or_none()
    if identity:
        picture = profile.get("picture") or ""
        if picture and identity.picture_url != picture:
            identity.picture_url = picture
            db.session.commit()
        return identity.user

    email = (profile.get("email") or "").strip().lower()
    if not email or not profile.get("email_verified"):
        return None  # only verified Google emails may claim an account

    user = db.session.execute(
        select(User).where(func.lower(User.email) == email)
    ).scalar_one_or_none()

    if user is None:
        # Brand-new member: unique name derived from the email, onboarding pending.
        base_name = email.split("@", 1)[0][:70] or "member"
        name, suffix = base_name, 1
        while db.session.execute(select(User.id).where(User.name == name)).scalar_one_or_none() is not None:
            suffix += 1
            name = f"{base_name}-{suffix}"
        user = User(name=name, email=email, onboarding=False)
        # Unusable-by-design password: Google members sign in with Google.
        user.set_password(token_urlsafe(24))
        db.session.add(user)
        db.session.flush()

    db.session.add(
        GoogleIdentity(
            google_id=google_id,
            email=email,
            picture_url=profile.get("picture") or "",
            user_id=user.id,
        )
    )
    db.session.commit()
    return user


@main_bp.route("/onboarding", methods=["GET", "POST"])
@login_required
def onboarding():
    if request.method == "GET" and current_user.onboarding:
        return redirect(url_for("dashboard.dashboard"))

    if request.method == "POST":
        cleaned_data, errors = validate_onboarding_form(request.form)
        if errors:
            _flash_errors(errors)
            return redirect(url_for("main.onboarding"))

        current_user.gender = cleaned_data["gender"]
        current_user.age = cleaned_data["age"]
        current_user.height = cleaned_data["height"]
        current_user.weight = cleaned_data["weight"]
        current_user.start_weight = cleaned_data["weight"]
        current_user.target_weight = cleaned_data["target_weight"]
        current_user.activity_level = cleaned_data["activity_level"]
        current_user.goal = cleaned_data["goal"]
        current_user.pace = cleaned_data["pace"]
        if cleaned_data.get("training_environment"):
            current_user.training_environment = cleaned_data["training_environment"]
        current_user.onboarding = True

        # Capture the zone before the first weight log is stamped, so it lands
        # on the right fiT-X day even if the dashboard never loaded first.
        try:
            offset = int(request.form.get("tz_offset", ""))
        except ValueError:
            offset = None
        if offset is not None and current_user.tz_offset_minutes is None and -840 <= offset <= 840:
            current_user.tz_offset_minutes = offset

        if not current_user.logs:
            db.session.add(WeightLog(weight=cleaned_data["weight"], user=current_user))
            from .challenges import update_challenges
            from .timeutil import user_now as _user_now

            update_challenges(current_user, {"kind": "weight", "at": _user_now(current_user)})

        db.session.commit()
        flash("Your profile is ready. Welcome to your dashboard.", "success")
        return _entry_destination("dashboard.dashboard")

    return render_template("onboarding.html")


@main_bp.route("/logout")
@login_required
def logout():
    logout_user()
    flash("You have been logged out.", "success")
    return redirect(url_for("main.login"))
