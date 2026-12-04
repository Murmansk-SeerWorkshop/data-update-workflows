from io import BytesIO
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from scripts import catch_up_dispatch as dispatch


class CatchUpOfficialVersionTests(unittest.TestCase):
    def test_timeout_retries_and_reads_fresh_version(self):
        with (
            patch.object(
                dispatch,
                "urlopen",
                side_effect=[
                    URLError(TimeoutError("connect timed out")),
                    BytesIO(b"20261204165006\n"),
                ],
            ) as open_url,
            patch.object(dispatch.time, "sleep") as sleep,
            patch.object(dispatch.time, "time_ns", side_effect=[10, 11]),
        ):
            self.assertEqual(dispatch.current_official(), "20261204165006")
        self.assertEqual(
            [call.args[0].rsplit("=", 1)[1] for call in open_url.call_args_list],
            ["10", "11"],
        )
        sleep.assert_called_once_with(1)

    def test_nonretryable_status_or_invalid_body_is_never_retried(self):
        responses = (
            HTTPError(dispatch.VERSION_URL, 403, "forbidden", None, None),
            BytesIO(b"unexpected response"),
        )
        for response in responses:
            with (
                self.subTest(response=response),
                patch.object(dispatch, "urlopen", side_effect=[response]) as open_url,
            ):
                with self.assertRaises((HTTPError, ValueError)):
                    dispatch.current_official()
                open_url.assert_called_once()
