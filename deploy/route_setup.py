#!/usr/bin/env python3
"""Set up the password-protected route map on the public analyzer. Run it yourself, on your PC:

    python deploy/route_setup.py                  # everything (first time, or to start over)
    python deploy/route_setup.py --password-only  # just a new password

It asks for the password twice (nothing shows as you type), then:
  1. makes a new track key and stores it as the CARPI_TRACK_KEY secret of the carpi-data repo (with the
     GitHub CLI, `gh`), so its Action can seal the trimmed tracks (deploy/publish.py);
  2. makes a long random ntfy topic for the login alerts and shows it: subscribe to it in the ntfy app;
  3. writes deploy/build/render.env (git-ignored) with CARPI_TRACK_KEY, CARPI_ROUTE_PASSWORD (salted hash)
     and CARPI_NTFY. In Render: your service > Environment > Add from .env, paste it, Save. Then delete
     the file. The route map appears after the next publish (Actions > Publish analyzer > Run workflow).
The key is never printed. Starting over makes a new key and topic: re-subscribe in ntfy.
"""
import argparse
import getpass as _getpass
import secrets
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from carpi_app import route_login, sealed  # noqa: E402

REPO = "YurySergeev/carpi-data"
OUT = HERE / "build" / "render.env"
MIN_LEN = 8


def ask_password(getpass):
    first = getpass("Route map password (on your resume): ")
    if len(first) < MIN_LEN:
        print(f"Use at least {MIN_LEN} characters.")
        return None
    if getpass("Again: ") != first:
        print("The two didn't match; nothing changed.")
        return None
    return first


def write_env(path, values):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# For Render: service > Environment > Add from .env. Delete this file afterwards."]
    path.write_text("\n".join(lines + [f"{k}={v}" for k, v in values.items()]) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def main(argv=None, getpass=_getpass.getpass, run=subprocess.run, ask=input):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--password-only", action="store_true", help="only a new password (same key and topic)")
    ap.add_argument("--repo", default=REPO, help=f"repo that gets the key as a secret (default {REPO})")
    ap.add_argument("--out", type=Path, default=OUT, help="where to write the Render settings")
    a = ap.parse_args(argv)

    password = ask_password(getpass)
    if password is None:
        return 1
    values = {"CARPI_ROUTE_PASSWORD": route_login.hash_password(password)}
    if a.password_only:
        write_env(a.out, values)
        print(f"Wrote {a.out}: add it in Render (Environment > Add from .env), then delete the file.")
        return 0

    key = sealed.new_key()
    topic = "carpi-" + secrets.token_urlsafe(18).replace("_", "-").lower()
    r = run(["gh", "secret", "set", "CARPI_TRACK_KEY", "--repo", a.repo], input=key, text=True, capture_output=True)
    if r.returncode:
        print(f"Couldn't store the key on {a.repo}: {(r.stderr or r.stdout).strip()}\n"
              "Nothing was written. Check `gh auth status` and run this again.")
        return 1
    values = {"CARPI_TRACK_KEY": key, **values, "CARPI_NTFY": f"https://ntfy.sh/{topic}"}
    write_env(a.out, values)
    print(f"Stored the track key as a secret on {a.repo}.\n"
          f"Wrote {a.out}.\n\n"
          f"1. In the ntfy app: Subscribe to topic > {topic}  (server ntfy.sh)\n"
          f"2. Render: your service > Environment > Add from .env > paste the file > Save. Then delete the file.\n"
          f"3. GitHub: {a.repo} > Actions > Publish analyzer > Run workflow (or wait for the next upload).")
    if ask("Send a test alert now? [y/N] ").strip().lower().startswith("y"):
        ok = route_login.deliver(values["CARPI_NTFY"], "Test from route_setup.py: alerts work")
        print("Sent: it should be on your phone." if ok else "The test alert didn't go out (see above).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
