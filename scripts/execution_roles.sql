CREATE ROLE nirnay_runtime LOGIN;
CREATE ROLE nirnay_migrator LOGIN;

REVOKE CREATE ON SCHEMA execution FROM PUBLIC;
GRANT USAGE ON SCHEMA execution TO nirnay_runtime;
GRANT USAGE ON SCHEMA execution TO nirnay_migrator;
GRANT CREATE ON SCHEMA execution TO nirnay_migrator;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA execution TO nirnay_runtime;
REVOKE ALL ON execution.schema_migrations FROM nirnay_runtime;
GRANT SELECT ON execution.schema_migrations TO nirnay_runtime;

GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA execution TO nirnay_migrator;
ALTER DEFAULT PRIVILEGES FOR ROLE nirnay_migrator IN SCHEMA execution
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO nirnay_runtime;
