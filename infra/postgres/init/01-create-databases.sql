-- Runs ONCE, only when the postgres data volume is empty
-- (docker-entrypoint-initdb.d semantics). To re-run: docker compose down -v
--
-- One database + one login role per service. The role owns its database and
-- has no CONNECT right on any other one, so "Booking Service queries users_db"
-- fails with a permission error instead of silently working.
--
-- CREATEDB is granted ONLY so pytest-django can create test_<db> inside the
-- container. Remove it in any shared/production environment.
-- Passwords are development values; production uses a secret store.

CREATE ROLE user_svc    LOGIN PASSWORD 'user_svc_pw'    CREATEDB;
CREATE ROLE event_svc   LOGIN PASSWORD 'event_svc_pw'   CREATEDB;
CREATE ROLE search_svc  LOGIN PASSWORD 'search_svc_pw'  CREATEDB;
CREATE ROLE booking_svc LOGIN PASSWORD 'booking_svc_pw' CREATEDB;

CREATE DATABASE users_db   OWNER user_svc;
CREATE DATABASE events_db  OWNER event_svc;
CREATE DATABASE search_db  OWNER search_svc;
CREATE DATABASE booking_db OWNER booking_svc;

-- By default every role may CONNECT to every database (granted to PUBLIC).
REVOKE CONNECT, TEMPORARY ON DATABASE users_db   FROM PUBLIC;
REVOKE CONNECT, TEMPORARY ON DATABASE events_db  FROM PUBLIC;
REVOKE CONNECT, TEMPORARY ON DATABASE search_db  FROM PUBLIC;
REVOKE CONNECT, TEMPORARY ON DATABASE booking_db FROM PUBLIC;
