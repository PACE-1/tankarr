# Code map: users and access

These small modules decide who a request is from and what it may do.

| Module | Holds |
|---|---|
| `auth.py` | Checks credentials: login, session, API key, local address, trusted proxy. Produces a `Principal`. |
| `access.py` | `Principal`, `Role`, `Policy`, `CurrentUser`, `AccessMiddleware`. |
| `users.py` | `UserStore`: accounts, password hashes, session stamps. The first administrator is row 1 without a password; its login stays in the settings. |
| `user_routes.py` | `/api/users`, for administrators. |
| `route_policies.py` | `ROUTE_POLICIES`: one line per route. This table is the permissions matrix. |
| `api_keys.py` | `ApiKeyStore` and `/api/auth/keys`: a user's limited keys. |
| `api_v1.py` | `/api/v1`: typed routes for other applications. |
| `opds.py` | `/opds`: the read-only catalogue for reader apps. |
| `reader_app.py` | `/v1`: the API of the Tankarr Reader app, for the login of any account. |
| `content_limit.py` | The optional highest content rating of a user. |
| `requester_view.py` | Allow-lists: which fields of a series, book or link a requester sees. |

## The path of a request

1. `AuthenticationMiddleware` calls `AuthenticationManager.identify`. No user: 401, except for the public paths listed in `auth.py`.
2. The user is stored in the request scope (`set_principal`).
3. `AccessMiddleware` finds the route and its policy. No policy, or not allowed: 403.
4. For a user with a content limit it checks the path parameters `manga_id`, `release_id` and `chapter_id`. Outside the limit: 404, the same answer as for a series that does not exist.
5. The route runs.

An installation without a required login has one user, the first administrator (`OWNER_ID`), and so has every request that is let in by its local address, by the trusted proxy or by the API key.

## Accounts and sessions

- `UserStore.get(user_id)` answers from memory; every write reloads it. `User.principal()` is what a request carries.
- A session of another user than the first administrator names the user and the account's `stamp`. `UserStore.update` renews the stamp for a new role, a new password or a blocked sign-in, and deleting removes the account, so such a session ends with the next request. Ids are never used again.
- Nobody can change their own account on `/api/users`, and the first administrator cannot be changed at all. That is why an administrator always remains.
- A valid session counts before the local address: a requester who signed in at home stays a requester.
- It also counts before a password or key in the same request. Otherwise a requester could try the administrator's password from their own session without the throttle counting it.
- `oidc.py` finds the account by issuer and subject. Only with admin groups or owner subjects configured are there separate accounts; changing these settings signs everybody out.

## Personal data

| Table | Key | Holds |
|---|---|---|
| `reader_bookmark` | user, series | One reading position per series |
| `reader_preference` | user, series | Reading view; null follows the series |
| `dismissed_alert` | user, alert | Alerts of the System page |
| `anilist_account` | user | The connected AniList account, without its token |
| `anilist_progress` | user, series | Finished books that wait to be sent |

The `Database` methods for them require `user_id`. A new personal table references `user_account(id) ON DELETE CASCADE`. When books are merged or split, `reset_chapter_files` moves the bookmarks of every user.

`anilist_progress.py` holds everything about the last two. The tokens are in `anilist-tokens.json` (mode 0600), under the random key that the account row names, so they are in no backup. Something personal that is not in the database is removed by a function in `UserStore.on_delete`.

## Adding a route

1. Add its line to `ROUTE_POLICIES`: `ADMIN`, or `REQUESTER` when a requester needs it. `tests/test_access.py` fails without it.
2. Ask for the user with a parameter `user: CurrentUser`; `user.user_id` is the key for everything personal.
3. A `REQUESTER` route returns no file paths, sources, job or error texts. Check `user.is_admin` before adding any of these, and prefer an allow-list. Its validator (`ETag`) must differ from the administrator's when the body does.
4. Name path parameters `manga_id` or `release_id`, so that the content limit applies by itself. A route that lists series filters with `visible_series`; one that lists catalogue titles returns `visible_titles(database, user, titles)`, as search and discovery do.

## Limited keys

A limited key belongs to a user and carries scopes, for example `reading`. It opens a route only when the route names that scope **and** the user's role is enough.

- `ApiKeyStore` keeps one row per key in `api_key`: user, name, scopes and the SHA-256 digest. The key itself (`tk_` and 32 letters) is only in the answer that creates it.
- `ApiKeyStore.principal` reads the account on every request, so its role, content limit and `disabled` apply at once.
- Something that starts like such a key and is not valid raises `RefusedCredential`: neither a session nor a local address lets the request in then.
- Only below `/opds` a key may also be the password of HTTP Basic, whatever the user name. Any other password is refused there, also a correct one of an account.
- To open a route to an existing scope, name it in the policy: `Policy(Access.REQUESTER, scope="reading")`. For a new scope add it to `KeyScope`, and to `ADMIN_SCOPES` when its routes are for administrators.

Another kind of credential is a function `(scope) -> Principal | None` in `AuthenticationManager.limited_credentials`. It returns None quickly for every other request, and it runs before the login checks. The release push key is one.

A refused key counts as a failed sign-in when it came in the `Authorization` or `X-Api-Key` header. A key in the address needs its own throttle; the calendar feed shows how.

`Principal.is_admin` is false for every limited key, also for a key of an administrator, so such a key gets the requester's view.

## The Tankarr Reader app

The routes under `/v1` take the login of any account and no limited key. The list goes through `requester_series` and `visible_series`; every other path is checked by its `manga_id` or `release_id`. One route is not: `DELETE /v1/series/{series_id}/bookmark` removes only the user's own bookmark and always gives the same answer, because the app repeats it until it succeeds.

A login that is refused there stays refused at a trusted address, which would otherwise make it the first administrator.

## Rules that must hold

| Rule | Test |
|---|---|
| Every route has a policy, every policy a route. | `test_every_route_has_a_policy_and_every_policy_a_route` |
| A requester reaches only the routes marked `REQUESTER`. | `test_the_matrix_holds_for_every_route` |
| The release push key and the calendar key each open one route. | `test_the_installation_keys_open_exactly_one_route` |
| No paths or operational data for a requester. | `test_a_requester_reads_the_library_without_paths_or_operational_data` |
| A changed or deleted user is signed out at once. | `tests/test_users.py` |
| The first administrator keeps bookmarks after an upgrade from schema 16 and 25, and after a restore. | `tests/test_users.py` |
| A content limit hides a series everywhere. | `test_a_content_limit_hides_a_series_everywhere` |
| A key opens the routes of its scope only, and nothing its user may not do now. | `tests/test_api_keys.py` |
| No key in the database, a list or the log. | `test_a_key_is_shown_once_and_stored_as_a_digest` |
| An app reaches only readable books within the content limit, and no file outside the library. | `tests/test_opds.py` |
| The Tankarr Reader app shows an added account nothing outside its limit, and its login opens no administrator route. | `tests/test_reader_app.py` |
| The schema of `/api/v1` changes only on purpose. | `test_the_published_schema_only_changes_on_purpose` |

## The versioned API

Register its routes with `@app.get("/api/v1/...")`, not with an `APIRouter`: `AccessMiddleware` reads the routes of the application. Give every route a response model. Never rename or remove a field, a parameter or a path, and never make a parameter required. After an intended addition run `UPDATE_API_V1=1 pytest tests/test_api_v1.py` and read the difference in `tests/fixtures/api-v1.json`.
