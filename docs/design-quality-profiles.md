# Quality profiles

A quality profile says where the files of a series may come from, which of
those sources are good enough to keep, and which words in a release name make
one release better than another. A series without a profile behaves exactly as
before: the global source order, title rules and release preference apply.

## The profile

| Part | Meaning |
| --- | --- |
| Sources | An ordered list, best first. Every kind that is not listed is not allowed |
| Tier | Each listed source is **permanent** (good enough to keep) or **temporary** (better than nothing) |
| Terms | Words or phrases with a score, positive or negative, matched against indexer release names |
| Cutoff | The term score from which a file from a permanent source is final |
| Upgrades | Whether better releases may replace files that are not final. Off by default |

The source kinds are the ones Tankarr can tell apart without guessing:
`usenet`, `torrent` and `direct` (a public library such as archive.org) for
indexer releases, and `official`, `origin`, `scan_hq`, `aggregator` and
`unknown` for the pages of configured sources, as in the existing source
ranking.

## One decision, one order

The profile is part of the shared decision path (`release_decision.py`), not a
second set of rules next to it. A release first has to be the right work and
the right book or chapter; the profile cannot make a wrong release acceptable.
Then:

1. A source kind that the profile does not list is refused, with that reason
   shown in Interactive Search and in the history of the book or chapter.
2. Permanent sources come before temporary ones, and sources of one tier keep
   the order of the list.
3. Releases of the same source kind are ordered by the term score, and after
   that by the existing rules.

The global required and blocked terms still apply to every series. Pages of
configured sources use the same list: a release of a kind that is not allowed
is not queued, and its slot stays in Wanted with the reason. An explicit
source order in Settings and a source chosen for the series still go first
among the allowed releases. A person can always choose any release by hand.

## Replacing files

A file is *final* when it comes from a permanent source and its term score is
at least the cutoff. Only a file that is not final may be replaced, and only
by a release that is strictly better: a better tier, or the same tier and a
higher term score. An equal release never replaces anything, so two similar
releases cannot replace each other in turn.

Where a file came from is read from what Tankarr recorded when it imported the
file. A file without that record (imported before this version, or added by
hand) is final. A file from a source that the profile no longer allows is not.

Pages of configured sources are replaced by such pages, and indexer releases
by indexer releases. Between pages only the tier counts, because they have no
release name to score. A whole book that replaces its loose chapters is a
separate, existing setting. A pack never replaces a single book.

The owned file is never touched before its replacement is there. The new
release is downloaded, checked and packaged like any other import. Only then
does the new file take the slot, in one step with the move of the old file to
the recycle bin, from where it can be brought back by hand. A replacement that fails any check
leaves the owned file where it is.

Upgrades look only at releases that Tankarr reads anyway: the pages its
sources list, and the indexers' feed. They do not add searches.

## Not included

- Page resolution and file size as criteria. They are known only after the
  download, when the decision has been made.
- A profile for the whole library. The global settings are that.
- Translation candidates. They are chosen in another language and have rules
  of their own.
