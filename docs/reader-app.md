---
description: Read your Tankarr library on iPhone and iPad with Tankarr Reader, the companion app - how to connect it, offline reading, shared bookmarks, reverse proxies and troubleshooting.
---

# Tankarr Reader for iPhone and iPad

**Tankarr Reader** is the companion app of Tankarr. It opens the books and
chapters of your library on an iPhone, an iPad or a Mac with Apple silicon,
keeps the ones you choose for offline reading, and shares its bookmarks with
Tankarr's built-in web reader.

[Get it on the App Store](https://apps.apple.com/app/tankarr-reader/id6828301550){ .md-button .md-button--primary }
[Source code](https://github.com/Renzodef/tankarr-reader){ .md-button }

It is free, needs iOS or iPadOS 17 and has no account of its own. It needs
**Tankarr 0.25 or later**: from that version Tankarr answers the app directly,
and there is nothing to install or to switch on next to it.

![The library in Tankarr Reader: covers with type and publication status](assets/screenshots/reader-app-library.webp){ width="32%" }
![A series in Tankarr Reader: status, missing chapters, authors and the chapter list](assets/screenshots/reader-app-series.webp){ width="32%" }
![A page open in Tankarr Reader, read from right to left](assets/screenshots/reader-app-page.webp){ width="32%" }

## Connect the app

1. Open the app. On the first start it shows **Connection**; later you find it
   in the **⋯** menu of the library.
2. Enter the address of your Tankarr, the same one you open in the browser:
    - **Local address** for your home network: the server's `.local` name, for
      example `http://nas.local:8787`, or its private IPv4 address;
    - **HTTPS address** for a server you reach from outside, for example
      `https://tankarr.example.com`.

    One of the two is enough. With both, **Automatic** tries the local address
    first and then the HTTPS one.
3. Enter the user name and password you use to sign in to Tankarr, then tap
   **Connect**. Every [user](configuration.md#users-and-roles) with a password
   can connect, not only an administrator.

The app accepts plain `http://` only for addresses of a local network:
`localhost`, names ending in `.local` and private IPv4 addresses. Everything
else needs `https://`, because the login travels with every request. If Tankarr
runs under a [URL base](configuration.md), include it in the address:
`https://example.com/tankarr`.

## What it can do

- Browse and search the library, with covers, publication status and the number
  of missing books or chapters.
- Read page by page or by continuous scrolling, in the direction Tankarr knows
  for the series.
- Download books and chapters to the device and read them without a network.
- Save, move and remove bookmarks. They are the bookmarks of the
  [built-in reader](how-it-works.md#built-in-reader-and-bookmarks): save one on
  the phone and the browser continues from there, and the other way round.

The app cannot change anything else. It does not add series, start searches or
downloads on the server, or delete files.

The app can also announce new chapters with push notifications. That needs a
separate notification service with an Apple key, which Tankarr does not
include, so the app does not offer it when it is connected to Tankarr. Use
Tankarr's own [notifications](integrations.md#notifications) instead.

## Accounts in the app

Each account has its own bookmarks, the same ones as in the browser. A requester
sees less than an administrator:

- the series with books, without those that Tankarr still waits for;
- no links to catalogue pages, and no titles of the downloaded releases;
- with a [content limit](configuration.md#users-and-roles), only the series
  within it. The others are not listed, and their covers, books and pages are
  not found. Books that were saved on the device before the limit was set stay
  there: remove them in the app.

An app key does not open the app, and neither does an account that signs in only
through an identity provider, because it has no password in Tankarr.

## Behind a reverse proxy

The app talks to the paths under `/v1/` with HTTP Basic authentication and does
not follow redirects.

- A proxy that only forwards requests needs no extra rule. It must pass the
  `Authorization` header on, which is the default of the common ones.
- A proxy that signs users in itself (Authelia, Authentik, Caddy
  `forward_auth`) answers with a login page the app cannot fill in. Let the
  paths under `/v1/` through without the proxy's login. Tankarr still asks for
  its own user name and password there, and slows down repeated failures. This
  is also true with `TANKARR_AUTH_METHOD=external`, where the proxy's word is
  enough for everything else. Set `TANKARR_AUTH_USERNAME` and
  `TANKARR_AUTH_PASSWORD` for the app.

## When it does not connect

| What you see | What to check |
| --- | --- |
| "Invalid reader username or password." | Use the user name and password of your Tankarr account, not the API key or an app key. A wrong password is refused at home too, also with `TANKARR_AUTH_REQUIRED_FOR_LOCAL=false`. |
| "Resource unavailable (429)" | Too many failed attempts. Wait a minute, then try again with the right password. |
| "The data couldn't be read because it isn't in the correct format." | The Tankarr version, on the System page: it must be 0.25 or later. Behind a proxy with its own login, let `/v1/` through. |
| "This address is not your configured Tankarr reader." | Another server or another library answers at this address. Sign in again to use it. |
| "Use a valid HTTPS address." | `http://` works only for addresses of the local network. Use `https://` for the others. |
| A series is not in the library | Your account may have a content limit. For an administrator the app lists the series that have a downloaded book or chapter, and the monitored ones that still miss some. |
| A series has books, but its page is empty | The reader opens CBZ archives and folders of pictures. Other files, such as PDF, are counted but not listed. |
