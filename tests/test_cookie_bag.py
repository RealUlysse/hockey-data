"""Yahoo sets the same cookie name once per domain; flattening breaks auth."""

import hockey_data.auth.session as session


def test_duplicate_names_survive_with_their_domain(monkeypatch):
    monkeypatch.setattr(
        session,
        "load_yahoo_cookies",
        lambda: [
            {"name": "SPTB", "value": "rw", "domain": ".pub-api-rw.fantasysports.yahoo.com"},
            {"name": "SPTB", "value": "hockey", "domain": ".hockey.fantasysports.yahoo.com"},
            {"name": "A3", "value": "auth", "domain": ".yahoo.com"},
        ],
    )
    bag = session.yahoo_cookie_bag()
    # `Cookies` est un Mapping nom -> valeur(s) : les vrais cookies sont dans .jar.
    values = {(c.name, c.domain, c.value) for c in bag.jar}
    assert ("SPTB", ".hockey.fantasysports.yahoo.com", "hockey") in values
    assert ("SPTB", ".pub-api-rw.fantasysports.yahoo.com", "rw") in values
    # Le dictionnaire plat, lui, n'en garde qu'un.
    assert len(session.yahoo_cookie_jar()) == 2


def test_empty_values_are_dropped(monkeypatch):
    monkeypatch.setattr(
        session,
        "load_yahoo_cookies",
        lambda: [{"name": "A3", "value": "", "domain": ".yahoo.com"}],
    )
    assert len(list(session.yahoo_cookie_bag().jar)) == 0
