# Code map: requests

A user asks for a title; an administrator approves or declines it; the state then follows the files.

| Module | Holds |
|---|---|
| `requests.py` | `RequestStore`: the table `title_request`. `Requests`: create, approve, follow. |
| `request_routes.py` | `/api/requests` for everybody, `/api/requests/queue` for administrators. |
| `request_rules.py` | The table `request_rule`: a user's limit and automatic approval. |
| `request_notices.py` | Who hears what about a request. |
| `notification_outbox.py`, `personal_notification_routes.py` | Notifications that are tried again, and a user's own channels: `/api/notifications`. |
| `comic_runs.py` | `ComicRuns`: comics as titles (`cv:<Comic Vine id>`): search, look-up, their series, and how often requesters may ask Comic Vine. |
| `reading_lists.py` | A user's own AniList list: `/api/reading-list`, and the loop that reads it. |
| `recommendations.py` | Because you read: `/api/recommendations`, and the titles a user does not want to see. |
| `catalogue_add.py` | `CatalogueAdds.add`: the one way a catalogue work joins the library, and the table `series_setup`. |

## Adding a work

Add New, an approval, an import list and the adoption of files all call `CatalogueAdds.add`. `TankarrService.add_catalogue_series` writes the series and calls `together` in the same transaction: quality profile, single volumes, the `series_setup` row and the answered requests. Afterwards the set-up runs in the background (identity, sources, first search) and deletes its row. Start-up runs every row that is left.

While the catalogue is down, `set_up` raises `SourceUnreachable` before the search, because nothing is known to be missing yet. The row stays, and `CatalogueAdds` tries again after `RETRY_SECONDS`.

## One request

- A row belongs to one user and one MangaBaka id, or `cv:<id>` for a comic. The queue groups rows by title.
- `create` reads the catalogue's own record. It checks the content limit against that record and against a series that is already in the library.
- `approve` answers the ids the administrator saw, inside the transaction that adds or changes the series. The second of two approvals finds nothing open: 409, and its transaction is undone.
- A title in the library is extended instead of added: monitor mode, single volumes, search. If the series already follows everything that was asked, the request is approved without a decision. The same user cannot ask for that again, and has at most `MAX_COVERED` such requests for one title.
- Any other add of the title settles its open requests. `sync` does so for a series that got its catalogue identity later.
- `sync` runs every 30 seconds and writes `progress` from the counts of the library page, or per volume from `load_series_units`.

## Comics

- `title_allowed` in `content_limit.py` decides for both catalogues: with a content limit there are no runs of Comic Vine, whatever their text says. A comic from MangaBaka follows its rating. `ComicRuns` refuses before it asks Comic Vine. A pinned comic in the library stays unrated even when another catalogue rates a namesake.
- A run marked as adult is left out of a requester's search and refused as "not found" unless the call says `adult`.
- `Allowance` limits what requesters spend of the key, for each user and together. Answers are kept for an hour, single runs for six. A question that Comic Vine does not answer is given back; an id it does not know is not. An administrator's search is always new and is not counted.
- The request stores what the approval needs (`work.comic`), so approving asks Comic Vine nothing. `CatalogueAdds.add_comic` adds the manual work and pins it in one transaction. The set-up then reads the list of issues, and turns the monitoring on when the run is not numbered from 1.
- A comic is requested as a whole run. When the library has another run of the same name and year, nothing is monitored unless the administrator chooses it, and automatic approval leaves the request to them.

## Limits and automatic approval

- `RequestStore.create` checks the limit in the transaction that stores the row. `size` is the number of volumes a request counts for: the named volumes, one for new releases only, otherwise the catalogue's volume count, or its chapters divided by nine, or one when neither is known. A row with size 0 was covered by the library and counts for nothing. Declined and withdrawn requests give their share back.
- `automatic` marks a request that needs no administrator. `approve_automatic` runs right after `create` and on every `sync`, so a request survives a crash or a catalogue that is down. An error that will not go away makes it `failed`: an administrator answers it.

## Notifications

- Everything about a request is written to `notification_outbox` in the transaction that causes it. `NotificationOutbox.run` sends it, with eight attempts over about two hours.
- `Notifier` sends the installation's other events at once; what a channel refuses goes to the outbox too.
- `told` keeps a file that goes and comes back from being announced twice.
- A user stores an ntfy topic or the number and token of a Discord webhook, never a host. The URL is built from the administrator's setting or a constant, and redirects are not followed.

## Reading lists and recommendations

- `ReadingLists.sync` runs `AniListImportList` with the statuses `PLANNING` and the ledger `user:<id>`, and hands every work to `Requests.create`. All checks of a request by hand hold. `RequestLimit` pauses an entry without recording it, so it comes up again; every other refusal is final.
- The ledger belongs to the user, not to the AniList name: a title is requested once, also after another list is linked. Deleting the user deletes it (trigger `forget_reading_list`).
- `Recommendations.for_user` asks `Discovery.similar` about the six series the user has the latest bookmarks in, by MangaBaka id. It leaves out owned, requested and dismissed titles and applies the content limit. It is off while discovery is off.

## Screens

| File in `frontend/src` | Holds |
|---|---|
| `components/RequestDialog.tsx` | What a requester sends, and `RequestOptionsContext`: set for a requester, null for an administrator. |
| `components/DiscoverTitles.tsx` | `TitleAction`: the one button of a title. The server's `title_state` decides what a requester sees. |
| `pages/MyRequestsPage.tsx`, `pages/RequestsPage.tsx` | A user's own requests; the queue. The queue approves through `AddModal`. |
| `components/RequestQuota.tsx`, `components/PersonalNotifications.tsx` | What is left of a limit; a user's own channels, under My requests. |
| `pages/UsersPage.tsx` | The rules of a requester. |
| `components/ReadingListPanel.tsx`, `components/RecommendedRow.tsx` | The AniList list, under My requests; the first row of Discover. |

`RequesterApp` has Find a title (`AddPage`), Discover (when on), My requests. The administrator's menu shows Requests only when there is a requester or a request (`health.requests.used`).

## Rules that must hold

| Rule | Test in `tests/test_requests.py` |
|---|---|
| Two approvals at the same moment add one series. | `test_two_administrators_approve_at_the_same_moment` |
| A crash leaves all of an approval or nothing, and the first search is not lost. | `test_a_crash_leaves_all_of_an_approval_or_nothing` |
| A catalogue that is down delays the first search; it runs once. | `test_the_first_search_waits_for_the_catalogue`, `test_an_outage_after_the_approval_only_delays_the_search` |
| What the library covers cannot be requested without end. | `test_the_library_covers_a_title_once_for_each_wish` |
| A user sees and withdraws only their own requests. | `test_a_requester_sees_and_changes_only_their_own` |
| The content limit holds for a direct call. | `test_a_content_limit_also_holds_for_a_direct_request` |
| An account with a content limit has no comics on any path. | `test_an_account_with_a_limit_has_no_comics` (`test_comic_requests.py`) |
| One user cannot spend the Comic Vine key. | `test_one_user_cannot_spend_the_key` (`test_comic_requests.py`) |
| A limit holds for requests at the same moment. | `test_a_limit_holds_for_requests_at_the_same_moment` (`test_request_rules.py`) |
| A user's address cannot name a host. | `test_an_address_cannot_name_a_host` (`test_request_rules.py`) |
| A reading list keeps the limits of its user. | `test_planned_titles_become_requests_within_the_limit` (`test_reading_lists.py`) |
| Recommendations use only the user's own bookmarks. | `test_recommendations_follow_only_your_own_reading` (`test_reading_lists.py`) |
| Text from users has no control characters. | `test_clean_text` |
