# Sleep Health hosted classroom demo

This package is an independent deployment. It does not include a Mac database, demo passwords, private sleep entries, or a session secret. The included `nhanes_seed.sqlite` has the public survey data and empty application tables. It stays untouched; the start command creates a writable copy for the hosted instance.

## 1. Upload the package to GitHub

Extract the ZIP. Upload the **contents** of the `sleep_health_deploy` folder into the root of the private GitHub repository. In GitHub's web uploader, keep the `templates` and `static` folders intact. Confirm `app.py`, `requirements.txt`, `start.sh`, and `nhanes_seed.sqlite` are visible at the top level after committing. Do not upload the ZIP itself, an existing Mac database, or any secrets.

## 2. Create the Render web service

In Render, choose **New → Web Service**, connect the private repository, and choose the Python runtime. Leave Root Directory blank when the files are at the repository root.

| Setting | Value |
|---|---|
| Build Command | `pip install -r requirements.txt` |
| Start Command | `sh start.sh` |
| Health Check Path | `/login` |

Add these environment variables in Render before deploying:

| Variable | Value |
|---|---|
| `SLEEP_SECRET_KEY` | A fresh random secret (32+ characters); not a demo password |
| `SLEEP_HTTPS` | `1` |
| `DEMO_PATIENT_PASSWORD` | A fresh random password for `patient@example.test` |
| `DEMO_CLINICIAN_PASSWORD` | A different fresh random password for `clinician@example.test` |
| `DEMO_ADMINISTRATOR_PASSWORD` | A different fresh random password for `admin@example.test` |
| `DEMO_RESEARCHER_PASSWORD` | A different fresh random password for `researcher@example.test` |

Each role password must have 16–256 characters. Use your password manager, or run `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'` separately for each value. Paste the values directly into Render, not into GitHub or chat. The deployment will stop if any required setting is missing.

For a short free demo, do not set `SLEEP_DATABASE`. Render can erase the writable SQLite copy when the service restarts, redeploys, or spins down. The app will recreate it and re-provision the role accounts from the environment, but any submitted demo entries will be lost. For persistent demo entries, attach a paid disk at `/var/data` and set `SLEEP_DATABASE=/var/data/sleep_health.sqlite`.

## 3. Verify before sharing

Once the service is live, open its HTTPS address on your phone with Wi-Fi off or in a private browser window. Check that the sign-in screen opens, a hosted demo account works, and logged-out visitors cannot access the dashboards. Share the link and only the appropriate demo account's credentials separately. All users of a shared demo account can see entries made by that account. Enter only fictional data and turn off the hosted service when the class demo ends.

This is a classroom deployment, not a clinical service. The app landing page is public, but the four role dashboards still require a login. No national prevalence, diagnosis, or risk score is produced.

Render documentation: [Deploy Flask](https://render.com/docs/deploy-flask), [Environment variables](https://render.com/docs/configure-environment-variables), and [Persistent disks](https://render.com/docs/disks).
