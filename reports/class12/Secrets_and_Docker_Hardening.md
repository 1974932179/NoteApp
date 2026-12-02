# Class 12 — Credential rotation and Docker hardening

**Name:** Siyuan Wu

**Lab date:** 1 December 2026

I rotated the local NotesApp database password and signing keys, then rebuilt
the Web service to run with a dedicated Linux account and narrower filesystem
access. The existing PostgreSQL volume and encrypted comments were preserved.

## Git history

The history search identified commits that touched the database password and
signing keys, including `11ef180` for Docker Compose and `7010de7` for the Web
Dockerfile. The previous configuration contained hardcoded credentials, and
the Dockerfile created a configuration file and a sample credential backup
inside the image. An exposed value can remain in older Git revisions, so
rotation was required to retire the previous credentials.
[Git history screenshot](screenshots/01-git-history.png)

## Credential rotation

I created independent replacement values for `POSTGRES_PASSWORD`,
`JWT_SECRET`, and `SECRET_KEY` in the local, Git-ignored `.env`. Compose now
passes the required values to the services, and the Flask app reads them
from its environment. The tracked example lists variable names with empty
values. I kept the original comment encryption key so the application
could decrypt existing comments.

I updated the password of the `notesapp` role in the existing PostgreSQL
database, then checked authentication from the Web container. The previous
database password returned **password authentication failed**. A separate
check confirmed that the replacement password connected successfully.
[Old password rejection](screenshots/02-db-password-rejected.png)

## Container permissions

The Web image now runs as the dedicated `notesapp` user. I removed the
Docker socket and whole-project mounts from the Web service and removed the
image build steps that wrote the sample credentials. The log and backup
directories use mode `0750`, and the log file uses `0640`, with
`notesapp` as owner and group.

After rebuilding, `id` reported `uid=999(notesapp)` and
`gid=999(notesapp)`. The directory and log permissions matched the expected
modes, and the check printed **Docker socket absent**.
[Container verification](screenshots/03-container-hardening.png)

## App verification

After signing in over local HTTPS, the teacher's **All grades** page
displayed the original records and decrypted comments. In particular,
Alice's Computer Science record (ID 2) still showed **10.0** and
`class 11 form check`, a value saved in the previous lab. This confirmed
that the app could still connect to the existing database and read the
retained data. [Teacher grades page](screenshots/04-teacher-grades.png)

Compose configuration validation and all nine local regression tests passed.
AI assistance was used to draft the report and run verification checks.
