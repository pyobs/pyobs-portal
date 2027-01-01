# Simple status of the telescope

Status: implemented, unreleased
Repos: pyobs-portal, pyobs-web-client
Date: 2027-01-01

Step 2 of `pyobs-web-client/specs/plans/2027-01-01-app-for-observers.md`.

## Goal

Someone with an account for the portal, but not for web-admin, sees in the app whether the roof is open and whether the telescope is observing.

## Decisions

- `GET /api/status/`, for every signed-in user, not public.
- An observation of a project that the user may not see is only "another project": its end, but no name, project, target or number.
- "Observing" needs an observation in `in_progress` whose time is now, or whose end passed less than 30 min ago: the end is
  only an estimate. Not without a limit, since a crashed mastermind can leave old ones in that state.
- A reservation counts if nothing is being observed. Its reason is not repeated here.
- The roof comes from web-admin's `/api/state/`, with the token the portal has already (`WEBADMIN_TOKEN`). The modules are found by their interface
  `IRoof`, so there is no new setting.
- Cached for 30 s per worker, where the roofs are for 10 min. Timeout 5 s per request. While web-admin is down, a known roof is "unknown".

## Not part of this

- A token with fewer rights: web-admin can't limit one to `state/` yet, so the portal's token still opens the whole API.
- The app: shows this to accounts that web-admin has refused. Own PR in pyobs-web-client.
