# Execution runtime and migration boundary

## Separate authorities

`NirnayRuntime` uses two distinct DSNs and role authorities. Schema deployment
is an explicit `NirnayRuntime::DeploySchema` operation using the migration DSN,
after database clock health is validated. Normal runtime construction uses
`ExecutionSchemaMode::kVerifyOnly` and performs
no `CREATE`, `ALTER`, `DROP`, or migration advisory lock. Missing, old, future,
or checksum-mismatched schemas fail closed.

Legacy `PostgresExecutionStore` callers retain `kMigrate` by default for
compatibility. The production composition root always selects verify-only mode.
`MigrateExecutionSchema` is the deployment-only entry point that applies the
existing versioned migrations through v9 and verifies their checksums.

`scripts/execution_roles.sql` is a reviewed role template for an administrator;
it is not executed by the runtime or tests. The migration role owns schema
changes. The runtime role has table DML and read-only access to
`execution.schema_migrations`, but cannot create schema objects or write
migration history. New tables default to read-only for the runtime role until an
administrator explicitly grants their DML, so future migrations cannot silently
expand runtime authority. Distinct DSNs are required even in local tests; test
DSNs do not prove production role isolation, TLS, or administrator acceptance.

## Time authority

`PostgresExecutionClock` reads database `clock_timestamp()` and converts it to
signed 64-bit UTC nanoseconds with exact integer arithmetic. System UTC and
monotonic readings are health evidence only. There is no system-time fallback.
Malformed timestamps, unavailable connections, skew, or regression cause the
existing clock validator to latch failure. DSNs and passwords are not included
in error messages. Dispatch lease additions are checked for signed 64-bit
overflow.

## Fail-closed composition

A successfully constructed runtime has verified the migrated schema and healthy
database clock. It can verify the existing execution projection, but it exposes
no transport or dispatch method. Production trust distribution, broker
transport, and independent approval are unavailable, so its route remains
`NO_ROUTE` with an explicit blocking reason.

Local migration and runtime tests prove construction and failure semantics only.
They do not qualify production roles, TLS, backup/restore, failover, broker
access, or live authorization. `NO_TRADE`, `EXECUTION_MODE=DISABLED`, and
`LIVE_TRADING_ENABLED=false` remain unchanged.
