"""A configured Cirra credential is private, bounded, and never silently omitted."""

import os
import unittest
from unittest.mock import patch

from taskmaster import cirra, config, sources
from tests.helpers import FIXTURES, Workspace
from tests.test_cirra import PR_HEAD, _Route, serve

TOKEN = "taskmaster-reader-test-" + "a" * 48
ENV = "TASKMASTER_TEST_CIRRA_TOKEN"


class ReaderCredentials(Workspace):
    def setUp(self):
        super().setUp()
        self.received = []
        received = self.received

        class AuthRoute(_Route):
            def do_GET(self):
                received.append(self.headers.get("Authorization"))
                if received[-1] != "Bearer " + TOKEN:
                    self.send_error(401)
                    return
                super().do_GET()

        self.url = serve(self, FIXTURES / "cirra" / "recorded", AuthRoute)

    def live_store(self, **credential):
        path = self.config(audit={"mode": "live", "url": self.url, **credential})
        return config.load(path).objectives[0].audit_store

    def test_environment_reference_authenticates_each_request(self):
        store = self.live_store(token_env=ENV)
        with patch.dict(os.environ, {ENV: TOKEN}):
            result = cirra.read(store, [PR_HEAD])
        self.assertTrue(result.audits)
        self.assertGreater(len(self.received), 2)
        self.assertEqual(set(self.received), {"Bearer " + TOKEN})
        self.assertNotIn(TOKEN, repr(result))

    def test_private_token_file_authenticates(self):
        path = self.tmp / "credential"
        path.write_text(TOKEN + "\r\n", encoding="ascii", newline="")
        path.chmod(0o600)
        result = cirra.read(self.live_store(token_file=str(path)), [PR_HEAD])
        self.assertTrue(result.audits)
        self.assertEqual(set(self.received), {"Bearer " + TOKEN})

    def test_absent_optional_auth_remains_compatible_with_older_reader(self):
        self.url = serve(self, FIXTURES / "cirra" / "recorded")
        self.assertTrue(cirra.read(self.live_store(), [PR_HEAD]).audits)

    def test_configured_missing_env_never_sends_an_anonymous_request(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(sources.SourceError) as error:
                cirra.read(self.live_store(token_env=ENV), [PR_HEAD])
        self.assertEqual(error.exception.code, "optional_source_unavailable")
        self.assertEqual(self.received, [])

    def test_configured_bad_file_never_sends_an_anonymous_request(self):
        path = self.tmp / "credential"
        for content in (None, "", "short", "a" * 4096, TOKEN + "\ninjected"):
            with self.subTest(content_length=None if content is None else len(content)):
                if content is not None:
                    path.write_text(content, encoding="ascii")
                    path.chmod(0o600)
                with self.assertRaises(sources.SourceError) as error:
                    cirra.read(self.live_store(token_file=str(path)), [PR_HEAD])
                self.assertNotIn(str(path), str(error.exception))
                self.assertNotIn(TOKEN, str(error.exception))
                self.assertEqual(self.received, [])

    def test_token_file_cannot_be_a_symlink(self):
        original, link = self.tmp / "credential", self.tmp / "link"
        original.write_text(TOKEN, encoding="ascii")
        original.chmod(0o600)
        try:
            link.symlink_to(original)
        except OSError:
            self.skipTest("file symlinks are unavailable")
        with self.assertRaises(sources.SourceError):
            cirra.read(self.live_store(token_file=str(link)), [PR_HEAD])
        self.assertEqual(self.received, [])

    @unittest.skipUnless(os.name == "posix", "POSIX permission boundary")
    def test_public_or_writable_token_file_is_refused(self):
        path = self.tmp / "credential"
        path.write_text(TOKEN, encoding="ascii")
        for mode in (0o644, 0o660, 0o700):
            with self.subTest(mode=mode):
                path.chmod(mode)
                with self.assertRaises(sources.SourceError):
                    cirra.read(self.live_store(token_file=str(path)), [PR_HEAD])
        self.assertEqual(self.received, [])

    def test_provider_refusal_does_not_retry_without_auth(self):
        with patch.dict(os.environ, {ENV: "b" * 64}):
            with self.assertRaises(sources.SourceError) as error:
                cirra.read(self.live_store(token_env=ENV), [PR_HEAD])
        self.assertEqual(error.exception.code, "optional_source_unavailable")
        self.assertEqual(self.received, ["Bearer " + "b" * 64])

    def test_credential_references_are_validated(self):
        for fields in ({"token_env": ""}, {"token_env": "bad\nname"},
                       {"token_file": ""}, {"token_env": ENV, "token_file": "credential"}):
            with self.subTest(fields=fields), self.assertRaises(config.ConfigError):
                self.live_store(**fields)
        with self.assertRaises(config.ConfigError):
            config.load(self.config(audit={"mode": "saved_snapshot", "path": "recorded",
                                          "manifest": "manifest.json", "token_env": ENV}))

    def test_binding_tracks_credential_reference_without_reading_its_value(self):
        first = config.load(self.config(audit={"mode": "live", "url": self.url}))
        second = config.load(self.config(audit={"mode": "live", "url": self.url,
                                               "token_env": ENV}))
        with patch.dict(os.environ, {ENV: TOKEN}):
            third = config.load(self.config(audit={"mode": "live", "url": self.url,
                                                  "token_env": ENV}))
        self.assertNotEqual(first.objectives[0].binding_sha256, second.objectives[0].binding_sha256)
        self.assertEqual(second.objectives[0].binding_sha256, third.objectives[0].binding_sha256)
