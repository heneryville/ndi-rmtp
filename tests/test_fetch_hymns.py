import importlib.util
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("fetch_hymns", ROOT / "scripts" / "fetch-hymns.py")
fh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fh)

FIXTURE = (ROOT / "tests" / "fixtures" / "hymn_page.html").read_text()
ACC = ("https://assets.churchofjesuschrist.org/da/7b/da7b733762af4ef874b7a25c250a085c3f0df7d6/"
       "come_come_ye_saints_accompaniment_eng.mp3")


def test_accompaniment_url_picks_accompaniment_not_vocal():
    assert fh.accompaniment_url(FIXTURE) == ACC


def test_accompaniment_url_none_when_absent():
    assert fh.accompaniment_url('{"assetType":"AUDIO_VOCAL_CONGREGATION","distributionUrl":"https://x/y.mp3"}') is None


def test_main_skips_existing(tmp_path, monkeypatch):
    lst = tmp_path / "hymns.txt"
    lst.write_text("# c\nhttps://example.org/songs/a\n")
    dest = tmp_path / "hymns"
    dest.mkdir()
    (dest / "come_come_ye_saints_accompaniment_eng.mp3").write_bytes(b"x")

    class Resp:
        def __init__(self, data):
            self.data = data
        def read(self):
            return self.data
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    calls = []

    def fake(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else req
        calls.append(url)
        assert url.endswith("/a"), f"unexpected download {url}"
        return Resp(FIXTURE.encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert fh.main(lst, dest) == 0
    assert calls == ["https://example.org/songs/a"]
