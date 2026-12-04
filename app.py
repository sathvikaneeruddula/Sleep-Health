"""Local classroom demo for the NHANES sleep-health database."""
import csv
import io
import math
import os
import re
from pathlib import Path
import secrets
import sqlite3
from collections import deque
from datetime import timedelta
from contextlib import closing
from functools import wraps
from threading import Lock
from time import monotonic

import click
from flask import Flask, Response, abort, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

ROOT = Path(__file__).resolve().parent
ROLES = ("patient", "clinician", "administrator", "researcher")
RESERVED_EMAILS = {
    "patient@example.test", "clinician@example.test",
    "admin@example.test", "researcher@example.test",
}
SIGNUP_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
NIGHTS = {0: "Never", 1: "Rarely (1–2 nights per week)",
          2: "Occasionally (3–4 nights per week)", 3: "Frequently (5+ nights per week)"}
FIELDS = (
    ("weekday_sleep_hours", "Weekday sleep hours", None),
    ("weekend_sleep_hours", "Weekend sleep hours", None),
    ("snoring_frequency", "Snoring frequency", NIGHTS),
    ("breathing_pause_frequency", "Snorting or breathing pauses", NIGHTS),
    ("told_doctor_sleep_trouble", "Ever told a doctor about trouble sleeping?", {1: "Yes", 2: "No"}),
    ("daytime_sleepiness", "Daytime sleepiness", {
        0: "Never", 1: "Rarely (once per month)", 2: "Sometimes (2–4 times per month)",
        3: "Often (5–15 times per month)", 4: "Almost always (16–30 times per month)",
    }),
)
KEYS = tuple(field[0] for field in FIELDS)
PATIENT_COMPARISON_FIELDS = tuple(FIELDS[i] for i in (2, 3, 5))
YES_NO = {1: "Yes", 2: "No"}
PROFILE_GROUPS = (
    ("Demographics", (
        ("age_years", "Age at screening", "RIDAGEYR", {80: "80 or older"}),
        ("sex", "Sex (survey field)", "RIAGENDR", {1: "Male", 2: "Female"}),
        ("race_ethnicity", "Race and Hispanic origin", "RIDRETH3", {
            1: "Mexican American", 2: "Other Hispanic", 3: "Non-Hispanic White",
            4: "Non-Hispanic Black", 6: "Non-Hispanic Asian", 7: "Other race, including multiracial",
        }),
    )),
    ("Sleep questionnaire", tuple(
        (key, label, source, options if options is not None else {2: "Less than 3 hours", 14: "14 hours or more"})
        for (key, label, options), source in zip(FIELDS, ("SLD012", "SLD013", "SLQ030", "SLQ040", "SLQ050", "SLQ120"))
    )),
    ("Body measurements", (
        ("bmi", "BMI (kg/m²)", "BMXBMI", {}), ("waist_cm", "Waist circumference (cm)", "BMXWAIST", {}),
    )),
    ("Diabetes questionnaire", (
        ("diabetes_status", "Told by a doctor you have diabetes", "DIQ010", {**YES_NO, 3: "Borderline"}),
        ("prediabetes_history", "Ever told you have prediabetes", "DIQ160", YES_NO),
        ("insulin_use", "Currently taking insulin", "DIQ050", YES_NO),
        ("diabetes_pills", "Takes diabetic pills to lower blood sugar", "DIQ070", YES_NO),
    )),
    ("Smoking questionnaire", (
        ("ever_100_cigarettes", "Smoked at least 100 cigarettes", "SMQ020", YES_NO),
        ("current_smoking", "Currently smokes cigarettes", "SMQ040", {1: "Every day", 2: "Some days", 3: "Not at all"}),
        ("age_started_regularly", "Age started smoking regularly", "SMD030", {0: "Never smoked regularly"}),
        ("days_smoked_past_30", "Days smoked in the past 30 days", "SMD641", {}),
        ("cigarettes_per_day_30", "Average cigarettes per day in the past 30 days", "SMD650",
         {1: "1 or less", 95: "95 or more"}),
    )),
)
MISSING_LABELS = {
    "refused": "Refused", "dont_know": "Don’t know", "not_applicable": "Not applicable",
    "no_component_record": "No record in this survey component", "unknown": "Missing (reason unknown)",
}
ADMIN_SUMMARY_SQL = """
WITH age_bands AS (
    SELECT CASE
               WHEN age_years <= 24 THEN 1
               WHEN age_years <= 44 THEN 2
               WHEN age_years <= 64 THEN 3
               ELSE 4
           END AS age_band,
           sex, snoring_frequency, breathing_pause_frequency, daytime_sleepiness
    FROM PARTICIPANT
    WHERE age_years >= 16
)
SELECT age_band, sex, COUNT(*) AS people,
       COUNT(CASE WHEN snoring_frequency = 3 THEN 1 END) AS snoring_count,
       COUNT(snoring_frequency) AS snoring_valid,
       COUNT(CASE WHEN breathing_pause_frequency = 3 THEN 1 END) AS pauses_count,
       COUNT(breathing_pause_frequency) AS pauses_valid,
       COUNT(CASE WHEN daytime_sleepiness >= 3 THEN 1 END) AS sleepiness_count,
       COUNT(daytime_sleepiness) AS sleepiness_valid
FROM age_bands
GROUP BY age_band, sex
ORDER BY age_band, sex
"""
AGE_BANDS = {1: "16–24", 2: "25–44", 3: "45–64", 4: "65+"}
SURVEY_SEX = {1: "Male", 2: "Female"}
RESEARCH_GROUPS = {
    "diabetes": ("Reported diabetes status", "diabetes_status", {1: "Yes", 2: "No", 3: "Borderline"}),
    "smoking": ("Current smoking status", "current_smoking", {1: "Every day", 2: "Some days", 3: "Not at all"}),
    "sex": ("Sex (survey field)", "sex", SURVEY_SEX),
}
RESEARCH_OUTCOMES = {
    "snoring": ("Frequent snoring", "snoring_frequency", 3, "Five or more nights per week."),
    "pauses": ("Frequent snorting or breathing pauses", "breathing_pause_frequency", 3, "Five or more nights per week."),
    "sleepiness": ("Daytime sleepiness often or almost always", "daytime_sleepiness", 3, "Five or more times per month."),
}


def research_summary(database, group_key, outcome_key):
    _, group_column, labels = RESEARCH_GROUPS[group_key]
    _, outcome_column, cutoff, _ = RESEARCH_OUTCOMES[outcome_key]
    # Identifiers come exclusively from these fixed application maps.
    # No user-supplied SQL runs, and the analytical query never reads app tables.
    query = f"""
        SELECT {group_column} AS group_code,
               COUNT(CASE WHEN {outcome_column} >= ? THEN 1 END) AS reporting,
               COUNT({outcome_column}) AS valid
        FROM PARTICIPANT
        WHERE age_years >= 20 AND {group_column} IS NOT NULL
        GROUP BY {group_column}
        ORDER BY {group_column}
    """
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as survey:
        results = survey.execute(query, (cutoff,)).fetchall()
    return [
        (labels[code], reporting, valid, f"{100 * reporting / valid:.1f}" if valid else "")
        for code, reporting, valid in results
    ]


def patient_comparisons(connection, entry):
    if entry is None:
        return []
    results = []
    for column, label, options in PATIENT_COMPARISON_FIELDS:
        answer = entry[column]
        if answer is None:
            results.append((label, None, None, None, None))
            continue
        # Column names are fixed by the app; the stored answer is bound as a parameter.
        valid, same_or_more = connection.execute(
            f"""SELECT COUNT({column}), COUNT(CASE WHEN {column} >= ? THEN 1 END)
                FROM PARTICIPANT""",
            (answer,),
        ).fetchone()
        percent = f"{100 * same_or_more / valid:.1f}" if valid else None
        results.append((label, options[answer], same_or_more, valid, percent))
    return results


def create_app(config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE=os.getenv("SLEEP_DATABASE", str(ROOT / "sleep_health.sqlite")),
        SECRET_KEY=os.getenv("SLEEP_SECRET_KEY"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("SLEEP_HTTPS") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=2),
        SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=16 * 1024,
        SIGNUP_POSTS_PER_MINUTE=10,
        LOGIN_POSTS_PER_MINUTE=40,
    )
    if config:
        app.config.update(config)
    if not app.config["SECRET_KEY"] or len(app.config["SECRET_KEY"]) < 32:
        raise RuntimeError("Set SLEEP_SECRET_KEY to a random secret of at least 32 characters.")
    dummy_hash = generate_password_hash(secrets.token_urlsafe(32))
    # This demo deploys a single worker. Service-wide caps bound expensive hashing.
    auth_attempts = {"signup": deque(), "login": deque()}
    auth_lock = Lock()

    def auth_retry_after(action, limit):
        with auth_lock:
            now = monotonic()
            attempts = auth_attempts[action]
            while attempts and now - attempts[0] >= 60:
                attempts.popleft()
            if len(attempts) >= limit:
                return max(1, math.ceil(60 - (now - attempts[0])))
            attempts.append(now)
        return None

    def db():
        if "db" not in g:
            uri = Path(app.config["DATABASE"]).resolve().as_uri()
            g.db = sqlite3.connect(uri + "?mode=rw", uri=True)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
        return g.db

    @app.teardown_appcontext
    def close_db(_error):
        if (connection := g.pop("db", None)) is not None:
            connection.close()

    @app.before_request
    def load_account_and_validate_form():
        g.account = None
        if (user_id := session.get("user_id")) is not None:
            g.account = db().execute(
                "SELECT user_id, display_name, role FROM APP_USER WHERE user_id = ?", (user_id,)
            ).fetchone()
            if g.account is None:
                session.clear()
        if request.method == "POST":
            expected = session.get("csrf")
            submitted = request.form.get("csrf", "")
            if not expected or not secrets.compare_digest(expected.encode(), submitted.encode()):
                abort(400, description="Form expired or invalid. Reload the page and try again.")
        session.setdefault("csrf", secrets.token_urlsafe(32))

    @app.after_request
    def prevent_caching(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    def role_required(role):
        def decorate(view):
            @wraps(view)
            def wrapped(*args, **kwargs):
                if g.account is None:
                    return redirect(url_for("login"))
                if g.account["role"] != role:
                    abort(403)
                return view(*args, **kwargs)
            return wrapped
        return decorate

    @app.get("/")
    def home():
        if g.account is None:
            return redirect(url_for("login"))
        if g.account["role"] == "patient":
            return redirect(url_for("patient"))
        if g.account["role"] == "clinician":
            return redirect(url_for("clinician"))
        if g.account["role"] == "administrator":
            return redirect(url_for("administrator"))
        if g.account["role"] == "researcher":
            return redirect(url_for("researcher"))
        return render_template("pending.html")

    def research_options():
        group = request.args.get("group", "diabetes")
        outcome = request.args.get("outcome", "snoring")
        if group not in RESEARCH_GROUPS or outcome not in RESEARCH_OUTCOMES:
            abort(400, description="Choose a listed group and outcome.")
        return group, outcome

    @app.get("/researcher")
    @role_required("researcher")
    def researcher():
        group, outcome = research_options()
        return render_template("researcher.html", group=group, outcome=outcome,
                               group_options=RESEARCH_GROUPS, outcome_options=RESEARCH_OUTCOMES,
                               rows=research_summary(app.config["DATABASE"], group, outcome))

    @app.get("/researcher/export")
    @role_required("researcher")
    def researcher_csv():
        group, outcome = research_options()
        rows = research_summary(app.config["DATABASE"], group, outcome)
        data = io.StringIO(newline="")
        writer = csv.writer(data)
        writer.writerow(("survey_cycle", "minimum_age", "group_by", "group", "outcome",
                         "reporting_count", "valid_answer_count", "percent_unweighted"))
        for label, reporting, valid, percent in rows:
            writer.writerow(("2017–2018", 20, RESEARCH_GROUPS[group][0], label,
                             RESEARCH_OUTCOMES[outcome][0], reporting, valid, percent))
        return Response(data.getvalue(), mimetype="text/csv", headers={
            "Content-Disposition": f'attachment; filename="nhanes_{group}_{outcome}.csv"'
        })

    @app.get("/administrator")
    @role_required("administrator")
    def administrator():
        # Only group-level results leave this fixed, read-only query.
        uri = Path(app.config["DATABASE"]).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as survey:
            survey.row_factory = sqlite3.Row
            rows = survey.execute(ADMIN_SUMMARY_SQL).fetchall()
        totals = {key: sum(row[key] for row in rows) for key in (
            "snoring_count", "snoring_valid", "pauses_count", "pauses_valid",
            "sleepiness_count", "sleepiness_valid",
        )}
        return render_template("administrator.html", rows=rows, age_bands=AGE_BANDS,
                               sex_labels=SURVEY_SEX, totals=totals)

    @app.get("/clinician")
    @role_required("clinician")
    def clinician():
        search = request.args.get("seqn")
        if search is None:
            return render_template("clinician.html")
        search = search.strip()
        if not re.fullmatch(r"[0-9]{1,12}", search) or int(search) == 0:
            return render_template("clinician.html", search=search[:12],
                                   error="Enter a positive participant ID (SEQN) using digits."), 400
        seqn = int(search)
        uri = Path(app.config["DATABASE"]).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as survey:
            survey.row_factory = sqlite3.Row
            columns = ", ".join(field[0] for _, fields in PROFILE_GROUPS for field in fields)
            profile = survey.execute(
                f"SELECT {columns} FROM PARTICIPANT WHERE participant_id = ?", (seqn,)
            ).fetchone()
            if profile is None:
                return render_template("clinician.html", search=search,
                                       error="No survey participant found with that SEQN."), 404
            readings = survey.execute(
                """SELECT reading_number, systolic_mmHg, diastolic_mmHg
                   FROM BLOOD_PRESSURE_READING WHERE participant_id = ? ORDER BY reading_number""",
                (seqn,),
            ).fetchall()
            reasons = dict(survey.execute(
                "SELECT source_variable, reason FROM SURVEY_MISSINGNESS WHERE participant_id = ?", (seqn,)
            ).fetchall())

        def show(value, source, options):
            if value is None:
                return MISSING_LABELS.get(reasons.get(source), "Not recorded")
            return options.get(value, value)

        groups = [
            (title, [(label, show(profile[key], source, options)) for key, label, source, options in fields])
            for title, fields in PROFILE_GROUPS
        ]
        blood_pressure = [
            (row["reading_number"],
             show(row["systolic_mmHg"], f"BPXSY{row['reading_number']}", {}),
             show(row["diastolic_mmHg"], f"BPXDI{row['reading_number']}", {}))
            for row in readings
        ]
        return render_template("clinician.html", search=search, seqn=seqn, groups=groups,
                               blood_pressure=blood_pressure)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.account is not None:
            return redirect(url_for("home"))
        if request.method == "GET":
            return render_template("login.html", created=request.args.get("created") == "1")
        if (retry := auth_retry_after("login", app.config["LOGIN_POSTS_PER_MINUTE"])) is not None:
            return render_template("login.html", error="Too many sign-in attempts. Try again in a minute."), 429, {
                "Retry-After": str(retry),
            }
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        account = db().execute(
            "SELECT user_id, password_hash FROM APP_USER WHERE email = ?", (email,)
        ).fetchone()
        if len(password) <= 256 and check_password_hash(
            account["password_hash"] if account else dummy_hash, password
        ) and account is not None:
            session.clear()
            session["user_id"] = account["user_id"]
            session["csrf"] = secrets.token_urlsafe(32)
            session.permanent = True
            return redirect(url_for("home"), code=303)
        return render_template("login.html", error="Invalid email or password."), 401

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if g.account is not None:
            return redirect(url_for("home"))
        if request.method == "GET":
            return render_template("register.html")
        email = request.form.get("email", "").strip().lower()
        name = request.form.get("display_name", "").strip()
        password = request.form.get("password", "")
        form = {"email": email[:254], "display_name": name[:100]}

        def registration_error(message, status=400):
            return render_template("register.html", error=message, **form), status

        if (retry := auth_retry_after("signup", app.config["SIGNUP_POSTS_PER_MINUTE"])) is not None:
            return render_template("register.html", error="Too many sign-up attempts. Try again in a minute.",
                                   **form), 429, {"Retry-After": str(retry)}
        if len(email) > 254 or not SIGNUP_EMAIL.fullmatch(email):
            return registration_error("Enter an email address in the format name@example.com.")
        if not 1 <= len(name) <= 100:
            return registration_error("Enter a display name or nickname up to 100 characters.")
        if not 16 <= len(password) <= 256 or len(password.strip()) < 16:
            return registration_error("Choose a password of at least 16 characters (up to 256).")
        if password != request.form.get("confirm_password", ""):
            return registration_error("The passwords do not match.")
        if request.form.get("demo_acknowledgment") != "yes":
            return registration_error("Confirm that you’ll use fictional sleep entries.")
        if email in RESERVED_EMAILS:
            return registration_error("Could not create an account with that email. Try signing in or use a different email.", 409)
        with db() as connection:
            created = connection.execute(
                """INSERT INTO APP_USER (email, password_hash, display_name, role)
                   VALUES (?, ?, ?, 'patient') ON CONFLICT(email) DO NOTHING""",
                (email, generate_password_hash(password), name),
            )
        if created.rowcount != 1:
            return registration_error("Could not create an account with that email. Try signing in or use a different email.", 409)
        session.clear()
        return redirect(url_for("login", created=1), code=303)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"), code=303)

    def render_patient(error=None, submitted=None, status=200):
        entries = db().execute(
            "SELECT * FROM USER_SLEEP_ENTRY WHERE user_id = ? ORDER BY entry_id DESC LIMIT 25",
            (g.account["user_id"],),
        ).fetchall()
        comparisons = patient_comparisons(db(), entries[0] if entries else None)
        return render_template(
            "patient.html", fields=FIELDS, entries=entries, comparisons=comparisons,
            error=error, submitted=submitted or {}, saved=request.args.get("saved") == "1",
        ), status

    @app.route("/patient", methods=["GET", "POST"])
    @role_required("patient")
    def patient():
        if request.method == "GET":
            return render_patient()
        submitted = {key: request.form.get(key, "").strip() for key in KEYS}
        values = []
        for key, label, options in FIELDS:
            raw = submitted[key]
            if not raw:
                values.append(None)
            elif options is None:
                try:
                    value = float(raw)
                    if not math.isfinite(value) or not 0 <= value <= 24:
                        raise ValueError
                except ValueError:
                    return render_patient(f"{label} must be between 0 and 24.", submitted, 400)
                values.append(value)
            elif raw in {str(code) for code in options}:
                values.append(int(raw))
            else:
                return render_patient(f"Select a valid response for {label}.", submitted, 400)
        if all(value is None for value in values):
            return render_patient("Enter at least one answer before saving.", submitted, 400)
        # Column names are application constants; the owner and all values are bound parameters.
        with db() as connection:
            connection.execute(
                f"INSERT INTO USER_SLEEP_ENTRY (user_id, {', '.join(KEYS)}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (g.account["user_id"], *values),
            )
        return redirect(url_for("patient", saved=1), code=303)

    @app.cli.command("create-user")
    @click.argument("email")
    @click.option("--name", required=True)
    @click.option("--role", type=click.Choice(ROLES), default="patient", show_default=True)
    @click.password_option(confirmation_prompt=True)
    def create_user(email, name, role, password):
        email, name = email.strip().lower(), name.strip()
        if len(email) > 254 or email.count("@") != 1 or not all(email.split("@")) or any(c.isspace() for c in email):
            raise click.ClickException("Enter a valid email address.")
        if not 1 <= len(name) <= 100 or not 12 <= len(password) <= 256:
            raise click.ClickException("Use a display name and a password of 12 to 256 characters.")
        try:
            with db() as connection:
                connection.execute(
                    "INSERT INTO APP_USER (email, password_hash, display_name, role) VALUES (?, ?, ?, ?)",
                    (email, generate_password_hash(password), name, role),
                )
        except sqlite3.IntegrityError as exc:
            raise click.ClickException("The account could not be created. The email may already exist.") from exc
        click.echo(f"Created {role} account for {email}.")

    return app
