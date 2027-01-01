# Push notifications for observations

Status: implemented, unreleased
Repos: pyobs-portal, pyobs-web-client
Date: 2027-01-01

Step 3 of `pyobs-web-client/specs/plans/2027-01-01-app-for-observers.md`.

## Decisions

- Only push messages to the Android app, no email. Everyone else looks in the portal.
- Reported: an observation that goes from `in_progress` to completed, failed or aborted. A start as well, but that is off by default.
- Not if its end is more than an hour ago: after a crash the mastermind marks what was left as aborted.
- Only members of the project, checked when sending. Superusers only if they are members, readers of a public project not at all.
- Each user chooses the events and can mute projects.
- A device belongs to who signed in on it last.
- Sent by the Celery worker. Saving an observation never waits for it or fails because of it. What can't be sent is lost.
- Messages pass through Google, so they only have the name of the task, the state, the site and the number of the observation.
- Off without `FIREBASE_CREDENTIALS_FILE`. One key per site, which should only be allowed to send messages.

## Open

- The app: register the device, settings page, a tap opens the observation (step 4, pyobs-web-client).
- The key for each site, and the file in the `celery` container. The `web` container needs the setting too, but not the file.
- Why an observation has failed (step 5).
