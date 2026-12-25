# Distilled documentation examples

Use these examples to identify the governing principle, not as text templates. These are illustrative passages, not descriptions of any particular project. "Balanced" preserves every load-bearing fact with the least explanation the reader needs at that point.

## Preserve prerequisites, defaults, and limits

**Original:** "Run `tool sync` after installing. It syncs changed files and, by default, keeps deleted files; pass `--prune` to remove them. It requires a writable destination directory."

**Over-trimmed:** "Run `tool sync` to sync files. Use `--prune` to clean up."

**Balanced:** Keep the install prerequisite, the default behavior (deleted files are kept), the flag that changes it, and the destination-directory requirement. A shorter version that drops the default or the permission requirement makes the command fail for the reader.

When trimming, ask which facts would make a reader run the wrong command or hit an unexpected failure. Those facts stay.

## Replace change narration with current behavior

**Change narration:** "We added a retry limit because previous releases could retry forever. The new default is three attempts; previously it was unlimited."

**Balanced:** "Requests are retried up to three times by default. Set `max_retries` to change the limit."

Document what the product does now. Release notes and migration guides may discuss changes, but reference and how-to pages keep only the current contract.

## A how-to step includes its verification

**Incomplete:** "Start the server and check the logs."

**Balanced:** "Start the server with `tool serve --port 8080`. The process prints `listening on http://localhost:8080`; open that URL to confirm the page loads. If the port is already in use, pass a different `--port` value."

A step names the action, the observable result, and the likely recovery when it fails. Keep the failure text accurate to the real output.

## A reference entry answers the next question

**Vague:** "`timeout`: request timeout."

**Balanced:** "`timeout` (number, seconds, default `30`): maximum time to wait for a response. Values from `1` to `600` are accepted; `0` disables the timeout. A timeout returns `TIMEOUT` and does not retry."

The reference states the type, default, accepted range, and failure behavior. It does not restate the feature name.

## Commands are reproducible

**Ambiguous:** `deploy.sh /path`

**Balanced:** "From the repository root, run `./scripts/deploy.sh <target-directory>`. The target must exist and be writable. On success the script prints the deployed version; on failure it exits non-zero without changing the target."

Show the working directory, placeholder meaning, prerequisites, and observable result. Use a placeholder instead of a machine-specific path, and never paste fabricated command output.

## Keep warnings and safety limits

**Over-trimmed:** "Delete the old directory, then restart the service."

**Balanced:** "Stop the service before deleting its old directory; deleting it while the service runs can leave in-flight writes unrecovered. Restart the service after the directory is removed."

Warnings, irreversible actions, security consequences, and data-loss conditions are load-bearing facts, not decoration.

## Update alternate-language docs with the same facts

**Incomplete edit:** Add a new configuration key, its default, and its failure behavior only to the English guide.

**Balanced edit:** Add the same key, default, and failure behavior to each maintained language version, using the terminology already established in that document. Verify commands and examples in every updated version.

Do not copy a sentence mechanically if the other language uses different established terms. Match the facts, not just the sentence count.

## Localized UI copy and diagnostics

**Vague or partial:** "Failed to save."

**Balanced:** "Could not save `<file>`: permission denied. Choose a writable location or update its permissions and retry."

For user-visible text, name the subject, the failure, and the recovery when it is known. Update every locale that the project maintains, and leave code identifiers, protocol fields, and user-provided content unchanged.

## Do not turn documentation into a reasoning transcript

**Noisy:** "Because of the way the loader works, we decided to put the config check first. This means that, as mentioned above, missing keys fail early. Overall, this is a better design."

**Balanced:** "The loader validates the configuration before starting any service. A missing required key stops startup with an error that names the key."

Keep conclusions and consequences. Drop the argument with absent alternatives, planning residue, and repeated transitions.

## Deliberate keep

A short paragraph can stay unchanged when it records a limitation, compatibility promise, or migration constraint that readers need. Removing it to shorten the page would create a real risk, so keep it and note why in the review report.

## Scope check

When reviewing a document, report what was verified against the source of truth, what was left unchanged on purpose, and any unverified claim you could not confirm. Do not silently broaden the edit to unrelated pages.
