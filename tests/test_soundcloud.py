"""SoundCloud test source (2026-12-11): token, finding a seed, related tracks over pages, artist from metadata or an
"Artist - Title" title. Offline: requests is replaced by canned answers."""

import pytest

from music_hunter import sources


class Resp:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def track(urn, title, user="Uploader", ms=300_000, artist=None, isrc=None, access="playable"):
    return {"urn": urn, "title": title, "user": {"username": user}, "duration": ms, "metadata_artist": artist,
            "isrc": isrc, "access": access}


@pytest.fixture
def sc(monkeypatch):
    monkeypatch.setenv("SOUNDCLOUD_CLIENT_ID", "id")
    monkeypatch.setenv("SOUNDCLOUD_CLIENT_SECRET", "secret")
    monkeypatch.setitem(sources.CFG, "api_delay_seconds", 0)
    calls = {"token": 0, "get": []}
    pages = {
        "/tracks": {"collection": [track("sc:1", "Night Drive (Remix)", artist="Zed"),
                                   track("sc:2", "Zed - Night Drive", user="Some Label", ms=241_000),
                                   track("sc:3", "Zed - Night Drive", user="Fan", ms=180_000)]},
        "/tracks/sc:2/related": {"collection": [track("sc:2", "Zed - Night Drive"),
                                                track("sc:10", "Other - One", isrc="QZ1")],
                                 "next_href": "https://api.soundcloud.com/next-page"},
        "next-page": {"collection": [track("sc:11", "Two", user="Third", access="preview")], "next_href": None},
    }

    def post(url, **kw):
        assert url == sources.SOUNDCLOUD_AUTH and kw["auth"] == ("id", "secret")
        calls["token"] += 1
        return Resp({"access_token": "tok", "expires_in": 3600})

    def get(url, params=None, headers=None, **kw):
        assert headers["Authorization"] == "OAuth tok"
        calls["get"].append((url, params))
        key = "next-page" if url.endswith("next-page") else url.removeprefix(sources.SOUNDCLOUD_URL)
        return Resp(pages[key])

    monkeypatch.setattr(sources.requests, "post", post)
    monkeypatch.setattr(sources.requests, "get", get)
    client = sources.SoundCloud()
    client.calls = calls
    return client


def test_find_and_related(sc):
    seed = sc.find("Zed", "Night Drive", 240.0)
    # The remix is another song; the fan upload is too short; the label's upload is the seed.
    assert (seed.urn, seed.artist, seed.title, seed.duration_s) == ("sc:2", "Zed", "Night Drive", 241.0)
    related = sc.related(seed.urn)
    assert [(r.urn, r.artist, r.title, r.isrc, r.kind) for r in related] == [
        ("sc:10", "Other", "One", "QZ1", "playable"), ("sc:11", "Third", "Two", None, "preview")]
    assert sc.calls["token"] == 1                      # one token for the whole run
    assert sc.calls["get"][-1][1] is None              # the next page's link carries its own query


def test_needs_credentials(monkeypatch):
    monkeypatch.delenv("SOUNDCLOUD_CLIENT_ID", raising=False)
    monkeypatch.delenv("SOUNDCLOUD_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(sources, "load_env", lambda: None)
    with pytest.raises(RuntimeError, match="SOUNDCLOUD_CLIENT_ID"):
        sources.SoundCloud()
