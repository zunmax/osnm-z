"""OpenSea HTTP sessions, authentication, and bounded GraphQL requests."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.cookiejar import CookieJar
from typing import Any
from urllib.parse import urljoin, urlsplit

import h2.exceptions
import httpx
from eth_utils.address import is_address, is_same_address, to_checksum_address

from . import __version__, logging
from .config import (
    APP_ID,
    GRAPHQL_URL,
    HTTP_KEEPALIVE_EXPIRY_SECONDS,
    SITE_URL,
    OpenSeaConfig,
)
from .domain import ZERO_ADDRESS
from .json_codec import encode_json
from .opensea_protocol import (
    SIWE_STATEMENT,
    CollectionLocator,
    CollectionMetadata,
    EligibilitySnapshot,
    ErrorKind,
    MintTransactionAction,
    ProtocolError,
    create_siwe_message,
    decode_collection,
    decode_config_change_transaction_hashes,
    decode_eligibility,
    decode_graphql_envelope,
    decode_mint_action,
    decode_nonce_response,
    graphql_data,
    is_retryable_request_error,
    matching_collection_slug,
    validate_authentication_response,
    validate_slug,
)
from .scheduling import NANOSECONDS_PER_SECOND, utc_now_ns
from .signing import WalletSigner, WalletSignerError

CONNECTED_ACCOUNT_HINT_COOKIE = "connected-account-server-hint"
NONCE_RESPONSE_LIMIT = 4 * 1024
AUTH_RESPONSE_LIMIT = 64 * 1024
GRAPHQL_RESPONSE_LIMIT = 2 * 1024 * 1024
RETRY_AFTER_LIMIT_SECONDS = 10.0
# HTTPX must time out first: canceling a request leaves a silent HTTP/2 connection in use.
ACTION_TIMEOUT_MARGIN_SECONDS = 0.1
OPENSEA_REQUEST_TIMEOUT_FRACTION = 0.9
# OpenSea allows five mint-data requests, then one more every four seconds.
PRIVATE_REQUEST_BURST = 5
COLLECTION_QUERY = """
query MintCollectionMetadata($slug: String!) {
  collectionBySlug(slug: $slug) {
    __typename
    ... on Collection {
      slug
      address
      chain { identifier networkId }
    }
  }
  dropBySlug(slug: $slug) {
    __typename
    disabledReason
    identifier { contractAddress chain { identifier } }
    ... on Erc721SeaDropV1 {
      maxSupply
      totalSupply
    }
    stages {
      __typename
      uuid
      label
      stageType
      stageIndex
      startTime
      endTime
      maxTotalMintableByWallet
      price {
        token { unit symbol contractAddress chain { identifier } }
      }
    }
  }
}
"""
COLLECTION_SEARCH_QUERY = """
query MintCollectionSearch($query: String!) {
  collectionsByQuery(query: $query, limit: 50) {
    __typename
    slug
    address
    chain { identifier networkId }
  }
}
"""
ELIGIBILITY_QUERY = """
query DropEligibilityQuery($collectionSlug: String!, $address: Address!) {
  dropBySlug(slug: $collectionSlug) {
    __typename
    ... on Erc721SeaDropV1 { minterQuantityMinted(minter: $address) }
    accountStageEligibility {
      wallets {
        address
        quantityMinted
        stages {
          dropStageUuid
          isEligible
          maxTotalMintableByWallet
          price {
            token { unit symbol contractAddress chain { identifier } }
          }
        }
      }
    }
    stages {
      __typename
      uuid
      stageType
      stageIndex
      isEligible
      eligibleMinterAddress
      maxTotalMintableByWallet
      eligibleMaxTotalMintableByWallet
      eligiblePrice {
        token { unit symbol contractAddress chain { identifier } }
      }
    }
  }
}
"""
MINT_ACTION_QUERY = """
query MintActionTimelineQuery(
  $address: Address!
  $fromAssets: [AssetQuantityInput!]!
  $toAssets: [AssetQuantityInput!]!
  $recipient: Address
) {
  swap(
    address: $address
    fromAssets: $fromAssets
    toAssets: $toAssets
    recipient: $recipient
    action: MINT
  ) {
    actions {
      __typename
      ... on TransactionAction {
        transactionSubmissionData {
          to
          data
          value
        }
      }
    }
    errors { __typename }
  }
}
"""
DROP_CONFIG_CHANGES_QUERY = """
query DropConfigChangesQuery(
  $collectionSlug: String!
  $limit: Int!
  $after: Cursor
) {
  dropBySlug(slug: $collectionSlug) {
    configChangeHistory(limit: $limit, after: $after) {
      items {
        timestamp
        transactionHash
      }
    }
  }
}
"""
DROP_CONFIG_CHANGE_LIMIT = 20


class WalletOpenSeaClient:
    __slots__ = (
        "_action_timeout",
        "_app_id",
        "_attempts",
        "_authenticated_wallet",
        "_authentication_lock",
        "_client",
        "_clock_lead_range",
        "_eligibility_timeout",
        "_graphql_url",
        "_mint_data_clients",
        "_mint_data_requests",
        "_retry_interval_ms",
        "_site_url",
        "fastest_round_trip_ns",
    )

    def __init__(self, config: OpenSeaConfig) -> None:
        try:
            cookies = CookieJar()
            ssl_context = httpx.create_ssl_context()
            # httpcore can leave an answer unread while earlier requests on the same HTTP/2
            # connection still wait, so overlapping mint-data requests use separate connections.
            self._mint_data_clients = tuple(
                httpx.AsyncClient(
                    verify=ssl_context,
                    cookies=cookies,
                    timeout=config.request_timeout_ms / 1000,
                    limits=httpx.Limits(
                        max_connections=4,
                        max_keepalive_connections=4,
                        keepalive_expiry=HTTP_KEEPALIVE_EXPIRY_SECONDS,
                    ),
                    follow_redirects=False,
                    http2=True,
                    headers={"user-agent": f"osnm-z/{__version__}"},
                )
                for _ in range(PRIVATE_REQUEST_BURST)
            )
        except (TypeError, ValueError) as error:
            raise ProtocolError(ErrorKind.CLIENT) from error
        # The first client also carries every other request, so its connection is already open.
        self._client = self._mint_data_clients[0]
        self._mint_data_requests = [0] * len(self._mint_data_clients)
        self._site_url = SITE_URL
        self._graphql_url = GRAPHQL_URL
        self._app_id = APP_ID
        self._action_timeout = config.action_request_timeout_ms / 1000
        self._eligibility_timeout = config.eligibility_request_timeout_ms / 1000
        self._attempts = config.attempts
        self._retry_interval_ms = config.retry_interval_ms
        self._authenticated_wallet: str | None = None
        self._authentication_lock = asyncio.Lock()
        self._clock_lead_range = (-math.inf, math.inf)
        self.fastest_round_trip_ns = 0

    async def __aenter__(self) -> WalletOpenSeaClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await asyncio.gather(*(client.aclose() for client in self._mint_data_clients))

    def __repr__(self) -> str:
        return (
            f"WalletOpenSeaClient(site_url={self._site_url!r}, "
            f"graphql_url={self._graphql_url!r}, "
            f"is_authenticated={self._authenticated_wallet is not None}, ...)"
        )

    async def collection_metadata(
        self, slug: str, request_timeout_seconds: float | None = None
    ) -> CollectionMetadata:
        return await self._retry_request(
            "collection metadata",
            lambda: self._collection_metadata_once(slug, request_timeout_seconds),
        )

    async def config_change_transaction_hashes(
        self, slug: str, request_timeout_seconds: float
    ) -> tuple[str, ...]:
        """Return newest-first transaction hashes from OpenSea's drop history."""
        validate_slug(slug)
        data = await self._graphql(
            "DropConfigChangesQuery",
            DROP_CONFIG_CHANGES_QUERY,
            {"collectionSlug": slug, "limit": DROP_CONFIG_CHANGE_LIMIT, "after": None},
            slug,
            request_timeout_seconds,
        )
        return decode_config_change_transaction_hashes(data)

    async def _collection_metadata_once(
        self, slug: str, request_timeout: float | None
    ) -> CollectionMetadata:
        validate_slug(slug)
        data = await self._graphql(
            "MintCollectionMetadata", COLLECTION_QUERY, {"slug": slug}, slug, request_timeout
        )
        return decode_collection(data, slug)

    async def resolve_collection(
        self, locator: CollectionLocator, expected_chain_id: int
    ) -> CollectionMetadata:
        if locator.slug is not None:
            metadata = await self.collection_metadata(locator.slug)
            if metadata.network_id != expected_chain_id:
                raise ProtocolError(ErrorKind.COLLECTION_CHAIN_MISMATCH)
            return metadata
        if locator.contract is None:
            raise ProtocolError(ErrorKind.INVALID_COLLECTION_LOCATOR)
        contract = locator.contract
        data = await self._retry_request(
            "collection search",
            lambda: self._graphql(
                "MintCollectionSearch",
                COLLECTION_SEARCH_QUERY,
                {"query": to_checksum_address(contract)},
                "search",
            ),
        )
        slug = matching_collection_slug(data, contract, expected_chain_id)
        metadata = await self.collection_metadata(slug)
        if not is_same_address(metadata.address, contract) or (
            metadata.network_id != expected_chain_id
        ):
            raise ProtocolError(ErrorKind.COMPATIBILITY)
        return metadata

    async def authenticate(
        self,
        signer: WalletSigner,
        wallet: str,
        chain_id: int,
        slug: str,
        request_timeout_seconds: float | None = None,
    ) -> None:
        async with self._authentication_lock:
            await self._retry_request(
                "wallet authentication",
                lambda: self._authenticate_once(
                    signer, wallet, chain_id, slug, request_timeout_seconds
                ),
            )

    async def _authenticate_once(
        self,
        signer: WalletSigner,
        wallet: str,
        chain_id: int,
        slug: str,
        request_timeout: float | None,
    ) -> None:
        if chain_id <= 0 or not is_address(wallet):
            raise ProtocolError(ErrorKind.INVALID_PROTOCOL_VALUE)
        validate_slug(slug)
        self._set_connected_account_hint(wallet)
        collection_url = self._collection_url(slug)
        nonce = await self._request_nonce(collection_url, request_timeout)
        issued_at = (
            datetime.fromtimestamp(utc_now_ns() / NANOSECONDS_PER_SECOND, UTC)
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
        )
        address = to_checksum_address(wallet)
        domain = urlsplit(self._site_url).hostname
        if domain is None:
            raise ProtocolError(ErrorKind.COMPATIBILITY)
        message = create_siwe_message(domain, address, collection_url, chain_id, nonce, issued_at)
        if not is_same_address(signer.identity.address, wallet):
            raise ProtocolError(ErrorKind.INVALID_PROTOCOL_VALUE)
        try:
            signature = signer.sign_personal_message(message.encode())
        except WalletSignerError as error:
            raise ProtocolError(ErrorKind.SIGNING) from error
        body: dict[str, object] = {
            "message": {
                "domain": domain,
                "address": address,
                "statement": SIWE_STATEMENT,
                "uri": collection_url,
                "version": "1",
                "chainId": str(chain_id),
                "nonce": nonce,
                "issuedAt": issued_at,
                "accountType": "Ethereum",
            },
            "signature": signature,
            "chainArch": "EVM",
        }
        url = urljoin(self._site_url, "/__api/auth/siwe/verify")
        response = await self._send(
            url,
            headers={"origin": self._origin(), "referer": collection_url},
            body=body,
            request_timeout=request_timeout,
        )
        try:
            _validate_authentication_status(response)
            try:
                response_body = await _read_limited_body(response, AUTH_RESPONSE_LIMIT)
            except _BodyReadError as error:
                raise ProtocolError(ErrorKind.TRANSPORT) from error
        finally:
            await response.aclose()
        validate_authentication_response(response_body, wallet)
        self._authenticated_wallet = to_checksum_address(wallet)

    async def eligibility(self, slug: str, wallet: str) -> EligibilitySnapshot:
        snapshot = await self._retry_request(
            "wallet eligibility", lambda: self._eligibility_once(slug, wallet)
        )
        if snapshot.minter_quantity_minted is not None:
            return snapshot
        # Recheck an unknown count once during setup, without discarding usable eligibility.
        try:
            async with asyncio.timeout(self._eligibility_timeout):
                await asyncio.sleep(self._retry_interval_ms / 1000)
                return await self._eligibility_once(slug, wallet)
        except (ProtocolError, TimeoutError):
            return snapshot

    async def _eligibility_once(self, slug: str, wallet: str) -> EligibilitySnapshot:
        self._require_session(wallet)
        validate_slug(slug)
        data = await self._graphql(
            "DropEligibilityQuery",
            ELIGIBILITY_QUERY,
            {"address": wallet.lower(), "collectionSlug": slug},
            slug,
            self._eligibility_timeout,
        )
        return decode_eligibility(data, wallet)

    async def mint_transaction_action(
        self,
        collection: CollectionMetadata,
        wallet: str,
        quantity: int,
    ) -> MintTransactionAction:
        try:
            async with asyncio.timeout(self._action_timeout + ACTION_TIMEOUT_MARGIN_SECONDS):
                return await self._mint_action(collection, wallet, quantity)
        except TimeoutError as error:
            raise ProtocolError(ErrorKind.TRANSPORT) from error

    async def warm_mint_data_connection(self, slug: str, request_timeout_seconds: float) -> None:
        """Open every mint-data connection without requesting wallet or mint data."""
        results = await asyncio.gather(
            *(
                self._graphql(
                    "MintConnectionPreparation",
                    "query MintConnectionPreparation { __typename }",
                    {},
                    slug,
                    request_timeout_seconds,
                    client,
                )
                for client in self._mint_data_clients
            ),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def _mint_action(
        self,
        collection: CollectionMetadata,
        wallet: str,
        quantity: int,
    ) -> MintTransactionAction:
        self._require_session(wallet)
        if quantity <= 0:
            raise ProtocolError(ErrorKind.INVALID_PROTOCOL_VALUE)
        variables: dict[str, object] = {
            "address": to_checksum_address(wallet),
            "fromAssets": [
                {
                    "asset": {
                        "contractAddress": to_checksum_address(ZERO_ADDRESS),
                        "chain": collection.chain_identifier,
                    }
                }
            ],
            "toAssets": [
                {
                    "asset": {
                        "contractAddress": to_checksum_address(collection.drop_address),
                        "chain": collection.chain_identifier,
                        "tokenId": "0",
                    },
                    "quantity": str(quantity),
                }
            ],
            "recipient": None,
        }
        least_busy = self._mint_data_requests.index(min(self._mint_data_requests))
        self._mint_data_requests[least_busy] += 1
        try:
            data = await self._graphql(
                "MintActionTimelineQuery",
                MINT_ACTION_QUERY,
                variables,
                collection.slug,
                self._action_timeout,
                self._mint_data_clients[least_busy],
            )
        finally:
            self._mint_data_requests[least_busy] -= 1
        return decode_mint_action(data)

    async def _request_nonce(self, referer: str, request_timeout: float | None) -> str:
        response = await self._send(
            urljoin(self._site_url, "/__api/auth/siwe/nonce"),
            headers={"origin": self._origin(), "referer": referer},
            request_timeout=request_timeout,
        )
        try:
            _validate_authentication_status(response)
            try:
                body = await _read_limited_body(response, NONCE_RESPONSE_LIMIT)
            except _BodyReadError as error:
                if isinstance(error.__cause__, httpx.HTTPError):
                    raise ProtocolError(ErrorKind.TRANSPORT) from error
                raise ProtocolError(ErrorKind.INVALID_NONCE_RESPONSE) from error
        finally:
            await response.aclose()
        return decode_nonce_response(body)

    async def _graphql(
        self,
        operation_name: str,
        query: str,
        variables: dict[str, object],
        slug: str,
        request_timeout: float | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> Any:
        referer = self._collection_url(slug)
        headers = {
            "accept": "application/json",
            "origin": self._origin(),
            "referer": referer,
            "x-app-id": self._app_id,
        }
        response = await self._send(
            self._graphql_url,
            headers=headers,
            body={
                "operationName": operation_name,
                "query": query,
                "variables": variables,
            },
            request_timeout=request_timeout,
            client=client,
        )
        try:
            return graphql_data(await self._read_graphql_envelope(response))
        except ProtocolError as error:
            error.retry_after_seconds = _retry_after_seconds(response)
            raise

    async def _read_graphql_envelope(self, response: httpx.Response) -> dict[str, Any]:
        try:
            _validate_http_response(response)
            try:
                body = await _read_limited_body(response, GRAPHQL_RESPONSE_LIMIT)
            except _BodyReadError as error:
                if isinstance(error.__cause__, httpx.HTTPError):
                    raise ProtocolError(ErrorKind.TRANSPORT) from error
                raise ProtocolError(ErrorKind.COMPATIBILITY) from error
            return decode_graphql_envelope(body)
        finally:
            await response.aclose()

    async def _send(
        self,
        url: str,
        *,
        headers: dict[str, str],
        body: dict[str, object] | None = None,
        request_timeout: float | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> httpx.Response:
        client = client or self._client
        request_headers = (
            headers if body is None else {**headers, "content-type": "application/json"}
        )
        try:
            request = client.build_request(
                "POST",
                url,
                headers=request_headers,
                content=None if body is None else encode_json(body),
                timeout=client.timeout if request_timeout is None else request_timeout,
            )
            sent_at_ns = utc_now_ns()
            response = await client.send(request, stream=True)
        # HTTPX does not convert a TLS error on an open connection, which is an OSError.
        except (httpx.HTTPError, OSError) as error:
            raise ProtocolError(ErrorKind.TRANSPORT) from error
        received_at_ns = utc_now_ns()
        if url == self._graphql_url:
            round_trip_ns = received_at_ns - sent_at_ns
            self.fastest_round_trip_ns = min(
                self.fastest_round_trip_ns or round_trip_ns, round_trip_ns
            )
        self._observe_server_clock(response, sent_at_ns, received_at_ns)
        return response

    async def _retry_request[T](
        self, operation_name: str, operation: Callable[[], Awaitable[T]]
    ) -> T:
        for attempt in range(1, self._attempts + 1):
            try:
                return await operation()
            except ProtocolError as error:
                if not is_retryable_request_error(error) or attempt == self._attempts:
                    raise
                logging.warn(f"OpenSea {operation_name} attempt {attempt} failed: {error}")
                await asyncio.sleep(
                    max(self._retry_interval_ms / 1000, error.retry_after_seconds or 0.0)
                )
        raise AssertionError("bounded OpenSea retry loop did not return")

    def _observe_server_clock(
        self, response: httpx.Response, sent_at_ns: int, received_at_ns: int
    ) -> None:
        """Narrow the clock difference using a Date header, which drops fractions of a second."""
        try:
            server_time = parsedate_to_datetime(response.headers["date"]).timestamp()
        except (KeyError, ValueError):
            return
        lowest = sent_at_ns / NANOSECONDS_PER_SECOND - server_time - 1
        highest = received_at_ns / NANOSECONDS_PER_SECOND - server_time
        previous_lowest, previous_highest = self._clock_lead_range
        if max(lowest, previous_lowest) <= min(highest, previous_highest):
            lowest, highest = max(lowest, previous_lowest), min(highest, previous_highest)
        self._clock_lead_range = (lowest, highest)

    def minimum_clock_error_seconds(self) -> float:
        """Return the proven launch clock error: positive when fast, negative when slow."""
        lowest, highest = self._clock_lead_range
        return max(lowest, 0.0) + min(highest, 0.0)

    def _collection_url(self, slug: str) -> str:
        validate_slug(slug)
        return urljoin(self._site_url, f"/collection/{slug}/overview")

    def _origin(self) -> str:
        parsed = urlsplit(self._site_url)
        if not parsed.scheme or not parsed.hostname:
            raise ProtocolError(ErrorKind.COMPATIBILITY)
        port = f":{parsed.port}" if parsed.port is not None else ""
        return f"{parsed.scheme}://{parsed.hostname}{port}"

    def _set_connected_account_hint(self, wallet: str) -> None:
        hostname = urlsplit(self._site_url).hostname
        if hostname is None:
            raise ProtocolError(ErrorKind.COMPATIBILITY)
        self._client.cookies.set(
            CONNECTED_ACCOUNT_HINT_COOKIE,
            to_checksum_address(wallet),
            domain=f".{hostname}",
            path="/",
        )

    def _require_session(self, wallet: str) -> None:
        if self._authenticated_wallet is None:
            raise ProtocolError(ErrorKind.SESSION_REQUIRED)
        if not is_same_address(self._authenticated_wallet, wallet):
            raise ProtocolError(ErrorKind.AUTHENTICATION_SESSION_MISMATCH)


class _BodyReadError(RuntimeError):
    pass


async def _read_limited_body(response: httpx.Response, limit: int) -> bytes:
    body = bytearray()
    try:
        async for chunk in response.aiter_bytes():
            if len(chunk) > limit - len(body):
                raise _BodyReadError
            body.extend(chunk)
    except httpx.HTTPError as error:
        raise _BodyReadError from error
    except (h2.exceptions.ProtocolError, OSError) as error:
        # HTTPX does not convert a TLS error or a connection that the server closes mid-body.
        raise _BodyReadError from httpx.RemoteProtocolError(str(error))
    return bytes(body)


def _retry_after_seconds(response: httpx.Response) -> float | None:
    try:
        seconds = float(response.headers["retry-after"])
    except (KeyError, ValueError):
        return None
    return min(seconds, RETRY_AFTER_LIMIT_SECONDS) if seconds >= 0 else None


def _validate_authentication_status(response: httpx.Response) -> None:
    if not response.is_success:
        error = ProtocolError(ErrorKind.AUTHENTICATION, response.status_code)
        error.retry_after_seconds = _retry_after_seconds(response)
        raise error


def _validate_http_response(response: httpx.Response) -> None:
    if response.status_code == 429:
        raise ProtocolError(ErrorKind.RATE_LIMITED)
    if response.status_code == 401:
        raise ProtocolError(ErrorKind.AUTHENTICATION_REQUIRED)
    if not response.is_success:
        raise ProtocolError(ErrorKind.HTTP, response.status_code)
    content_length = response.headers.get("content-length")
    try:
        if content_length is not None and int(content_length) > GRAPHQL_RESPONSE_LIMIT:
            raise ProtocolError(ErrorKind.COMPATIBILITY)
    except ValueError as error:
        raise ProtocolError(ErrorKind.COMPATIBILITY) from error
