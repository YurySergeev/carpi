"""deploy/route_setup.py: makes the route map's secrets on Yury's PC (never shown in chat), stores the key
as a carpi-data GitHub secret, and writes the settings for Render."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy"))
import route_setup  # noqa: E402

from carpi_app import route_login, sealed  # noqa: E402


class Gh:
    def __init__(self, code=0):
        self.calls, self.code = [], code

    def __call__(self, args, input=None, text=None, capture_output=None):
        self.calls.append((args, input))

        class R:
            returncode = self.code
            stdout, stderr = "", "gh: not logged in" if self.code else ""
        return R()


def prompts(*answers):
    it = iter(answers)
    return lambda _prompt="": next(it)


def settings(path):
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if line and not line.startswith("#"))


def test_everything_is_made_and_the_key_goes_to_github(tmp_path, capsys):
    gh, out = Gh(), tmp_path / "render.env"
    code = route_setup.main(["--out", str(out)], getpass=prompts("resume-2026", "resume-2026"), run=gh,
                            ask=prompts("n"))
    assert code == 0
    env = settings(out)
    assert set(env) == {"CARPI_TRACK_KEY", "CARPI_ROUTE_PASSWORD", "CARPI_NTFY"}
    [(args, given)] = gh.calls
    assert args == ["gh", "secret", "set", "CARPI_TRACK_KEY", "--repo", "YurySergeev/carpi-data"]
    assert given == env["CARPI_TRACK_KEY"]
    sealed.seal({}, env["CARPI_TRACK_KEY"])                                    # a working key
    assert route_login.check_password("resume-2026", env["CARPI_ROUTE_PASSWORD"])
    assert env["CARPI_NTFY"].startswith("https://ntfy.sh/carpi-") and len(env["CARPI_NTFY"]) > 40
    shown = capsys.readouterr().out
    assert env["CARPI_NTFY"].rsplit("/", 1)[1] in shown                         # to subscribe to in the app
    assert env["CARPI_TRACK_KEY"] not in shown and "resume-2026" not in shown


def test_the_two_passwords_must_match_and_be_long_enough(tmp_path, capsys):
    out = tmp_path / "render.env"
    assert route_setup.main(["--out", str(out)], getpass=prompts("resume-2026", "resume-2027"), run=Gh(),
                            ask=prompts("n")) == 1
    assert route_setup.main(["--out", str(out)], getpass=prompts("short", "short"), run=Gh(), ask=prompts("n")) == 1
    assert not out.exists()
    err = capsys.readouterr().out
    assert "didn't match" in err and "at least 8" in err


def test_nothing_is_written_if_github_refuses(tmp_path, capsys):
    out = tmp_path / "render.env"
    assert route_setup.main(["--out", str(out)], getpass=prompts("resume-2026", "resume-2026"), run=Gh(code=1),
                            ask=prompts("n")) == 1
    assert not out.exists() and "gh: not logged in" in capsys.readouterr().out


def test_changing_only_the_password(tmp_path):
    gh, out = Gh(), tmp_path / "render.env"
    assert route_setup.main(["--out", str(out), "--password-only"], getpass=prompts("new-pass-1", "new-pass-1"),
                            run=gh, ask=prompts("n")) == 0
    assert gh.calls == [] and set(settings(out)) == {"CARPI_ROUTE_PASSWORD"}


def test_a_test_alert_on_request(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(route_setup.route_login, "deliver", lambda url, text: sent.append((url, text)) or True)
    out = tmp_path / "render.env"
    route_setup.main(["--out", str(out)], getpass=prompts("resume-2026", "resume-2026"), run=Gh(), ask=prompts("y"))
    assert sent and sent[0][0] == settings(out)["CARPI_NTFY"]
