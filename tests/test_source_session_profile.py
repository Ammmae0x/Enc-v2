"""Offline checks for experimental, exact-origin session profiles."""

import copy
import pickle
import unittest

from bot.utils.source_session_profile import (
    MAX_COOKIE_HEADER_BYTES,
    MAX_PROFILE_BYTES,
    MAX_PROFILE_RECORDS,
    MAX_PROFILE_TTL,
    ProfileRejected,
    parse_exact_origin_profile,
)


NOW = 2_000_000_000
ORIGIN = "https://media.example"
PREFIX = b"# Netscape HTTP Cookie File\n"


def record(
    domain="media.example",
    subdomains="FALSE",
    path="/",
    secure="TRUE",
    expires="0",
    name="test_auth",
    value="SYNTHETIC_VALUE",
):
    return "\t".join(
        (domain, subdomains, path, secure, expires, name, value)
    ).encode("ascii") + b"\n"


def load(payload=PREFIX + record(), origin=ORIGIN, expiry=NOW + 600):
    return parse_exact_origin_profile(
        origin, payload, now=NOW, expires_at=expiry
    )


class SourceSessionProfileTests(unittest.TestCase):
    def test_exact_https_origin_only(self):
        session = load()
        self.assertEqual(
            session.cookie_header_for(ORIGIN + "/video", now=NOW),
            "test_auth=SYNTHETIC_VALUE",
        )
        for url in (
            "http://media.example/",
            "https://media.example:444/",
            "https://other.example/",
            "https://sub.media.example/",
            "https://evilmedia.example/",
            "https://media.example.evil.example/",
            "https://media.example./",
            "https://media.example@evil.example/",
            "https://evil.example@media.example/",
            "https://media.example\\@evil.example/",
            "https://MEDIA.EXAMPLE/",
            "//media.example/",
            "https://media.example/\n",
            "https://media.example:99999/",
            "https://[::1]/",
        ):
            with self.subTest(url=url):
                self.assertIsNone(session.cookie_header_for(url, now=NOW))
        self.assertIsNotNone(
            session.cookie_header_for("https://media.example:443/", now=NOW)
        )

    def test_profile_scope_is_rebuilt_after_redirects(self):
        session = load()
        requests = [
            ORIGIN + "/watch",
            "https://cdn.example/video",
            "http://media.example/watch",
            ORIGIN + "/manifest",
            "https://sub.media.example/chunk",
        ]
        headers = [
            session.cookie_header_for(url, now=NOW) for url in requests
        ]
        self.assertEqual([value is not None for value in headers], [True, False, False, True, False])

    def test_final_dispatch_has_no_ambient_headers_or_cross_origin_requests(self):
        profile = load()
        first = profile.request_headers_for(
            ORIGIN + "/watch", now=NOW, byte_range=(0, 1023)
        )
        self.assertEqual(first, {
            "Cookie": "test_auth=SYNTHETIC_VALUE",
            "Accept-Encoding": "identity",
            "Range": "bytes=0-1023",
        })
        # A mutable prior request cannot taint a newly built dispatch.
        first["Authorization"] = "SYNTHETIC_STALE"
        first["Cookie"] = "SYNTHETIC_OTHER"
        self.assertEqual(profile.request_headers_for(ORIGIN, now=NOW), {
            "Cookie": "test_auth=SYNTHETIC_VALUE",
            "Accept-Encoding": "identity",
        })
        for target in ("https://cdn.example/media", "http://media.example/media",
                       "https://sub.media.example/media", "https://media.example:444/media"):
            self.assertIsNone(profile.request_headers_for(target, now=NOW))
        self.assertIsNone(profile.request_headers_for(ORIGIN, now=NOW + 600))
        for invalid in ((-1, 0), (2, 1), (True, 2), (0, 2**63), "0-9"):
            self.assertIsNone(
                profile.request_headers_for(ORIGIN, now=NOW, byte_range=invalid)
            )
        with self.assertRaises(TypeError):
            profile.request_headers_for(
                ORIGIN, now=NOW, headers={"Cookie": "SYNTHETIC_STALE"}
            )

    def test_host_and_secure_cookie_constraints(self):
        for kwargs in (
            {"domain": ".media.example"},
            {"domain": "sub.media.example"},
            {"domain": "other.example"},
            {"domain": "MEDIA.EXAMPLE"},
            {"subdomains": "TRUE"},
            {"secure": "FALSE"},
            {"path": "unscoped"},
            {"name": "bad name"},
            {"value": "bad;value"},
            {"expires": "-1"},
            {"expires": str(NOW)},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ProfileRejected):
                load(PREFIX + record(**kwargs))

    def test_expiry_and_clock_rewind(self):
        session = load(PREFIX + record(expires=str(NOW + 10)))
        self.assertIsNotNone(session.cookie_header_for(ORIGIN, now=NOW + 9))
        for current in (NOW + 10, NOW + 600, NOW - 1, float("nan"), float("inf"), 10**1000):
            self.assertIsNone(session.cookie_header_for(ORIGIN, now=current))
        session = load()
        self.assertIsNone(session.cookie_header_for(ORIGIN, now=NOW + 600))
        for expiry in (NOW, NOW - 1, NOW + MAX_PROFILE_TTL + 1, float("nan"), True):
            with self.assertRaises(ProfileRejected):
                load(expiry=expiry)

    def test_path_boundary_and_order(self):
        session = load(
            PREFIX + record(path="/")
            + record(path="/watch", name="path_auth", value="SYNTHETIC_PATH")
        )
        self.assertEqual(
            session.cookie_header_for(ORIGIN + "/watch/file", now=NOW),
            "path_auth=SYNTHETIC_PATH; test_auth=SYNTHETIC_VALUE",
        )
        self.assertEqual(
            session.cookie_header_for(ORIGIN + "/watcher", now=NOW),
            "test_auth=SYNTHETIC_VALUE",
        )

    def test_httponly_metadata_and_crlf(self):
        session = load((PREFIX + b"#HttpOnly_" + record()).replace(b"\n", b"\r\n"))
        self.assertIsNotNone(session.cookie_header_for(ORIGIN, now=NOW))

    def test_overbound_and_malformed_files(self):
        for payload in (
            b"",
            b"x" * (MAX_PROFILE_BYTES + 1),
            b"wrong header\n" + record(),
            PREFIX,
            PREFIX + record() + record(),
            PREFIX + b"\xff",
            PREFIX + record(value="S" * MAX_COOKIE_HEADER_BYTES),
            PREFIX + b"".join(record(name=f"c{i}") for i in range(MAX_PROFILE_RECORDS + 1)),
            PREFIX + b"malformed\v" + record(),
        ):
            with self.subTest(length=len(payload)), self.assertRaises(ProfileRejected):
                load(payload)

    def test_origins_must_be_explicit_canonical_https(self):
        for origin in (
            "https://media.example/",
            "https://media.example?token=secret",
            "http://media.example",
            "https://media.example:8443",
            "https://localhost",
            "https://media.local",
            "https://127.0.0.1",
        ):
            with self.assertRaises(ProfileRejected):
                load(origin=origin)

    def test_errors_repr_and_serialization_do_not_expose_values(self):
        with self.assertRaises(ProfileRejected) as caught:
            load(PREFIX + record(value="SYNTHETIC_SECRET;forged"))
        self.assertNotIn("SYNTHETIC_SECRET", str(caught.exception))
        session = load()
        self.assertNotIn("SYNTHETIC_VALUE", repr(session))
        for operation in (pickle.dumps, copy.deepcopy):
            with self.assertRaises(TypeError):
                operation(session)


if __name__ == "__main__":
    unittest.main()
