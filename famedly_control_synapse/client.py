import logging
from http import HTTPStatus
from pathlib import Path
from typing import Final, Literal, TypeVar

from pydantic import BaseModel, Field, ValidationError
from synapse.api.errors import HttpResponseException
from synapse.module_api import ModuleApi
from synapse.module_api.errors import Codes, SynapseError
from synapse.types import JsonDict

from famedly_control_synapse.config import FamedlyControlConfig

logger = logging.getLogger(__name__)

_T = TypeVar("_T", bound=BaseModel)


class MembershipAction:
    """Action type for group membership changes."""

    ADD: Final = "Add"
    REM: Final = "Rem"


class DiffRecord(BaseModel):
    """One record from a diff for a group."""

    external_user_id: str = Field(alias="user_id")
    action: Literal["Add", "Rem"]  # Add: User was added, Rem: User was removed


class ManyGroupsDiffResponse(BaseModel):
    """Response containing multiple group diffs."""

    next_sync: str
    data: dict[str, list[DiffRecord]]  # Mapping from Group IDs to list of changes


class MemberInfo(BaseModel):
    """External User Id."""

    external_user_id: str = Field(alias="user_id")


class GroupMembersResponse(BaseModel):
    """Response containing list of group members."""

    members: list[MemberInfo]


class Problem(BaseModel):
    """A failure answer of the Famedly Control API (RFC 9457)."""

    type: str
    errors: list[dict[str, str]] = Field(default_factory=list)


_PROBLEM_TYPE_PREFIX = "urn:famedly-control:"


class FamedlyControlClient:
    def __init__(self, api: ModuleApi, config: FamedlyControlConfig):
        self.url = config.famedly_control.api_url.encoded_string().rstrip("/")
        self.http_client = api.http_client
        self._token_file = Path(config.famedly_control.token_file)
        self._host = config.famedly_control.host

    def _headers(self) -> dict[bytes, list[bytes]]:
        """The request headers, with the token the file holds now.

        The kubelet replaces the file before the token expires, so it is read for
        every request rather than kept.
        """
        try:
            token = self._token_file.read_text(encoding="utf-8").strip()
        except OSError as e:
            msg = f"Famedly Control API: cannot read token_file: {e}"
            logger.error(msg)
            raise FamedlyControlError(msg=msg) from e
        if not token:
            msg = f"Famedly Control API: token_file {self._token_file} is empty"
            logger.error(msg)
            raise FamedlyControlError(msg=msg)
        headers = {b"Authorization": [f"Bearer {token}".encode()]}
        if self._host:
            headers[b"Host"] = [self._host.encode()]
        return headers

    async def _request(self, uri: str, body: dict, model: type[_T]) -> _T:
        """POST to the Famedly Control API and return a validated response model.

        Args:
            uri: The full URI to POST to.
            body: The JSON body to include in the POST request.
            model: The Pydantic model class to validate the response against.

        Raises:
            FamedlyUnknownSyncTokenError: For specific error involving the requested 'sync' token. Triggers a sync loop
                reset.
            FamedlyControlError: For all error conditions (API errors, network
                failures, validation errors, or any other unexpected exception).
        """
        headers = self._headers()
        try:
            response = await self.http_client.post_json_get_json(
                uri, body, headers=headers
            )
        except HttpResponseException as e:
            try:
                problem = Problem.model_validate_json(e.response)
            except ValidationError:
                msg = f"Famedly Control API: {e.msg}"
            else:
                code = problem.type.removeprefix(_PROBLEM_TYPE_PREFIX)
                if code == "unknown-sync-token":
                    raise FamedlyUnknownSyncTokenError() from e
                msg = f"Famedly Control API: {code}"
                if problem.errors:
                    msg += f" {problem.errors}"
            logger.error(msg)
            raise FamedlyControlError(e.code, msg) from e
        except Exception as e:
            # Realistically, the known options here are RequestTimedOutError and ValueError. The second happens when it
            # is not parsable JSON. The first is a timeout on receiving the headers, not the body of the response.
            # XXX(jason): Is the timeout worth responding with a 504(Gateway Timeout) code?
            # This gets `None` as it will default to "M_UNKNOWN"
            errcode = Codes.NOT_JSON if isinstance(e, ValueError) else None
            msg = f"Famedly Control API: Unexpected error: {e}"
            logger.error(msg)
            raise FamedlyControlError(msg=msg, errcode=errcode) from e

        try:
            return model.model_validate(response)
        except ValidationError as e:
            msg = f"Famedly Control API: Unexpected response format: {response}"
            logger.error(msg + f"\n{e}")
            raise FamedlyControlError(HTTPStatus.BAD_GATEWAY, msg)

    async def get_group_members(self, group_id: str) -> list[str]:
        """Get the current members of a group.

        Args:
            group_id: The UUID of the group.

        Returns:
            List of external user IDs who are members of the group.

        Raises:
            FamedlyControlError: If the API returns an error or network failure occurs.
        """
        response = await self._request(
            self.url + "/get_group_members",
            {"group_id": group_id},
            GroupMembersResponse,
        )
        return [member.external_user_id for member in response.members]

    async def get_all_groups_diffs(
        self, sync: str | None, timeout: int = 30
    ) -> ManyGroupsDiffResponse:
        """Get group membership diffs for all known groups. Long polling.

        Warning: This can return a lot of data!

        Args:
            sync: Monotonically increasing sync token from previous response.
            timeout: How long to wait in seconds if response would be empty.

        Returns:
            ManyGroupsDiffResponse containing next_sync token and mapping of group diffs.

        Raises:
            FamedlyControlError: If the API returns an error or network failure occurs.
        """
        body: dict = {"timeout": timeout}
        if sync is not None:
            body["sync"] = sync
        return await self._request(
            self.url + "/get_all_groups_diffs",
            body,
            ManyGroupsDiffResponse,
        )


class FamedlyControlError(SynapseError):
    """Base exception for FamedlyControl API errors."""

    def __init__(
        self,
        code: int | None = None,
        msg: str | None = None,
        errcode: str | None = None,
        additional_fields: JsonDict | None = None,
    ):
        super().__init__(
            code or HTTPStatus.INTERNAL_SERVER_ERROR,
            msg or "An error occurred with the Famedly Control API",
            errcode=errcode or Codes.UNKNOWN,
            additional_fields=additional_fields,
        )


class FamedlyUnknownSyncTokenError(Exception):
    pass
