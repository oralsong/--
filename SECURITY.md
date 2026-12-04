# Security

## Sensitive data

Do not commit API keys, access tokens, credentials, private task files, or runtime logs to this repository.

TaskPilot stores runtime configuration under:

```text
%LOCALAPPDATA%\TaskPilot
```

The API key is encrypted with Windows DPAPI for the current Windows user. The encrypted value may still be copied together with the user's local profile, so that directory must not be published.

## Desktop automation risk

TaskPilot sends real mouse and keyboard input to the active Windows desktop. Review the selected task, target applications, and generated plan before execution. Use the preview mode when possible and keep the stop hotkey available.

Do not run TaskPilot against untrusted task documents or untrusted source repositories without reviewing the actions it proposes.
