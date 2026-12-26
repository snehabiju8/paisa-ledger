-- Runs once, as the postgres superuser, when the cluster is first initialised
-- (docker-entrypoint-initdb.d). CI runs the same file with psql.
--
-- Roles:
--   ledger_owner : owns the schema; migrations and ops scripts run as this role.
--   ledger_app   : the API and worker. Gets only DML on tables, never DDL. Migrations
--                  narrow it further (e.g. ledger_entries is INSERT/SELECT only).
-- Passwords here are for local development only; override them in real deployments.

CREATE ROLE ledger_owner LOGIN PASSWORD 'owner';
CREATE ROLE ledger_app   LOGIN PASSWORD 'app';

CREATE DATABASE paisa      OWNER ledger_owner;
CREATE DATABASE paisa_test OWNER ledger_owner;
CREATE DATABASE paisa_load OWNER ledger_owner;

\connect paisa
ALTER SCHEMA public OWNER TO ledger_owner;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO ledger_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ledger_owner IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE ON TABLES TO ledger_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ledger_owner IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO ledger_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ledger_owner IN SCHEMA public
    GRANT EXECUTE ON FUNCTIONS TO ledger_app;

\connect paisa_test
ALTER SCHEMA public OWNER TO ledger_owner;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO ledger_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ledger_owner IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE ON TABLES TO ledger_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ledger_owner IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO ledger_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ledger_owner IN SCHEMA public
    GRANT EXECUTE ON FUNCTIONS TO ledger_app;

\connect paisa_load
ALTER SCHEMA public OWNER TO ledger_owner;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO ledger_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ledger_owner IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE ON TABLES TO ledger_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ledger_owner IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO ledger_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ledger_owner IN SCHEMA public
    GRANT EXECUTE ON FUNCTIONS TO ledger_app;
