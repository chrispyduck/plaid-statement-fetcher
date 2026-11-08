from __future__ import annotations

from datetime import UTC, date, datetime

from statement_fetcher.models import DownloadedStatement, LinkedAccount, LinkedItem, StateFile
from statement_fetcher.plaid_api import PlaidAPIError
from statement_fetcher.settings import Settings
from statement_fetcher.storage import (
    load_configuration,
    load_state,
    save_state,
    upsert_linked_item,
)
from statement_fetcher.sync import refresh_statements, sync_statements


class FakeSyncPlaidClient:
    def __init__(self) -> None:
        self.download_calls = 0
        self.refresh_calls: list[tuple[date, date]] = []

    def refresh_statements(self, access_token: str, start_date: date, end_date: date) -> str | None:
        assert access_token == "access_1"
        self.refresh_calls.append((start_date, end_date))
        return "req_1"

    def list_statements(self, access_token: str) -> dict:
        assert access_token == "access_1"
        return {
            "institution_name": "Chase",
            "accounts": [
                {
                    "account_id": "acc_1",
                    "account_name": "Everyday Checking",
                    "statements": [
                        {
                            "statement_id": "stmt_1",
                            "date_posted": "2026-06-30",
                            "month": 6,
                            "year": 2026,
                        }
                    ],
                }
            ],
        }

    def download_statement(self, access_token: str, statement_id: str) -> tuple[bytes, str | None]:
        assert access_token == "access_1"
        assert statement_id == "stmt_1"
        self.download_calls += 1
        content = b"%PDF-1.7 fake"
        return content, None


def test_sync_downloads_and_dedupes(tmp_path) -> None:
    settings = Settings(plaid_env="sandbox", PSF_CONFIG_ROOT=tmp_path)

    linked_item = LinkedItem(
        institution_id="ins_1",
        institution_name="Chase",
        item_id="item_1",
        access_token="access_1",
        accounts=[LinkedAccount(account_id="acc_1", account_name="Checking")],
    )
    upsert_linked_item(settings, linked_item)

    client = FakeSyncPlaidClient()

    first = sync_statements(settings, plaid_client=client)
    second = sync_statements(settings, plaid_client=client)

    assert first.downloaded == 1
    assert second.downloaded == 0
    assert second.skipped_existing == 1

    # sync_statements only lists/downloads; it never triggers a Plaid refresh itself.
    assert client.refresh_calls == []

    state = load_state(settings)
    assert len(state.downloaded_statements) == 1
    assert "2026-06-30" in state.downloaded_statements[0].file_path


class FakeSyncPlaidClientReissuesStatementId:
    """Lists the already-downloaded statement_id alongside a brand new one for the same
    account/date, as observed in production for Chase/Navy Federal after a refresh
    window kept re-covering the newest known statement date.
    """

    def __init__(self) -> None:
        self.download_calls: list[str] = []

    def list_statements(self, access_token: str) -> dict:
        return {
            "institution_name": "Chase",
            "accounts": [
                {
                    "account_id": "acc_1",
                    "account_name": "Everyday Checking",
                    "statements": [
                        {
                            "statement_id": "stmt_1",
                            "date_posted": "2026-06-30",
                            "month": 6,
                            "year": 2026,
                        },
                        {
                            "statement_id": "stmt_1_reissued",
                            "date_posted": "2026-06-30",
                            "month": 6,
                            "year": 2026,
                        },
                    ],
                }
            ],
        }

    def download_statement(self, access_token: str, statement_id: str) -> tuple[bytes, str | None]:
        self.download_calls.append(statement_id)
        return b"%PDF-1.7 fake", None


def test_sync_skips_statement_reissued_under_new_id_for_same_period(tmp_path) -> None:
    settings = Settings(plaid_env="sandbox", PSF_CONFIG_ROOT=tmp_path)

    linked_item = LinkedItem(
        institution_id="ins_1",
        institution_name="Chase",
        item_id="item_1",
        access_token="access_1",
        accounts=[LinkedAccount(account_id="acc_1", account_name="Checking")],
    )
    upsert_linked_item(settings, linked_item)

    first_client = FakeSyncPlaidClient()
    first = sync_statements(settings, plaid_client=first_client)
    assert first.downloaded == 1

    reissue_client = FakeSyncPlaidClientReissuesStatementId()
    captured_events: list[tuple[str, str, dict[str, str | int] | None]] = []
    second = sync_statements(
        settings,
        plaid_client=reissue_client,
        event_callback=lambda event_type, message, metadata: captured_events.append(
            (event_type, message, metadata)
        ),
    )

    # Neither the already-known statement_id nor the newly-reissued one for the same
    # account/date should trigger a fresh download.
    assert second.downloaded == 0
    assert reissue_client.download_calls == []
    assert [event_type for event_type, _m, _meta in captured_events].count(
        "statement_duplicate_period"
    ) == 1

    state = load_state(settings)
    assert len(state.downloaded_statements) == 1


def test_sync_since_filter(tmp_path) -> None:
    settings = Settings(plaid_env="sandbox", PSF_CONFIG_ROOT=tmp_path)

    linked_item = LinkedItem(
        institution_id="ins_1",
        institution_name="Chase",
        item_id="item_1",
        access_token="access_1",
        accounts=[LinkedAccount(account_id="acc_1", account_name="Checking")],
    )
    upsert_linked_item(settings, linked_item)

    client = FakeSyncPlaidClient()
    result = sync_statements(
        settings,
        plaid_client=client,
        since=date(2026, 7, 1),
    )

    assert result.downloaded == 0
    assert result.skipped_filtered == 1
    assert client.download_calls == 0


class FakeSyncPlaidClientWithSparseAccounts:
    def refresh_statements(self, access_token: str, start_date: date, end_date: date) -> str | None:
        return "req_1"

    def list_statements(self, access_token: str) -> dict:
        assert access_token == "access_1"
        return {
            "institution_name": "Chase",
            "accounts": [
                {
                    "account_id": "acc_1",
                    "account_name": "Everyday Checking",
                    "statements": [],
                }
            ],
        }

    def download_statement(self, access_token: str, statement_id: str) -> tuple[bytes, str | None]:
        raise AssertionError("No statement downloads expected")


def test_sync_logs_no_statement_and_unavailable_accounts(tmp_path) -> None:
    settings = Settings(plaid_env="sandbox", PSF_CONFIG_ROOT=tmp_path)

    linked_item = LinkedItem(
        institution_id="ins_1",
        institution_name="Chase",
        item_id="item_1",
        access_token="access_1",
        accounts=[
            LinkedAccount(account_id="acc_1", account_name="Checking"),
            LinkedAccount(account_id="acc_2", account_name="Savings"),
        ],
    )
    upsert_linked_item(settings, linked_item)

    client = FakeSyncPlaidClientWithSparseAccounts()
    captured_events: list[tuple[str, str, dict[str, str | int] | None]] = []

    summary = sync_statements(
        settings,
        plaid_client=client,
        event_callback=lambda event_type, message, metadata: captured_events.append(
            (event_type, message, metadata)
        ),
    )

    assert summary.downloaded == 0
    event_types = [event_type for event_type, _message, _metadata in captured_events]
    assert "account_no_statements" in event_types
    assert "account_statement_unavailable" in event_types

    unavailable = [
        entry for entry in captured_events if entry[0] == "account_statement_unavailable"
    ]
    assert unavailable[0][2] is not None
    assert unavailable[0][2]["account_id"] == "acc_2"


def test_refresh_statements_narrows_window_from_known_statements(tmp_path) -> None:
    settings = Settings(plaid_env="sandbox", PSF_CONFIG_ROOT=tmp_path)

    linked_item = LinkedItem(
        institution_id="ins_1",
        institution_name="Chase",
        item_id="item_1",
        access_token="access_1",
        accounts=[LinkedAccount(account_id="acc_1", account_name="Checking")],
    )
    upsert_linked_item(settings, linked_item)

    client = FakeSyncPlaidClient()

    # No prior statements for this item yet: falls back to the default 2-year lookback.
    first = refresh_statements(settings, plaid_client=client)
    assert first.requested == 1
    assert first.failed == 0
    assert len(client.refresh_calls) == 1

    # Download a statement, then refresh again: the window should narrow to start
    # the day after the newest statement already on disk, so the refresh request
    # itself doesn't re-cover (and risk re-minting the id of) a statement we already
    # have.
    sync_statements(settings, plaid_client=client)
    refresh_statements(settings, plaid_client=client)

    assert len(client.refresh_calls) == 2
    assert client.refresh_calls[1][0] == date(2026, 7, 1)


class FakeSyncPlaidClientRefreshFails:
    def refresh_statements(self, access_token: str, start_date: date, end_date: date) -> str | None:
        raise PlaidAPIError("refresh not supported", status_code=400)

    def list_statements(self, access_token: str) -> dict:
        raise AssertionError("refresh_statements should not call list_statements")

    def download_statement(self, access_token: str, statement_id: str) -> tuple[bytes, str | None]:
        raise AssertionError("refresh_statements should not download anything")


class FakeSyncPlaidClientOneItemLoginRequired:
    """Chase (access_1) needs reauth; Citibank (access_2) is healthy.

    Regression test for a bug where a single item's ITEM_LOGIN_REQUIRED error during
    sync_statements aborted the whole job, so no items after the failing one were ever
    attempted.
    """

    def list_statements(self, access_token: str) -> dict:
        if access_token == "access_1":
            raise PlaidAPIError(
                "Plaid API request failed",
                status_code=400,
                details={"error_code": "ITEM_LOGIN_REQUIRED", "request_id": "req_1"},
            )
        assert access_token == "access_2"
        return {
            "institution_name": "Citibank Online",
            "accounts": [
                {
                    "account_id": "acc_2",
                    "account_name": "Checking",
                    "statements": [
                        {
                            "statement_id": "stmt_2",
                            "date_posted": "2026-06-30",
                            "month": 6,
                            "year": 2026,
                        }
                    ],
                }
            ],
        }

    def download_statement(self, access_token: str, statement_id: str) -> tuple[bytes, str | None]:
        assert access_token == "access_2"
        assert statement_id == "stmt_2"
        return b"%PDF-1.7 fake", None


def test_sync_continues_past_item_with_login_required(tmp_path) -> None:
    settings = Settings(plaid_env="sandbox", PSF_CONFIG_ROOT=tmp_path)

    upsert_linked_item(
        settings,
        LinkedItem(
            institution_id="ins_56",
            institution_name="Chase",
            item_id="item_1",
            access_token="access_1",
            accounts=[LinkedAccount(account_id="acc_1", account_name="Checking")],
        ),
    )
    upsert_linked_item(
        settings,
        LinkedItem(
            institution_id="ins_5",
            institution_name="Citibank Online",
            item_id="item_2",
            access_token="access_2",
            accounts=[LinkedAccount(account_id="acc_2", account_name="Checking")],
        ),
    )

    client = FakeSyncPlaidClientOneItemLoginRequired()
    captured_events: list[tuple[str, str, dict[str, str | int] | None]] = []

    summary = sync_statements(
        settings,
        plaid_client=client,
        event_callback=lambda event_type, message, metadata: captured_events.append(
            (event_type, message, metadata)
        ),
    )

    # The failing item (Chase) must not prevent the healthy item (Citibank) after it
    # from being listed and downloaded.
    assert summary.downloaded == 1
    assert summary.errors == 1

    event_types = [event_type for event_type, _message, _metadata in captured_events]
    assert "item_login_required" in event_types
    login_required_event = next(
        entry for entry in captured_events if entry[0] == "item_login_required"
    )
    assert login_required_event[2]["item_id"] == "item_1"
    assert login_required_event[2]["reauth_required"] is True

    config = load_configuration(settings)
    items_by_id = {item.item_id: item for item in config.linked_items}
    assert items_by_id["item_1"].login_required is True
    assert items_by_id["item_2"].login_required is False


def test_sync_clears_login_required_once_item_recovers(tmp_path) -> None:
    settings = Settings(plaid_env="sandbox", PSF_CONFIG_ROOT=tmp_path)

    upsert_linked_item(
        settings,
        LinkedItem(
            institution_id="ins_1",
            institution_name="Chase",
            item_id="item_1",
            access_token="access_1",
            accounts=[LinkedAccount(account_id="acc_1", account_name="Checking")],
        ),
    )

    failing_client = FakeSyncPlaidClientOneItemLoginRequired()
    sync_statements(settings, plaid_client=failing_client)

    config = load_configuration(settings)
    assert config.linked_items[0].login_required is True

    recovered_client = FakeSyncPlaidClient()
    sync_statements(settings, plaid_client=recovered_client)

    config = load_configuration(settings)
    assert config.linked_items[0].login_required is False


def test_refresh_statements_handles_failure_per_item(tmp_path) -> None:
    settings = Settings(plaid_env="sandbox", PSF_CONFIG_ROOT=tmp_path)

    linked_item = LinkedItem(
        institution_id="ins_1",
        institution_name="Chase",
        item_id="item_1",
        access_token="access_1",
        accounts=[LinkedAccount(account_id="acc_1", account_name="Checking")],
    )
    upsert_linked_item(settings, linked_item)

    client = FakeSyncPlaidClientRefreshFails()
    captured_events: list[tuple[str, str, dict[str, str | int] | None]] = []

    summary = refresh_statements(
        settings,
        plaid_client=client,
        event_callback=lambda event_type, message, metadata: captured_events.append(
            (event_type, message, metadata)
        ),
    )

    assert summary.requested == 0
    assert summary.failed == 1
    event_types = [event_type for event_type, _message, _metadata in captured_events]
    assert "statement_refresh_failed" in event_types


class FakeRelinkedPlaidClient:
    """The new item lists the same statement as before, but under a new statement_id."""

    def __init__(self) -> None:
        self.removed_tokens: list[str] = []
        self.download_calls = 0

    def remove_item(self, access_token: str) -> None:
        self.removed_tokens.append(access_token)

    def list_statements(self, access_token: str) -> dict:
        assert access_token == "access_new"
        return {
            "institution_name": "Chase",
            "accounts": [
                {
                    "account_id": "acc_new",
                    "account_name": "Everyday Checking",
                    "statements": [
                        {"statement_id": "stmt_new", "date_posted": "2026-06-30"},
                    ],
                }
            ],
        }

    def download_statement(self, access_token: str, statement_id: str) -> tuple[bytes, str | None]:
        self.download_calls += 1
        return b"%PDF-1.7 fake", None


def test_sync_merges_relinked_item_without_redownloading(tmp_path) -> None:
    settings = Settings(plaid_env="sandbox", PSF_CONFIG_ROOT=tmp_path)
    account = {"account_name": "Checking", "account_mask": "0001", "account_type": "depository"}
    upsert_linked_item(
        settings,
        LinkedItem(
            institution_id="ins_1",
            institution_name="Chase",
            item_id="item_old",
            access_token="access_old",
            accounts=[LinkedAccount(account_id="acc_old", **account)],
            created_at=datetime(2026, 7, 1, tzinfo=UTC),
        ),
    )
    save_state(
        settings,
        StateFile(
            environment="sandbox",
            downloaded_statements=[
                DownloadedStatement(
                    statement_id="stmt_old",
                    institution_name="Chase",
                    account_id="acc_old",
                    account_name="Checking",
                    statement_date=date(2026, 6, 30),
                    file_path=str(tmp_path / "old.pdf"),
                    dedupe_key="Chase|acc_old|stmt_old",
                )
            ],
        ),
    )
    upsert_linked_item(
        settings,
        LinkedItem(
            institution_id="ins_1",
            institution_name="Chase",
            item_id="item_new",
            access_token="access_new",
            accounts=[LinkedAccount(account_id="acc_new", **account)],
            created_at=datetime(2026, 10, 8, tzinfo=UTC),
        ),
    )

    client = FakeRelinkedPlaidClient()
    result = sync_statements(settings, plaid_client=client)

    assert client.removed_tokens == ["access_old"]
    assert [item.item_id for item in load_configuration(settings).linked_items] == ["item_new"]
    assert result.downloaded == 0
    assert result.skipped_existing == 1
    assert client.download_calls == 0
    [statement] = load_state(settings).downloaded_statements
    assert statement.account_id == "acc_new"
    assert statement.statement_id == "stmt_new"
    assert statement.dedupe_key == "Chase|acc_new|stmt_new"
    assert statement.file_path == str(tmp_path / "old.pdf")
