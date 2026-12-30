"""Authors, their aliases and works, and which series they belong to."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from typing import Any

from tankarr.database_common import utc_now


class AuthorStore:
    """The author methods of ``Database``."""

    def create_author(self, author_id: str, display_name: str) -> dict[str, Any]:
        now = utc_now()
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO author (
                    id, display_name, created_at, updated_at
                ) VALUES (?, ?, ?, ?)
                """,
                (author_id, display_name, now, now),
            )
            row = connection.execute(
                "SELECT * FROM author WHERE id=?", (author_id,)
            ).fetchone()
            return self._decode_author_row(connection, row)

    def add_author_alias(
        self,
        author_id: str,
        *,
        normalized_name: str,
        name: str,
        source_url: str,
    ) -> None:
        now = utc_now()
        with self.connect() as connection:
            self._require_author(connection, author_id)
            connection.execute(
                """
                INSERT INTO author_alias (
                    author_id, normalized_name, name, source_url, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(author_id, normalized_name) DO UPDATE SET
                    name=excluded.name,
                    source_url=excluded.source_url,
                    updated_at=excluded.updated_at
                """,
                (author_id, normalized_name, name, source_url, now, now),
            )
            connection.execute(
                "UPDATE author SET updated_at=? WHERE id=?", (now, author_id)
            )

    def find_authors_by_alias(self, normalized_name: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT author.*
                FROM author
                JOIN author_alias ON author_alias.author_id = author.id
                WHERE author.merged_into IS NULL
                  AND author_alias.normalized_name=?
                ORDER BY author.created_at, author.id
                """,
                (normalized_name,),
            ).fetchall()
            return [self._decode_author_row(connection, row) for row in rows]

    def get_author(
        self, author_id: str, *, include_works: bool = True
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            requested = author_id
            seen: set[str] = set()
            row = connection.execute(
                "SELECT * FROM author WHERE id=?", (author_id,)
            ).fetchone()
            while row is not None and row["merged_into"]:
                current = str(row["id"])
                if current in seen:
                    raise RuntimeError(f"Author merge cycle detected at {current}")
                seen.add(current)
                row = connection.execute(
                    "SELECT * FROM author WHERE id=?", (row["merged_into"],)
                ).fetchone()
            if row is None:
                return None
            result = self._decode_author_row(
                connection, row, include_works=include_works
            )
            result["redirected_from"] = requested if requested != result["id"] else None
            return result

    def list_authors(
        self, *, include_merged: bool = False, include_works: bool = False
    ) -> list[dict[str, Any]]:
        where = "" if include_merged else "WHERE merged_into IS NULL"
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM author {where} ORDER BY lower(display_name), id"
            ).fetchall()
            return [
                self._decode_author_row(connection, row, include_works=include_works)
                for row in rows
            ]

    def list_author_identities(
        self, *, include_merged: bool = False
    ) -> list[dict[str, Any]]:
        """Bulk form used by reconciliation; avoids per-author SQL queries."""

        where = "" if include_merged else "WHERE merged_into IS NULL"
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM author {where} ORDER BY lower(display_name), id"
            ).fetchall()
            result = {
                str(row["id"]): {
                    **dict(row),
                    "aliases": [],
                    "work_ids": [],
                    "work_count": 0,
                    "library_manga_count": 0,
                }
                for row in rows
            }
            if not result:
                return []
            placeholders = ",".join("?" for _ in result)
            for alias in connection.execute(
                f"""
                SELECT author_id, normalized_name, name, source_url
                FROM author_alias
                WHERE author_id IN ({placeholders})
                ORDER BY lower(name), normalized_name
                """,
                tuple(result),
            ).fetchall():
                result[str(alias["author_id"])]["aliases"].append(dict(alias))
            for work in connection.execute(
                f"""
                SELECT author_id, catalogue_id
                FROM author_work
                WHERE author_id IN ({placeholders})
                ORDER BY catalogue_id
                """,
                tuple(result),
            ).fetchall():
                result[str(work["author_id"])]["work_ids"].append(
                    str(work["catalogue_id"])
                )
            for author_id, item in result.items():
                item["work_count"] = len(item["work_ids"])
            for linked in connection.execute(
                f"""
                SELECT author_id, COUNT(*) AS manga_count
                FROM manga_author
                WHERE author_id IN ({placeholders})
                GROUP BY author_id
                """,
                tuple(result),
            ).fetchall():
                result[str(linked["author_id"])]["library_manga_count"] = int(
                    linked["manga_count"]
                )
        return list(result.values())

    def update_author_display_name(self, author_id: str, display_name: str) -> None:
        """Apply the refresh-derived spelling unless a manual override is set."""

        with self.connect() as connection:
            self._require_author(connection, author_id)
            connection.execute(
                "UPDATE author SET display_name=?, updated_at=? "
                "WHERE id=? AND display_name_override IS NULL",
                (display_name, utc_now(), author_id),
            )

    def set_author_display_name_override(
        self, author_id: str, display_name: str | None
    ) -> None:
        """Pin the shown name, or clear the pin with None.

        The override is copied into display_name so every reader shows it.
        Clearing keeps the current name and makes the author due for a refresh,
        which restores the most observed catalogue spelling.
        """

        now = utc_now()
        with self.connect() as connection:
            self._require_author(connection, author_id)
            if display_name is None:
                connection.execute(
                    "UPDATE author SET display_name_override=NULL, "
                    "next_refresh_at=?, updated_at=? WHERE id=?",
                    (now, now, author_id),
                )
            else:
                connection.execute(
                    "UPDATE author SET display_name=?, display_name_override=?, "
                    "updated_at=? WHERE id=?",
                    (display_name, display_name, now, author_id),
                )

    def seed_author_work(self, author_id: str, card: dict[str, Any]) -> None:
        catalogue_id = str(card.get("external_id") or "").strip()
        if not catalogue_id:
            return
        now = utc_now()
        payload = {
            key: value
            for key, value in card.items()
            if key not in {"in_library", "library_manga_id"}
        }
        with self.connect() as connection:
            self._require_author(connection, author_id)
            connection.execute(
                """
                INSERT INTO mangabaka_work (catalogue_id, data_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(catalogue_id) DO UPDATE SET
                    data_json=excluded.data_json,
                    updated_at=excluded.updated_at
                """,
                (catalogue_id, json.dumps(payload, ensure_ascii=False), now),
            )
            connection.execute(
                """
                INSERT INTO author_work (
                    author_id, catalogue_id, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(author_id, catalogue_id) DO UPDATE SET
                    last_seen_at=excluded.last_seen_at
                """,
                (author_id, catalogue_id, now, now),
            )

    def replace_author_works(
        self,
        author_id: str,
        cards: list[dict[str, Any]],
        *,
        refreshed_at: str,
        next_refresh_at: str,
    ) -> None:
        by_id = {
            str(card.get("external_id") or "").strip(): {
                key: value
                for key, value in card.items()
                if key not in {"in_library", "library_manga_id"}
            }
            for card in cards
            if str(card.get("external_id") or "").strip()
        }
        with self.connect() as connection:
            self._require_author(connection, author_id)
            for catalogue_id, payload in by_id.items():
                connection.execute(
                    """
                    INSERT INTO mangabaka_work (catalogue_id, data_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(catalogue_id) DO UPDATE SET
                        data_json=excluded.data_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        catalogue_id,
                        json.dumps(payload, ensure_ascii=False),
                        refreshed_at,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO author_work (
                        author_id, catalogue_id, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(author_id, catalogue_id) DO UPDATE SET
                        last_seen_at=excluded.last_seen_at
                    """,
                    (author_id, catalogue_id, refreshed_at, refreshed_at),
                )
            if by_id:
                placeholders = ",".join("?" for _ in by_id)
                connection.execute(
                    f"DELETE FROM author_work WHERE author_id=? "
                    f"AND catalogue_id NOT IN ({placeholders})",
                    (author_id, *by_id),
                )
            else:
                connection.execute(
                    "DELETE FROM author_work WHERE author_id=?", (author_id,)
                )
            connection.execute(
                """
                UPDATE author
                SET last_refreshed_at=?, next_refresh_at=?, refresh_failures=0,
                    last_refresh_error=NULL, updated_at=?
                WHERE id=?
                """,
                (refreshed_at, next_refresh_at, refreshed_at, author_id),
            )

    def mark_author_refreshed(
        self, author_id: str, *, refreshed_at: str, next_refresh_at: str
    ) -> None:
        """Record a successful refresh that found no works, keeping links."""

        with self.connect() as connection:
            self._require_author(connection, author_id)
            connection.execute(
                """
                UPDATE author
                SET last_refreshed_at=?, next_refresh_at=?, refresh_failures=0,
                    last_refresh_error=NULL, updated_at=?
                WHERE id=?
                """,
                (refreshed_at, next_refresh_at, refreshed_at, author_id),
            )

    def record_author_refresh_failure(
        self, author_id: str, *, error: str, next_refresh_at: str
    ) -> None:
        now = utc_now()
        with self.connect() as connection:
            self._require_author(connection, author_id)
            connection.execute(
                """
                UPDATE author
                SET refresh_failures=refresh_failures + 1,
                    last_refresh_error=?, next_refresh_at=?, updated_at=?
                WHERE id=?
                """,
                (error[:1000], next_refresh_at, now, author_id),
            )

    def list_authors_due(self, now: str, *, limit: int = 1) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT author.*
                FROM author
                WHERE author.merged_into IS NULL
                  AND EXISTS (
                      SELECT 1 FROM manga_author WHERE manga_author.author_id=author.id
                  )
                  AND (author.next_refresh_at IS NULL OR author.next_refresh_at <= ?)
                ORDER BY
                    CASE WHEN author.next_refresh_at IS NULL THEN 0 ELSE 1 END,
                    author.next_refresh_at,
                    author.created_at
                LIMIT ?
                """,
                (now, max(1, int(limit))),
            ).fetchall()
            return [self._decode_author_row(connection, row) for row in rows]

    def replace_manga_authors(self, manga_id: str, links: list[dict[str, Any]]) -> None:
        now = utc_now()
        by_author: dict[str, dict[str, set[str]]] = {}
        for link in links:
            author_id = str(link.get("author_id") or "").strip()
            if not author_id:
                continue
            grouped = by_author.setdefault(
                author_id, {"credited_names": set(), "roles": set()}
            )
            grouped["credited_names"].update(
                str(value).strip()
                for value in link.get("credited_names") or []
                if str(value).strip()
            )
            grouped["roles"].update(
                str(value).strip()
                for value in link.get("roles") or []
                if str(value).strip()
            )
        with self.connect() as connection:
            self._require_manga(connection, manga_id)
            for author_id, values in by_author.items():
                self._require_author(connection, author_id)
                connection.execute(
                    """
                    INSERT INTO manga_author (
                        manga_id, author_id, credited_names_json, roles_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(manga_id, author_id) DO UPDATE SET
                        credited_names_json=excluded.credited_names_json,
                        roles_json=excluded.roles_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        manga_id,
                        author_id,
                        json.dumps(
                            sorted(values["credited_names"]), ensure_ascii=False
                        ),
                        json.dumps(sorted(values["roles"]), ensure_ascii=False),
                        now,
                        now,
                    ),
                )
            if by_author:
                placeholders = ",".join("?" for _ in by_author)
                connection.execute(
                    f"DELETE FROM manga_author WHERE manga_id=? "
                    f"AND author_id NOT IN ({placeholders})",
                    (manga_id, *by_author),
                )
            else:
                connection.execute(
                    "DELETE FROM manga_author WHERE manga_id=?", (manga_id,)
                )

    def list_manga_authors(self, manga_id: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT author.id, author.display_name,
                       manga_author.credited_names_json, manga_author.roles_json
                FROM manga_author
                JOIN author ON author.id=manga_author.author_id
                WHERE manga_author.manga_id=? AND author.merged_into IS NULL
                ORDER BY lower(author.display_name), author.id
                """,
                (manga_id,),
            ).fetchall()
        return [
            {
                "id": str(row["id"]),
                "name": str(row["display_name"]),
                "credited_names": json.loads(row["credited_names_json"] or "[]"),
                "roles": json.loads(row["roles_json"] or "[]"),
            }
            for row in rows
        ]

    def library_manga_for_author(self, author_id: str) -> list[dict[str, Any]]:
        """Library series linked to one author, as ``list_manga`` rows."""

        with self.connect() as connection:
            ids = [
                str(row["manga_id"])
                for row in connection.execute(
                    "SELECT manga_id FROM manga_author WHERE author_id=?",
                    (author_id,),
                ).fetchall()
            ]
        if not ids:
            return []
        return self.list_manga(ids, with_logical_counts=False)

    def manga_authors_by_series(self) -> dict[str, list[dict[str, Any]]]:
        """``list_manga_authors`` for every series in one query."""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT manga_author.manga_id, author.id, author.display_name,
                       manga_author.credited_names_json, manga_author.roles_json
                FROM manga_author
                JOIN author ON author.id=manga_author.author_id
                WHERE author.merged_into IS NULL
                ORDER BY manga_author.manga_id, lower(author.display_name), author.id
                """
            ).fetchall()
        links: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            links[str(row["manga_id"])].append(
                {
                    "id": str(row["id"]),
                    "name": str(row["display_name"]),
                    "credited_names": json.loads(row["credited_names_json"] or "[]"),
                    "roles": json.loads(row["roles_json"] or "[]"),
                }
            )
        return dict(links)

    def merge_authors(
        self,
        target_author_id: str,
        source_author_id: str,
        *,
        reason: str,
        evidence: dict[str, Any],
    ) -> None:
        if target_author_id == source_author_id:
            return
        now = utc_now()
        with self.connect() as connection:
            target = self._require_author(connection, target_author_id)
            source = self._require_author(connection, source_author_id)
            if target["merged_into"] or source["merged_into"]:
                raise ValueError("Author merges require two active author records")
            connection.execute(
                """
                INSERT INTO author_alias (
                    author_id, normalized_name, name, source_url, created_at, updated_at
                )
                SELECT ?, normalized_name, name, source_url, created_at, ?
                FROM author_alias WHERE author_id=?
                ON CONFLICT(author_id, normalized_name) DO UPDATE SET
                    updated_at=excluded.updated_at
                """,
                (target_author_id, now, source_author_id),
            )
            connection.execute(
                """
                INSERT INTO author_work (
                    author_id, catalogue_id, first_seen_at, last_seen_at
                )
                SELECT ?, catalogue_id, first_seen_at, last_seen_at
                FROM author_work WHERE author_id=?
                ON CONFLICT(author_id, catalogue_id) DO UPDATE SET
                    last_seen_at=MAX(author_work.last_seen_at, excluded.last_seen_at)
                """,
                (target_author_id, source_author_id),
            )
            source_links = connection.execute(
                "SELECT * FROM manga_author WHERE author_id=?",
                (source_author_id,),
            ).fetchall()
            for source_link in source_links:
                manga_id = str(source_link["manga_id"])
                target_link = connection.execute(
                    "SELECT * FROM manga_author WHERE manga_id=? AND author_id=?",
                    (manga_id, target_author_id),
                ).fetchone()
                names = set(json.loads(source_link["credited_names_json"] or "[]"))
                roles = set(json.loads(source_link["roles_json"] or "[]"))
                created_at = str(source_link["created_at"])
                if target_link is not None:
                    names.update(json.loads(target_link["credited_names_json"] or "[]"))
                    roles.update(json.loads(target_link["roles_json"] or "[]"))
                    created_at = min(created_at, str(target_link["created_at"]))
                connection.execute(
                    """
                    INSERT INTO manga_author (
                        manga_id, author_id, credited_names_json, roles_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(manga_id, author_id) DO UPDATE SET
                        credited_names_json=excluded.credited_names_json,
                        roles_json=excluded.roles_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        manga_id,
                        target_author_id,
                        json.dumps(sorted(names), ensure_ascii=False),
                        json.dumps(sorted(roles), ensure_ascii=False),
                        created_at,
                        now,
                    ),
                )
            connection.execute(
                "DELETE FROM manga_author WHERE author_id=?", (source_author_id,)
            )
            connection.execute(
                "UPDATE author SET merged_into=? WHERE merged_into=?",
                (target_author_id, source_author_id),
            )
            connection.execute(
                """
                UPDATE author
                SET merged_into=?, next_refresh_at=?, updated_at=?
                WHERE id=?
                """,
                (target_author_id, now, now, source_author_id),
            )
            connection.execute(
                "UPDATE author SET next_refresh_at=?, updated_at=? WHERE id=?",
                (now, now, target_author_id),
            )
            if source["display_name_override"]:
                # A name chosen by hand survives the merge unless the target
                # has its own.
                connection.execute(
                    """
                    UPDATE author SET display_name=?, display_name_override=?
                    WHERE id=? AND display_name_override IS NULL
                    """,
                    (
                        source["display_name_override"],
                        source["display_name_override"],
                        target_author_id,
                    ),
                )
            connection.execute(
                """
                INSERT INTO author_merge (
                    source_author_id, target_author_id, reason, evidence_json, merged_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(source_author_id) DO UPDATE SET
                    target_author_id=excluded.target_author_id,
                    reason=excluded.reason,
                    evidence_json=excluded.evidence_json,
                    merged_at=excluded.merged_at
                """,
                (
                    source_author_id,
                    target_author_id,
                    reason,
                    json.dumps(evidence, ensure_ascii=False),
                    now,
                ),
            )

    @staticmethod
    def _require_author(connection: sqlite3.Connection, author_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM author WHERE id=?", (author_id,)
        ).fetchone()
        if row is None:
            raise KeyError(author_id)
        return row

    @staticmethod
    def _decode_author_row(
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        include_works: bool = True,
    ) -> dict[str, Any]:
        result = dict(row)
        author_id = str(row["id"])
        alias_rows = connection.execute(
            """
            SELECT normalized_name, name, source_url, created_at, updated_at
            FROM author_alias
            WHERE author_id=?
            ORDER BY lower(name), normalized_name
            """,
            (author_id,),
        ).fetchall()
        aliases = [dict(alias) for alias in alias_rows]
        result["aliases"] = aliases
        result["source_urls"] = list(
            dict.fromkeys(
                str(alias["source_url"])
                for alias in alias_rows
                if str(alias["source_url"] or "").strip()
            )
        )
        work_rows = connection.execute(
            """
            SELECT author_work.catalogue_id, mangabaka_work.data_json
            FROM author_work
            JOIN mangabaka_work
              ON mangabaka_work.catalogue_id=author_work.catalogue_id
            WHERE author_work.author_id=?
            ORDER BY author_work.catalogue_id
            """,
            (author_id,),
        ).fetchall()
        result["work_ids"] = [str(work["catalogue_id"]) for work in work_rows]
        if include_works:
            result["works"] = [
                json.loads(work["data_json"] or "{}") for work in work_rows
            ]
        result["work_count"] = len(work_rows)
        result["library_manga_count"] = int(
            connection.execute(
                "SELECT COUNT(*) FROM manga_author WHERE author_id=?", (author_id,)
            ).fetchone()[0]
        )
        result["merged_from"] = [
            {
                "id": str(merged["id"]),
                "name": str(merged["display_name"]),
                "reason": str(merged["reason"]),
                "evidence": json.loads(merged["evidence_json"] or "{}"),
                "merged_at": str(merged["merged_at"]),
            }
            for merged in connection.execute(
                """
                SELECT source.id, source.display_name, author_merge.reason,
                       author_merge.evidence_json, author_merge.merged_at
                FROM author_merge
                JOIN author AS source ON source.id=author_merge.source_author_id
                WHERE author_merge.target_author_id=?
                ORDER BY author_merge.merged_at, source.id
                """,
                (author_id,),
            ).fetchall()
        ]
        result["refresh_failures"] = int(result.get("refresh_failures") or 0)
        return result
