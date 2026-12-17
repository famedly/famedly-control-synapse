# Copyright (C) 2026 Famedly
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.
import json
import tempfile
from collections.abc import Coroutine
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from parameterized import parameterized
from synapse.server import HomeServer
from synapse.util.clock import Clock
from twisted.internet.defer import Deferred, ensureDeferred
from twisted.internet.testing import MemoryReactor
from twisted.trial import unittest
from twisted.web.resource import Resource
from twisted.web.server import Request, Site

from famedly_control_synapse.client import (
    FamedlyControlClient,
    FamedlyControlError,
    FamedlyUnknownSyncTokenError,
)
from famedly_control_synapse.config import FamedlyControlConfig
from tests.utils.module_api_testcase import ModuleApiTestCase
from tests.utils.server import FakeTransport

GROUP_ID = "0b6a5d43-35f6-4b5d-9a5e-2f3b0c1a8e11"


def _config(api_url: str, token_file: str, host: str | None = None):
    return FamedlyControlConfig(
        famedly_control={"api_url": api_url, "token_file": token_file, "host": host},
        auth_provider="https://idp.example.com",
        admin_user="admin",
    )


def _make_client(api_url: str):
    token_file = Path(tempfile.mkdtemp()) / "token"
    token_file.write_text("test_token")
    api = MagicMock()
    api.http_client = MagicMock()
    api.http_client.post_json_get_json = AsyncMock()
    return api, FamedlyControlClient(api, _config(api_url, str(token_file)))


class TestClientUrlConstruction(unittest.TestCase):
    """Ensure the client builds endpoint URLs without double slashes."""

    api_urls_with_path = [
        "http://api.example.com/famedlyControl",
        "http://api.example.com/famedlyControl/",
    ]

    api_urls_bare_domain = [
        "http://api.example.com",
        "http://api.example.com/",
    ]

    def test_get_group_members_url_with_path(self):
        for api_url in self.api_urls_with_path:
            api, client = _make_client(api_url)
            api.http_client.post_json_get_json.return_value = {"members": []}
            self.successResultOf(ensureDeferred(client.get_group_members("some_group")))

            called_uri = api.http_client.post_json_get_json.call_args[0][0]
            self.assertEqual(
                called_uri,
                "http://api.example.com/famedlyControl/get_group_members",
                f"Failed for api_url={api_url!r}",
            )

    def test_get_group_members_url_bare_domain(self):
        for api_url in self.api_urls_bare_domain:
            api, client = _make_client(api_url)
            api.http_client.post_json_get_json.return_value = {"members": []}
            self.successResultOf(ensureDeferred(client.get_group_members("some_group")))

            called_uri = api.http_client.post_json_get_json.call_args[0][0]
            self.assertEqual(
                called_uri,
                "http://api.example.com/get_group_members",
                f"Failed for api_url={api_url!r}",
            )

    def test_get_all_groups_diffs_url_with_path(self):
        for api_url in self.api_urls_with_path:
            api, client = _make_client(api_url)
            api.http_client.post_json_get_json.return_value = {
                "next_sync": "1",
                "data": {},
            }
            self.successResultOf(ensureDeferred(client.get_all_groups_diffs(sync=None)))

            called_uri = api.http_client.post_json_get_json.call_args[0][0]
            self.assertEqual(
                called_uri,
                "http://api.example.com/famedlyControl/get_all_groups_diffs",
                f"Failed for api_url={api_url!r}",
            )

    def test_get_all_groups_diffs_url_bare_domain(self):
        for api_url in self.api_urls_bare_domain:
            api, client = _make_client(api_url)
            api.http_client.post_json_get_json.return_value = {
                "next_sync": "1",
                "data": {},
            }
            self.successResultOf(ensureDeferred(client.get_all_groups_diffs(sync=None)))

            called_uri = api.http_client.post_json_get_json.call_args[0][0]
            self.assertEqual(
                called_uri,
                "http://api.example.com/get_all_groups_diffs",
                f"Failed for api_url={api_url!r}",
            )


class _Backend(Resource):
    """Answers every POST with the response set last and records the requests."""

    isLeaf = True
    status: int
    body: Any
    content_type: bytes

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[tuple[Request, Any]] = []

    def render_POST(self, request: Request) -> bytes:
        self.requests.append((request, json.loads(request.content.read())))
        request.setResponseCode(self.status)
        request.setHeader(b"Content-Type", self.content_type)
        return json.dumps(self.body).encode()


class TestClientResponse(ModuleApiTestCase):
    """The client against a real HTTP server, as the backend answers."""

    def prepare(self, reactor: MemoryReactor, clock: Clock, homeserver: HomeServer):
        super().prepare(reactor, clock, homeserver)
        self.token_file = Path(tempfile.mkdtemp()) / "token"
        self.token_file.write_text("token-1\n")
        self.reactor.lookups["fc.famedly-control.svc"] = "10.1.2.3"
        self.backend = _Backend()
        self.client = FamedlyControlClient(
            self.module_api,
            _config(
                "http://fc.famedly-control.svc:8080/fc/group_membership_diff",
                str(self.token_file),
                host="example.org",
            ),
        )

    def _serve(
        self,
        call: Coroutine[Any, Any, Any],
        status: int,
        body: Any,
        content_type: bytes = b"application/json",
    ) -> Deferred:
        """Start `call` and let the backend answer it with `status` and `body`."""
        self.backend.status = status
        self.backend.body = body
        self.backend.content_type = content_type
        d = ensureDeferred(call)
        self.pump()
        # A later request reuses the pooled connection.
        if self.reactor.tcpClients:
            host, port, factory = self.reactor.tcpClients.pop()[:3]
            assert (host, port) == ("10.1.2.3", 8080)
            client = factory.buildProtocol(None)
            server = Site(self.backend, reactor=self.reactor).buildProtocol(None)
            server.makeConnection(FakeTransport(client, self.reactor, server))  # type: ignore[call-arg]
            client.makeConnection(FakeTransport(server, self.reactor, client))  # type: ignore[call-arg]
        # Synapse's body producer runs on the fake clock, a tick after 0.
        self.pump(by=0.1)
        return d

    def _problem(self, call, code: str, status: int, **extra: Any):
        problem = {
            "type": f"urn:famedly-control:{code}",
            "title": code.replace("-", " "),
            "status": status,
            **extra,
        }
        return self._serve(call, status, problem, b"application/problem+json")

    def test_request_carries_host_token_and_body(self) -> None:
        d = self._serve(
            self.client.get_group_members(GROUP_ID),
            200,
            {"members": [{"user_id": "user1"}, {"user_id": "user2"}]},
        )

        assert self.get_success(d) == ["user1", "user2"]
        [(request, body)] = self.backend.requests
        assert request.path == b"/fc/group_membership_diff/get_group_members"
        assert request.requestHeaders.getRawHeaders(b"host") == [b"example.org"]
        assert request.requestHeaders.getRawHeaders(b"authorization") == [
            b"Bearer token-1"
        ]
        assert body == {"group_id": GROUP_ID}

    def test_get_all_groups_diffs(self) -> None:
        d = self._serve(
            self.client.get_all_groups_diffs(sync="7", timeout=30),
            200,
            {"next_sync": "8", "data": {GROUP_ID: [{"user_id": "u", "action": "Add"}]}},
        )

        response = self.get_success(d)
        assert response.next_sync == "8"
        assert response.data[GROUP_ID][0].external_user_id == "u"
        assert self.backend.requests[0][1] == {"timeout": 30, "sync": "7"}

    def test_after_unauthorized_the_next_request_reads_the_file_again(self) -> None:
        d = self._problem(self.client.get_group_members(GROUP_ID), "unauthorized", 401)
        assert self.get_failure(d, FamedlyControlError).value.code == 401

        self.token_file.write_text("token-2")
        d = self._serve(self.client.get_group_members(GROUP_ID), 200, {"members": []})

        self.get_success(d)
        assert self.backend.requests[1][0].requestHeaders.getRawHeaders(
            b"authorization"
        ) == [b"Bearer token-2"]

    @parameterized.expand([("missing", None), ("empty", " \n")])
    def test_unusable_token_file_fails_the_request(self, _, content) -> None:
        if content is None:
            self.token_file.unlink()
        else:
            self.token_file.write_text(content)

        failure = self.get_failure(
            self.client.get_group_members(GROUP_ID), FamedlyControlError
        )

        assert failure.value.code == 500
        assert self.reactor.tcpClients == []

    def test_unknown_sync_token_resets_the_sync(self) -> None:
        d = self._problem(
            self.client.get_all_groups_diffs(sync="1"), "unknown-sync-token", 422
        )
        self.get_failure(d, FamedlyUnknownSyncTokenError)

    @parameterized.expand(
        [("forbidden", 403), ("unauthorized", 401), ("internal", 500)]
    )
    def test_problem_keeps_its_status(self, code, status) -> None:
        d = self._problem(self.client.get_group_members(GROUP_ID), code, status)

        failure = self.get_failure(d, FamedlyControlError)
        assert failure.value.code == status
        assert failure.value.msg == f"Famedly Control API: {code}"

    def test_invalid_request_names_its_errors(self) -> None:
        errors = [{"path": "group_id", "error": "not a UUID"}]
        d = self._problem(
            self.client.get_group_members(GROUP_ID),
            "invalid-request",
            422,
            errors=errors,
        )

        failure = self.get_failure(d, FamedlyControlError)
        assert failure.value.code == 422
        assert failure.value.msg == f"Famedly Control API: invalid-request {errors}"

    def test_error_without_problem_keeps_its_status(self) -> None:
        d = self._serve(
            self.client.get_group_members(GROUP_ID), 502, "Bad Gateway", b"text/plain"
        )

        failure = self.get_failure(d, FamedlyControlError)
        assert failure.value.code == 502
        assert failure.value.msg == "Famedly Control API: Bad Gateway"

    def test_unexpected_success_body(self) -> None:
        d = self._serve(
            self.client.get_group_members(GROUP_ID), 200, {"members": "not_a_list"}
        )

        failure = self.get_failure(d, FamedlyControlError)
        assert failure.value.code == 502
        assert failure.value.msg.startswith(
            "Famedly Control API: Unexpected response format"
        )

    def test_request_fail_with_generic_exception(self) -> None:
        self.client.http_client.post_json_get_json = AsyncMock(  # type: ignore[method-assign]
            side_effect=RuntimeError("something broke")
        )
        failure = self.get_failure(
            self.client.get_group_members(GROUP_ID), FamedlyControlError
        )
        assert failure.value.code == 500
        assert (
            failure.value.msg
            == "Famedly Control API: Unexpected error: something broke"
        )
