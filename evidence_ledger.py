"""An offline, human-reviewed ledger of claims and their source references."""
import argparse
import csv
import html
import io
import json
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

MAX_BYTES = 2 * 1024 * 1024
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
REVIEW_STATUSES = ("unreviewed", "confirmed by reviewer", "disputed", "needs context")


class LedgerError(ValueError):
    """An invalid input document, rather than an evidence finding."""


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise LedgerError("duplicate JSON object key")
        result[key] = value
    return result


def invalid_constant(_):
    raise LedgerError("non-standard JSON constant")


def read_ledger(path):
    with Path(path).open("rb") as handle:
        content = handle.read(MAX_BYTES + 1)
    if len(content) > MAX_BYTES:
        raise LedgerError("input exceeds 2 MiB")
    return json.loads(content.decode("utf-8"), object_pairs_hook=strict_object,
                      parse_constant=invalid_constant)


def fields(value, required, optional, location):
    if not isinstance(value, dict):
        raise LedgerError(f"{location}: expected object")
    if set(required) - value.keys():
        raise LedgerError(f"{location}: missing required field(s)")
    if value.keys() - set(required) - set(optional):
        raise LedgerError(f"{location}: unknown field(s)")


def string(value, location):
    if not isinstance(value, str) or not value.strip():
        raise LedgerError(f"{location}: expected non-empty string")
    # Allow normal line breaks and tabs, but not terminal escape controls.
    if any(ord(c) < 32 and c not in "\n\r\t" or 127 <= ord(c) <= 159
           or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise LedgerError(f"{location}: contains unsupported control character")
    return value


def identifier(value, location):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise LedgerError(f"{location}: expected a 1–64 character ASCII identifier")
    return value


def canonical_url(value, location):
    """Conservative key: lower-case scheme/host, remove fragment and default port.

    Preserve path and query exactly; never resolve or fetch the URL.
    """
    value = string(value, location)
    if any(c.isspace() or c in '<>\\' for c in value):
        raise LedgerError(f"{location}: invalid URL")
    try:
        parsed = urlsplit(value)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        raise LedgerError(f"{location}: invalid URL") from None
    if parsed.scheme not in {"http", "https"} or not host or parsed.username is not None:
        raise LedgerError(f"{location}: expected HTTP(S) URL without credentials")
    # Preserve IPv6 distinction and port; normalize empty path.
    host = host.lower()
    if ":" in host:
        host = f"[{host}]"
    default = 80 if parsed.scheme == "http" else 443
    authority = host + (f":{port}" if port is not None and port != default else "")
    return parsed.scheme.lower(), authority, parsed.path or "/", parsed.query


def audit(document):
    fields(document, ("sources", "claims"), ("title",), "ledger")
    if "title" in document:
        string(document["title"], "title")
    sources, claims = document["sources"], document["claims"]
    if not isinstance(sources, list) or not isinstance(claims, list) or not claims:
        raise LedgerError("expected sources array and a non-empty claims array")
    source_by_id, key_by_id, seen_urls = {}, {}, {}
    claim_ids, referenced, findings, details = set(), set(), [], []

    def flag(code, subject, message):
        findings.append({"code": code, "subject": subject, "message": message})

    for index, source in enumerate(sources, 1):
        where = f"sources[{index}]"
        fields(source, ("id", "url"), ("title",), where)
        sid = identifier(source["id"], where + ".id")
        if sid in source_by_id:
            raise LedgerError(f"{where}: duplicate source identifier")
        key = canonical_url(source["url"], where + ".url")
        if "title" in source:
            string(source["title"], where + ".title")
        source_by_id[sid], key_by_id[sid] = source, key
        if key in seen_urls:
            flag("duplicate-source", sid, f"same normalized URL as {seen_urls[key]}")
        else:
            seen_urls[key] = sid

    covered = 0
    for index, claim in enumerate(claims, 1):
        where = f"claims[{index}]"
        fields(claim, ("id", "text", "citations"), ("review_note", "review_status"), where)
        cid = identifier(claim["id"], where + ".id")
        if cid in claim_ids:
            raise LedgerError(f"{where}: duplicate claim identifier")
        claim_ids.add(cid)
        string(claim["text"], where + ".text")
        review_status = claim.get("review_status", "unreviewed")
        if not isinstance(review_status, str) or review_status not in REVIEW_STATUSES:
            raise LedgerError(f"{where}.review_status: expected one of " + ", ".join(REVIEW_STATUSES))
        if "review_note" in claim:
            string(claim["review_note"], where + ".review_note")
        if not isinstance(claim["citations"], list):
            raise LedgerError(f"{where}.citations: expected array")
        unique_ids, unique_urls = set(), set()
        claim_findings_before = len(findings)
        valid = []
        for reference in claim["citations"]:
            sid = identifier(reference, where + ".citations")
            if sid in unique_ids:
                flag("duplicate-reference", cid, f"source {sid} repeated")
                continue
            unique_ids.add(sid)
            if sid not in source_by_id:
                flag("unknown-reference", cid, f"source {sid} is not in the registry")
                continue
            referenced.add(sid)
            key = key_by_id[sid]
            if key in unique_urls:
                flag("duplicate-reference", cid, f"source {sid} duplicates a URL in this claim")
                continue
            unique_urls.add(key)
            valid.append(sid)
        if valid:
            covered += 1
        else:
            flag("missing-citation", cid, "no known source URL is referenced")
        details.append({"id": cid, "text": claim["text"], "citations": valid,
                        "review_note": claim.get("review_note", ""),
                        "review_status": review_status,
                        "findings": findings[claim_findings_before:]})
    return {
        "title": document.get("title", "Evidence ledger"),
        "summary": {"claims": len(claims), "claims_with_known_source": covered,
                    "sources": len(sources), "findings": len(findings)},
        "findings": findings,
        "claims": details,
        "sources": sources,
        "unreferenced_sources": [sid for sid in source_by_id if sid not in referenced],
        "limitation": "Citation coverage only; no claim, source quality, or URL reachability verified. "
                      "Human-review status is user-supplied and is not verified by this tool.",
    }


def escaped(text):
    # Present input as literal prose, not executable HTML/Markdown/images/links.
    safe = html.escape(" ".join(text.split()), quote=True)
    return re.sub(r"[\\`*_{}\[\]()#+!|~.:-]", lambda m: f"&#{ord(m[0])};", safe)


def markdown(report):
    summary = report["summary"]
    sources = {s["id"]: s for s in report["sources"]}
    lines = [f'# {escaped(report["title"])}', "", report["limitation"], "",
             f'**Coverage:** {summary["claims_with_known_source"]}/{summary["claims"]} claims; '
             f'{summary["sources"]} registered sources; {summary["findings"]} findings.',
             "", "## Claim review"]
    for claim in report["claims"]:
        lines += ["", f'### {escaped(claim["id"])}', "", escaped(claim["text"]), "",
                  f'**Human review:** {escaped(claim.get("review_status", "unreviewed"))}']
        for sid in claim["citations"]:
            source = sources[sid]
            title = escaped(source.get("title", sid))
            # Code span is intentionally not a clickable link.
            lines.append(f'- {title}: <code>{html.escape(source["url"], quote=True)}</code>')
        if not claim["citations"]:
            lines.append("- No registered citation.")
        if claim["review_note"]:
            lines.append("- Reviewer note: " + escaped(claim["review_note"]))
        for finding in claim["findings"]:
            lines.append(f'- Finding: {escaped(finding["code"])} — {escaped(finding["message"])}')
    lines += ["", "## Registry findings"]
    registry = [f for f in report["findings"] if f["code"] == "duplicate-source"]
    lines.extend(f'- {escaped(f["subject"])}: {escaped(f["message"])}' for f in registry)
    if not registry:
        lines.append("- None.")
    lines += ["", "## Unreferenced source IDs",
              ", ".join(escaped(sid) for sid in report["unreferenced_sources"]) or "None."]
    return "\n".join(lines) + "\n"


def csv_text(value):
    """Make a possibly formula-like note inert without spreadsheet-specific escapes."""
    probe = unicodedata.normalize("NFKC", value)
    stripped = probe.lstrip()
    leading = probe[:len(probe) - len(stripped)]
    if (stripped.startswith(("=", "+", "-", "@", "'"))
            or any(char in "\t\r\n" for char in leading)
            or (stripped and unicodedata.category(stripped[0]) == "Cf")):
        # Do not depend on a spreadsheet preserving an apostrophe escape.
        # JSON retains the original note.
        return "[text] " + value
    return value


def csv_report(report):
    """Export one row per claim with counts, claim findings and review metadata."""
    output = io.StringIO(newline="")
    writer = csv.writer(output, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(("id", "citation_count", "finding_codes", "review_status", "review_note"))
    for claim in report["claims"]:
        writer.writerow((claim["id"], len(claim["citations"]),
                         ";".join(f["code"] for f in claim["findings"]),
                         claim["review_status"], csv_text(claim["review_note"])))
    return output.getvalue()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", help="path to a manually curated JSON ledger")
    parser.add_argument("--format", choices=("markdown", "json", "csv"), default="markdown")
    args = parser.parse_args(argv)
    try:
        report = audit(read_ledger(args.ledger))
    except (LedgerError, OSError, UnicodeError, json.JSONDecodeError, RecursionError) as error:
        # Avoid echoing arbitrary file content or paths to CI logs.
        reason = str(error) if type(error) is LedgerError else type(error).__name__
        print(f"Input error: {reason}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(report, indent=2, ensure_ascii=True))
    elif args.format == "csv":
        output = csv_report(report)
        # Write UTF-8 and exact CSV newlines even on Windows when redirected.
        # In-memory text streams (e.g. a caller's StringIO) have no buffer.
        binary = getattr(sys.stdout, "buffer", None)
        if binary is None:
            sys.stdout.write(output)
        else:
            binary.write(output.encode("utf-8"))
    else:
        print(markdown(report), end="")
    return 1 if report["findings"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
