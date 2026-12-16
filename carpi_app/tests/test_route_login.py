"""carpi_app/route_login.py: the public route map's password, its try limit, and the login alert."""
import pytest

from carpi_app import route_login as rl


def test_the_password_is_stored_salted_and_checked():
    stored = rl.hash_password("resume-2026", iterations=1000)
    assert stored.startswith("pbkdf2_sha256$1000$") and "resume-2026" not in stored
    assert rl.check_password("resume-2026", stored)
    assert not rl.check_password("resume-2027", stored) and not rl.check_password("", stored)
    assert rl.hash_password("resume-2026", iterations=1000) != stored             # a new salt each time


@pytest.mark.parametrize("stored", ["", None, "plain", "pbkdf2_sha256$x$y$z", "md5$1$aa$bb", "pbkdf2_sha256$1000$!!$!!"])
def test_a_missing_or_broken_setting_never_lets_anyone_in(stored):
    assert not rl.check_password("anything", stored)


def test_not_a_string_is_refused():
    assert not rl.check_password(None, rl.hash_password("x", iterations=1000))


def test_five_wrong_tries_per_address_then_wait():
    clock = [0.0]
    lim = rl.Limiter(now=lambda: clock[0])
    for _ in range(5):
        assert not lim.blocked("1.2.3.4")
        lim.fail("1.2.3.4")
    assert lim.blocked("1.2.3.4") and not lim.blocked("5.6.7.8")
    clock[0] = rl.TRY_WINDOW_S + 1
    assert not lim.blocked("1.2.3.4")


def test_the_visitors_address_comes_from_renders_proxy():
    assert rl.client_address({"X-Forwarded-For": "203.0.113.7, 10.0.0.1"}, "10.0.0.1") == "203.0.113.7"
    assert rl.client_address({}, "10.0.0.1") == "10.0.0.1" and rl.client_address({}, None) == "?"


@pytest.mark.parametrize("ua, words", [
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
     "Chrome on Windows"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 "
     "Edg/131.0", "Edge on Windows"),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 "
     "Mobile/15E148 Safari/604.1", "Safari on iPhone"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14.6; rv:133.0) Gecko/20100101 Firefox/133.0", "Firefox on Mac"),
    ("Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile "
     "Safari/537.36", "Chrome on Android"),
    ("Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)", "a bot"),
    ("", "an unknown browser"),
])
def test_the_browser_in_plain_words(ua, words):
    assert rl.browser(ua) == words


@pytest.mark.parametrize("ref, words", [
    ("https://www.linkedin.com/", "came from linkedin.com"),
    ("https://mail.google.com/mail/u/0/", "came from mail.google.com"),
    ("https://carpi-analyzer.onrender.com/", "typed or pasted the address"),
    ("", "typed or pasted the address"), (None, "typed or pasted the address"),
    ("not a url", "typed or pasted the address"),
])
def test_where_the_visitor_came_from(ref, words):
    assert rl.came_from(ref, "carpi-analyzer.onrender.com") == words


def test_the_alert_says_who_and_from_where_but_no_address():
    text = rl.alert_text("Mozilla/5.0 (Windows NT 10.0) Chrome/131.0 Safari/537.36", "https://www.linkedin.com/feed",
                         "carpi-analyzer.onrender.com")
    assert text == "Chrome on Windows · came from linkedin.com"


class Opener:
    def __init__(self, fail=False):
        self.requests, self.fail = [], fail

    def __call__(self, req, timeout=None):
        if self.fail:
            raise OSError("ntfy is down")
        self.requests.append((req, timeout))

        class R:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return R()


def test_the_alert_is_a_post_to_the_ntfy_topic():
    o = Opener()
    assert rl.deliver("https://ntfy.sh/carpi-abc", "Chrome on Windows · came from linkedin.com", opener=o)
    [(req, timeout)] = o.requests
    assert req.full_url == "https://ntfy.sh/carpi-abc" and req.get_method() == "POST" and timeout
    assert req.data.decode() == "Chrome on Windows · came from linkedin.com"
    assert req.get_header("Title") == rl.ALERT_TITLE and req.get_header("Tags")
    assert req.get_header("Content-type") == "text/plain; charset=utf-8"          # the "·" arrives intact


def test_a_failed_alert_never_breaks_the_login(capsys):
    assert rl.deliver("https://ntfy.sh/carpi-abc", "x", opener=Opener(fail=True)) is False
    assert "alert failed" in capsys.readouterr().out
    assert rl.deliver("", "x", opener=Opener()) is False                    # not set up: nothing sent
    t = rl.send_alert("https://ntfy.sh/carpi-abc", "x", opener=Opener(fail=True))
    t.join(5)
    assert not t.is_alive()


def test_the_session_secret_comes_from_the_track_key():
    a = rl.session_secret("a2V5LWtleS1rZXk=")
    assert a and a == rl.session_secret("a2V5LWtleS1rZXk=") and a != rl.session_secret("b3RoZXI=")
    assert "a2V5" not in a and rl.session_secret("") is None and rl.session_secret(None) is None
