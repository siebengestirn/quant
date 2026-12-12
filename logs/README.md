# Runtime and verification logs

Repository-local logs are written here instead of private or system temporary directories.

- `tests/`: test-runner console output, JUnit reports, and isolated test temporary directories.
- `operations/`: bounded operational and provider-qualification logs.
- `recovery/`: recovery and disaster-recovery drill evidence.

Everything except this README and `.gitignore` is ignored by Git. Logs must not contain credentials, tokens, order secrets, personal account data, or unbounded raw provider payloads. A log file is operational output, not independent acceptance evidence; signed and digest-pinned release evidence belongs in the governed assurance workflow.
