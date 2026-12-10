"""Sync and async clients for the NoneCap API.

Both clients expose the same surface:

- ``client.solve(...)`` — submit a captcha and wait for the token (the
  convenient path; long-polls under the hood).
- ``client.solves.create / retrieve / cancel / list / list_all`` — the raw
  resource methods, mapping one to one to the REST API.
- ``client.feedback.report / report_many`` — tell us whether the tokens we
  minted were accepted downstream.
- ``client.recognize(...)`` / ``client.report_recognition_outcome(...)`` — the
  answer to one challenge's images, for callers that run their own browser.
- ``client.me()`` — account info and credit balance.

``rqdata`` is optional for both types: many enterprise sitekeys issue none.
When the site passes one to its widget, send it.
"""

from __future__ import annotations

import asyncio
import base64
import time
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import datetime
from typing import (
    Any,
    Literal,
    Optional,
    Union,
    overload,
)

import httpx

from ._errors import (
    APIConnectionError,
    APIError,
    APITimeoutError,
    ConflictError,
    SolveFailedError,
    SolveTimeoutError,
    error_from_response,
)
from ._types import (
    Account,
    Feedback,
    FeedbackBatch,
    FeedbackOutcome,
    FeedbackReport,
    Proxy,
    Recognition,
    RecognitionOutcome,
    RecognitionOutcomeResult,
    RecognitionTasklistData,
    RecognizeBox,
    RecognizeImage,
    RecognizePoint,
    RecognizeTasklist,
    RecognizeType,
    Solve,
    SolvePage,
    SolveStatus,
    SolveType,
)
from ._version import __version__

DEFAULT_BASE_URL = "https://api.nonecap.com"
DEFAULT_REQUEST_TIMEOUT = 100.0
"""Per-request timeout (seconds): just above the API's 90s long-poll window."""
DEFAULT_SOLVE_TIMEOUT = 180.0
"""Default overall budget (seconds) for the ``solve()`` helper."""
_MAX_WAIT_SECONDS = 90
"""The API caps server-side long-poll at 90 seconds."""
_POLL_RETRY_DELAY = 1.0
#: Retries of a recognize call the API answered 503 (a transient miss, nothing charged),
#: the wait when the 503 named no ``Retry-After``, and the cap on one that did.
_RECOGNIZE_RETRIES = 2
_RECOGNIZE_RETRY_DEFAULT = 2.0
_RECOGNIZE_RETRY_MAX = 10.0


def _recognize_retry_wait(exc: APIError, retry: int) -> Optional[float]:
    """Seconds to wait before retrying a recognize call that raised ``exc``; None raises it."""
    if retry >= _RECOGNIZE_RETRIES or exc.status != 503:
        return None
    named = float(exc.retry_after) if exc.retry_after is not None else _RECOGNIZE_RETRY_DEFAULT
    return min(named, _RECOGNIZE_RETRY_MAX)
"""Seconds between re-polls after a long-poll GET was lost (reset, timeout, 5xx)."""
FEEDBACK_BATCH_MAX = 500
"""The API caps one ``POST /v1/feedback`` call at 500 items."""

_USER_AGENT = f"nonecap-python/{__version__}"


def _wait_seconds(deadline: float) -> int:
    """The ``wait`` value for the next long-poll: whole seconds until
    ``deadline``, clamped to the server's 1-90 window. The floor of 1 keeps
    the param valid, so callers must decide whether the deadline has passed
    with the clock, not with this return value."""
    remaining = int(deadline - time.monotonic()) + 1
    return max(1, min(_MAX_WAIT_SECONDS, remaining))


def _poll_error_is_retryable(exc: Exception) -> bool:
    """A lost long-poll GET leaves the solve running server-side: re-poll the
    same id instead of surfacing an error that callers turn into a re-solve."""
    if isinstance(exc, APIConnectionError):
        return True
    return isinstance(exc, APIError) and (exc.status or 0) >= 500


def _request_timeout_for_wait(wait: Optional[int], default: float) -> float:
    """Give the socket a margin beyond the server's long-poll window."""
    if wait is None:
        return default
    return float(wait) + 15.0


def _build_solve_body(
    *,
    type: SolveType,
    sitekey: str,
    url: str,
    rqdata: Optional[str],
    user_agent: Optional[str],
    proxy: Union[Proxy, str, None],
    webhook_url: Optional[str],
) -> dict[str, Any]:
    body: dict[str, Any] = {"type": type, "sitekey": sitekey, "url": url}
    if rqdata is not None:
        body["rqdata"] = rqdata
    # user_agent. Optional. Send the user agent of the browser that loaded the page, as is.
    # On most sites it changes nothing; on some it is required for the token to be accepted.
    # If you do not have it, leave the field out.
    # The solve may present a different browser than the one you send; submit the token
    # with the user_agent in the response.
    if user_agent is not None:
        body["user_agent"] = user_agent
    if proxy is not None:
        body["proxy"] = proxy
    if webhook_url is not None:
        body["webhook_url"] = webhook_url
    return body


def _list_params(
    *,
    limit: Optional[int],
    starting_after: Optional[str],
    status: Optional[SolveStatus],
    type: Optional[SolveType],
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if limit is not None:
        params["limit"] = limit
    if starting_after is not None:
        params["starting_after"] = starting_after
    if status is not None:
        params["status"] = status
    if type is not None:
        params["type"] = type
    return params


def _feedback_fields(
    outcome: FeedbackOutcome,
    reason: Optional[str],
    context: Optional[str],
    reported_at: Union[str, datetime, None],
) -> dict[str, Any]:
    """The body of one report. A ``datetime`` is sent as an ISO string; pass a
    timezone-aware one, since the server reads a naive timestamp as its own."""
    body: dict[str, Any] = {"outcome": outcome}
    if reason is not None:
        body["reason"] = reason
    if context is not None:
        body["context"] = context
    if reported_at is not None:
        body["reported_at"] = (
            reported_at.isoformat() if isinstance(reported_at, datetime) else reported_at
        )
    return body


def _feedback_chunks(reports: Sequence[FeedbackReport]) -> Iterator[list[dict[str, Any]]]:
    """Split reports into request-sized batches, preserving order."""
    for start in range(0, len(reports), FEEDBACK_BATCH_MAX):
        yield [
            {
                "solve_id": report["solve_id"],
                **_feedback_fields(
                    report["outcome"],
                    report.get("reason"),
                    report.get("context"),
                    report.get("reported_at"),
                ),
            }
            for report in reports[start : start + FEEDBACK_BATCH_MAX]
        ]


def _merged_batch(parts: list[FeedbackBatch]) -> FeedbackBatch:
    """Fold the replies to a chunked ``report_many`` into one result."""
    return FeedbackBatch(
        object="feedback_batch",
        recorded=sum(part.recorded for part in parts),
        updated=sum(part.updated for part in parts),
        unchanged=sum(part.unchanged for part in parts),
        failed=sum(part.failed for part in parts),
        results=[result for part in parts for result in part.results],
    )


def _encode_image(image: RecognizeImage) -> str:
    if isinstance(image, (bytes, bytearray, memoryview)):
        return base64.b64encode(image).decode("ascii")
    return image


def _build_recognize_body(
    *,
    type: Optional[RecognizeType],
    task: Optional[str],
    image_data: Optional[Sequence[RecognizeImage]],
    image_urls: Optional[Sequence[str]],
    image_examples: Optional[Sequence[RecognizeImage]],
    data: Optional[RecognizeTasklist],
    host: Optional[str],
) -> dict[str, Any]:
    for name, images in (
        ("image_data", image_data),
        ("image_urls", image_urls),
        ("image_examples", image_examples),
    ):
        if isinstance(images, (str, bytes)):
            raise TypeError(f"{name} must be a list of images, not a single one.")
    body: dict[str, Any]
    if data is not None:
        if any(v is not None for v in (type, task, image_data, image_urls, image_examples)):
            raise ValueError("Pass either data= (the full tasklist) or type=/task=/images.")
        body = {"data": data}
    else:
        if type is None or task is None:
            raise ValueError("recognize() needs type= and task=, or the tasklist as data=.")
        body = {"type": type, "task": task}
        if image_data is not None and image_urls is None:
            body["image_data"] = [_encode_image(image) for image in image_data]
        elif image_urls is not None and image_data is None:
            body["image_urls"] = list(image_urls)
        else:
            raise ValueError("Pass exactly one of image_data or image_urls.")
        if image_examples is not None:
            body["image_examples"] = [_encode_image(image) for image in image_examples]
    if host is not None:
        body["host"] = host
    return body


def _process_response(response: httpx.Response) -> Any:
    """Parse a response, mapping non-2xx envelopes to typed errors.

    202 is a success here: the API returns it for a solve that is still
    pending/solving, with the solve resource as the body.
    """
    try:
        payload = response.json() if response.content else None
    except ValueError:
        raise APIError(
            f"Unexpected non-JSON response (HTTP {response.status_code}): "
            f"{response.text[:200]}",
            status=response.status_code,
        ) from None

    if response.status_code < 400:
        return payload

    error = (payload or {}).get("error") if isinstance(payload, dict) else None
    error = error if isinstance(error, dict) else {}
    retry_after_raw = response.headers.get("retry-after")
    retry_after = (
        int(retry_after_raw) if retry_after_raw and retry_after_raw.isdigit() else None
    )
    raise error_from_response(
        response.status_code,
        error.get("code"),
        error.get("message") or f"HTTP {response.status_code}",
        error.get("param"),
        request_id=error.get("request_id") or response.headers.get("x-request-id"),
        retry_after=retry_after,
    )


class _BaseClient:
    def __init__(self, *, api_key: str, base_url: Optional[str], timeout: float) -> None:
        if not api_key:
            raise ValueError("A NoneCap API key is required. Pass it as NoneCap(api_key=...).")
        self._api_key = api_key
        self._base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._timeout = timeout

    def _url(self, path: str) -> str:
        return self._base_url + path

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        }


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


class Solves:
    """Operations on solves (sync). Reached as ``client.solves``."""

    def __init__(self, client: NoneCap) -> None:
        self._client = client

    def create(
        self,
        *,
        type: SolveType,
        sitekey: str,
        url: str,
        rqdata: Optional[str] = None,
        user_agent: Optional[str] = None,
        proxy: Union[Proxy, str, None] = None,
        webhook_url: Optional[str] = None,
        wait: Optional[int] = None,
    ) -> Solve:
        """Submit a solve. Pass ``wait`` (1-90 seconds) to hold the connection
        open until it finishes instead of returning a pending solve.

        ``user_agent``. Optional.
        Send the user agent of the browser that loaded the page, as is.
        On most sites it changes nothing; on some it is required for the token to be accepted.
        If you do not have it, leave the field out.
        The solve may present a different browser than the one you send; submit the token
        with the ``user_agent`` in the response."""
        body = _build_solve_body(
            type=type,
            sitekey=sitekey,
            url=url,
            rqdata=rqdata,
            user_agent=user_agent,
            proxy=proxy,
            webhook_url=webhook_url,
        )
        payload = self._client._request(
            "POST",
            "/v1/solves",
            params={"wait": wait} if wait is not None else None,
            json=body,
            wait=wait,
        )
        return Solve._from_dict(payload)

    def start(
        self,
        *,
        type: SolveType,
        sitekey: str,
        url: str,
        rqdata: Optional[str] = None,
        user_agent: Optional[str] = None,
        proxy: Union[Proxy, str, None] = None,
        webhook_url: Optional[str] = None,
    ) -> SolveHandle:
        """Submit a solve and return a :class:`SolveHandle` without waiting.

        The handle's ``id`` is populated immediately, so you can later
        :meth:`SolveHandle.cancel` the solve or block on its outcome with
        :meth:`SolveHandle.result`. Use this over :meth:`NoneCap.solve` when you
        need to hold a reference you can cancel — for clean shutdown, freeing a
        worker slot, or stopping early.
        """
        body = _build_solve_body(
            type=type,
            sitekey=sitekey,
            url=url,
            rqdata=rqdata,
            user_agent=user_agent,
            proxy=proxy,
            webhook_url=webhook_url,
        )
        return self._start_from_body(body)

    def _start_from_body(self, body: dict[str, Any]) -> SolveHandle:
        """Shared by :meth:`start` and :meth:`NoneCap.solve`: POST the solve
        (without long-polling) and wrap the pending resource in a handle."""
        payload = self._client._request("POST", "/v1/solves", json=body)
        return SolveHandle(self, Solve._from_dict(payload))

    def retrieve(self, solve_id: str, *, wait: Optional[int] = None) -> Solve:
        """Fetch a solve by id. Pass ``wait`` to long-poll until it finishes."""
        payload = self._client._request(
            "GET",
            f"/v1/solves/{solve_id}",
            params={"wait": wait} if wait is not None else None,
            wait=wait,
        )
        return Solve._from_dict(payload)

    def cancel(self, solve_id: str) -> Solve:
        """Cancel a pending or in-flight solve. Cancelled solves are never charged."""
        payload = self._client._request("DELETE", f"/v1/solves/{solve_id}")
        return Solve._from_dict(payload)

    def list(
        self,
        *,
        limit: Optional[int] = None,
        starting_after: Optional[str] = None,
        status: Optional[SolveStatus] = None,
        type: Optional[SolveType] = None,
    ) -> SolvePage:
        """Fetch one page of solves, newest first."""
        payload = self._client._request(
            "GET",
            "/v1/solves",
            params=_list_params(
                limit=limit, starting_after=starting_after, status=status, type=type
            ),
        )
        return SolvePage._from_dict(payload)

    def list_all(
        self,
        *,
        limit: Optional[int] = None,
        status: Optional[SolveStatus] = None,
        type: Optional[SolveType] = None,
    ) -> Iterator[Solve]:
        """Iterate every solve across pages, newest first.

        >>> for solve in client.solves.list_all():
        ...     print(solve.id, solve.status)
        """
        cursor: Optional[str] = None
        while True:
            page = self.list(limit=limit, starting_after=cursor, status=status, type=type)
            yield from page.data
            if not page.has_more or not page.data:
                return
            cursor = page.data[-1].id


class SolveHandle:
    """A handle to a submitted solve, returned by :meth:`Solves.start`.

    Like :class:`asyncio.Task`, this is a distinct object you hold onto — not
    the result itself. ``id`` is available as soon as ``start()`` returns; call
    :meth:`result` to block until the solve finishes, or :meth:`cancel` to stop
    it early.
    """

    def __init__(self, solves: Solves, solve: Solve) -> None:
        self.id: str = solve.id
        """The solve's id, available immediately after ``start()``."""
        self._solves = solves
        self._solve = solve
        self._settled: Optional[Solve] = solve if solve.is_terminal else None

    def result(self, timeout: Optional[float] = None) -> Solve:
        """Wait for the solve to finish and return it.

        Long-polls under the hood until the solve is terminal, exactly like
        :meth:`NoneCap.solve`. ``timeout`` is the overall budget in seconds
        (defaults to ``DEFAULT_SOLVE_TIMEOUT``). Raises :class:`SolveTimeoutError`
        if the budget elapses first, or :class:`SolveFailedError` if the solve
        ends without a token.

        Only a *terminal* outcome is memoized: once the solve settles, later
        calls replay it without another request. A :class:`SolveTimeoutError` is
        not cached, so a later call with a larger ``timeout`` resumes polling.
        """
        if self._settled is not None:
            return self._result_from(self._settled)
        budget = DEFAULT_SOLVE_TIMEOUT if timeout is None else timeout
        deadline = time.monotonic() + budget
        solve = self._solve
        while not solve.is_terminal:
            if time.monotonic() >= deadline:
                raise SolveTimeoutError(
                    f"Solve {solve.id} did not finish within {budget:g}s "
                    f"(last status: {solve.status}).",
                    solve_id=solve.id,
                    solve=solve,
                )
            try:
                solve = self._solves.retrieve(solve.id, wait=_wait_seconds(deadline))
            except (APIConnectionError, APIError) as exc:
                if not _poll_error_is_retryable(exc):
                    raise
                time.sleep(max(0.0, min(_POLL_RETRY_DELAY, deadline - time.monotonic())))
                continue
            self._solve = solve
        self._settled = solve
        return self._result_from(solve)

    def cancel(self) -> Solve:
        """Cancel the solve and return its resulting state. Cancelled solves are
        never charged. If the solve has already finished, the server replies 409;
        that is swallowed and the solve's current state is returned instead, so
        cancelling a completed solve is never an error.

        A terminal result (including ``cancelled``) is memoized as the handle's
        settled outcome, so a later :meth:`result` reflects it instead of polling
        — ``cancelled`` is terminal-but-not-solved, so ``result()`` then raises
        :class:`SolveFailedError`.
        """
        try:
            solve = self._solves.cancel(self.id)
        except ConflictError:
            solve = self._solves.retrieve(self.id)
        self._solve = solve
        if solve.is_terminal:
            self._settled = solve
        return solve

    @staticmethod
    def _result_from(solve: Solve) -> Solve:
        """Map a settled (terminal) solve to ``result()``'s return/raise."""
        if solve.status != "solved":
            raise SolveFailedError(solve)
        return solve


class Feedbacks:
    """Reporting what your downstream target did with the tokens we minted
    (sync). Reached as ``client.feedback``.

    Feedback is free, own-solves-only, and idempotent per solve id: reporting
    the same solve again corrects the earlier verdict. Only solves that
    produced a token can be reported, and only within the API's reporting
    window (~30 days from the solve); a correction to something you already
    reported is never cut off by that window.
    """

    def __init__(self, client: NoneCap) -> None:
        self._client = client

    def report(
        self,
        solve_id: str,
        *,
        outcome: FeedbackOutcome,
        reason: Optional[str] = None,
        context: Optional[str] = None,
        reported_at: Union[str, datetime, None] = None,
    ) -> Feedback:
        """Report one solve's downstream outcome and return what was recorded.

        Unlike :meth:`report_many`, a rejected report raises:
        :class:`NotFoundError` if the solve is not yours or never minted a
        token, :class:`ValidationError` if a field is wrong or the reporting
        window has closed.

        >>> nc.feedback.report(solve.id, outcome="rejected", reason="...")
        """
        payload = self._client._request(
            "POST",
            f"/v1/solves/{solve_id}/feedback",
            json=_feedback_fields(outcome, reason, context, reported_at),
        )
        return Feedback._from_dict(payload)

    def report_many(self, reports: Sequence[FeedbackReport]) -> FeedbackBatch:
        """Report many verdicts at once — the path to use at volume. Buffer
        verdicts as you learn them and flush them here.

        The call succeeds even when individual items are rejected: each is
        resolved on its own so one stale id never discards the rest. Check
        ``batch.failed`` rather than relying on a raised error.

        More than ``FEEDBACK_BATCH_MAX`` reports are split across sequential
        requests and merged into one result, in request order. An empty
        sequence is a no-op that returns an empty batch without a request.

        >>> batch = nc.feedback.report_many(
        ...     [{"solve_id": "solve_01J...", "outcome": "accepted"}]
        ... )
        >>> [r for r in batch.results if r.status == "error"]
        []
        """
        # Chunks go in order and the server upserts last-write-wins, so a solve
        # reported twice still ends at its last value. Duplicates split across a
        # chunk boundary each get written, though, so the earlier one reports
        # "recorded"/"updated" where a single request would say "unchanged".
        return _merged_batch(
            [
                FeedbackBatch._from_dict(
                    self._client._request("POST", "/v1/feedback", json={"feedback": chunk})
                )
                for chunk in _feedback_chunks(reports)
            ]
        )


class NoneCap(_BaseClient):
    """The NoneCap API client (sync).

    >>> from nonecap import NoneCap
    >>> nc = NoneCap(api_key="nc_live_...")
    >>> solve = nc.solve(type="hcaptcha", sitekey="...", url="https://example.com")
    >>> solve.token
    'P1_...'
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: Optional[str] = None,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        super().__init__(api_key=api_key, base_url=base_url, timeout=timeout)
        self._http = http_client or httpx.Client()
        self._owns_http = http_client is None
        self.solves = Solves(self)
        self.feedback = Feedbacks(self)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        wait: Optional[int] = None,
    ) -> Any:
        try:
            response = self._http.request(
                method,
                self._url(path),
                params=params,
                json=json,
                headers=self._headers,
                timeout=_request_timeout_for_wait(wait, self._timeout),
            )
        except httpx.TimeoutException as exc:
            raise APITimeoutError(f"Request to {path} timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise APIConnectionError(
                f"Could not reach the NoneCap API at {self._base_url}: {exc}"
            ) from exc
        return _process_response(response)

    def solve(
        self,
        *,
        type: SolveType,
        sitekey: str,
        url: str,
        rqdata: Optional[str] = None,
        user_agent: Optional[str] = None,
        proxy: Union[Proxy, str, None] = None,
        webhook_url: Optional[str] = None,
        timeout: float = DEFAULT_SOLVE_TIMEOUT,
    ) -> Solve:
        """Submit a solve and wait for it to finish, returning the solved solve.

        Uses the server's long-poll under the hood and keeps polling until the
        solve is terminal or ``timeout`` seconds elapse. Raises
        :class:`SolveFailedError` if the solve fails/expires/is cancelled, or
        :class:`SolveTimeoutError` on timeout.

        This is sugar for ``solves.start(...).result(timeout)``; reach for
        :meth:`Solves.start` directly when you need a handle you can cancel.
        """
        body = _build_solve_body(
            type=type,
            sitekey=sitekey,
            url=url,
            rqdata=rqdata,
            user_agent=user_agent,
            proxy=proxy,
            webhook_url=webhook_url,
        )
        return self.solves._start_from_body(body).result(timeout)

    @overload
    def recognize(
        self,
        *,
        type: Literal["hcaptcha"],
        task: str,
        image_data: Optional[Sequence[RecognizeImage]] = None,
        image_urls: Optional[Sequence[str]] = None,
        image_examples: Optional[Sequence[RecognizeImage]] = None,
        host: Optional[str] = None,
    ) -> Recognition[list[bool], None]: ...

    @overload
    def recognize(
        self,
        *,
        type: Literal["hcaptcha_area_select"],
        task: str,
        image_data: Optional[Sequence[RecognizeImage]] = None,
        image_urls: Optional[Sequence[str]] = None,
        image_examples: Optional[Sequence[RecognizeImage]] = None,
        host: Optional[str] = None,
    ) -> Recognition[RecognizeBox, list[RecognizePoint]]: ...

    @overload
    def recognize(
        self,
        *,
        data: RecognizeTasklist,
        host: Optional[str] = None,
    ) -> Recognition[RecognitionTasklistData, Optional[list[list[RecognizePoint]]]]: ...

    def recognize(
        self,
        *,
        type: Optional[RecognizeType] = None,
        task: Optional[str] = None,
        image_data: Optional[Sequence[RecognizeImage]] = None,
        image_urls: Optional[Sequence[str]] = None,
        image_examples: Optional[Sequence[RecognizeImage]] = None,
        data: Optional[RecognizeTasklist] = None,
        host: Optional[str] = None,
    ) -> Recognition[Any, Any]:
        """Recognize one challenge's images and return the answer in the same response.

        For callers that run their own browser or extension and want only the answer:
        no token, no polling. Send either the simple form (``type``, ``task`` and exactly
        one of ``image_data`` / ``image_urls``) or the challenge's full tasklist as
        ``data``; :class:`Recognition` says which answer shape comes back. ``host`` is the
        site's bare domain, when you know it.

        Raises :class:`RecognitionFailedError` when no answer was found or the challenge
        type is not supported; nothing is charged then. An answered call is charged in
        full, whether or not the answer works on the challenge. A 503 (a transient miss,
        nothing charged) is retried up to twice after its ``Retry-After`` (at most 10 s),
        then raised.

        >>> rec = nc.recognize(
        ...     type="hcaptcha", task="Please click each image containing a bus",
        ...     image_data=tiles,
        ... )
        >>> rec.data
        [True, False, False, True, False, False, False, True, False]
        """
        body = _build_recognize_body(
            type=type,
            task=task,
            image_data=image_data,
            image_urls=image_urls,
            image_examples=image_examples,
            data=data,
            host=host,
        )
        retry = 0
        while True:
            try:
                payload = self._request("POST", "/v1/recognize", json=body)
            except APIError as exc:
                wait = _recognize_retry_wait(exc, retry)
                if wait is None:
                    raise
                time.sleep(wait)
                retry += 1
                continue
            return Recognition._from_dict(payload)

    def report_recognition_outcome(
        self, recognition_id: str, result: RecognitionOutcome
    ) -> RecognitionOutcomeResult:
        """Report whether a recognition's answer worked on the challenge.

        Optional, and it only records the result: it never refunds the call
        (``refunded_credits`` is always 0). The first report for an id sticks; a repeat
        returns the recorded outcome. Raises :class:`NotFoundError` for an id that is not
        one of your recognitions.
        """
        payload = self._request(
            "POST", "/v1/recognize/outcome", json={"id": recognition_id, "result": result}
        )
        return RecognitionOutcomeResult._from_dict(payload)

    def me(self) -> Account:
        """Fetch your account, including the current credit balance."""
        return Account._from_dict(self._request("GET", "/v1/me"))

    def close(self) -> None:
        """Close the underlying HTTP client (only if this client created it)."""
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> NoneCap:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Async
# ---------------------------------------------------------------------------


class AsyncSolves:
    """Operations on solves (async). Reached as ``client.solves``."""

    def __init__(self, client: AsyncNoneCap) -> None:
        self._client = client

    async def create(
        self,
        *,
        type: SolveType,
        sitekey: str,
        url: str,
        rqdata: Optional[str] = None,
        user_agent: Optional[str] = None,
        proxy: Union[Proxy, str, None] = None,
        webhook_url: Optional[str] = None,
        wait: Optional[int] = None,
    ) -> Solve:
        """Submit a solve. Pass ``wait`` (1-90 seconds) to hold the connection
        open until it finishes instead of returning a pending solve.

        ``user_agent``. Optional.
        Send the user agent of the browser that loaded the page, as is.
        On most sites it changes nothing; on some it is required for the token to be accepted.
        If you do not have it, leave the field out.
        The solve may present a different browser than the one you send; submit the token
        with the ``user_agent`` in the response."""
        body = _build_solve_body(
            type=type,
            sitekey=sitekey,
            url=url,
            rqdata=rqdata,
            user_agent=user_agent,
            proxy=proxy,
            webhook_url=webhook_url,
        )
        payload = await self._client._request(
            "POST",
            "/v1/solves",
            params={"wait": wait} if wait is not None else None,
            json=body,
            wait=wait,
        )
        return Solve._from_dict(payload)

    async def start(
        self,
        *,
        type: SolveType,
        sitekey: str,
        url: str,
        rqdata: Optional[str] = None,
        user_agent: Optional[str] = None,
        proxy: Union[Proxy, str, None] = None,
        webhook_url: Optional[str] = None,
    ) -> AsyncSolveHandle:
        """Submit a solve and return an :class:`AsyncSolveHandle` without waiting.

        The handle's ``id`` is populated immediately, so you can later
        :meth:`AsyncSolveHandle.cancel` the solve or await its outcome with
        :meth:`AsyncSolveHandle.result`. Use this over :meth:`AsyncNoneCap.solve`
        when you need a handle you can cancel — for clean shutdown, freeing a
        worker slot, or stopping early.
        """
        body = _build_solve_body(
            type=type,
            sitekey=sitekey,
            url=url,
            rqdata=rqdata,
            user_agent=user_agent,
            proxy=proxy,
            webhook_url=webhook_url,
        )
        return await self._start_from_body(body)

    async def _start_from_body(self, body: dict[str, Any]) -> AsyncSolveHandle:
        """Shared by :meth:`start` and :meth:`AsyncNoneCap.solve`: POST the solve
        (without long-polling) and wrap the pending resource in a handle."""
        payload = await self._client._request("POST", "/v1/solves", json=body)
        return AsyncSolveHandle(self, Solve._from_dict(payload))

    async def retrieve(self, solve_id: str, *, wait: Optional[int] = None) -> Solve:
        """Fetch a solve by id. Pass ``wait`` to long-poll until it finishes."""
        payload = await self._client._request(
            "GET",
            f"/v1/solves/{solve_id}",
            params={"wait": wait} if wait is not None else None,
            wait=wait,
        )
        return Solve._from_dict(payload)

    async def cancel(self, solve_id: str) -> Solve:
        """Cancel a pending or in-flight solve. Cancelled solves are never charged."""
        payload = await self._client._request("DELETE", f"/v1/solves/{solve_id}")
        return Solve._from_dict(payload)

    async def list(
        self,
        *,
        limit: Optional[int] = None,
        starting_after: Optional[str] = None,
        status: Optional[SolveStatus] = None,
        type: Optional[SolveType] = None,
    ) -> SolvePage:
        """Fetch one page of solves, newest first."""
        payload = await self._client._request(
            "GET",
            "/v1/solves",
            params=_list_params(
                limit=limit, starting_after=starting_after, status=status, type=type
            ),
        )
        return SolvePage._from_dict(payload)

    async def list_all(
        self,
        *,
        limit: Optional[int] = None,
        status: Optional[SolveStatus] = None,
        type: Optional[SolveType] = None,
    ) -> AsyncIterator[Solve]:
        """Iterate every solve across pages, newest first.

        >>> async for solve in client.solves.list_all():
        ...     print(solve.id, solve.status)
        """
        cursor: Optional[str] = None
        while True:
            page = await self.list(limit=limit, starting_after=cursor, status=status, type=type)
            for solve in page.data:
                yield solve
            if not page.has_more or not page.data:
                return
            cursor = page.data[-1].id


class AsyncSolveHandle:
    """A handle to a submitted solve, returned by ``await`` :meth:`AsyncSolves.start`.

    Like :class:`asyncio.Task`, this is a distinct object you hold onto — not
    the result itself. ``id`` is available as soon as ``start()`` resolves;
    ``await`` :meth:`result` to wait until the solve finishes, or ``await``
    :meth:`cancel` to stop it early.
    """

    def __init__(self, solves: AsyncSolves, solve: Solve) -> None:
        self.id: str = solve.id
        """The solve's id, available immediately after ``start()``."""
        self._solves = solves
        self._solve = solve
        self._settled: Optional[Solve] = solve if solve.is_terminal else None
        self._inflight: Optional[asyncio.Future[Solve]] = None

    async def result(self, timeout: Optional[float] = None) -> Solve:
        """Wait for the solve to finish and return it.

        Long-polls under the hood until the solve is terminal, exactly like
        :meth:`AsyncNoneCap.solve`. ``timeout`` is the overall budget in seconds
        (defaults to ``DEFAULT_SOLVE_TIMEOUT``). Raises :class:`SolveTimeoutError`
        if the budget elapses first, or :class:`SolveFailedError` if the solve
        ends without a token.

        Only a *terminal* outcome is memoized: once the solve settles, later
        calls replay it without another request. A :class:`SolveTimeoutError` is
        not cached, so a later call with a larger ``timeout`` resumes polling.
        Concurrent calls share one in-flight poll rather than each opening their
        own long-poll connection.
        """
        if self._settled is not None:
            return self._result_from(self._settled)
        budget = DEFAULT_SOLVE_TIMEOUT if timeout is None else timeout
        if self._inflight is None:
            self._inflight = asyncio.ensure_future(self._poll(budget))
        task = self._inflight
        try:
            solve = await task
        except asyncio.CancelledError:
            # cancel() cancels the shared poll once it has settled the handle;
            # awaiters then replay the cached terminal outcome.
            if task.cancelled() and self._settled is not None:
                return self._result_from(self._settled)
            if self._inflight is task:
                self._inflight = None
            raise
        except SolveTimeoutError:
            # Timeouts are retryable: drop the shared poll so a later call (with
            # a larger budget) starts fresh instead of replaying the timeout.
            if self._inflight is task:
                self._inflight = None
            raise
        if self._inflight is task:
            self._inflight = None
        self._settled = solve
        return self._result_from(solve)

    async def _poll(self, budget: float) -> Solve:
        """The shared long-poll loop. Returns a terminal solve or raises
        :class:`SolveTimeoutError`; never caches (the caller settles)."""
        deadline = time.monotonic() + budget
        solve = self._solve
        while not solve.is_terminal:
            if time.monotonic() >= deadline:
                raise SolveTimeoutError(
                    f"Solve {solve.id} did not finish within {budget:g}s "
                    f"(last status: {solve.status}).",
                    solve_id=solve.id,
                    solve=solve,
                )
            try:
                solve = await self._solves.retrieve(solve.id, wait=_wait_seconds(deadline))
            except (APIConnectionError, APIError) as exc:
                if not _poll_error_is_retryable(exc):
                    raise
                remaining = deadline - time.monotonic()
                await asyncio.sleep(max(0.0, min(_POLL_RETRY_DELAY, remaining)))
                continue
            self._solve = solve
        return solve

    async def cancel(self) -> Solve:
        """Cancel the solve and return its resulting state. Cancelled solves are
        never charged. If the solve has already finished, the server replies 409;
        that is swallowed and the solve's current state is returned instead, so
        cancelling a completed solve is never an error.

        A terminal result (including ``cancelled``) is memoized as the handle's
        settled outcome and any in-flight :meth:`result` poll is stopped, so an
        awaiting or later ``result()`` settles to the cancelled solve instead of
        polling on. ``cancelled`` is terminal-but-not-solved, so ``result()``
        then raises :class:`SolveFailedError`.
        """
        try:
            solve = await self._solves.cancel(self.id)
        except ConflictError:
            solve = await self._solves.retrieve(self.id)
        self._solve = solve
        if solve.is_terminal:
            self._settled = solve
            inflight = self._inflight
            self._inflight = None
            if inflight is not None and not inflight.done():
                inflight.cancel()
        return solve

    @staticmethod
    def _result_from(solve: Solve) -> Solve:
        """Map a settled (terminal) solve to ``result()``'s return/raise."""
        if solve.status != "solved":
            raise SolveFailedError(solve)
        return solve


class AsyncFeedbacks:
    """Reporting what your downstream target did with the tokens we minted
    (async). Reached as ``client.feedback``.

    Feedback is free, own-solves-only, and idempotent per solve id: reporting
    the same solve again corrects the earlier verdict. Only solves that
    produced a token can be reported, and only within the API's reporting
    window (~30 days from the solve); a correction to something you already
    reported is never cut off by that window.
    """

    def __init__(self, client: AsyncNoneCap) -> None:
        self._client = client

    async def report(
        self,
        solve_id: str,
        *,
        outcome: FeedbackOutcome,
        reason: Optional[str] = None,
        context: Optional[str] = None,
        reported_at: Union[str, datetime, None] = None,
    ) -> Feedback:
        """Report one solve's downstream outcome and return what was recorded.

        Unlike :meth:`report_many`, a rejected report raises:
        :class:`NotFoundError` if the solve is not yours or never minted a
        token, :class:`ValidationError` if a field is wrong or the reporting
        window has closed.
        """
        payload = await self._client._request(
            "POST",
            f"/v1/solves/{solve_id}/feedback",
            json=_feedback_fields(outcome, reason, context, reported_at),
        )
        return Feedback._from_dict(payload)

    async def report_many(self, reports: Sequence[FeedbackReport]) -> FeedbackBatch:
        """Report many verdicts at once — the path to use at volume. Buffer
        verdicts as you learn them and flush them here.

        The call succeeds even when individual items are rejected: each is
        resolved on its own so one stale id never discards the rest. Check
        ``batch.failed`` rather than relying on a raised error.

        More than ``FEEDBACK_BATCH_MAX`` reports are split across sequential
        requests and merged into one result, in request order. An empty
        sequence is a no-op that returns an empty batch without a request.
        """
        # Same last-write-wins caveat across a chunk boundary as the sync client.
        parts = []
        for chunk in _feedback_chunks(reports):
            payload = await self._client._request(
                "POST", "/v1/feedback", json={"feedback": chunk}
            )
            parts.append(FeedbackBatch._from_dict(payload))
        return _merged_batch(parts)


class AsyncNoneCap(_BaseClient):
    """The NoneCap API client (async).

    >>> from nonecap import AsyncNoneCap
    >>> async with AsyncNoneCap(api_key="nc_live_...") as nc:
    ...     solve = await nc.solve(type="hcaptcha", sitekey="...", url="https://example.com")
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: Optional[str] = None,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        super().__init__(api_key=api_key, base_url=base_url, timeout=timeout)
        self._http = http_client or httpx.AsyncClient()
        self._owns_http = http_client is None
        self.solves = AsyncSolves(self)
        self.feedback = AsyncFeedbacks(self)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        wait: Optional[int] = None,
    ) -> Any:
        try:
            response = await self._http.request(
                method,
                self._url(path),
                params=params,
                json=json,
                headers=self._headers,
                timeout=_request_timeout_for_wait(wait, self._timeout),
            )
        except httpx.TimeoutException as exc:
            raise APITimeoutError(f"Request to {path} timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise APIConnectionError(
                f"Could not reach the NoneCap API at {self._base_url}: {exc}"
            ) from exc
        return _process_response(response)

    async def solve(
        self,
        *,
        type: SolveType,
        sitekey: str,
        url: str,
        rqdata: Optional[str] = None,
        user_agent: Optional[str] = None,
        proxy: Union[Proxy, str, None] = None,
        webhook_url: Optional[str] = None,
        timeout: float = DEFAULT_SOLVE_TIMEOUT,
    ) -> Solve:
        """Submit a solve and wait for it to finish, returning the solved solve.

        Uses the server's long-poll under the hood and keeps polling until the
        solve is terminal or ``timeout`` seconds elapse. Raises
        :class:`SolveFailedError` if the solve fails/expires/is cancelled, or
        :class:`SolveTimeoutError` on timeout.

        This is sugar for ``(await solves.start(...)).result(timeout)``; reach
        for :meth:`AsyncSolves.start` directly when you need a handle you can
        cancel.
        """
        body = _build_solve_body(
            type=type,
            sitekey=sitekey,
            url=url,
            rqdata=rqdata,
            user_agent=user_agent,
            proxy=proxy,
            webhook_url=webhook_url,
        )
        handle = await self.solves._start_from_body(body)
        return await handle.result(timeout)

    @overload
    async def recognize(
        self,
        *,
        type: Literal["hcaptcha"],
        task: str,
        image_data: Optional[Sequence[RecognizeImage]] = None,
        image_urls: Optional[Sequence[str]] = None,
        image_examples: Optional[Sequence[RecognizeImage]] = None,
        host: Optional[str] = None,
    ) -> Recognition[list[bool], None]: ...

    @overload
    async def recognize(
        self,
        *,
        type: Literal["hcaptcha_area_select"],
        task: str,
        image_data: Optional[Sequence[RecognizeImage]] = None,
        image_urls: Optional[Sequence[str]] = None,
        image_examples: Optional[Sequence[RecognizeImage]] = None,
        host: Optional[str] = None,
    ) -> Recognition[RecognizeBox, list[RecognizePoint]]: ...

    @overload
    async def recognize(
        self,
        *,
        data: RecognizeTasklist,
        host: Optional[str] = None,
    ) -> Recognition[RecognitionTasklistData, Optional[list[list[RecognizePoint]]]]: ...

    async def recognize(
        self,
        *,
        type: Optional[RecognizeType] = None,
        task: Optional[str] = None,
        image_data: Optional[Sequence[RecognizeImage]] = None,
        image_urls: Optional[Sequence[str]] = None,
        image_examples: Optional[Sequence[RecognizeImage]] = None,
        data: Optional[RecognizeTasklist] = None,
        host: Optional[str] = None,
    ) -> Recognition[Any, Any]:
        """Recognize one challenge's images and return the answer in the same response.

        For callers that run their own browser or extension and want only the answer:
        no token, no polling. Send either the simple form (``type``, ``task`` and exactly
        one of ``image_data`` / ``image_urls``) or the challenge's full tasklist as
        ``data``; :class:`Recognition` says which answer shape comes back. ``host`` is the
        site's bare domain, when you know it.

        Raises :class:`RecognitionFailedError` when no answer was found or the challenge
        type is not supported; nothing is charged then. An answered call is charged in
        full, whether or not the answer works on the challenge. A 503 (a transient miss,
        nothing charged) is retried up to twice after its ``Retry-After`` (at most 10 s),
        then raised.
        """
        body = _build_recognize_body(
            type=type,
            task=task,
            image_data=image_data,
            image_urls=image_urls,
            image_examples=image_examples,
            data=data,
            host=host,
        )
        retry = 0
        while True:
            try:
                payload = await self._request("POST", "/v1/recognize", json=body)
            except APIError as exc:
                wait = _recognize_retry_wait(exc, retry)
                if wait is None:
                    raise
                await asyncio.sleep(wait)
                retry += 1
                continue
            return Recognition._from_dict(payload)

    async def report_recognition_outcome(
        self, recognition_id: str, result: RecognitionOutcome
    ) -> RecognitionOutcomeResult:
        """Report whether a recognition's answer worked on the challenge.

        Optional, and it only records the result: it never refunds the call
        (``refunded_credits`` is always 0). The first report for an id sticks; a repeat
        returns the recorded outcome. Raises :class:`NotFoundError` for an id that is not
        one of your recognitions.
        """
        payload = await self._request(
            "POST", "/v1/recognize/outcome", json={"id": recognition_id, "result": result}
        )
        return RecognitionOutcomeResult._from_dict(payload)

    async def me(self) -> Account:
        """Fetch your account, including the current credit balance."""
        return Account._from_dict(await self._request("GET", "/v1/me"))

    async def close(self) -> None:
        """Close the underlying HTTP client (only if this client created it)."""
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> AsyncNoneCap:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()
