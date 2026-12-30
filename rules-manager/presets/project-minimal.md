## Project Rules: Minimal

Preset Canary: `RULES_CANARY_PROJECT_MINIMAL_V1`

- **Respect repository scope**: Modify only files directly relevant to the user's request and keep existing unrelated work untouched.
- **Maintain file hygiene**: Use UTF-8 without BOM and consistent LF line endings unless the project specifies otherwise.
- **Smoke-test every change**: Run at least one focused verification command after editing and report exact results.
- **Never commit secrets**: Keep tokens, local paths, and machine-specific overrides out of tracked files.
