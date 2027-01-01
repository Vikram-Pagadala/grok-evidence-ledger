# Roadmap / contribution ideas

The following are contribution ideas; completed items are marked. Open a discussion or issue before substantial implementation.

1. **Implemented: CSV review export.** The claim-per-row CSV includes ID, distinct known citation count, finding codes, review status and notes. Spreadsheet formula handling and limits are documented; Markdown, JSON and exit codes are unchanged.
2. **Implemented: optional explicit human-review status.** The validated review_status and optional review_note are separate from automated citation findings.
3. **Help wanted: offline inline-citation importer.** Convert a deliberately small, documented subset of saved Grok inline citation syntax into proposed claim/source JSON. No network, no fabricated claim-to-source mapping, report unparsed text/ambiguous references explicitly, and use synthetic fixture tests.
