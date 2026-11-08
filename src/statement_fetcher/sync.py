from __future__ import annotations

import hashlib
import logging
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial
from pathlib import Path

from .logging_utils import set_log_context
from .models import DownloadedStatement, LinkedItem, StateFile
from .plaid_api import PlaidClient
from .provider_errors import ProviderAPIError
from .settings import Settings
from .storage import (
    load_configuration,
    load_state,
    merge_duplicate_accounts,
    save_state,
    set_item_login_required,
    statement_dedupe_key,
)

logger = logging.getLogger(__name__)


@dataclass
class SyncSummary:
    listed: int = 0
    downloaded: int = 0
    skipped_existing: int = 0
    skipped_filtered: int = 0
    errors: int = 0


@dataclass
class RefreshSummary:
    requested: int = 0
    failed: int = 0


def _make_pacer(settings: Settings) -> Callable[[], None]:
    """Return a callable that sleeps as needed to respect the configured min interval
    between Plaid requests, so repeated calls from a loop don't burst against Plaid.
    """
    min_interval = max(0.0, float(settings.sync_min_interval_seconds))
    last_call = 0.0

    def pace() -> None:
        nonlocal last_call
        if min_interval <= 0:
            return
        now = time.monotonic()
        elapsed = now - last_call
        wait_for = min_interval - elapsed
        if wait_for > 0:
            time.sleep(wait_for)
        last_call = time.monotonic()

    return pace


def _sanitize_name(value: str) -> str:
    value = re.sub(r"[\\/:*?\"<>|]", "_", value).strip()
    value = re.sub(r"\s+", " ", value)
    return value or "unknown"


def _statement_date(statement: dict) -> date:
    date_posted = statement.get("date_posted")
    if date_posted:
        return date.fromisoformat(date_posted)
    return date(int(statement["year"]), int(statement["month"]), 1)


def merge_duplicate_linked_items(settings: Settings, plaid: PlaidClient) -> list[LinkedItem]:
    """Merge accounts duplicated by re-linking an institution, then drop superseded items.

    Must not run while a sync job is in flight: sync rewrites downloaded_statements
    wholesale when it finishes, which would undo the re-pointing done here.
    """
    removed_items = merge_duplicate_accounts(settings)
    for item in removed_items:
        logger.info(
            "Removed superseded linked item item_id=%s institution=%s",
            item.item_id,
            item.institution_name,
        )
        # Best-effort: the item is already gone locally, this just stops Plaid from
        # keeping (and billing for) a connection nothing uses any more.
        try:
            plaid.remove_item(item.access_token)
        except ProviderAPIError as exc:
            logger.warning(
                "Removing superseded item at Plaid failed item_id=%s: %s", item.item_id, exc
            )
    return removed_items


def _adopt_reissued_statements(
    account_id: str,
    account_statements: list[dict],
    institution_name: str,
    state: StateFile,
    existing_entries: dict[str, DownloadedStatement],
    existing_keys: set[str],
) -> None:
    """Re-key already-downloaded statements whose statement_id the provider has changed.

    Statement ids are scoped to the provider item, so once a re-linked item has replaced
    an older one (see `merge_duplicate_accounts`), every statement comes back under a new
    id. A listed statement that isn't known yet is matched to a downloaded record for the
    same account and date whose id is no longer listed; if exactly one such record
    exists it's the same statement, so it's re-keyed instead of downloaded again.
    """
    listed_ids = {
        statement.get("statement_id")
        for statement in account_statements
        if statement.get("statement_id")
    }
    stale_by_date: dict[date, list[DownloadedStatement]] = {}
    for entry in state.downloaded_statements:
        if entry.account_id == account_id and entry.statement_id not in listed_ids:
            stale_by_date.setdefault(entry.statement_date, []).append(entry)
    if not stale_by_date:
        return

    for statement in account_statements:
        statement_id = statement.get("statement_id")
        if not statement_id:
            continue
        statement_date = _statement_date(statement)
        dedupe_key = statement_dedupe_key(
            institution_name, account_id, statement_date, statement_id
        )
        if dedupe_key in existing_keys:
            continue
        candidates = stale_by_date.get(statement_date) or []
        if len(candidates) != 1:
            continue
        entry = candidates.pop()
        logger.info(
            "Adopting downloaded statement under new statement_id account_id=%s date=%s "
            "old_statement_id=%s new_statement_id=%s",
            account_id,
            statement_date,
            entry.statement_id,
            statement_id,
        )
        existing_keys.discard(entry.dedupe_key)
        existing_entries.pop(entry.dedupe_key, None)
        entry.statement_id = statement_id
        entry.dedupe_key = dedupe_key
        existing_keys.add(dedupe_key)
        existing_entries[dedupe_key] = entry


def _build_output_path(
    output_dir: Path,
    statement_date: date,
    institution_name: str,
    account_name: str,
    statement_id: str,
) -> Path:
    date_text = statement_date.isoformat()
    institution_clean = _sanitize_name(institution_name)
    account_clean = _sanitize_name(account_name)

    base_name = f"{date_text}, {institution_clean}, {account_clean}.pdf"
    base_path = output_dir / base_name
    if not base_path.exists():
        return base_path

    with_statement_id = (
        output_dir / f"{date_text}, {institution_clean}, {account_clean}, {statement_id}.pdf"
    )
    if not with_statement_id.exists():
        return with_statement_id

    short_hash = hashlib.sha256(statement_id.encode("utf-8")).hexdigest()[:8]
    return output_dir / f"{date_text}, {institution_clean}, {account_clean}, {short_hash}.pdf"


def _retry_download(
    settings: Settings,
    download_call: Callable[[], tuple[bytes, str | None]],
    statement_id: str,
    pace_callback: Callable[[], None] | None = None,
) -> tuple[bytes, str | None]:
    attempt = 0
    while True:
        attempt += 1
        try:
            if pace_callback:
                pace_callback()
            logger.info(
                "Downloading statement statement_id=%s attempt=%s",
                statement_id,
                attempt,
            )
            return download_call()
        except ProviderAPIError as exc:
            should_retry = exc.retriable and attempt < settings.retry_max_attempts
            if not should_retry:
                logger.error(
                    "Statement download failed statement_id=%s attempt=%s retriable=%s",
                    statement_id,
                    attempt,
                    exc.retriable,
                )
                raise

            delay = min(
                settings.retry_max_delay_seconds,
                settings.retry_base_delay_seconds * (2 ** (attempt - 1)),
            )
            jitter = random.uniform(0.0, 0.25)
            logger.warning(
                "Retrying statement download statement_id=%s next_delay=%.2fs",
                statement_id,
                delay + jitter,
            )
            time.sleep(delay + jitter)


def _provider_error_code(exc: ProviderAPIError) -> tuple[str | None, bool]:
    """Return (error_code, reauth_required) for a provider error."""
    error_code = (exc.details or {}).get("error_code")
    return error_code, error_code == "ITEM_LOGIN_REQUIRED"


def _note_item_provider_error(
    settings: Settings,
    linked_item: LinkedItem,
    exc: ProviderAPIError,
    event_callback: Callable[[str, str, dict[str, str | int] | None], None] | None,
    *,
    event_type: str,
    message: str,
) -> bool:
    """Record a provider failure against a linked item, flagging ITEM_LOGIN_REQUIRED so
    the UI can surface it and the next successful call against the item clears it again.
    Returns whether the item needs reauthentication.
    """
    error_code, reauth_required = _provider_error_code(exc)
    if reauth_required:
        set_item_login_required(settings, linked_item.item_id, required=True)
    if event_callback:
        event_callback(
            event_type,
            message,
            {
                "item_id": linked_item.item_id,
                "institution_name": linked_item.institution_name,
                "error_code": error_code,
                "reauth_required": reauth_required,
            },
        )
    return reauth_required


def refresh_statements(
    settings: Settings,
    *,
    plaid_client: PlaidClient | None = None,
    progress_callback: Callable[[RefreshSummary], None] | None = None,
    event_callback: Callable[[str, str, dict[str, str | int] | None], None] | None = None,
    job_id: str | None = None,
) -> RefreshSummary:
    """Ask Plaid to check each linked item's institution for newly-posted statements.

    Plaid's Statements product only fetches statements once, at Link time, for the
    requested date window; it does not detect newly-posted statements on its own.
    /statements/list will not return anything new until this has been requested (and
    Plaid has finished processing it, which happens asynchronously). This is
    deliberately separate from sync_statements/list+download so the two can be run on
    independent schedules.
    """
    set_log_context(job_id=job_id)
    logger.info("Statement refresh started job_id=%s", job_id)
    summary = RefreshSummary()
    plaid = plaid_client or PlaidClient(settings)
    pace_plaid_requests = _make_pacer(settings)

    config = load_configuration(settings)
    state = load_state(settings)
    logger.info("Statement refresh covers %s linked item(s)", len(config.linked_items))

    for linked_item in config.linked_items:
        set_log_context(job_id=job_id, institution=linked_item.institution_name)
        item_account_ids = {account.account_id for account in linked_item.accounts}
        known_statement_dates = [
            entry.statement_date
            for entry in state.downloaded_statements
            if entry.account_id in item_account_ids
        ]
        refresh_end = settings.statements_end_date or date.today()
        refresh_start = (
            # +1 day: a refresh window that still includes the newest statement we
            # already have causes some institutions (seen with Chase and Navy Federal)
            # to re-mint that statement under a brand new statement_id on every refresh,
            # which then looks like a new statement to sync_statements and gets
            # downloaded again every cycle.
            max(known_statement_dates) + timedelta(days=1)
            if known_statement_dates
            else settings.statements_start_date or (refresh_end - timedelta(days=730))
        )
        if refresh_start > refresh_end:
            logger.info(
                "Skipping refresh for item_id=%s institution=%s: already up to date "
                "(latest known statement=%s, refresh window ends=%s)",
                linked_item.item_id,
                linked_item.institution_name,
                refresh_start,
                refresh_end,
            )
            continue

        pace_plaid_requests()
        request_id_call: Callable[[], str | None] = partial(
            plaid.refresh_statements, linked_item.access_token, refresh_start, refresh_end
        )
        try:
            request_id = request_id_call()
            logger.info(
                "Requested statement refresh item_id=%s start=%s end=%s request_id=%s",
                linked_item.item_id,
                refresh_start,
                refresh_end,
                request_id,
            )
            summary.requested += 1
            if event_callback:
                event_callback(
                    "statement_refresh_requested",
                    "Requested provider check for newly posted statements",
                    {
                        "item_id": linked_item.item_id,
                        "institution_name": linked_item.institution_name,
                        "start_date": refresh_start.isoformat(),
                        "end_date": refresh_end.isoformat(),
                    },
                )
        except ProviderAPIError as exc:
            # Best-effort: some items/institutions may not support refresh. A failure
            # here just means /statements/list won't show anything new for this item
            # until the next attempt.
            summary.failed += 1
            logger.warning(
                "Statement refresh request failed item_id=%s: %s",
                linked_item.item_id,
                exc,
            )
            _note_item_provider_error(
                settings,
                linked_item,
                exc,
                event_callback,
                event_type="statement_refresh_failed",
                message="Requesting a statement refresh failed",
            )
        if progress_callback:
            progress_callback(summary)

    set_log_context(job_id=job_id)
    logger.info(
        "Statement refresh completed requested=%s failed=%s job_id=%s",
        summary.requested,
        summary.failed,
        job_id,
    )
    return summary


def sync_statements(
    settings: Settings,
    *,
    plaid_client: PlaidClient | None = None,
    dry_run: bool = False,
    since: date | None = None,
    account_id: str | None = None,
    max_downloads: int | None = None,
    progress_callback: Callable[[SyncSummary], None] | None = None,
    event_callback: Callable[[str, str, dict[str, str | int] | None], None] | None = None,
    job_id: str | None = None,
) -> SyncSummary:
    set_log_context(job_id=job_id)
    logger.info(
        "Sync started job_id=%s dry_run=%s since=%s account_id=%s max_downloads=%s",
        job_id,
        dry_run,
        since,
        account_id,
        max_downloads,
    )
    summary = SyncSummary()
    plaid = plaid_client or PlaidClient(settings)

    if not dry_run:
        merge_duplicate_linked_items(settings, plaid)

    config = load_configuration(settings)
    state = load_state(settings)
    existing_keys = {entry.dedupe_key for entry in state.downloaded_statements}
    existing_entries = {entry.dedupe_key: entry for entry in state.downloaded_statements}
    # Belt-and-suspenders against providers re-minting a statement_id for a period we
    # already downloaded (see refresh_statements' window comment): if an account/date
    # we already have comes back under a statement_id we've never seen, treat it as
    # the same statement rather than downloading (and filing) it a second time.
    existing_period_keys = {
        (entry.institution_name, entry.account_id, entry.statement_date)
        for entry in state.downloaded_statements
    }
    pace_plaid_requests = _make_pacer(settings)
    logger.info("Sync covers %s linked item(s)", len(config.linked_items))

    for linked_item in config.linked_items:
        set_log_context(job_id=job_id, institution=linked_item.institution_name)
        item_listed_before = summary.listed
        item_downloaded_before = summary.downloaded
        item_skipped_existing_before = summary.skipped_existing
        item_skipped_filtered_before = summary.skipped_filtered
        item_errors_before = summary.errors

        logger.info(
            "Listing statements for item_id=%s institution=%s",
            linked_item.item_id,
            linked_item.institution_name,
        )
        account_aliases = {account.account_id: account.alias for account in linked_item.accounts}
        try:
            pace_plaid_requests()
            response = plaid.list_statements(linked_item.access_token)
        except ProviderAPIError as exc:
            summary.errors += 1
            _, reauth_required = _provider_error_code(exc)
            _note_item_provider_error(
                settings,
                linked_item,
                exc,
                event_callback,
                event_type="item_login_required" if reauth_required else "item_list_failed",
                message=(
                    "Institution requires reauthentication before statements can sync"
                    if reauth_required
                    else "Failed to list statements for institution"
                ),
            )
            logger.error(
                "Listing statements failed item_id=%s institution=%s reauth_required=%s: %s",
                linked_item.item_id,
                linked_item.institution_name,
                reauth_required,
                exc,
            )
            # Move on to the next linked item instead of aborting the whole sync job:
            # one institution needing reauth shouldn't block every other item's statements.
            continue
        else:
            if linked_item.login_required:
                set_item_login_required(settings, linked_item.item_id, required=False)

        institution_name = response.get("institution_name") or linked_item.institution_name
        accounts = response.get("accounts") or []
        response_account_ids = {
            str(response_account.get("account_id"))
            for response_account in accounts
            if response_account.get("account_id")
        }

        for configured_account in linked_item.accounts:
            configured_account_id = configured_account.account_id
            if account_id and configured_account_id != account_id:
                continue
            if configured_account_id in response_account_ids:
                continue
            if event_callback:
                event_callback(
                    "account_statement_unavailable",
                    "Account has no statements available or does not support statements",
                    {
                        "account_id": configured_account_id,
                        "account_name": configured_account.alias or configured_account.account_name,
                        "institution_name": institution_name,
                        "reason": "not_returned_by_plaid_statements_list",
                    },
                )

        for response_account in accounts:
            response_account_id = response_account.get("account_id")
            if not response_account_id:
                continue

            if account_id and response_account_id != account_id:
                summary.skipped_filtered += len(response_account.get("statements") or [])
                continue

            source_name = response_account.get("account_name") or "Unknown Account"
            chosen_name = account_aliases.get(response_account_id) or source_name
            account_statements = response_account.get("statements") or []
            _adopt_reissued_statements(
                response_account_id,
                account_statements,
                institution_name,
                state,
                existing_entries,
                existing_keys,
            )

            listed_for_account = 0
            new_for_account = 0
            existing_for_account = 0

            for statement in account_statements:
                statement_id = statement.get("statement_id")
                if not statement_id:
                    continue
                listed_for_account += 1
                statement_date = _statement_date(statement)
                dedupe_key = statement_dedupe_key(
                    institution_name,
                    response_account_id,
                    statement_date,
                    statement_id,
                )
                if dedupe_key in existing_keys:
                    existing_for_account += 1
                    continue
                if (institution_name, response_account_id, statement_date) in existing_period_keys:
                    existing_for_account += 1
                    continue
                if since and statement_date < since:
                    continue
                new_for_account += 1

            if event_callback and listed_for_account > 0:
                event_callback(
                    "statement_list_fetched",
                    f"Fetched statement list: {listed_for_account} total, {new_for_account} new",
                    {
                        "account_id": response_account_id,
                        "total_statements": listed_for_account,
                        "new_statements": new_for_account,
                        "existing_statements": existing_for_account,
                    },
                )
            elif event_callback:
                event_callback(
                    "account_no_statements",
                    "No statements available for account",
                    {
                        "account_id": response_account_id,
                        "account_name": chosen_name,
                        "institution_name": institution_name,
                    },
                )

            for statement in account_statements:
                summary.listed += 1
                if progress_callback:
                    progress_callback(summary)

                statement_id = statement.get("statement_id")
                if not statement_id:
                    summary.errors += 1
                    logger.warning(
                        "Statement missing statement_id account_id=%s institution=%s",
                        response_account_id,
                        institution_name,
                    )
                    if event_callback:
                        event_callback(
                            "statement_missing_id",
                            "Statement payload missing statement_id",
                            {
                                "account_id": response_account_id,
                                "institution_name": institution_name,
                            },
                        )
                    if progress_callback:
                        progress_callback(summary)
                    continue

                statement_date = _statement_date(statement)
                if since and statement_date < since:
                    summary.skipped_filtered += 1
                    if event_callback:
                        event_callback(
                            "statement_filtered",
                            "Statement skipped by date/account/download filters",
                            {
                                "account_id": response_account_id,
                                "statement_id": statement_id,
                                "statement_date": statement_date.isoformat(),
                                "reason": "since_filter",
                            },
                        )
                    if progress_callback:
                        progress_callback(summary)
                    continue

                dedupe_key = statement_dedupe_key(
                    institution_name,
                    response_account_id,
                    statement_date,
                    statement_id,
                )
                if dedupe_key in existing_keys:
                    summary.skipped_existing += 1
                    existing_entry = existing_entries.get(dedupe_key)
                    if event_callback:
                        existing_metadata: dict[str, str | int] = {
                            "account_id": response_account_id,
                            "statement_id": statement_id,
                            "statement_date": statement_date.isoformat(),
                        }
                        if existing_entry and existing_entry.file_path:
                            existing_metadata["file_name"] = Path(existing_entry.file_path).name
                            existing_metadata["file_path"] = existing_entry.file_path
                        existing_metadata["dedupe_key"] = dedupe_key
                        event_callback(
                            "statement_existing",
                            "Statement already downloaded",
                            existing_metadata,
                        )
                    if progress_callback:
                        progress_callback(summary)
                    continue

                period_key = (institution_name, response_account_id, statement_date)
                if period_key in existing_period_keys:
                    summary.skipped_existing += 1
                    if event_callback:
                        event_callback(
                            "statement_duplicate_period",
                            "Statement skipped: a statement was already downloaded for "
                            "this account and date under a different statement_id",
                            {
                                "account_id": response_account_id,
                                "statement_id": statement_id,
                                "statement_date": statement_date.isoformat(),
                                "dedupe_key": dedupe_key,
                            },
                        )
                    if progress_callback:
                        progress_callback(summary)
                    continue

                if max_downloads is not None and summary.downloaded >= max_downloads:
                    summary.skipped_filtered += 1
                    if event_callback:
                        event_callback(
                            "statement_filtered",
                            "Statement skipped by date/account/download filters",
                            {
                                "account_id": response_account_id,
                                "statement_id": statement_id,
                                "statement_date": statement_date.isoformat(),
                                "reason": "max_downloads",
                            },
                        )
                    if progress_callback:
                        progress_callback(summary)
                    continue

                output_path = _build_output_path(
                    settings.output_dir,
                    statement_date,
                    institution_name,
                    chosen_name,
                    statement_id,
                )

                if dry_run:
                    summary.downloaded += 1
                    if progress_callback:
                        progress_callback(summary)
                    continue

                download_call: Callable[[], tuple[bytes, str | None]] = partial(
                    plaid.download_statement, linked_item.access_token, statement_id
                )

                try:
                    pdf_bytes, plaid_hash = _retry_download(
                        settings,
                        download_call,
                        statement_id,
                        pace_callback=pace_plaid_requests,
                    )
                except ProviderAPIError as exc:
                    summary.errors += 1
                    _, reauth_required = _provider_error_code(exc)
                    if reauth_required:
                        set_item_login_required(settings, linked_item.item_id, required=True)
                    logger.exception(
                        "Failed downloading statement statement_id=%s account_id=%s",
                        statement_id,
                        response_account_id,
                    )
                    if event_callback:
                        event_callback(
                            "statement_download_failed",
                            "Statement download failed",
                            {
                                "account_id": response_account_id,
                                "statement_id": statement_id,
                                "statement_date": statement_date.isoformat(),
                                "file_name": output_path.name,
                                "reauth_required": reauth_required,
                            },
                        )
                    if progress_callback:
                        progress_callback(summary)
                    continue

                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(pdf_bytes)
                checksum = hashlib.sha256(pdf_bytes).hexdigest()
                if plaid_hash and plaid_hash != checksum:
                    summary.errors += 1
                    logger.error(
                        "Checksum mismatch statement_id=%s plaid_hash=%s computed=%s",
                        statement_id,
                        plaid_hash,
                        checksum,
                    )
                    if event_callback:
                        event_callback(
                            "statement_checksum_mismatch",
                            "Statement checksum mismatch",
                            {
                                "account_id": response_account_id,
                                "statement_id": statement_id,
                                "statement_date": statement_date.isoformat(),
                                "file_name": output_path.name,
                            },
                        )
                    if progress_callback:
                        progress_callback(summary)
                    continue

                state.downloaded_statements.append(
                    DownloadedStatement(
                        statement_id=statement_id,
                        institution_name=institution_name,
                        account_id=response_account_id,
                        account_name=chosen_name,
                        statement_date=statement_date,
                        file_path=str(output_path),
                        dedupe_key=dedupe_key,
                    )
                )
                existing_entries[dedupe_key] = state.downloaded_statements[-1]
                existing_keys.add(dedupe_key)
                existing_period_keys.add(period_key)
                summary.downloaded += 1
                if event_callback:
                    event_callback(
                        "statement_downloaded",
                        "Statement downloaded",
                        {
                            "account_id": response_account_id,
                            "statement_id": statement_id,
                            "statement_date": statement_date.isoformat(),
                            "file_name": output_path.name,
                            "file_path": str(output_path),
                            "dedupe_key": dedupe_key,
                        },
                    )
                logger.info(
                    "Statement downloaded statement_id=%s path=%s",
                    statement_id,
                    output_path,
                )
                if progress_callback:
                    progress_callback(summary)

        logger.info(
            "Finished item_id=%s institution=%s: listed=%s downloaded=%s skipped_existing=%s "
            "skipped_filtered=%s errors=%s",
            linked_item.item_id,
            linked_item.institution_name,
            summary.listed - item_listed_before,
            summary.downloaded - item_downloaded_before,
            summary.skipped_existing - item_skipped_existing_before,
            summary.skipped_filtered - item_skipped_filtered_before,
            summary.errors - item_errors_before,
        )

    set_log_context(job_id=job_id)
    if not dry_run:
        save_state(settings, state)

    if progress_callback:
        progress_callback(summary)

    logger.info(
        "Sync completed job_id=%s listed=%s downloaded=%s skipped_existing=%s "
        "skipped_filtered=%s errors=%s",
        job_id,
        summary.listed,
        summary.downloaded,
        summary.skipped_existing,
        summary.skipped_filtered,
        summary.errors,
    )

    return summary
