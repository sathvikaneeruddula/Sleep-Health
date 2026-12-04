"""Initialize the separate hosted SQLite database before starting Gunicorn."""
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile


ROOT = Path(__file__).resolve().parent
SEED = ROOT / "nhanes_seed.sqlite"
ACCOUNTS = (
    ("patient", "patient@example.test", "Demo Patient"),
    ("clinician", "clinician@example.test", "Demo Clinician"),
    ("administrator", "admin@example.test", "Demo Administrator"),
    ("researcher", "researcher@example.test", "Demo Researcher"),
)
VALID_ROLES = {role for role, _, _ in ACCOUNTS}


def initialize_database(target):
    target = Path(target).resolve()
    if target == SEED.resolve():
        raise ValueError("Use a separate writable path for SLEEP_DATABASE, not the seed.")
    if target.exists():
        if not target.is_file():
            raise ValueError("SLEEP_DATABASE must name a SQLite file, not a directory.")
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
        staged = Path(temporary.name)
    try:
        shutil.copyfile(SEED, staged)
        # An existing database is never replaced, including on a restart.
        try:
            os.link(staged, target)
        except FileExistsError:
            pass
    finally:
        staged.unlink()
    return target


def hosted_settings(env):
    secret = env.get("SLEEP_SECRET_KEY", "")
    if len(secret) < 32:
        raise ValueError("Set SLEEP_SECRET_KEY to a randomly generated secret of at least 32 characters.")
    if env.get("SLEEP_HTTPS") != "1":
        raise ValueError("Set SLEEP_HTTPS=1 for the HTTPS-hosted demo.")
    passwords = {}
    for role in VALID_ROLES:
        key = f"DEMO_{role.upper()}_PASSWORD"
        password = env.get(key, "")
        if not 16 <= len(password) <= 256:
            raise ValueError(f"Set {key} to a fresh password of 16–256 characters.")
        passwords[role] = password
    if len(set(passwords.values())) != len(passwords) or secret in passwords.values():
        raise ValueError("Use a different password for every role, distinct from the session secret.")
    return passwords


def provision_accounts(target, passwords, generate, verify):
    uri = Path(target).resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        for role, email, display_name in ACCOUNTS:
            password = passwords[role]
            existing = db.execute(
                "SELECT role, password_hash FROM APP_USER WHERE email = ?", (email,)
            ).fetchone()
            if existing is None:
                db.execute(
                    "INSERT INTO APP_USER (email, password_hash, display_name, role) VALUES (?, ?, ?, ?)",
                    (email, generate(password), display_name, role),
                )
            else:
                if existing[0] != role:
                    raise ValueError("A hosted demo account does not have its expected role.")
                if not verify(existing[1], password):
                    db.execute("UPDATE APP_USER SET password_hash = ? WHERE email = ?",
                               (generate(password), email))


if __name__ == "__main__":
    from werkzeug.security import check_password_hash, generate_password_hash

    try:
        role_passwords = hosted_settings(os.environ)
        database = initialize_database(os.environ.get("SLEEP_DATABASE") or ROOT / "instance/sleep_health.sqlite")
        provision_accounts(database, role_passwords, generate_password_hash, check_password_hash)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise SystemExit(f"Hosted demo setup stopped: {exc}") from None
    print("Hosted demo database and four role accounts are ready.")
