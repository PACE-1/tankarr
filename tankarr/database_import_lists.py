"""What Tankarr did with each entry of an import list, per list account."""

from __future__ import annotations

from typing import Any

from tankarr.database_common import utc_now


class ImportListStore:
    """The import list methods of ``Database``."""

    def import_list_items(self, provider: str, account: str) -> list[dict[str, Any]]:
        """The ledger of one list account; an added work no longer in the
        library reads as 'removed' (the operator deleted it)."""

        with self.connect() as connection:
            rows = connection.execute(
                "SELECT item.provider, item.account, item.external_id, item.title, "
                "item.catalogue_id, item.manga_id, "
                "CASE WHEN item.status IN ('added', 'in_library') "
                "AND item.manga_id IS NOT NULL AND manga.id IS NULL "
                "THEN 'removed' ELSE item.status END AS status, "
                "item.reason, item.created_at, item.updated_at "
                "FROM import_list_item AS item "
                "LEFT JOIN manga ON manga.id = item.manga_id "
                "WHERE item.provider = ? AND item.account = ? "
                "ORDER BY item.updated_at DESC, item.external_id",
                (str(provider), str(account)),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_import_list_item(
        self,
        provider: str,
        account: str,
        external_id: str,
        *,
        status: str,
        title: str = "",
        catalogue_id: str | None = None,
        manga_id: str | None = None,
        reason: str = "",
    ) -> None:
        now = utc_now()
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO import_list_item (
                    provider, account, external_id, title, catalogue_id,
                    manga_id, status, reason, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider, account, external_id) DO UPDATE SET
                    title = excluded.title,
                    catalogue_id = excluded.catalogue_id,
                    manga_id = excluded.manga_id,
                    status = excluded.status,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (
                    str(provider),
                    str(account),
                    str(external_id),
                    str(title or ""),
                    catalogue_id,
                    manga_id,
                    str(status),
                    str(reason or "")[:500],
                    now,
                    now,
                ),
            )

    def requeue_import_list_items(
        self,
        provider: str,
        account: str,
        *,
        from_status: str,
        to_status: str,
        reason: str,
        external_ids: list[str] | None = None,
    ) -> int:
        """Move entries of one status to another (skipped → retry)."""

        query = (
            "UPDATE import_list_item SET status = ?, reason = ?, updated_at = ? "
            "WHERE provider = ? AND account = ? AND status = ?"
        )
        params: list[Any] = [
            str(to_status),
            str(reason),
            utc_now(),
            str(provider),
            str(account),
            str(from_status),
        ]
        if external_ids is not None:
            if not external_ids:
                return 0
            query += f" AND external_id IN ({','.join('?' * len(external_ids))})"
            params.extend(str(item) for item in external_ids)
        with self.connect() as connection:
            return int(connection.execute(query, params).rowcount)
