"""SQLite persistence for immutable ticker fleet configuration."""

from __future__ import annotations

import json
import hmac
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from sports_ticker.domain import (
    DisplaySettings,
    EventNotFoundError,
    GroupCredentialsError,
    NewsEvent,
    OverlayEvent,
    ScheduleBlock,
    ScheduleCondition,
    ScheduleRuleNotFoundError,
    ScoreAlertEvent,
    SpotifyAccountNotFoundError,
    TickerNotFoundError,
)

from sports_ticker.domain.settings import settings_from_mapping, settings_to_mapping

from .models import (
    DeviceMetadata,
    PairingState,
    SpotifyConnection,
    SpotifyOAuthAttempt,
    TickerRecord,
)


_UNSET = object()


def _jsonable(value: Any) -> Any:
    """Convert immutable containers into JSON-compatible values."""

    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, frozenset, set)):
        return [_jsonable(item) for item in value]
    if isinstance(value, bytearray):
        return bytes(value).decode("utf-8")
    return value


def _dump(value: Any) -> str:
    return json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":"))


def _clear_incompatible_sports_pin(settings: dict[str, Any]) -> None:
    """Clear pinned sports fields when a partial update changes the top-level mode."""

    if str(settings.get("mode", "sports")).strip().lower() != "sports":
        settings["sports_presentation"] = "rotation"
        settings["pinned_content_id"] = ""


def _pairing(value: PairingState | Mapping[str, Any] | None) -> PairingState | None:
    if value is None or isinstance(value, PairingState):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("pairing must be PairingState, a mapping, or None")
    clients = value.get("client_ids", value.get("clients", ()))
    return PairingState(
        pairing_code=value.get("pairing_code"),
        pairing_code_expires_at=value.get("pairing_code_expires_at", value.get("expires_at")),
        controller_group_id=value.get("controller_group_id"),
        paired=value.get("paired", False),
        client_ids=clients,
    )


def _device(value: DeviceMetadata | Mapping[str, Any] | None) -> DeviceMetadata:
    if value is None:
        return DeviceMetadata()
    if isinstance(value, DeviceMetadata):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("device metadata must be DeviceMetadata, a mapping, or None")
    metadata = value.get("metadata", {})
    if not isinstance(metadata, Mapping):
        metadata = {}
    metadata = dict(metadata)
    metadata.update(
        {
            key: item
            for key, item in value.items()
            if key not in {"last_seen", "last_seen_at", "metadata"}
        }
    )
    return DeviceMetadata(
        last_seen_at=value.get("last_seen_at", value.get("last_seen")),
        metadata=metadata,
    )


_TICKER_SELECT = (
    "SELECT t.ticker_id, t.name, t.created_at, t.updated_at, "
    "d.settings_json, "
    "p.pairing_code, p.pairing_code_expires_at, p.controller_group_id, "
    "p.paired AS pairing_paired, p.client_ids_json, "
    "dev.last_seen_at AS device_last_seen_at, dev.metadata_json AS device_metadata_json "
    "FROM tickers AS t "
    "LEFT JOIN ticker_display_settings AS d ON d.ticker_id = t.ticker_id "
    "LEFT JOIN ticker_pairing AS p ON p.ticker_id = t.ticker_id "
    "LEFT JOIN ticker_devices AS dev ON dev.ticker_id = t.ticker_id"
)
_CONTROLLER_SESSION_REFRESH_SECONDS = 60.0


class TickerRepository:
    """Persist global settings and isolated ticker records in SQLite."""

    def __init__(self, database: str | Path | sqlite3.Connection) -> None:
        """Open the database and create every required table explicitly."""

        if isinstance(database, sqlite3.Connection):
            self._connection = database
            self._owns_connection = False
        else:
            self._connection = sqlite3.connect(str(database), check_same_thread=False)
            self._owns_connection = True
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        if self._owns_connection:
            target = str(database).strip()
            if target != ":memory:" and not target.startswith("file::memory:"):
                self._connection.execute("PRAGMA journal_mode = WAL")
                self._connection.execute("PRAGMA synchronous = NORMAL")
        self._lock = threading.RLock()
        self._create_schema()
        from .update_ledger import UpdateLedger
        self.updates = UpdateLedger(self)

    def _create_schema(self) -> None:
        with self._transaction():
            schema = (
                """
                CREATE TABLE IF NOT EXISTS tickers (
                    ticker_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """,
                """

                CREATE TABLE IF NOT EXISTS ticker_display_settings (
                    ticker_id TEXT PRIMARY KEY,
                    settings_json TEXT NOT NULL,
                    FOREIGN KEY (ticker_id) REFERENCES tickers(ticker_id) ON DELETE CASCADE
                );
                """,
                """

                CREATE TABLE IF NOT EXISTS ticker_pairing (
                    ticker_id TEXT PRIMARY KEY,
                    pairing_code TEXT,
                    pairing_code_expires_at REAL,
                    controller_group_id TEXT,
                    paired INTEGER NOT NULL,
                    client_ids_json TEXT NOT NULL,
                    FOREIGN KEY (ticker_id) REFERENCES tickers(ticker_id) ON DELETE CASCADE
                );
                """,
                """

                CREATE TABLE IF NOT EXISTS ticker_devices (
                    ticker_id TEXT PRIMARY KEY,
                    last_seen_at REAL,
                    metadata_json TEXT NOT NULL,
                    FOREIGN KEY (ticker_id) REFERENCES tickers(ticker_id) ON DELETE CASCADE
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS device_credentials (
                    ticker_id TEXT PRIMARY KEY REFERENCES tickers(ticker_id) ON DELETE CASCADE,
                    token_sha256 TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS overlay_events (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL CHECK (event_type IN ('alerts', 'news')),
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    target_ticker_ids_json TEXT,
                    delivery_state TEXT NOT NULL CHECK (
                        delivery_state IN ('pending', 'acknowledged', 'expired')
                    )
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS overlay_event_deliveries (
                    event_id TEXT NOT NULL,
                    ticker_id TEXT NOT NULL,
                    delivery_state TEXT NOT NULL CHECK (
                        delivery_state IN ('acknowledged', 'expired')
                    ),
                    acknowledged_at REAL,
                    PRIMARY KEY (event_id, ticker_id),
                    FOREIGN KEY (event_id) REFERENCES overlay_events(event_id) ON DELETE CASCADE,
                    FOREIGN KEY (ticker_id) REFERENCES tickers(ticker_id) ON DELETE CASCADE
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS spotify_connections (
                    ticker_id TEXT NOT NULL,
                    spotify_account_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    refresh_token_ciphertext TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('connected', 'reauthorization_required')),
                    priority INTEGER NOT NULL DEFAULT 0 CHECK (priority IN (0, 1)),
                    connected_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (ticker_id, spotify_account_id),
                    FOREIGN KEY (ticker_id) REFERENCES tickers(ticker_id) ON DELETE CASCADE
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS controller_groups (
                    group_id TEXT PRIMARY KEY,
                    secret_hash TEXT NOT NULL UNIQUE,
                    created_at REAL NOT NULL
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS spotify_group_connections (
                    controller_group_id TEXT NOT NULL,
                    spotify_account_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    refresh_token_ciphertext TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('connected', 'reauthorization_required')),
                    priority INTEGER NOT NULL DEFAULT 0 CHECK (priority IN (0, 1)),
                    connected_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (controller_group_id, spotify_account_id)
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS spotify_oauth_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    ticker_id TEXT NOT NULL,
                    state_hash TEXT NOT NULL,
                    verifier_ciphertext TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    used_at REAL,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (ticker_id) REFERENCES tickers(ticker_id) ON DELETE CASCADE
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS controller_sessions (
                    token_hash TEXT PRIMARY KEY,
                    ticker_id TEXT NOT NULL,
                    controller_group_id TEXT,
                    created_at REAL NOT NULL,
                    last_used_at REAL NOT NULL,
                    FOREIGN KEY (ticker_id) REFERENCES tickers(ticker_id) ON DELETE CASCADE
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS ticker_schedule_blocks (
                    id TEXT PRIMARY KEY,
                    ticker_id TEXT NOT NULL,
                    days_of_week_json TEXT NOT NULL,
                    start_minute INTEGER NOT NULL,
                    end_minute INTEGER NOT NULL,
                    mode TEXT NOT NULL,
                    sports_filter TEXT,
                    enabled INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (ticker_id) REFERENCES tickers(ticker_id) ON DELETE CASCADE
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS ticker_schedule_conditions (
                    id TEXT PRIMARY KEY,
                    ticker_id TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('live_games')),
                    threshold INTEGER NOT NULL,
                    operator TEXT NOT NULL CHECK (operator IN ('gt', 'gte')),
                    when_mode TEXT NOT NULL,
                    action_sports_filter TEXT NOT NULL,
                    ignore_pinned INTEGER NOT NULL,
                    enabled INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (ticker_id) REFERENCES tickers(ticker_id) ON DELETE CASCADE
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS ticker_schedule_overrides (
                    ticker_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (ticker_id) REFERENCES tickers(ticker_id) ON DELETE CASCADE
                );
                """,
                """
                CREATE INDEX IF NOT EXISTS controller_sessions_ticker_id
                ON controller_sessions(ticker_id);
                """,
            )
            for statement in schema:
                self._connection.execute(statement)
            self._migrate_pairing_expiry_locked()
            self._migrate_controller_group_locked()
            self._migrate_controller_session_group_locked()
            self._migrate_spotify_connections_locked()
            self._migrate_schedule_override_expiry_locked()
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS ticker_schedule_blocks_ticker_day "
                "ON ticker_schedule_blocks(ticker_id, start_minute, end_minute)"
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS ticker_schedule_conditions_ticker "
                "ON ticker_schedule_conditions(ticker_id, threshold)"
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS controller_sessions_group_id "
                "ON controller_sessions(controller_group_id)"
            )
            self._connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS spotify_connections_one_priority "
                "ON spotify_connections(ticker_id) WHERE priority = 1"
            )
            self._connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS spotify_group_connections_one_priority "
                "ON spotify_group_connections(controller_group_id) WHERE priority = 1"
            )

    def _migrate_spotify_connections_locked(self) -> None:
        """Replace the former one-account table while preserving its account."""

        columns = {
            str(row["name"])
            for row in self._connection.execute("PRAGMA table_info(spotify_connections)")
        }
        if "priority" in columns:
            return
        self._connection.execute(
            "CREATE TABLE spotify_connections_next ("
            "ticker_id TEXT NOT NULL, spotify_account_id TEXT NOT NULL, "
            "display_name TEXT NOT NULL, scopes_json TEXT NOT NULL, "
            "refresh_token_ciphertext TEXT NOT NULL, "
            "status TEXT NOT NULL CHECK (status IN ('connected', 'reauthorization_required')), "
            "priority INTEGER NOT NULL DEFAULT 0 CHECK (priority IN (0, 1)), "
            "connected_at REAL NOT NULL, updated_at REAL NOT NULL, "
            "PRIMARY KEY (ticker_id, spotify_account_id), "
            "FOREIGN KEY (ticker_id) REFERENCES tickers(ticker_id) ON DELETE CASCADE)"
        )
        self._connection.execute(
            "INSERT INTO spotify_connections_next "
            "(ticker_id, spotify_account_id, display_name, scopes_json, "
            "refresh_token_ciphertext, status, priority, connected_at, updated_at) "
            "SELECT ticker_id, spotify_account_id, display_name, scopes_json, "
            "refresh_token_ciphertext, status, 0, connected_at, updated_at "
            "FROM spotify_connections"
        )
        self._connection.execute("DROP TABLE spotify_connections")
        self._connection.execute("ALTER TABLE spotify_connections_next RENAME TO spotify_connections")

    def _migrate_schedule_override_expiry_locked(self) -> None:
        """Add the expiry timestamp used by temporary app schedule overrides."""

        columns = {
            str(row["name"])
            for row in self._connection.execute("PRAGMA table_info(ticker_schedule_overrides)")
        }
        if "expires_at" not in columns:
            self._connection.execute(
                "ALTER TABLE ticker_schedule_overrides ADD COLUMN expires_at REAL NOT NULL DEFAULT 0"
            )

    def _migrate_pairing_expiry_locked(self) -> None:
        """Add durable pairing expiry to databases created before the field existed."""

        columns = {
            str(row["name"])
            for row in self._connection.execute("PRAGMA table_info(ticker_pairing)")
        }
        if "pairing_code_expires_at" not in columns:
            self._connection.execute(
                "ALTER TABLE ticker_pairing ADD COLUMN pairing_code_expires_at REAL"
            )

    def _migrate_controller_group_locked(self) -> None:
        """Add the controller group owner used by shared app integrations."""

        columns = {
            str(row["name"])
            for row in self._connection.execute("PRAGMA table_info(ticker_pairing)")
        }
        if "controller_group_id" not in columns:
            self._connection.execute(
                "ALTER TABLE ticker_pairing ADD COLUMN controller_group_id TEXT"
            )

    def _migrate_controller_session_group_locked(self) -> None:
        """Add nullable group ownership to existing controller sessions."""

        columns = {
            str(row["name"])
            for row in self._connection.execute("PRAGMA table_info(controller_sessions)")
        }
        if "controller_group_id" not in columns:
            self._connection.execute(
                "ALTER TABLE controller_sessions ADD COLUMN controller_group_id TEXT"
            )

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        with self._lock:
            started = not self._connection.in_transaction
            if started:
                self._connection.execute("BEGIN")
            try:
                yield
            except Exception:
                if started:
                    self._connection.rollback()
                raise
            else:
                if started:
                    self._connection.commit()

    def merge_device_telemetry(self, ticker_id: str, values: Mapping[str, Any], *, now: float) -> TickerRecord:
        """Merge device facts without overwriting concurrent server commands."""

        def _merge(_current: TickerRecord, metadata: dict[str, Any]) -> bool:
            metadata.update(
                {key: value for key, value in values.items() if key not in {"last_seen", "last_seen_at"}}
            )
            return True

        return self.mutate_device_metadata(ticker_id, _merge, last_seen_at=now)

    def set_device_credential_hash(self, ticker_id: str, token_sha256: str, *, now: float) -> None:
        """Rotate one device credential through an authorized application operation."""
        from .device_credentials import validate_device_hash
        digest = validate_device_hash(token_sha256)
        with self._transaction():
            self._require_ticker_locked(str(ticker_id).strip())
            self._connection.execute(
                "INSERT INTO device_credentials(ticker_id, token_sha256, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(ticker_id) DO UPDATE SET token_sha256=excluded.token_sha256, updated_at=excluded.updated_at",
                (str(ticker_id).strip(), digest, now),
            )

    def authorize_device(self, ticker_id: str, token: str) -> bool:
        """Compare one supplied device credential with its durable hash."""
        from .device_credentials import device_token_hash
        try:
            supplied = device_token_hash(token)
        except ValueError:
            return False
        return self.authorize_device_hash(ticker_id, supplied)

    def authorize_device_hash(self, ticker_id: str, digest: str) -> bool:
        """Authorize a registration digest inside the registration transaction boundary."""
        with self._lock:
            row = self._connection.execute("SELECT token_sha256 FROM device_credentials WHERE ticker_id = ?", (ticker_id,)).fetchone()
        return row is not None and hmac.compare_digest(digest, row["token_sha256"])

    def close(self) -> None:
        """Close the owned database connection."""

        if self._owns_connection:
            with self._lock:
                self._connection.close()

    def __enter__(self) -> TickerRepository:
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    def create_ticker(
        self,
        ticker_id: str | TickerRecord,
        display_settings: DisplaySettings | Mapping[str, Any] | None = None,
        *,
        name: str = "Ticker",
        pairing: PairingState | Mapping[str, Any] | None = None,
        device: DeviceMetadata | Mapping[str, Any] | None = None,
        credential_hash: str | None = None,
    ) -> TickerRecord:
        if isinstance(ticker_id, TickerRecord):
            record = ticker_id
        else:
            now = time.time()
            record = TickerRecord(
                ticker_id=ticker_id,
                name=name,
                display_settings=settings_from_mapping(display_settings),
                pairing=_pairing(pairing),
                device=_device(device),
                created_at=now,
                updated_at=now,
            )

        with self._transaction():
            try:
                self._insert_record(record)
                if credential_hash is not None:
                    self.set_device_credential_hash(record.ticker_id, credential_hash, now=record.created_at)
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"ticker already exists: {record.ticker_id}") from exc
        return self.get_ticker(record.ticker_id)  # type: ignore[return-value]

    def _insert_record(self, record: TickerRecord) -> None:
        self._connection.execute(
            "INSERT INTO tickers (ticker_id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (record.ticker_id, record.name, record.created_at, record.updated_at),
        )
        self._write_children(record)

    def _write_children(self, record: TickerRecord) -> None:
        self._connection.execute(
            "INSERT INTO ticker_display_settings (ticker_id, settings_json) VALUES (?, ?)",
            (record.ticker_id, _dump(settings_to_mapping(record.display_settings))),
        )
        if record.pairing is not None:
            self._connection.execute(
                "INSERT INTO ticker_pairing "
                "(ticker_id, pairing_code, pairing_code_expires_at, controller_group_id, paired, client_ids_json) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    record.ticker_id,
                    record.pairing.pairing_code,
                    record.pairing.pairing_code_expires_at,
                    record.pairing.controller_group_id,
                    int(record.pairing.paired),
                    _dump(record.pairing.client_ids),
                ),
            )
        self._connection.execute(
            "INSERT INTO ticker_devices (ticker_id, last_seen_at, metadata_json) VALUES (?, ?, ?)",
            (record.ticker_id, record.device.last_seen_at, _dump(record.device.metadata)),
        )

    def get_ticker(self, ticker_id: str) -> TickerRecord | None:
        identifier = str(ticker_id).strip()
        with self._lock:
            row = self._connection.execute(
                f"{_TICKER_SELECT} WHERE t.ticker_id = ?",
                (identifier,),
            ).fetchone()
            if row is None:
                return None
            return self._record_from_joined_row(row)

    @staticmethod
    def _record_from_joined_row(row: sqlite3.Row) -> TickerRecord:
        pairing = None
        if row["pairing_paired"] is not None:
            pairing = PairingState(
                pairing_code=row["pairing_code"],
                pairing_code_expires_at=row["pairing_code_expires_at"],
                controller_group_id=row["controller_group_id"],
                paired=bool(row["pairing_paired"]),
                client_ids=tuple(json.loads(row["client_ids_json"])),
            )
        device = DeviceMetadata()
        if row["device_metadata_json"] is not None:
            device = DeviceMetadata(
                last_seen_at=row["device_last_seen_at"],
                metadata=json.loads(row["device_metadata_json"]),
            )
        display = DisplaySettings()
        if row["settings_json"] is not None:
            display = settings_from_mapping(json.loads(row["settings_json"]))
        return TickerRecord(
            ticker_id=row["ticker_id"],
            name=row["name"],
            display_settings=display,
            pairing=pairing,
            device=device,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def list_tickers(self) -> tuple[TickerRecord, ...]:
        with self._lock:
            rows = self._connection.execute(
                f"{_TICKER_SELECT} ORDER BY t.ticker_id"
            ).fetchall()
            return tuple(self._record_from_joined_row(row) for row in rows)

    def create_ticker_schedule_block(self, block: ScheduleBlock) -> ScheduleBlock:
        """Persist one recurring schedule block for one ticker."""

        if not isinstance(block, ScheduleBlock):
            raise TypeError("schedule block must be ScheduleBlock")
        with self._transaction():
            try:
                self._connection.execute(
                    "INSERT INTO ticker_schedule_blocks "
                    "(id, ticker_id, days_of_week_json, start_minute, end_minute, mode, sports_filter, "
                    "enabled, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        block.id,
                        block.ticker_id,
                        _dump(list(block.days_of_week)),
                        block.start_minute,
                        block.end_minute,
                        block.mode,
                        block.sports_filter,
                        int(block.enabled),
                        block.created_at,
                        block.updated_at,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise ValueError(f"schedule block already exists: {block.id}") from error
        return self.get_ticker_schedule_block(block.ticker_id, block.id)  # type: ignore[return-value]

    def get_ticker_schedule_block(self, ticker_id: str, block_id: str) -> ScheduleBlock | None:
        """Return one ticker-owned recurring schedule block."""

        owner = str(ticker_id).strip()
        identifier = str(block_id).strip()
        with self._lock:
            row = self._connection.execute(
                "SELECT id, ticker_id, days_of_week_json, start_minute, end_minute, mode, sports_filter, "
                "enabled, created_at, updated_at FROM ticker_schedule_blocks WHERE id = ? AND ticker_id = ?",
                (identifier, owner),
            ).fetchone()
        return _ticker_schedule_block_from_row(row) if row is not None else None

    def list_ticker_schedule_blocks(self, ticker_id: str) -> tuple[ScheduleBlock, ...]:
        """Return one ticker's recurring blocks in weekly timeline order."""

        owner = str(ticker_id).strip()
        with self._lock:
            rows = self._connection.execute(
                "SELECT id, ticker_id, days_of_week_json, start_minute, end_minute, mode, sports_filter, "
                "enabled, created_at, updated_at FROM ticker_schedule_blocks "
                "WHERE ticker_id = ? ORDER BY start_minute, end_minute, id",
                (owner,),
            ).fetchall()
        return tuple(_ticker_schedule_block_from_row(row) for row in rows)

    def update_ticker_schedule_block(self, block: ScheduleBlock) -> ScheduleBlock:
        """Replace one ticker-owned recurring schedule block."""

        if not isinstance(block, ScheduleBlock):
            raise TypeError("schedule block must be ScheduleBlock")
        with self._transaction():
            cursor = self._connection.execute(
                "UPDATE ticker_schedule_blocks SET days_of_week_json = ?, start_minute = ?, end_minute = ?, "
                "mode = ?, sports_filter = ?, enabled = ?, created_at = ?, updated_at = ? "
                "WHERE id = ? AND ticker_id = ?",
                (
                    _dump(list(block.days_of_week)),
                    block.start_minute,
                    block.end_minute,
                    block.mode,
                    block.sports_filter,
                    int(block.enabled),
                    block.created_at,
                    block.updated_at,
                    block.id,
                    block.ticker_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ScheduleRuleNotFoundError(block.id, resource="schedule block")
        return self.get_ticker_schedule_block(block.ticker_id, block.id)  # type: ignore[return-value]

    def delete_ticker_schedule_block(self, ticker_id: str, block_id: str) -> bool:
        """Delete one ticker-owned recurring schedule block."""

        owner = str(ticker_id).strip()
        identifier = str(block_id).strip()
        with self._transaction():
            cursor = self._connection.execute(
                "DELETE FROM ticker_schedule_blocks WHERE id = ? AND ticker_id = ?",
                (identifier, owner),
            )
            return cursor.rowcount == 1

    def create_ticker_schedule_condition(self, condition: ScheduleCondition) -> ScheduleCondition:
        """Persist one recurring live-game condition for one ticker."""

        if not isinstance(condition, ScheduleCondition):
            raise TypeError("schedule condition must be ScheduleCondition")
        with self._transaction():
            try:
                self._connection.execute(
                    "INSERT INTO ticker_schedule_conditions "
                    "(id, ticker_id, kind, threshold, operator, when_mode, action_sports_filter, "
                    "ignore_pinned, enabled, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        condition.id,
                        condition.ticker_id,
                        condition.kind,
                        condition.threshold,
                        condition.operator,
                        condition.when_mode,
                        condition.action_sports_filter,
                        int(condition.ignore_pinned),
                        int(condition.enabled),
                        condition.created_at,
                        condition.updated_at,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise ValueError(f"schedule condition already exists: {condition.id}") from error
        return self.get_ticker_schedule_condition(condition.ticker_id, condition.id)  # type: ignore[return-value]

    def get_ticker_schedule_condition(self, ticker_id: str, condition_id: str) -> ScheduleCondition | None:
        """Return one ticker-owned recurring condition."""

        owner = str(ticker_id).strip()
        identifier = str(condition_id).strip()
        with self._lock:
            row = self._connection.execute(
                "SELECT id, ticker_id, kind, threshold, operator, when_mode, action_sports_filter, "
                "ignore_pinned, enabled, created_at, updated_at FROM ticker_schedule_conditions "
                "WHERE id = ? AND ticker_id = ?",
                (identifier, owner),
            ).fetchone()
        return _ticker_schedule_condition_from_row(row) if row is not None else None

    def list_ticker_schedule_conditions(self, ticker_id: str) -> tuple[ScheduleCondition, ...]:
        """Return one ticker's conditions in priority order."""

        owner = str(ticker_id).strip()
        with self._lock:
            rows = self._connection.execute(
                "SELECT id, ticker_id, kind, threshold, operator, when_mode, action_sports_filter, "
                "ignore_pinned, enabled, created_at, updated_at FROM ticker_schedule_conditions "
                "WHERE ticker_id = ? ORDER BY threshold, updated_at, id",
                (owner,),
            ).fetchall()
        return tuple(_ticker_schedule_condition_from_row(row) for row in rows)

    def update_ticker_schedule_condition(self, condition: ScheduleCondition) -> ScheduleCondition:
        """Replace one ticker-owned recurring condition."""

        if not isinstance(condition, ScheduleCondition):
            raise TypeError("schedule condition must be ScheduleCondition")
        with self._transaction():
            cursor = self._connection.execute(
                "UPDATE ticker_schedule_conditions SET kind = ?, threshold = ?, operator = ?, when_mode = ?, "
                "action_sports_filter = ?, ignore_pinned = ?, enabled = ?, created_at = ?, updated_at = ? "
                "WHERE id = ? AND ticker_id = ?",
                (
                    condition.kind,
                    condition.threshold,
                    condition.operator,
                    condition.when_mode,
                    condition.action_sports_filter,
                    int(condition.ignore_pinned),
                    int(condition.enabled),
                    condition.created_at,
                    condition.updated_at,
                    condition.id,
                    condition.ticker_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ScheduleRuleNotFoundError(condition.id, resource="schedule condition")
        return self.get_ticker_schedule_condition(condition.ticker_id, condition.id)  # type: ignore[return-value]

    def delete_ticker_schedule_condition(self, ticker_id: str, condition_id: str) -> bool:
        """Delete one ticker-owned recurring condition."""

        owner = str(ticker_id).strip()
        identifier = str(condition_id).strip()
        with self._transaction():
            cursor = self._connection.execute(
                "DELETE FROM ticker_schedule_conditions WHERE id = ? AND ticker_id = ?",
                (identifier, owner),
            )
            return cursor.rowcount == 1

    def schedule_override_expires_at(self, ticker_id: str, *, now: float) -> float | None:
        """Return one temporary override expiry and clear expired state."""

        identifier = str(ticker_id).strip()
        with self._lock:
            row = self._connection.execute(
                "SELECT expires_at FROM ticker_schedule_overrides WHERE ticker_id = ? AND enabled = 1",
                (identifier,),
            ).fetchone()
            if row is None:
                return None
            expires_at = float(row["expires_at"])
            if expires_at > float(now):
                return expires_at
        with self._transaction():
            self._connection.execute(
                "DELETE FROM ticker_schedule_overrides WHERE ticker_id = ? AND expires_at <= ?",
                (identifier, float(now)),
            )
        return None

    def schedule_override_enabled(self, ticker_id: str, *, now: float | None = None) -> bool:
        """Return whether one ticker has a live temporary app override."""

        timestamp = time.time() if now is None else float(now)
        return self.schedule_override_expires_at(ticker_id, now=timestamp) is not None

    def set_schedule_override(
        self,
        ticker_id: str,
        enabled: bool,
        *,
        expires_at: float | None,
        now: float,
    ) -> bool:
        """Set or clear one ticker's temporary app-owned schedule override."""

        identifier = str(ticker_id).strip()
        with self._transaction():
            self._require_ticker_locked(identifier)
            if enabled:
                if expires_at is None or float(expires_at) <= float(now):
                    raise ValueError("schedule override expiry must be in the future")
                self._connection.execute(
                    "INSERT INTO ticker_schedule_overrides (ticker_id, enabled, updated_at, expires_at) "
                    "VALUES (?, 1, ?, ?) ON CONFLICT(ticker_id) DO UPDATE SET enabled = 1, "
                    "updated_at = excluded.updated_at, expires_at = excluded.expires_at",
                    (identifier, float(now), float(expires_at)),
                )
            else:
                self._connection.execute(
                    "DELETE FROM ticker_schedule_overrides WHERE ticker_id = ?",
                    (identifier,),
                )
        return bool(enabled)

    def list_tickers_for_controller(self, token_hash: str) -> tuple[TickerRecord, ...]:
        """Return only tickers owned by one hashed controller token."""

        digest = str(token_hash).strip()
        if not digest:
            return ()
        with self._lock:
            rows = self._connection.execute(
                f"{_TICKER_SELECT} "
                "WHERE EXISTS ("
                "SELECT 1 FROM controller_sessions AS s "
                "WHERE s.ticker_id = t.ticker_id AND ("
                "s.token_hash = ? OR EXISTS ("
                "SELECT 1 FROM controller_sessions AS anchor "
                "WHERE anchor.token_hash = ? AND anchor.controller_group_id IS NOT NULL "
                "AND anchor.controller_group_id = s.controller_group_id))) "
                "ORDER BY t.ticker_id",
                (digest, digest),
            ).fetchall()
            return tuple(self._record_from_joined_row(row) for row in rows)

    def controller_group_id_for_ticker(self, ticker_id: str) -> str | None:
        """Return the shared controller group assigned to one ticker."""

        identifier = str(ticker_id).strip()
        with self._lock:
            row = self._connection.execute(
                "SELECT controller_group_id FROM ticker_pairing WHERE ticker_id = ?",
                (identifier,),
            ).fetchone()
            value = None if row is None else row["controller_group_id"]
            return str(value).strip() if value else None

    def controller_group_id_for_pairing_code(self, pairing_code: str) -> str | None:
        """Return the current group owner for one unexpired pairing code."""

        with self._lock:
            row = self._connection.execute(
                "SELECT controller_group_id FROM ticker_pairing WHERE pairing_code = ?",
                (str(pairing_code).strip(),),
            ).fetchone()
            value = None if row is None else row["controller_group_id"]
            return str(value).strip() if value else None

    def update_ticker_settings(
        self,
        ticker_id: str,
        *,
        name: str | object = _UNSET,
        display_settings: DisplaySettings | Mapping[str, Any] | object = _UNSET,
    ) -> TickerRecord:
        """Update ticker display settings or name inside one atomic transaction."""

        identifier = str(ticker_id).strip()
        with self._transaction():
            current = self.get_ticker(identifier)
            if current is None:
                raise TickerNotFoundError(identifier)
            next_settings = current.display_settings
            if display_settings is not _UNSET:
                if isinstance(display_settings, Mapping):
                    merged_settings = settings_to_mapping(current.display_settings)
                    merged_settings.update(display_settings)
                    _clear_incompatible_sports_pin(merged_settings)
                    next_settings = settings_from_mapping(merged_settings)
                else:
                    next_settings = settings_from_mapping(display_settings)  # type: ignore[arg-type]
            next_name = current.name if name is _UNSET else str(name)
            now = time.time()
            next_record = TickerRecord(
                ticker_id=current.ticker_id,
                name=next_name,
                display_settings=next_settings,
                pairing=current.pairing,
                device=current.device,
                created_at=current.created_at,
                updated_at=now,
            )
            self._connection.execute(
                "UPDATE tickers SET name = ?, updated_at = ? WHERE ticker_id = ?",
                (next_record.name, next_record.updated_at, identifier),
            )
            if display_settings is not _UNSET:
                self._connection.execute(
                    "INSERT INTO ticker_display_settings (ticker_id, settings_json) VALUES (?, ?) "
                    "ON CONFLICT(ticker_id) DO UPDATE SET settings_json = excluded.settings_json",
                    (identifier, _dump(settings_to_mapping(next_record.display_settings))),
                )
            return next_record

    def mutate_device_metadata(
        self,
        ticker_id: str,
        mutator: Callable[[TickerRecord, dict[str, Any]], bool | None],
        *,
        last_seen_at: float | None | object = _UNSET,
    ) -> TickerRecord:
        """Apply one atomic metadata transform without overwriting concurrent updates."""

        identifier = str(ticker_id).strip()
        with self._transaction():
            current = self.get_ticker(identifier)
            if current is None:
                raise TickerNotFoundError(identifier)
            metadata = dict(current.device.metadata)
            changed = mutator(current, metadata)
            if changed is False and last_seen_at is _UNSET:
                return current
            next_last_seen = current.device.last_seen_at if last_seen_at is _UNSET else last_seen_at
            next_device = DeviceMetadata(last_seen_at=next_last_seen, metadata=metadata)  # type: ignore[arg-type]
            now = time.time()
            next_record = TickerRecord(
                ticker_id=current.ticker_id,
                name=current.name,
                display_settings=current.display_settings,
                pairing=current.pairing,
                device=next_device,
                created_at=current.created_at,
                updated_at=now,
            )
            self._connection.execute(
                "INSERT INTO ticker_devices (ticker_id, last_seen_at, metadata_json) VALUES (?, ?, ?) "
                "ON CONFLICT(ticker_id) DO UPDATE SET "
                "last_seen_at = excluded.last_seen_at, metadata_json = excluded.metadata_json",
                (identifier, next_device.last_seen_at, _dump(next_device.metadata)),
            )
            self._connection.execute(
                "UPDATE tickers SET updated_at = ? WHERE ticker_id = ?",
                (now, identifier),
            )
            return next_record

    def update_pairing_state(
        self,
        ticker_id: str,
        pairing: PairingState | Mapping[str, Any] | None,
    ) -> TickerRecord:
        """Replace pairing state for one ticker inside an atomic transaction."""

        identifier = str(ticker_id).strip()
        with self._transaction():
            current = self.get_ticker(identifier)
            if current is None:
                raise TickerNotFoundError(identifier)
            next_pairing = _pairing(pairing)
            now = time.time()
            next_record = TickerRecord(
                ticker_id=current.ticker_id,
                name=current.name,
                display_settings=current.display_settings,
                pairing=next_pairing,
                device=current.device,
                created_at=current.created_at,
                updated_at=now,
            )
            if next_pairing is None:
                self._connection.execute(
                    "DELETE FROM ticker_pairing WHERE ticker_id = ?",
                    (identifier,),
                )
            else:
                self._connection.execute(
                    "INSERT INTO ticker_pairing "
                    "(ticker_id, pairing_code, pairing_code_expires_at, controller_group_id, paired, client_ids_json) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(ticker_id) DO UPDATE SET "
                    "pairing_code = excluded.pairing_code, "
                    "pairing_code_expires_at = excluded.pairing_code_expires_at, "
                    "controller_group_id = excluded.controller_group_id, "
                    "paired = excluded.paired, "
                    "client_ids_json = excluded.client_ids_json",
                    (
                        identifier,
                        next_pairing.pairing_code,
                        next_pairing.pairing_code_expires_at,
                        next_pairing.controller_group_id,
                        int(next_pairing.paired),
                        _dump(next_pairing.client_ids),
                    ),
                )
            self._connection.execute(
                "UPDATE tickers SET updated_at = ? WHERE ticker_id = ?",
                (now, identifier),
            )
            return next_record

    def delete_ticker(self, ticker_id: str) -> bool:
        identifier = str(ticker_id).strip()
        with self._transaction():
            row = self._connection.execute(
                "SELECT ticker_id FROM tickers WHERE ticker_id = ?", (identifier,)
            ).fetchone()
            if row is None:
                return False
            events = self._connection.execute(
                "SELECT event_id, target_ticker_ids_json FROM overlay_events "
                "WHERE target_ticker_ids_json IS NOT NULL"
            ).fetchall()
            for event in events:
                targets = tuple(str(value) for value in json.loads(event["target_ticker_ids_json"]))
                if identifier not in targets:
                    continue
                remaining = tuple(target for target in targets if target != identifier)
                if remaining:
                    self._connection.execute(
                        "UPDATE overlay_events SET target_ticker_ids_json = ? WHERE event_id = ?",
                        (_dump(remaining), event["event_id"]),
                    )
                else:
                    self._connection.execute(
                        "DELETE FROM overlay_events WHERE event_id = ?", (event["event_id"],)
                    )
            cursor = self._connection.execute("DELETE FROM tickers WHERE ticker_id = ?", (identifier,))
            return cursor.rowcount == 1

    def publish_event(self, event: OverlayEvent) -> OverlayEvent:
        """Persist one alert or news event with optional ticker targets."""

        if not isinstance(event, (ScoreAlertEvent, NewsEvent)):
            raise TypeError("event must be a ScoreAlertEvent or NewsEvent")
        targets = event.target_ticker_ids
        with self._transaction():
            if targets:
                placeholders = ", ".join("?" for _ in targets)
                rows = self._connection.execute(
                    f"SELECT ticker_id FROM tickers WHERE ticker_id IN ({placeholders})",
                    tuple(targets),
                ).fetchall()
                existing = {str(row["ticker_id"]) for row in rows}
                missing = [ticker_id for ticker_id in targets if ticker_id not in existing]
                if missing:
                    raise TickerNotFoundError(missing[0])
            try:
                self._connection.execute(
                    "INSERT INTO overlay_events "
                    "(event_id, event_type, kind, payload_json, created_at, expires_at, "
                    "target_ticker_ids_json, delivery_state) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        event.event_id,
                        event.event_type,
                        event.kind,
                        _dump(event.payload),
                        event.created_at,
                        event.expires_at,
                        None if targets is None else _dump(targets),
                        event.delivery_state,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"event already exists: {event.event_id}") from exc
        return event

    def publish(self, event: OverlayEvent) -> OverlayEvent:
        """Persist one durable overlay event."""

        return self.publish_event(event)

    def publish_alert(self, event: ScoreAlertEvent) -> ScoreAlertEvent:
        """Persist one score alert event."""

        result = self.publish_event(event)
        return result  # type: ignore[return-value]

    def publish_news(self, event: NewsEvent) -> NewsEvent:
        """Persist one news event."""

        result = self.publish_event(event)
        return result  # type: ignore[return-value]

    def read_pending_events(
        self,
        ticker_id: str,
        *,
        now: float | None = None,
        event_type: str | None = None,
    ) -> tuple[OverlayEvent, ...]:
        """Read unacknowledged active events visible to one ticker."""

        identifier = str(ticker_id).strip()
        current_time = time.time() if now is None else float(now)
        if event_type is not None and event_type not in {"alerts", "news"}:
            raise ValueError("event_type must be alerts or news")
        with self._lock:
            self._require_ticker_locked(identifier)
            query = (
                "SELECT e.event_id, e.event_type, e.kind, e.payload_json, e.created_at, e.expires_at, "
                "e.target_ticker_ids_json, e.delivery_state "
                "FROM overlay_events AS e "
                "LEFT JOIN overlay_event_deliveries AS d "
                "ON d.event_id = e.event_id AND d.ticker_id = ? "
                "WHERE e.created_at <= ? AND e.expires_at > ? AND e.delivery_state = 'pending' "
                "AND (d.delivery_state IS NULL OR d.delivery_state != 'acknowledged')"
            )
            parameters: list[Any] = [identifier, current_time, current_time]
            if event_type is not None:
                query += " AND e.event_type = ?"
                parameters.append(event_type)
            query += " ORDER BY e.created_at, e.event_id"
            rows = self._connection.execute(query, tuple(parameters)).fetchall()
            result: list[OverlayEvent] = []
            for row in rows:
                targets = self._event_targets(row)
                if targets is not None and identifier not in targets:
                    continue
                result.append(self._event_from_row(row))
            return tuple(result)

    def pending_events_for_ticker(
        self,
        ticker_id: str,
        *,
        now: float | None = None,
    ) -> tuple[OverlayEvent, ...]:
        """Return pending events for one ticker."""

        return self.read_pending_events(ticker_id, now=now)

    def read_pending_alerts(
        self,
        ticker_id: str,
        *,
        now: float | None = None,
    ) -> tuple[OverlayEvent, ...]:
        """Return pending score alerts for one ticker."""

        return self.read_pending_events(ticker_id, now=now, event_type="alerts")

    def read_pending_news(
        self,
        ticker_id: str,
        *,
        now: float | None = None,
    ) -> tuple[OverlayEvent, ...]:
        """Return pending news events for one ticker."""

        return self.read_pending_events(ticker_id, now=now, event_type="news")

    def acknowledge_event(
        self,
        ticker_id: str,
        event_id: str,
        *,
        now: float | None = None,
    ) -> bool:
        """Acknowledge one event for one authorized ticker."""

        identifier = str(ticker_id).strip()
        event_identifier = str(event_id).strip()
        current_time = time.time() if now is None else float(now)
        with self._transaction():
            self._require_ticker_locked(identifier)
            row = self._connection.execute(
                "SELECT event_id, expires_at, target_ticker_ids_json FROM overlay_events "
                "WHERE event_id = ?",
                (event_identifier,),
            ).fetchone()
            if row is None:
                raise EventNotFoundError(event_identifier)
            if row["expires_at"] <= current_time:
                return False
            targets = self._event_targets(row)
            if targets is not None and identifier not in targets:
                return False
            self._connection.execute(
                "INSERT INTO overlay_event_deliveries "
                "(event_id, ticker_id, delivery_state, acknowledged_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(event_id, ticker_id) DO UPDATE SET "
                "delivery_state = excluded.delivery_state, acknowledged_at = excluded.acknowledged_at",
                (event_identifier, identifier, "acknowledged", current_time),
            )
            return True

    def acknowledge(self, ticker_id: str, event_id: str, *, now: float | None = None) -> bool:
        """Acknowledge one durable event for one ticker."""

        return self.acknowledge_event(ticker_id, event_id, now=now)

    def remove_expired_events(self, *, now: float | None = None) -> int:
        """Delete expired events and their per-ticker delivery records."""

        current_time = time.time() if now is None else float(now)
        with self._transaction():
            cursor = self._connection.execute(
                "DELETE FROM overlay_events WHERE expires_at <= ?",
                (current_time,),
            )
            return int(cursor.rowcount)

    def remove_expired(self, *, now: float | None = None) -> int:
        """Delete expired durable events."""

        return self.remove_expired_events(now=now)

    def save_spotify_connection(self, connection: SpotifyConnection) -> SpotifyConnection:
        """Create or update one encrypted Spotify connection."""

        if not isinstance(connection, SpotifyConnection):
            raise TypeError("connection must be SpotifyConnection")
        with self._transaction():
            self._require_ticker_locked(connection.ticker_id)
            self._connection.execute(
                "INSERT INTO spotify_connections "
                "(ticker_id, spotify_account_id, display_name, scopes_json, "
                "refresh_token_ciphertext, status, priority, connected_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(ticker_id, spotify_account_id) DO UPDATE SET "
                "display_name = excluded.display_name, scopes_json = excluded.scopes_json, "
                "refresh_token_ciphertext = excluded.refresh_token_ciphertext, "
                "status = excluded.status, priority = excluded.priority, updated_at = excluded.updated_at",
                (
                    connection.ticker_id,
                    connection.spotify_account_id,
                    connection.display_name,
                    _dump(connection.scopes),
                    connection.refresh_token_ciphertext,
                    connection.status,
                    int(connection.priority),
                    connection.connected_at,
                    connection.updated_at,
                ),
            )
        return self.get_spotify_connection(
            connection.ticker_id, connection.spotify_account_id
        )  # type: ignore[return-value]

    def get_spotify_connection(
        self, ticker_id: str, spotify_account_id: str | None = None
    ) -> SpotifyConnection | None:
        """Read one encrypted Spotify connection for backend-only use."""

        identifier = str(ticker_id).strip()
        account_id = "" if spotify_account_id is None else str(spotify_account_id).strip()
        clause = "WHERE ticker_id = ?"
        values: tuple[str, ...] = (identifier,)
        if account_id:
            clause += " AND spotify_account_id = ?"
            values = (identifier, account_id)
        with self._lock:
            row = self._connection.execute(
                "SELECT ticker_id, spotify_account_id, display_name, scopes_json, "
                "refresh_token_ciphertext, status, priority, connected_at, updated_at "
                f"FROM spotify_connections {clause} "
                "ORDER BY priority DESC, connected_at ASC LIMIT 1",
                values,
            ).fetchone()
        if row is None:
            return None
        return self._spotify_connection_from_row(row)

    def list_spotify_connections(self, ticker_id: str) -> tuple[SpotifyConnection, ...]:
        """Read every encrypted Spotify connection for one ticker."""

        identifier = str(ticker_id).strip()
        with self._lock:
            rows = self._connection.execute(
                "SELECT ticker_id, spotify_account_id, display_name, scopes_json, "
                "refresh_token_ciphertext, status, priority, connected_at, updated_at "
                "FROM spotify_connections WHERE ticker_id = ? "
                "ORDER BY priority DESC, connected_at ASC",
                (identifier,),
            ).fetchall()
        return tuple(self._spotify_connection_from_row(row) for row in rows)

    def save_group_spotify_connection(self, group_id: str, connection: SpotifyConnection) -> SpotifyConnection:
        """Create or update one encrypted Spotify connection shared by a controller group."""

        identifier = str(group_id).strip()
        if not identifier:
            raise ValueError("controller group ID must not be empty")
        if not isinstance(connection, SpotifyConnection):
            raise TypeError("connection must be SpotifyConnection")
        with self._transaction():
            self._connection.execute(
                "INSERT INTO spotify_group_connections "
                "(controller_group_id, spotify_account_id, display_name, scopes_json, "
                "refresh_token_ciphertext, status, priority, connected_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(controller_group_id, spotify_account_id) DO UPDATE SET "
                "display_name = excluded.display_name, scopes_json = excluded.scopes_json, "
                "refresh_token_ciphertext = excluded.refresh_token_ciphertext, "
                "status = excluded.status, priority = excluded.priority, updated_at = excluded.updated_at",
                (
                    identifier,
                    connection.spotify_account_id,
                    connection.display_name,
                    _dump(connection.scopes),
                    connection.refresh_token_ciphertext,
                    connection.status,
                    int(connection.priority),
                    connection.connected_at,
                    connection.updated_at,
                ),
            )
        return self.get_group_spotify_connection(identifier, connection.spotify_account_id)  # type: ignore[return-value]

    def get_group_spotify_connection(
        self, group_id: str, spotify_account_id: str | None = None
    ) -> SpotifyConnection | None:
        """Read one shared encrypted Spotify connection."""

        values: list[str] = [str(group_id).strip()]
        clause = "WHERE controller_group_id = ?"
        if spotify_account_id:
            clause += " AND spotify_account_id = ?"
            values.append(str(spotify_account_id).strip())
        with self._lock:
            row = self._connection.execute(
                "SELECT controller_group_id AS ticker_id, spotify_account_id, display_name, scopes_json, "
                "refresh_token_ciphertext, status, priority, connected_at, updated_at "
                f"FROM spotify_group_connections {clause} "
                "ORDER BY priority DESC, connected_at ASC LIMIT 1",
                tuple(values),
            ).fetchone()
        return None if row is None else self._spotify_connection_from_row(row)

    def list_group_spotify_connections(
        self, group_id: str, *, fallback_ticker_id: str | None = None
    ) -> tuple[SpotifyConnection, ...]:
        """Read shared connections and support legacy ticker-owned records during migration."""

        identifier = str(group_id).strip()
        with self._lock:
            rows = self._connection.execute(
                "SELECT controller_group_id AS ticker_id, spotify_account_id, display_name, scopes_json, "
                "refresh_token_ciphertext, status, priority, connected_at, updated_at "
                "FROM spotify_group_connections WHERE controller_group_id = ? "
                "ORDER BY priority DESC, connected_at ASC",
                (identifier,),
            ).fetchall()
            if not rows and fallback_ticker_id:
                rows = self._connection.execute(
                    "SELECT ticker_id, spotify_account_id, display_name, scopes_json, "
                    "refresh_token_ciphertext, status, priority, connected_at, updated_at "
                    "FROM spotify_connections WHERE ticker_id = ? "
                    "ORDER BY priority DESC, connected_at ASC",
                    (str(fallback_ticker_id).strip(),),
                ).fetchall()
        return tuple(self._spotify_connection_from_row(row) for row in rows)

    def delete_group_spotify_connection(self, group_id: str, spotify_account_id: str | None = None) -> bool:
        """Remove one shared Spotify account or every account in a controller group."""

        identifier = str(group_id).strip()
        with self._transaction():
            if spotify_account_id:
                cursor = self._connection.execute(
                    "DELETE FROM spotify_group_connections WHERE controller_group_id = ? AND spotify_account_id = ?",
                    (identifier, str(spotify_account_id).strip()),
                )
            else:
                cursor = self._connection.execute(
                    "DELETE FROM spotify_group_connections WHERE controller_group_id = ?",
                    (identifier,),
                )
            return cursor.rowcount > 0

    def set_group_spotify_priority(
        self, group_id: str, spotify_account_id: str | None
    ) -> tuple[SpotifyConnection, ...]:
        """Set one preferred shared Spotify account for a controller group."""

        identifier = str(group_id).strip()
        account_id = str(spotify_account_id or "").strip()
        with self._transaction():
            if account_id:
                row = self._connection.execute(
                    "SELECT 1 FROM spotify_group_connections "
                    "WHERE controller_group_id = ? AND spotify_account_id = ?",
                    (identifier, account_id),
                ).fetchone()
                if row is None:
                    raise SpotifyAccountNotFoundError(account_id)
            self._connection.execute(
                "UPDATE spotify_group_connections SET priority = 0 WHERE controller_group_id = ?",
                (identifier,),
            )
            if account_id:
                self._connection.execute(
                    "UPDATE spotify_group_connections SET priority = 1 "
                    "WHERE controller_group_id = ? AND spotify_account_id = ?",
                    (identifier, account_id),
                )
        return self.list_group_spotify_connections(identifier)

    @staticmethod
    def _spotify_connection_from_row(row: sqlite3.Row) -> SpotifyConnection:
        """Build one Spotify connection from a database row."""

        return SpotifyConnection(
            ticker_id=row["ticker_id"],
            spotify_account_id=row["spotify_account_id"],
            display_name=row["display_name"],
            scopes=tuple(json.loads(row["scopes_json"])),
            refresh_token_ciphertext=row["refresh_token_ciphertext"],
            status=row["status"],
            priority=bool(row["priority"]),
            connected_at=row["connected_at"],
            updated_at=row["updated_at"],
        )

    def set_spotify_priority(
        self, ticker_id: str, spotify_account_id: str | None
    ) -> tuple[SpotifyConnection, ...]:
        """Set one preferred account, or clear the account preference."""

        identifier = str(ticker_id).strip()
        account_id = str(spotify_account_id or "").strip()
        with self._transaction():
            self._require_ticker_locked(identifier)
            if account_id:
                row = self._connection.execute(
                    "SELECT 1 FROM spotify_connections "
                    "WHERE ticker_id = ? AND spotify_account_id = ?",
                    (identifier, account_id),
                ).fetchone()
                if row is None:
                    raise SpotifyAccountNotFoundError(account_id)
            self._connection.execute(
                "UPDATE spotify_connections SET priority = 0 WHERE ticker_id = ?",
                (identifier,),
            )
            if account_id:
                self._connection.execute(
                    "UPDATE spotify_connections SET priority = 1 "
                    "WHERE ticker_id = ? AND spotify_account_id = ?",
                    (identifier, account_id),
                )
        return self.list_spotify_connections(identifier)

    def delete_spotify_connection(
        self, ticker_id: str, spotify_account_id: str | None = None
    ) -> bool:
        """Delete one Spotify connection, or all ticker connections when omitted."""

        identifier = str(ticker_id).strip()
        account_id = str(spotify_account_id or "").strip()
        with self._transaction():
            self._require_ticker_locked(identifier)
            if not account_id:
                self._connection.execute(
                    "DELETE FROM spotify_oauth_attempts WHERE ticker_id = ?", (identifier,)
                )
                cursor = self._connection.execute(
                    "DELETE FROM spotify_connections WHERE ticker_id = ?", (identifier,)
                )
            else:
                cursor = self._connection.execute(
                    "DELETE FROM spotify_connections "
                    "WHERE ticker_id = ? AND spotify_account_id = ?",
                    (identifier, account_id),
                )
            return cursor.rowcount > 0

    def exchange_pairing_code(
        self,
        pairing_code: str,
        token_hash: str,
        *,
        now: float | None = None,
        controller_group_id: str | None = None,
        controller_group_secret_hash: str | None = None,
    ) -> TickerRecord:
        """Consume one pairing code and create one controller token record."""

        code = str(pairing_code).strip()
        digest = str(token_hash).strip()
        if not code or not digest:
            raise ValueError("pairing code and controller token are required")
        current_time = time.time() if now is None else float(now)
        group_id = str(controller_group_id or "").strip() or None
        secret_hash = str(controller_group_secret_hash or "").strip() or None
        if (group_id is None) != (secret_hash is None):
            raise ValueError("controller group credentials must be provided together")
        with self._transaction():
            row = self._connection.execute(
                "SELECT ticker_id, pairing_code_expires_at, controller_group_id FROM ticker_pairing WHERE pairing_code = ?",
                (code,),
            ).fetchone()
            if row is None:
                raise ValueError("pairing code is invalid or already used")
            expires_at = row["pairing_code_expires_at"]
            if expires_at is not None and current_time > float(expires_at):
                raise ValueError("pairing code has expired")
            ticker_id = str(row["ticker_id"])
            stored_group_id = str(row["controller_group_id"] or "").strip() or None
            if stored_group_id is not None and group_id is not None and stored_group_id != group_id:
                raise ValueError("pairing code belongs to another controller group")
            session_group_id = group_id
            if group_id is not None:
                assert secret_hash is not None
                group_row = self._connection.execute(
                    "SELECT secret_hash FROM controller_groups WHERE group_id = ?",
                    (group_id,),
                ).fetchone()
                if group_row is None:
                    if stored_group_id is not None:
                        raise GroupCredentialsError("controller group credentials are invalid")
                    self._connection.execute(
                        "INSERT INTO controller_groups (group_id, secret_hash, created_at) VALUES (?, ?, ?)",
                        (group_id, secret_hash, current_time),
                    )
                elif not hmac.compare_digest(str(group_row["secret_hash"]), secret_hash):
                    raise GroupCredentialsError("controller group credentials are invalid")
            self._connection.execute(
                "INSERT INTO controller_sessions (token_hash, ticker_id, controller_group_id, created_at, last_used_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (digest, ticker_id, session_group_id, current_time, current_time),
            )
            self._connection.execute(
                "UPDATE ticker_pairing SET paired = 1, pairing_code = NULL, pairing_code_expires_at = NULL, controller_group_id = ? WHERE ticker_id = ?",
                (stored_group_id or group_id, ticker_id),
            )
            record = self.get_ticker(ticker_id)
            if record is None:
                raise TickerNotFoundError(ticker_id)
            return record

    def issue_pairing_code(
        self,
        ticker_id: str,
        pairing_code: str,
        *,
        expires_at: float | None = None,
    ) -> TickerRecord:
        """Issue one unused controller pairing code for an existing ticker."""

        identifier = str(ticker_id).strip()
        code = str(pairing_code).strip()
        if not identifier or not code:
            raise ValueError("ticker ID and pairing code are required")
        with self._transaction():
            self._require_ticker_locked(identifier)
            existing = self._connection.execute(
                "SELECT ticker_id FROM ticker_pairing WHERE pairing_code = ?",
                (code,),
            ).fetchone()
            if existing is not None and str(existing["ticker_id"]) != identifier:
                raise ValueError("pairing code is already in use")
            pairing_row = self._connection.execute(
                "SELECT paired FROM ticker_pairing WHERE ticker_id = ?",
                (identifier,),
            ).fetchone()
            if pairing_row is None:
                self._connection.execute(
                    "INSERT INTO ticker_pairing "
                    "(ticker_id, pairing_code, pairing_code_expires_at, paired, client_ids_json) VALUES (?, ?, ?, ?, ?)",
                    (identifier, code, expires_at, 0, _dump(())),
                )
            else:
                self._connection.execute(
                    "UPDATE ticker_pairing SET pairing_code = ?, pairing_code_expires_at = ? WHERE ticker_id = ?",
                    (code, expires_at, identifier),
                )
            record = self.get_ticker(identifier)
            if record is None:
                raise TickerNotFoundError(identifier)
            return record

    def unpair_ticker(
        self,
        ticker_id: str,
        pairing_code: str,
        *,
        expires_at: float | None = None,
    ) -> TickerRecord:
        """Revoke one controller and reset the ticker to pairing mode."""

        identifier = str(ticker_id).strip()
        code = str(pairing_code).strip()
        if not identifier or not code:
            raise ValueError("ticker ID and pairing code are required")
        with self._transaction():
            self._require_ticker_locked(identifier)
            existing = self._connection.execute(
                "SELECT ticker_id FROM ticker_pairing WHERE pairing_code = ?",
                (code,),
            ).fetchone()
            if existing is not None and str(existing["ticker_id"]) != identifier:
                raise ValueError("pairing code is already in use")
            self._connection.execute(
                "DELETE FROM controller_sessions WHERE ticker_id = ?", (identifier,)
            )
            self._connection.execute(
                "DELETE FROM spotify_oauth_attempts WHERE ticker_id = ?", (identifier,)
            )
            self._connection.execute(
                "DELETE FROM spotify_connections WHERE ticker_id = ?", (identifier,)
            )
            self._connection.execute(
                "INSERT INTO ticker_pairing "
                "(ticker_id, pairing_code, pairing_code_expires_at, controller_group_id, paired, client_ids_json) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(ticker_id) DO UPDATE SET pairing_code = excluded.pairing_code, "
                "pairing_code_expires_at = excluded.pairing_code_expires_at, "
                "controller_group_id = excluded.controller_group_id, "
                "paired = excluded.paired, client_ids_json = excluded.client_ids_json",
                (identifier, code, expires_at, None, 0, _dump(())),
            )
            self._connection.execute(
                "UPDATE tickers SET updated_at = ? WHERE ticker_id = ?",
                (time.time(), identifier),
            )
            record = self.get_ticker(identifier)
            if record is None:
                raise TickerNotFoundError(identifier)
            return record

    def authorize_controller(
        self,
        ticker_id: str,
        token_hash: str,
        *,
        now: float | None = None,
    ) -> bool:
        """Validate one opaque controller token for its bound ticker."""

        identifier = str(ticker_id).strip()
        digest = str(token_hash).strip()
        if not identifier or not digest:
            return False
        current_time = time.time() if now is None else float(now)
        with self._lock:
            row = self._connection.execute(
                "SELECT last_used_at FROM controller_sessions "
                "WHERE token_hash = ? AND (ticker_id = ? OR (controller_group_id IS NOT NULL AND EXISTS ("
                "SELECT 1 FROM ticker_pairing WHERE ticker_id = ? AND controller_group_id = controller_sessions.controller_group_id)))",
                (digest, identifier, identifier),
            ).fetchone()
        if row is None:
            return False
        if current_time - float(row["last_used_at"]) >= _CONTROLLER_SESSION_REFRESH_SECONDS:
            with self._transaction():
                self._connection.execute(
                    "UPDATE controller_sessions SET last_used_at = ? WHERE token_hash = ?",
                    (current_time, digest),
                )
        return True

    def create_spotify_oauth_attempt(self, attempt: SpotifyOAuthAttempt) -> None:
        """Persist one authorization attempt before opening Spotify."""

        if not isinstance(attempt, SpotifyOAuthAttempt):
            raise TypeError("attempt must be SpotifyOAuthAttempt")
        with self._transaction():
            self._require_ticker_locked(attempt.ticker_id)
            self._connection.execute(
                "DELETE FROM spotify_oauth_attempts WHERE expires_at <= ? OR used_at IS NOT NULL",
                (attempt.created_at,),
            )
            self._connection.execute(
                "INSERT INTO spotify_oauth_attempts "
                "(attempt_id, ticker_id, state_hash, verifier_ciphertext, expires_at, used_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    attempt.attempt_id,
                    attempt.ticker_id,
                    attempt.state_hash,
                    attempt.verifier_ciphertext,
                    attempt.expires_at,
                    attempt.used_at,
                    attempt.created_at,
                ),
            )

    def consume_spotify_oauth_attempt(
        self,
        attempt_id: str,
        state_hash: str,
        *,
        now: float | None = None,
    ) -> SpotifyOAuthAttempt:
        """Atomically consume a matching unexpired OAuth attempt."""

        identifier = str(attempt_id).strip()
        digest = str(state_hash).strip()
        current_time = time.time() if now is None else float(now)
        with self._transaction():
            row = self._connection.execute(
                "SELECT attempt_id, ticker_id, state_hash, verifier_ciphertext, expires_at, used_at, created_at "
                "FROM spotify_oauth_attempts WHERE attempt_id = ?",
                (identifier,),
            ).fetchone()
            if row is None or row["used_at"] is not None or row["expires_at"] <= current_time:
                raise ValueError("Spotify authorization attempt is invalid or expired")
            if not hmac.compare_digest(str(row["state_hash"]), digest):
                raise ValueError("Spotify authorization state is invalid")
            self._connection.execute(
                "UPDATE spotify_oauth_attempts SET used_at = ? WHERE attempt_id = ? AND used_at IS NULL",
                (current_time, identifier),
            )
            return SpotifyOAuthAttempt(
                attempt_id=row["attempt_id"],
                ticker_id=row["ticker_id"],
                state_hash=row["state_hash"],
                verifier_ciphertext=row["verifier_ciphertext"],
                expires_at=row["expires_at"],
                created_at=row["created_at"],
                used_at=current_time,
            )

    def _require_ticker_locked(self, ticker_id: str) -> None:
        if not ticker_id:
            raise ValueError("ticker_id must not be empty")
        row = self._connection.execute(
            "SELECT ticker_id FROM tickers WHERE ticker_id = ?", (ticker_id,)
        ).fetchone()
        if row is None:
            raise TickerNotFoundError(ticker_id)

    @staticmethod
    def _event_targets(row: sqlite3.Row) -> tuple[str, ...] | None:
        value = row["target_ticker_ids_json"]
        if value is None:
            return None
        targets = tuple(str(item) for item in json.loads(value))
        return targets or None

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> OverlayEvent:
        event_type = row["event_type"]
        event_class = ScoreAlertEvent if event_type == "alerts" else NewsEvent
        return event_class(
            event_id=row["event_id"],
            kind=row["kind"],
            payload=json.loads(row["payload_json"]),
            created_at=row["created_at"],
            expires_at=row["expires_at"],
            target_ticker_ids=TickerRepository._event_targets(row),
            delivery_state=row["delivery_state"],
        )

    def create(self, *args: Any, **kwargs: Any) -> TickerRecord:
        return self.create_ticker(*args, **kwargs)

    def get(self, ticker_id: str) -> TickerRecord | None:
        return self.get_ticker(ticker_id)

    def list(self) -> tuple[TickerRecord, ...]:
        return self.list_tickers()

    def delete(self, ticker_id: str) -> bool:
        return self.delete_ticker(ticker_id)


def _ticker_schedule_block_from_row(row: sqlite3.Row) -> ScheduleBlock:
    """Build one ticker-owned schedule block from a database row."""

    return ScheduleBlock(
        id=row["id"],
        ticker_id=row["ticker_id"],
        days_of_week=tuple(json.loads(row["days_of_week_json"])),
        start_minute=row["start_minute"],
        end_minute=row["end_minute"],
        mode=row["mode"],
        sports_filter=row["sports_filter"],
        enabled=bool(row["enabled"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _ticker_schedule_condition_from_row(row: sqlite3.Row) -> ScheduleCondition:
    """Build one ticker-owned schedule condition from a database row."""

    return ScheduleCondition(
        id=row["id"],
        ticker_id=row["ticker_id"],
        kind=row["kind"],
        threshold=row["threshold"],
        operator=row["operator"],
        when_mode=row["when_mode"],
        action_sports_filter=row["action_sports_filter"],
        ignore_pinned=bool(row["ignore_pinned"]),
        enabled=bool(row["enabled"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


__all__ = ["TickerRepository"]
